"""Publication must retain its SQL lock until Git and SQL finish together."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime
from threading import Barrier, Event
from uuid import uuid4

import pygit2
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker
from typer.testing import CliRunner

from backend.app.db import make_engine
from backend.cli import main as cli_main
from backend.context_versions.adapters.git_libgit2 import GitSnapshotStore
from backend.context_versions.application import ContextVersionWriter
from backend.context_versions.codecs import MarkdownCodec
from backend.context_versions.domain import ContextVersionStorageError
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.library import LibraryItemTombstone
from backend.models.mcp_trace import MCPWriteIdempotency
from backend.models.review import ReviewItem
from backend.repositories.context_page_repo import get_page_by_id_for_update
from backend.schemas.page import ContextCombineDiffRequest
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.context_draft_workflow import parents_for
from backend.services.context_lifecycle import (
    apply_context_publication,
    combined_context_draft_target_id,
    combined_draft_requires_human_review,
)
from backend.services.context_version_storage import (
    ContextStorageServiceError,
    align_publication,
    verify_context_storage,
)
from backend.services.db_write_intent import acquire_write_intent
from backend.services.document_references import deleted_document_references
from backend.services.page_service import PageConflictError, PageService
from backend.services.review_service import ReviewService
from backend.tests.integration.test_context_review_publish import (
    ACTOR_UUID,
    _approve,
    _detail,
    _published_page_with_draft,
)
from backend.utils.block_identity import block_map_is_stale
from backend.utils.content_hash import content_hash


def test_combining_a_shared_draft_rolls_back_and_replays_one_confirmation(
    _empty_sqlite_schema,
    tmp_path,
    monkeypatch,
):
    database = tmp_path / "combine.sqlite"
    with sqlite3.connect(database) as connection:
        _empty_sqlite_schema.backup(connection)
    engine = make_engine(f"sqlite+pysqlite:///{database}")
    store = GitSnapshotStore(tmp_path / "repositories")
    writer = ContextVersionWriter(store, store)
    factory = sessionmaker(
        engine,
        expire_on_commit=False,
        info={"context_snapshot_store": store, "context_version_writer": writer},
    )
    try:
        with factory.begin() as session:
            workspace_id = seed_default_workspace(session).id
        service = PageService(factory)
        actor = {
            "actor_kind": "human",
            "actor_id": str(uuid4()),
            "actor_provenance": "browser_session",
        }
        body = (
            "# Shared draft\n\n"
            + "\n\n".join(f"Paragraph {number:02d}." for number in range(18))
            + "\n"
        )
        original = service.write_page(
            workspace_slug="default",
            slug="draft-combine",
            title="Shared draft",
            body_md=body,
            **actor,
        )

        def save(base, before, after, *, historical=False, author=actor):
            return service.autosave_page(
                page_id=original.id,
                workspace_id=workspace_id,
                version_id=base.version_id,
                base_version_id=base.version_id,
                base_content_hash=base.content_hash,
                expected_editing_revision=base.editing_revision,
                title=base.title,
                body_md=base.body_md.replace(before, after),
                idempotency_key=str(uuid4()),
                start_from_version_id=base.version_id if historical else None,
                **author,
            )

        def preview(draft, *, bring_in=False, combine_diff=None, **options):
            return service.preview_context_merge(
                original.id,
                draft.version_id,
                workspace_id,
                for_bring_in=bring_in,
                combine_diff=combine_diff,
                rest=combine_diff is not None,
                **options,
                **actor,
            )

        publication_draft = save(original, "Paragraph 05.", "Published contribution.")
        publication_preview = preview(publication_draft)
        publication = service.publish_draft(
            page_id=original.id,
            version_id=publication_draft.version_id,
            reason="Set the new head",
            workspace_id=workspace_id,
            publish_despite_findings=False,
            expected_editing_revision=publication_preview["editing_revision"],
            expected_published_version_id=original.version_id,
            result_hash=publication_preview["result"]["result_hash"],
            **actor,
        ).page
        named = save(publication, "Paragraph 06.", "가져온 단락 🙂\n\nParagraph 06.")
        named = save(named, "Paragraph 07.", "Named commit contribution.")
        named = save(named, "Paragraph 16.", "Named triple alternative.")
        service.discard_context_edit(
            original.id,
            named.version_id,
            workspace_id,
            idempotency_key="freeze-named-commit",
            **{key: actor[key] for key in ("actor_kind", "actor_id")},
        )
        removed_library_id = uuid4()
        inline_citation = (
            f"@cite{{/workspaces/{workspace_id}/library/items/{removed_library_id}}}"
        )
        long_edit = (
            "Source contribution. " + "가" * 24_000 + f" End of edit. {inline_citation}"
        )
        source = save(original, "Paragraph 11.", long_edit, historical=True)
        with factory.begin() as session:
            session.add(
                LibraryItemTombstone(
                    workspace_id=workspace_id,
                    library_item_id=removed_library_id,
                    uri="upload://combined-source",
                    title="Deleted source evidence",
                    citations=[
                        {
                            "citation_type": "document_reference",
                            "target_id": str(source.version_id),
                            "registration_origin": "inline",
                            "metadata_present": False,
                        }
                    ],
                )
            )
        first_save = Barrier(2, timeout=10)

        def save_to_destination(before, after, author):
            begun = service.begin_context_edit(
                original.id,
                workspace_id,
                author["actor_kind"],
                author["actor_id"],
                author["actor_provenance"],
                str(uuid4()),
            )
            assert begun.version_id == publication.version_id
            assert begun.start_from_version_id == publication.version_id
            first_save.wait()
            return save(begun, before, after, historical=True, author=author)

        with ThreadPoolExecutor(max_workers=2) as writers:
            editor_a = writers.submit(
                save_to_destination, "Paragraph 00.", "Destination contribution.", actor
            )
            editor_b = writers.submit(
                save_to_destination,
                "Paragraph 03.",
                "Other destination contribution.",
                {**actor, "actor_id": str(uuid4())},
            )
            first, second = editor_a.result(timeout=15), editor_b.result(timeout=15)
        assert first.version_id == second.version_id
        destination = max((first, second), key=lambda saved: saved.editing_revision)
        assert "Destination contribution." in destination.body_md
        assert "Other destination contribution." in destination.body_md
        request = service.submit_context_edit_for_review(
            original.id,
            source.version_id,
            workspace_id,
            expected_editing_revision=source.editing_revision,
            idempotency_key="review-source",
            **actor,
        )
        # A person's change request on F must follow the bytes into D (G10).
        with factory.begin() as session:
            session.get(ReviewItem, request.review_item_id).status = "changes_requested"
        old = preview(source, bring_in=True, combine_diff=ContextCombineDiffRequest())
        assert old["bring_in"]["destination_version_id"] == destination.version_id
        assert old["bring_in"]["source_open_review_count"] == 1
        assert old["result"] is None and old["keep_both"] is None
        assert old["combine_diff"]["next_cursor"] is not None
        assert old["combine_diff"]["references_changed"] is True

        destination = save(
            destination, "Paragraph 02.", "Newer destination contribution."
        )
        with pytest.raises(PageConflictError) as stale_diff:
            preview(
                source,
                bring_in=True,
                combine_diff=ContextCombineDiffRequest(
                    cursor=old["combine_diff"]["next_cursor"],
                    confirmation_hash=old["bring_in"]["confirmation_hash"],
                    result_hash=old["combine_diff"]["result_hash"],
                ),
            )
        assert stale_diff.value.server_editing_revision == destination.editing_revision

        def combine(seen, *, key):
            return service.bring_in_context_version(
                original.id,
                source.version_id,
                workspace_id,
                source.editing_revision,
                key,
                confirmation_hash=seen["bring_in"]["confirmation_hash"],
                result_hash=seen["combine_diff"]["result_hash"],
                **actor,
            )

        with pytest.raises(PageConflictError) as stale:
            combine(old, key="stale")
        assert stale.value.server_editing_revision == destination.editing_revision
        seen = preview(source, bring_in=True, combine_diff=ContextCombineDiffRequest())
        full = preview(source, bring_in=True)
        assert seen["combine_diff"]["result_hash"] == full["result"]["result_hash"]
        assert [
            (item["state"], item["title"], item["metadata_present"])
            for item in full["result_references"]
        ] == [("deleted", "Deleted source evidence", False)]
        heads = store.list_heads(workspace_id)

        def fail_after_save(*_args, **_kwargs):
            raise RuntimeError("projection stopped")

        with monkeypatch.context() as patches:
            patches.setattr(service, "_refresh_page_links", fail_after_save)
            with pytest.raises(RuntimeError, match="projection stopped"):
                combine(seen, key="combine-once")
        assert store.list_heads(workspace_id) == heads
        with factory() as session:
            rolled_back = session.get(ContextPageVersion, source.version_id)
            saved = session.get(ContextPageVersion, destination.version_id)
            assert (
                rolled_back.version_status == "draft" and rolled_back.commit_oid is None
            )
            assert saved.editing_revision == destination.editing_revision
            assert source.version_id not in parents_for(session, saved)
            assert not deleted_document_references(session, saved)
            assert (
                session.get(ReviewItem, request.review_item_id).status
                == "changes_requested"
            )
            receipt = select(MCPWriteIdempotency.id).where(
                MCPWriteIdempotency.idempotency_key == "combine-once"
            )
            assert session.scalar(receipt) is None

        combined = combine(seen, key="combine-once")
        assert combined.version_id == destination.version_id
        assert combined.editing_revision == destination.editing_revision + 1
        assert "Source contribution." in combined.body_md
        assert "Newer destination contribution." in combined.body_md
        assert [
            (item.state, item.title, item.metadata_present)
            for item in combined.references
        ] == [("deleted", "Deleted source evidence", False)]
        replayed = combine(seen, key="combine-once")
        assert replayed._replayed
        assert replayed.model_dump() == combined.model_dump()
        assert store.list_heads(workspace_id) == heads
        with factory() as session:
            frozen = session.get(ContextPageVersion, source.version_id)
            assert frozen.version_status == "closed" and frozen.commit_oid is not None
            assert frozen.body_md == source.body_md
            assert (
                combined_context_draft_target_id(session, frozen)
                == destination.version_id
            )
            assert source.version_id in combined.parent_version_ids
            assert session.get(ReviewItem, request.review_item_id).status == "withdrawn"
            assert combined_draft_requires_human_review(
                session, session.get(ContextPageVersion, destination.version_id)
            )

        # F/D conflict before a named commit introduces earlier Unicode lines.
        # The import has no additional overlap until D also edits its paragraph.
        source = save(original, "Paragraph 11.", "Source alternative.", historical=True)
        original_conflict = preview(source, bring_in=True)
        named_pin = {"commit_version_id": named.version_id}
        imported = preview(source, bring_in=True, **named_pin)
        left, right = imported["keep_both"], imported["latest"]
        first = original_conflict["keep_both"]["conflicts"]
        assert len(first) == len(left["conflicts"]) == len(right["conflicts"]) == 1
        region = left["conflicts"][0]
        assert region["ours"] == first[0]["ours"] == "Source alternative.\n"
        assert region["theirs"] == first[0]["theirs"]
        assert "alternatives" not in region
        assert region["keep_both_start"] > first[0]["keep_both_start"]

        destination = save(combined, "Paragraph 07.", "Destination alternative.")
        destination = save(
            destination, "Paragraph 16.", "Destination triple alternative."
        )
        source = save(source, "Paragraph 16.", "Source triple alternative.")
        imported = preview(source, bring_in=True, **named_pin)
        left, right = imported["keep_both"], imported["latest"]
        extra, original_region, triple = left["conflicts"]
        assert extra["alternatives"] == [
            {"side": "theirs", "text": "Destination alternative.\n"},
            {"side": "named_commit", "text": "Named commit contribution.\n"},
        ]
        assert extra["ours"] == "Paragraph 07.\n"
        assert extra["theirs"] == "Destination alternative.\n"
        assert original_region["ours"] == region["ours"]
        assert original_region["theirs"] == region["theirs"]
        assert "alternatives" not in original_region
        assert triple["alternatives"] == [
            {"side": "ours", "text": "Source triple alternative.\n"},
            {"side": "theirs", "text": "Destination triple alternative.\n"},
            {"side": "named_commit", "text": "Named triple alternative.\n"},
        ]
        assert extra["keep_both_end"] <= original_region["keep_both_start"]
        assert extra["latest_end"] <= original_region["latest_start"]
        assert original_region["keep_both_end"] <= triple["keep_both_start"]
        assert original_region["latest_end"] <= triple["latest_start"]
        for candidate in (left, right):
            assert not block_map_is_stale(candidate["block_map"], candidate["body_md"])
        raw = left.get("conflict_body_md", left["body_md"])
        triple_start, triple_end = triple["keep_both_start"], triple["keep_both_end"]
        raw = raw[:triple_start] + triple["alternatives"][0]["text"] + raw[triple_end:]
        start, end = (
            original_region["keep_both_start"],
            original_region["keep_both_end"],
        )
        assert "Source contribution." in raw[start:end]
        manual = raw[:start] + original_region["ours"] + raw[end:]
        extra_start, extra_end = extra["keep_both_start"], extra["keep_both_end"]
        manual = (
            manual[:extra_start] + extra["alternatives"][0]["text"] + manual[extra_end:]
        )
        chosen = preview(
            source,
            bring_in=True,
            on_conflict="keep_both",
            body_md=manual,
            **named_pin,
        )
        applied = service.bring_in_context_version(
            original.id,
            source.version_id,
            workspace_id,
            source.editing_revision,
            "confirm-import-conflicts",
            confirmation_hash=chosen["bring_in"]["confirmation_hash"],
            result_hash=chosen["result"]["result_hash"],
            on_conflict="keep_both",
            result_body_md=manual,
            **named_pin,
            **actor,
        )
        assert applied.version_id == destination.version_id
        assert applied.body_md == chosen["result"]["body_md"]
        assert "Source alternative." in applied.body_md
        assert "Source contribution." not in applied.body_md
        assert "가져온 단락 🙂\n\nParagraph 06." in applied.body_md
        assert "Destination alternative.\n\nParagraph 08." in applied.body_md
        assert "Named commit contribution." not in applied.body_md
        assert "Named triple alternative." not in applied.body_md
        assert "Source triple alternative.\n\nParagraph 17." in applied.body_md
        assert "Destination triple alternative." not in applied.body_md
        assert "Paragraph 17." in applied.body_md
    finally:
        engine.dispose()


def test_same_context_publication_failure_rolls_back_before_waiting_retry(
    _empty_sqlite_schema,
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    database = tmp_path / "publication.sqlite"
    with sqlite3.connect(database) as connection:
        _empty_sqlite_schema.backup(connection)
    engine = make_engine(f"sqlite+pysqlite:///{database}")
    store = GitSnapshotStore(tmp_path / "repositories")
    writer = ContextVersionWriter(store, store)
    factory = sessionmaker(
        engine,
        expire_on_commit=False,
        info={"context_snapshot_store": store, "context_version_writer": writer},
    )
    ready, release, attempted, acquired = Event(), Event(), Event(), Event()
    failed_oids = []

    class FailAfterHead(ContextVersionWriter):
        def align_head(self, workspace_id, page_id, commit_oid):
            super().align_head(workspace_id, page_id, commit_oid)
            failed_oids.append(commit_oid)
            ready.set()
            assert release.wait(timeout=15)
            raise ContextVersionStorageError("context_repository_unavailable")

    def publish(version_id, *, fail=False):
        with factory.begin() as session:
            if not fail:
                attempted.set()
            acquire_write_intent(session)
            if not fail:
                acquired.set()
            page = get_page_by_id_for_update(session, page_id)
            version = session.get(ContextPageVersion, version_id)
            apply_context_publication(
                session,
                page=page,
                version=version,
                require_latest_draft=True,
                context_version_writer=FailAfterHead(store, store) if fail else writer,
            )
            return version.commit_oid

    try:
        with factory.begin() as session:
            workspace = seed_default_workspace(session)
            workspace_id = workspace.id
            page = ContextPage(
                workspace_id=workspace_id,
                slug="git-publication",
                title="Git publication",
            )
            session.add(page)
            session.flush()
            page_id = page.id
            first = ContextPageVersion(
                workspace_id=workspace_id,
                page_id=page_id,
                version_no=1,
                body_md="# First\n\nOriginal content.\n",
                content_hash=content_hash("# First\n\nOriginal content.\n"),
                actor_type="human",
                created_by_actor_kind="human",
                created_by_actor_id=str(uuid4()),
                version_status="draft",
                created_at=datetime(2026, 11, 9, tzinfo=UTC),
            )
            session.add(first)
            session.flush()
            first_id = first.id
            page.current_version_id = page.latest_draft_version_id = first_id
            acquire_write_intent(session)
            apply_context_publication(
                session,
                page=page,
                version=first,
                require_latest_draft=True,
                context_version_writer=writer,
            )
            original_oid, original_body = first.commit_oid, first.body_md
            second = ContextPageVersion(
                workspace_id=workspace_id,
                page_id=page_id,
                version_no=2,
                parent_version_id=first_id,
                body_md="# Second\r\n\r\nNew content.  \n",
                content_hash=content_hash("# Second\r\n\r\nNew content.  \n"),
                actor_type="human",
                created_by_actor_kind="human",
                created_by_actor_id=str(uuid4()),
                version_status="draft",
                created_at=datetime(2026, 11, 9, 1, tzinfo=UTC),
            )
            session.add(second)
            session.flush()
            second_id, second_body = second.id, second.body_md
            page.current_version_id = page.latest_draft_version_id = second_id
        assert store.list_heads(workspace_id) == {page_id: original_oid}

        with ThreadPoolExecutor(max_workers=2) as executor:
            failing = executor.submit(publish, second_id, fail=True)
            try:
                assert ready.wait(timeout=15)
                waiting = executor.submit(publish, second_id)
                assert attempted.wait(timeout=15)
                # Prove a real SQLite writer is held. No sleep or throughput
                # threshold stands in for the transaction's locking behavior.
                with sqlite3.connect(database, timeout=0) as probe:
                    with pytest.raises(sqlite3.OperationalError, match="locked"):
                        probe.execute("UPDATE workspace SET slug=slug WHERE 1=0")
                assert not acquired.is_set()
                with factory() as session:
                    assert (
                        session.get(ContextPage, page_id).current_published_version_id
                        == first_id
                    )
                    assert session.get(ContextPageVersion, second_id).commit_oid is None
                assert store.list_heads(workspace_id) == {page_id: failed_oids[0]}
            finally:
                release.set()
            with pytest.raises(ContextStorageServiceError):
                failing.result(timeout=15)
            published_oid = waiting.result(timeout=15)

        assert acquired.is_set()
        assert published_oid == failed_oids[0]
        with factory() as session:
            first = session.get(ContextPageVersion, first_id)
            second = session.get(ContextPageVersion, second_id)
            assert first.version_status == "superseded_snapshot"
            assert first.body_md == original_body
            assert first._body_md is None
            assert second.version_status == "published_snapshot"
            assert second.body_md == second_body
            assert second.content_byte_size == len(second_body.encode("utf-8"))
            assert (
                session.get(ContextPage, page_id).current_published_version_id
                == second_id
            )
        assert store.list_heads(workspace_id) == {page_id: published_oid}
        assert store.read(
            workspace_id=workspace_id,
            page_id=page_id,
            commit_oid=published_oid,
            descriptor=MarkdownCodec.descriptor,
        ) == second_body.encode("utf-8")
        repository = pygit2.Repository(store.repository_path(workspace_id))
        try:
            assert [str(oid) for oid in repository[published_oid].parent_ids] == [
                original_oid
            ]
        finally:
            repository.free()
        verified = CliRunner().invoke(
            cli_main.app,
            ["context", "storage", "verify", "--db", str(engine.url)],
        )
        assert verified.exit_code == 0, verified.output
        assert "Verified 2 snapshots" in verified.output
        # Replaying this published snapshot reuses its commit and aligns a
        # stale derived head without ever making the commit its own parent.
        store.set_head(workspace_id, page_id, original_oid)
        stale = CliRunner().invoke(
            cli_main.app,
            ["context", "storage", "verify", "--db", str(engine.url)],
        )
        assert stale.exit_code == 2
        assert "context_snapshot_invalid" in stale.output
        with factory.begin() as session:
            acquire_write_intent(session)
            page = get_page_by_id_for_update(session, page_id)
            apply_context_publication(
                session,
                page=page,
                version=session.get(ContextPageVersion, second_id),
                require_latest_draft=False,
                context_version_writer=writer,
            )
        assert store.list_heads(workspace_id) == {page_id: published_oid}
    finally:
        release.set()
        engine.dispose()


def test_git_bodies_follow_publication_undo_and_storage_failure(
    session_factory, page_service
):
    """One DB traversal covers the body/map pair through undo and restore."""
    with session_factory.begin() as session:
        workspace, published, draft = _published_page_with_draft(session, "Git bodies")
        workspace_id, page_id = workspace.id, published.page_id
        old_id, current_id = published.draft_version_id, draft.draft_version_id
        old = session.get(ContextPageVersion, old_id)
        current = session.get(ContextPageVersion, current_id)
        old_body, current_body = old.body_md, current.body_md
        old_map = deepcopy(old.block_map)
        original_saved_at = old.last_saved_at
        approved = _approve(session, workspace_id, draft.review_item_id)
        current_body = current.body_md
        store = session.info["context_snapshot_store"]
        current_oid = current.commit_oid
        assert old._body_md is None and old._block_map is None
        assert old.block_map == old_map and old._block_map is None
        assert old.body_md == old_body and old._body_md is None
        assert old.last_saved_at == original_saved_at
        # The synonym preserves raw SQL expressions and never materializes a
        # historical read back into the database.
        assert (
            session.scalar(
                select(ContextPageVersion.body_md).where(
                    ContextPageVersion.id == old_id
                )
            )
            is None
        )
        ReviewService().undo_decision(
            session,
            workspace_id,
            draft.review_item_id,
            approved.undo.decision_id,
            actor_kind="human",
            actor_id=str(ACTOR_UUID),
            actor_user_id=ACTOR_UUID,
            actor_role="owner",
            actor_provenance="browser_session",
        )
        assert old._body_md == old_body
        assert old._block_map == old_map
        assert old.last_saved_at == original_saved_at
        assert current._body_md is None and current.body_md == current_body
        assert current.commit_oid == current_oid and current.version_status == "closed"
        assert store.list_heads(workspace_id)[page_id] == old.commit_oid

    with session_factory.begin() as session:
        old = session.get(ContextPageVersion, old_id)
        current = session.get(ContextPageVersion, current_id)
        _approve(session, workspace_id, draft.review_item_id)
        assert old._body_md is None and current.commit_oid == current_oid
        assert current._body_md == current_body
        verify_context_storage(session, store)
        # A readable Git copy must not hide an absent current DB FULL copy
        # from operator verification, even though ordinary reads can recover it.
        current.body_md = None
        with pytest.raises(ContextStorageServiceError):
            verify_context_storage(session, store)
        current.body_md = current_body
        page = session.get(ContextPage, page_id)
        page.current_published_version_id = old_id
        store.set_head(workspace_id, page_id, old.commit_oid)
        with pytest.raises(ContextStorageServiceError):
            verify_context_storage(session, store)
        page.current_published_version_id = current_id
        store.set_head(workspace_id, page_id, current_oid)
        with pytest.raises(ContextStorageServiceError):
            align_publication(session, page, None)
        assert store.list_heads(workspace_id)[page_id] == current_oid

    # Restore the historical snapshot as a new draft, whose lineage parent is
    # the current head. Its block addresses must come from the selected source.
    restored = page_service.restore_version(
        page_id=page_id,
        version_id=old_id,
        actor_kind="human",
        actor_id=str(ACTOR_UUID),
        actor_provenance="browser_session",
    )
    with session_factory() as session:
        restored_version = session.get(ContextPageVersion, restored.version_id)
        assert restored_version.body_md == old_body
        assert restored_version.block_map == old_map
        assert restored_version.version_status == "published_snapshot"
        current_id = restored_version.id
        current_oid = restored_version.commit_oid
        current_body = restored_version.body_md

    with session_factory() as session:
        historical = session.get(ContextPageVersion, old_id)
        session.expire(historical, ["_body_md"])
        session.expunge(historical)
        with pytest.raises(ContextStorageServiceError) as detached:
            _ = historical.body_md
        assert detached.value.error_code == "context_repository_unavailable"

    # A new publication may not destroy the DB's last exact copy if its
    # supposedly immutable Git snapshot differs. All SQL changes roll back.
    with pytest.raises(
        ContextStorageServiceError, match="storage operation"
    ) as failure:
        with session_factory.begin() as session:
            page = get_page_by_id_for_update(session, page_id)
            current = session.get(ContextPageVersion, current_id)
            current.body_md += "\nUnexpected mutation"
            candidate = ContextPageVersion(
                workspace_id=workspace_id,
                page_id=page_id,
                version_no=session.scalar(
                    select(func.max(ContextPageVersion.version_no)).where(
                        ContextPageVersion.page_id == page_id
                    )
                )
                + 1,
                parent_version_id=current_id,
                body_md="# Next\n",
                content_hash=content_hash("# Next\n"),
                actor_type="human",
                created_by_actor_kind="human",
                created_by_actor_id=str(ACTOR_UUID),
                version_status="draft",
            )
            session.add(candidate)
            session.flush()
            page.current_version_id = page.latest_draft_version_id = candidate.id
            apply_context_publication(
                session,
                page=page,
                version=candidate,
                require_latest_draft=True,
            )
    assert failure.value.error_code == "context_snapshot_invalid"
    with session_factory() as session:
        assert session.get(ContextPageVersion, current_id)._body_md == current_body
        assert store.list_heads(workspace_id)[page_id] == current_oid

    repository = store.repository_path(workspace_id)
    unavailable = repository.with_suffix(".offline")
    repository.rename(unavailable)
    try:
        with session_factory() as session:
            assert session.get(ContextPageVersion, current_id).body_md == current_body
            with pytest.raises(ContextStorageServiceError) as failure:
                _ = session.get(ContextPageVersion, old_id).body_md
            assert failure.value.error_code == "context_snapshot_invalid"
            # Review rows carry no body: the unreadable comparison base only
            # marks the diff unavailable and the read still succeeds.
            detail = _detail(session, workspace_id, draft.review_item_id)
            content = detail.evidence.operations[0].content
            assert content.can_diff is False
            assert content.unavailable_reason == "baseline_unavailable"
    finally:
        unavailable.rename(repository)
