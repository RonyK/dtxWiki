from importlib import import_module
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from backend.app.data_dir import data_dir
from backend.app.db import make_engine, make_session_factory
from backend.cli import main as cli_main
from backend.context_versions.adapters.git_libgit2 import GitSnapshotStore
from backend.context_versions.codecs import MarkdownCodec
from backend.models.base import Base, utc_now
from backend.models.change import ChangeSet
from backend.models.context import ContextCitation, ContextPage, ContextPageVersion
from backend.models.review import ReviewDecision, ReviewItem
from backend.models.workspace import Workspace
from backend.scripts.seed_dev import seed_default_workspace

ACTOR_ID = "00000000-0000-0000-0000-000000000010"


def _repair(database_url, mode="--apply"):
    return CliRunner().invoke(
        cli_main.app, ["context", "history", "repair", mode, "--db", database_url]
    )


def _migration():
    return import_module(
        "backend.migrations.revision_modules.v0_1.efcbcf724889_core_schema.workspace_schema"
    )


def _preflight_counts(session_factory):
    with session_factory.kw["bind"].connect() as connection:
        return _migration()._context_history_preflight_counts(connection)


def test_context_history_repair_dry_run_reports_without_mutation(tmp_path: Path):
    database_url, session_factory, page_id, head_id, rogue_id = _repairable_database(
        tmp_path
    )
    before = _history_snapshot(session_factory, page_id)

    result = _repair(database_url, "--dry-run")

    assert result.exit_code == 1
    assert "violations=4 repairable=4 blocking=0" in result.stdout
    assert "published_head_status_mismatch" in result.stdout
    assert "published_head_graph_mismatch" in result.stdout
    assert "published_head_marked_as_draft_head" in result.stdout
    assert "extra_published_snapshot" in result.stdout
    assert str(head_id) in result.stdout
    assert str(rogue_id) in result.stdout
    assert _history_snapshot(session_factory, page_id) == before


def test_context_history_repair_apply_uses_canonical_lineage(tmp_path: Path):
    database_url, session_factory, page_id, head_id, rogue_id = _repairable_database(
        tmp_path
    )
    before = _preserved_history_evidence_snapshot(session_factory, page_id)

    result = _repair(database_url)
    assert result.exit_code == 0, result.output
    assert _preserved_history_evidence_snapshot(session_factory, page_id) == before
    page_state, versions = _history_snapshot(session_factory, page_id)
    assert page_state == (head_id, head_id, None)
    assert versions[head_id] == ("published_snapshot", "linear")
    assert versions[rogue_id] == ("superseded_snapshot", "linear")
    with session_factory() as session:
        assert session.get(ContextPageVersion, head_id)._body_md is not None
        historical = session.get(ContextPageVersion, rogue_id)
        assert historical._body_md is None
        assert historical.block_map is None

    second = _repair(database_url)
    assert second.exit_code == 0, second.output
    assert "pages=0 versions=0" in second.stdout
    assert _history_snapshot(session_factory, page_id) == (page_state, versions)


def test_context_history_repair_refuses_ambiguous_apply_and_uses_exit_codes(
    tmp_path: Path,
):
    (
        database_url,
        session_factory,
        page_id,
        repairable_page_id,
    ) = _blocked_database(tmp_path)
    before = (
        _history_snapshot(session_factory, page_id),
        _history_snapshot(session_factory, repairable_page_id),
    )
    dry_run = _repair(database_url, "--dry-run")
    apply = _repair(database_url)

    assert dry_run.exit_code == 1
    assert "published_head_cross_page" in dry_run.stdout
    assert "current_version_cross_page" in dry_run.stdout
    assert "latest_draft_cross_page" in dry_run.stdout
    assert "current_version_unset" in dry_run.stdout
    assert "blocking=4" in dry_run.stdout
    assert apply.exit_code == 2
    assert (
        _history_snapshot(session_factory, page_id),
        _history_snapshot(session_factory, repairable_page_id),
    ) == before


def test_context_history_repair_apply_is_scoped_per_page(tmp_path: Path):
    (
        database_url,
        session_factory,
        blocked_page_id,
        repairable_page_id,
    ) = _mixed_repairable_and_blocked_database(tmp_path)
    before_blocked = _history_snapshot(session_factory, blocked_page_id)

    result = _repair(database_url)
    assert result.exit_code == 1, result.output
    assert _history_snapshot(session_factory, blocked_page_id) == before_blocked
    page_state, _versions = _history_snapshot(session_factory, repairable_page_id)
    current_id, published_id, latest_draft_id = page_state
    assert current_id == published_id
    assert latest_draft_id is None


def test_context_history_repair_clears_migration_preflight_blockers(tmp_path: Path):
    database_url, session_factory, page_id, head_id = (
        _migration_preflight_repairable_database(tmp_path)
    )

    applied = _repair(database_url)
    assert applied.exit_code == 0, applied.output
    page_state, _versions = _history_snapshot(session_factory, page_id)
    assert page_state == (head_id, head_id, None)
    assert not any(_preflight_counts(session_factory).values())


def _repairable_database(tmp_path: Path):
    database_url, session_factory, workspace_id = _empty_database(
        tmp_path / "repairable.db"
    )
    with session_factory.begin() as session:
        page = _page(workspace_id, slug="repairable-history")
        session.add(page)
        session.flush()
        head = _version(
            page.id,
            workspace_id=workspace_id,
            version_no=1,
            status="superseded_snapshot",
            graph_status="branched",
        )
        session.add(head)
        session.flush()
        rogue = _version(
            page.id,
            workspace_id=workspace_id,
            version_no=2,
            status="published_snapshot",
            graph_status="linear",
            parent_version_id=head.id,
            parent_commit_oid=head.commit_oid,
        )
        session.add(rogue)
        session.flush()
        change_set = ChangeSet(
            workspace_id=workspace_id,
            reason="Preserved history evidence",
            trigger_type="test_seed",
            actor_type="human",
            actor_id=UUID(ACTOR_ID),
            status="applied",
            risk_level="low",
        )
        session.add(change_set)
        session.flush()
        head.change_set_id = change_set.id
        citation = ContextCitation(
            workspace_id=workspace_id,
            target_kind="context_page_version",
            target_id=head.id,
            target_location={"section": "body"},
            cited_context_page_version_id=rogue.id,
            location={"paragraph": 1},
            snippet="Preserved citation evidence",
            citation_type="context_page",
            verification_status="verified",
            created_via="manual",
            created_by_actor_type="human",
        )
        review = ReviewItem(
            workspace_id=workspace_id,
            change_set_id=change_set.id,
            review_type="context_update",
            status="approved",
            risk_level="low",
            decision_summary="Preserved review evidence",
        )
        session.add_all([citation, review])
        session.flush()
        session.add(
            ReviewDecision(
                workspace_id=workspace_id,
                review_item_id=review.id,
                decision_type="approve",
                actor_type="human",
                actor_id=UUID(ACTOR_ID),
                decision_reason="Preserve the published evidence",
                resulting_review_status="approved",
                resulting_change_set_status="applied",
            )
        )
        page.current_version_id = head.id
        page.current_published_version_id = head.id
        page.latest_draft_version_id = head.id
        page.lifecycle_status = "published"
    return database_url, session_factory, page.id, head.id, rogue.id


def _blocked_database(tmp_path: Path):
    database_url, session_factory, workspace_id = _empty_database(
        tmp_path / "blocked.db"
    )
    with session_factory.begin() as session:
        page = _page(workspace_id, slug="blocked-history")
        session.add(page)
        session.flush()
        version = _version(
            page.id,
            workspace_id=workspace_id,
            version_no=1,
            status="published_snapshot",
            graph_status="linear",
        )
        session.add(version)
        session.flush()
        page.lifecycle_status = "published"

        repairable_page = _page(workspace_id, slug="repairable-but-blocked")
        session.add(repairable_page)
        session.flush()
        repairable_version = _version(
            repairable_page.id,
            workspace_id=workspace_id,
            version_no=1,
            status="superseded_snapshot",
            graph_status="linear",
        )
        session.add(repairable_version)
        session.flush()
        page.current_published_version_id = repairable_version.id
        repairable_page.current_version_id = version.id
        repairable_page.current_published_version_id = repairable_version.id
        repairable_page.latest_draft_version_id = version.id
        repairable_page.lifecycle_status = "published"
    return (
        database_url,
        session_factory,
        page.id,
        repairable_page.id,
    )


def _mixed_repairable_and_blocked_database(tmp_path: Path):
    database_url, session_factory, workspace_id = _empty_database(
        tmp_path / "mixed-repair-block.db"
    )
    with session_factory.begin() as session:
        blocked_page = _page(workspace_id, slug="ctx04-blocked")
        repairable_page = _page(workspace_id, slug="ctx04-repairable")
        session.add_all([blocked_page, repairable_page])
        session.flush()
        blocked_version = _version(
            blocked_page.id,
            workspace_id=workspace_id,
            version_no=1,
            status="published_snapshot",
            graph_status="linear",
        )
        repairable_version = _version(
            repairable_page.id,
            workspace_id=workspace_id,
            version_no=1,
            status="published_snapshot",
            graph_status="linear",
        )
        session.add_all([blocked_version, repairable_version])
        session.flush()

        blocked_page.current_published_version_id = blocked_version.id
        # Cross-page: names a version that belongs to `repairable_page`, the
        # one violation code the audit never treats as repairable.
        blocked_page.current_version_id = repairable_version.id
        blocked_page.lifecycle_status = "published"

        repairable_page.current_published_version_id = repairable_version.id
        repairable_page.current_version_id = repairable_version.id
        # Redundant overlap with no live draft behind it -- the one class
        # `_repair_context_head_pointers` clears deterministically.
        repairable_page.latest_draft_version_id = repairable_version.id
        repairable_page.lifecycle_status = "published"
    return database_url, session_factory, blocked_page.id, repairable_page.id


def _migration_preflight_repairable_database(tmp_path: Path):
    database_url, session_factory, workspace_id = _empty_database(
        tmp_path / "preflight-repairable.db"
    )
    with session_factory.begin() as session:
        page = _page(workspace_id, slug="preflight-repairable")
        session.add(page)
        session.flush()
        head = _version(
            page.id,
            workspace_id=workspace_id,
            version_no=1,
            status="published_snapshot",
            graph_status="linear",
        )
        session.add(head)
        session.flush()
        page.current_version_id = head.id
        page.latest_draft_version_id = head.id
        page.lifecycle_status = "published"
    return database_url, session_factory, page.id, head.id


def _empty_database(path: Path):
    database_url = f"sqlite+pysqlite:///{path}"
    engine = make_engine(database_url)
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    with session_factory.begin() as session:
        seed_default_workspace(session)
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        assert workspace is not None
        workspace_id = workspace.id
    return database_url, session_factory, workspace_id


def _page(workspace_id: UUID, *, slug: str) -> ContextPage:
    return ContextPage(
        id=uuid4(),
        workspace_id=workspace_id,
        slug=slug,
        title="Context History Repair",
        page_type="overview",
        tags=[],
        aliases=[],
        lifecycle_status="draft",
    )


def _version(
    page_id: UUID,
    *,
    workspace_id: UUID,
    version_no: int,
    status: str,
    graph_status: str,
    parent_version_id: UUID | None = None,
    parent_commit_oid: str | None = None,
) -> ContextPageVersion:
    version_id = uuid4()
    created_at = utc_now()
    body = f"# Context History Repair\n\nv{version_no}"
    oid = None
    if status in {"published_snapshot", "superseded_snapshot"}:
        # These fixtures model corruption after the Git migration. Provision
        # actual snapshot objects and their recorded parent edges rather than
        # bypassing the immutable Git graph required by storage validation.
        store = GitSnapshotStore(data_dir() / "repositories")
        oid = store.commit(
            workspace_id=workspace_id,
            page_id=page_id,
            version_id=version_id,
            created_at=created_at,
            payload=MarkdownCodec().encode(body),
            parents=[parent_commit_oid] if parent_commit_oid else [],
        )
        if status == "published_snapshot":
            store.set_head(workspace_id, page_id, oid)
    return ContextPageVersion(
        id=version_id,
        created_at=created_at,
        commit_oid=oid,
        content_byte_size=len(body.encode("utf-8")) if oid else None,
        workspace_id=workspace_id,
        page_id=page_id,
        parent_version_id=parent_version_id,
        version_no=version_no,
        body_md=body,
        content_hash=str(version_no) * 64,
        graph_status=graph_status,
        actor_type="human",
        actor_id=UUID(ACTOR_ID),
        version_status=status,
        created_by_actor_kind="human",
        created_by_actor_id=ACTOR_ID,
    )


def _history_snapshot(session_factory, page_id: UUID):
    with session_factory() as session:
        page = session.get(ContextPage, page_id)
        assert page is not None
        versions = session.scalars(
            select(ContextPageVersion).where(ContextPageVersion.page_id == page_id)
        ).all()
        return (
            (
                page.current_version_id,
                page.current_published_version_id,
                page.latest_draft_version_id,
            ),
            {
                version.id: (version.version_status, version.graph_status)
                for version in versions
            },
        )


def _preserved_history_evidence_snapshot(session_factory, page_id: UUID):
    with session_factory() as session:
        page = session.get(ContextPage, page_id)
        versions = session.scalars(
            select(ContextPageVersion)
            .where(ContextPageVersion.page_id == page_id)
            .order_by(ContextPageVersion.id)
        )
        return (
            _fields_except(
                page,
                "current_version_id",
                "current_published_version_id",
                "latest_draft_version_id",
                "updated_at",
            ),
            [
                _fields_except(
                    version,
                    "version_status",
                    "graph_status",
                    "commit_oid",
                    "content_byte_size",
                )
                for version in versions
            ],
            _rows_snapshot(session, ContextCitation),
            _rows_snapshot(session, ChangeSet),
            _rows_snapshot(session, ReviewDecision),
        )


def _fields_except(row, *excluded):
    return {
        column.name: getattr(row, column.name)
        for column in row.__table__.columns
        if column.name not in excluded
    }


def _rows_snapshot(session, model):
    return session.execute(select(model.__table__).order_by(model.id)).all()


def test_context_history_repair_preserves_a_draft_under_active_review(
    tmp_path: Path,
):
    """An active review corroborates the draft; repair must not strand it."""

    database_url, session_factory, page_id, head_id, draft_id = _coexist_draft_database(
        tmp_path, review_status="changes_requested"
    )
    before_reviews = _review_snapshot(session_factory)

    applied = _repair(database_url)
    assert applied.exit_code == 0, applied.output
    page_state, versions = _history_snapshot(session_factory, page_id)
    assert page_state == (head_id, head_id, draft_id)
    assert versions[draft_id] == ("draft", "linear")
    # The review still speaks for a version the page can still reach.
    assert _review_snapshot(session_factory) == before_reviews


def test_context_history_repair_refuses_ambiguous_draft_candidates(
    tmp_path: Path,
):
    """Two linear drafts and no current-pointer proof must abort, not guess."""

    database_url, session_factory, page_id, _head_id, _draft_id = (
        _coexist_draft_database(tmp_path, second_draft=True)
    )
    before = _history_snapshot(session_factory, page_id)
    dry_run = _repair(database_url, "--dry-run")
    applied = _repair(database_url)
    assert dry_run.exit_code == 1, dry_run.output
    assert "latest_draft_status_contradiction" in dry_run.stdout
    assert "blocking=1" in dry_run.stdout
    assert applied.exit_code == 2
    assert _history_snapshot(session_factory, page_id) == before


def _review_snapshot(session_factory):
    with session_factory() as session:
        return _rows_snapshot(session, ReviewItem)


def _coexist_draft_database(
    tmp_path: Path,
    *,
    second_draft: bool = False,
    review_status: str | None = None,
):
    database_url, session_factory, workspace_id = _empty_database(
        tmp_path / "coexist.db"
    )
    with session_factory.begin() as session:
        page = _page(workspace_id, slug="coexist")
        session.add(page)
        session.flush()
        old, head = _published_history(session, page)
        draft = _add_drafts(session, head, 2 if second_draft else 1)[0]
        if review_status is not None:
            change_set = ChangeSet(
                workspace_id=workspace_id,
                reason="Staged draft awaiting review",
                trigger_type="test_seed",
                actor_type="human",
                actor_id=UUID(ACTOR_ID),
                status="pending",
                risk_level="low",
            )
            session.add(change_set)
            session.flush()
            draft.change_set_id = change_set.id
            session.add(
                ReviewItem(
                    workspace_id=workspace_id,
                    change_set_id=change_set.id,
                    review_type="context_update",
                    status=review_status,
                    risk_level="low",
                    decision_summary="Draft under active review",
                )
            )
            session.flush()
        page.current_version_id = head.id
        page.current_published_version_id = head.id
        page.lifecycle_status = "published"
        # The defect under test: the draft pointer no longer names the draft.
        page.latest_draft_version_id = old.id
        ids = (page.id, head.id, draft.id)
    return database_url, session_factory, *ids


def test_context_history_repair_refuses_overlap_that_masks_live_drafts(
    tmp_path: Path,
):
    database_url, session_factory, page_id, _head_id, _draft_id = _overlap_database(
        tmp_path, draft_count=2
    )
    before = _history_snapshot(session_factory, page_id)
    dry_run = _repair(database_url, "--dry-run")
    applied = _repair(database_url)
    assert dry_run.exit_code == 1, dry_run.output
    assert "published_head_marked_as_draft_head" in dry_run.stdout
    assert "blocking=1" in dry_run.stdout
    assert applied.exit_code == 2
    assert _history_snapshot(session_factory, page_id) == before


def test_context_history_repair_restores_the_sole_draft_behind_an_overlap(
    tmp_path: Path,
):
    """One live draft is proof, so the overlap resolves to that draft."""

    database_url, session_factory, page_id, head_id, draft_id = _overlap_database(
        tmp_path, draft_count=1
    )
    with session_factory.kw["bind"].connect() as connection:
        with pytest.raises(RuntimeError, match="latest_draft_overlap_masks_live_draft"):
            _migration()._assert_context_history_preflight(connection)

    applied = _repair(database_url)
    assert applied.exit_code == 0, applied.output
    page_state, versions = _history_snapshot(session_factory, page_id)
    assert page_state == (head_id, head_id, draft_id)
    assert versions[draft_id] == ("draft", "linear")
    assert not any(_preflight_counts(session_factory).values())


def test_context_history_repair_restores_both_corrupt_pointers_from_one_draft(
    tmp_path: Path,
):
    database_url, session_factory, page_id, draft_id = _unpublished_draft_database(
        tmp_path
    )

    applied = _repair(database_url)
    assert applied.exit_code == 0, applied.output
    page_state, versions = _history_snapshot(session_factory, page_id)
    # Both edit-head pointers resolve to the proven draft; nothing is published.
    assert page_state == (draft_id, None, draft_id)
    assert versions[draft_id] == ("draft", "linear")


def _unpublished_draft_database(tmp_path: Path):
    """A never-published page whose two edit-head pointers are both corrupt."""

    database_url, session_factory, workspace_id = _empty_database(
        tmp_path / "unpublished-draft.db"
    )
    with session_factory.begin() as session:
        page = _page(workspace_id, slug="unpublished-draft")
        session.add(page)
        session.flush()
        stale = _version(
            page.id,
            workspace_id=workspace_id,
            version_no=1,
            status="superseded_snapshot",
            graph_status="linear",
        )
        session.add(stale)
        session.flush()
        draft = _version(
            page.id,
            workspace_id=workspace_id,
            version_no=2,
            status="draft",
            graph_status="linear",
            parent_version_id=stale.id,
        )
        session.add(draft)
        session.flush()
        # No published snapshot exists, so no published head can prove anything.
        page.current_published_version_id = None
        page.current_version_id = stale.id
        page.latest_draft_version_id = stale.id
        ids = (page.id, draft.id)
    return database_url, session_factory, *ids


def _published_history(session, page):
    workspace_id = page.workspace_id
    old = _version(
        page.id,
        workspace_id=workspace_id,
        version_no=1,
        status="superseded_snapshot",
        graph_status="linear",
    )
    session.add(old)
    session.flush()
    head = _version(
        page.id,
        workspace_id=workspace_id,
        version_no=2,
        status="published_snapshot",
        graph_status="linear",
        parent_version_id=old.id,
        parent_commit_oid=old.commit_oid,
    )
    session.add(head)
    session.flush()
    return old, head


def _add_drafts(session, head, draft_count):
    drafts = []
    for index in range(draft_count):
        draft = _version(
            head.page_id,
            workspace_id=head.workspace_id,
            version_no=head.version_no + 1 + index,
            status="draft",
            graph_status="linear",
            parent_version_id=head.id,
        )
        session.add(draft)
        session.flush()
        drafts.append(draft)
    return drafts


def _overlap_database(tmp_path: Path, *, draft_count: int):
    database_url, session_factory, workspace_id = _empty_database(
        tmp_path / "overlap.db"
    )
    with session_factory.begin() as session:
        page = _page(workspace_id, slug="overlap")
        session.add(page)
        session.flush()
        _, head = _published_history(session, page)
        drafts = _add_drafts(session, head, draft_count)
        page.current_version_id = head.id
        page.current_published_version_id = head.id
        page.lifecycle_status = "published"
        # The defect under test: the draft pointer names the published head.
        page.latest_draft_version_id = head.id
        ids = (page.id, head.id, drafts[0].id if drafts else None)
    return database_url, session_factory, *ids


def test_context_history_repair_restores_an_unset_latest_from_the_sole_draft(
    tmp_path: Path,
):
    """An unset draft pointer contradicts nothing, so nothing used to flag it."""

    database_url, session_factory, page_id, head_id, draft_id = _unset_pointer_database(
        tmp_path, draft_count=1
    )
    before = _preserved_history_evidence_snapshot(session_factory, page_id)

    applied = _repair(database_url)
    assert applied.exit_code == 0, applied.output
    page_state, versions = _history_snapshot(session_factory, page_id)
    assert page_state == (head_id, head_id, draft_id)
    assert versions[draft_id] == ("draft", "linear")
    assert _preserved_history_evidence_snapshot(session_factory, page_id) == before


def test_context_history_repair_restores_unset_current_on_a_published_only_page(
    tmp_path: Path,
):
    """With zero live drafts the proven published head is the only answer."""

    database_url, session_factory, page_id, head_id, _draft_id = (
        _unset_pointer_database(tmp_path, draft_count=0, unset_current=True)
    )

    applied = _repair(database_url)
    assert applied.exit_code == 0, applied.output
    page_state, _versions = _history_snapshot(session_factory, page_id)
    assert page_state == (head_id, head_id, None)


def test_context_history_repair_restores_both_unset_pointers_from_one_draft(
    tmp_path: Path,
):
    """Both pointers unset: the draft outranks the published head."""

    database_url, session_factory, page_id, head_id, draft_id = _unset_pointer_database(
        tmp_path, draft_count=1, unset_current=True
    )

    counts = _preflight_counts(session_factory)
    assert counts["current_version_unset_with_versions"] == 1
    assert counts["latest_draft_unset_with_live_draft"] == 1
    applied = _repair(database_url)
    assert applied.exit_code == 0, applied.output
    page_state, versions = _history_snapshot(session_factory, page_id)
    assert page_state == (draft_id, head_id, draft_id)
    assert versions[head_id] == ("published_snapshot", "linear")
    assert not any(_preflight_counts(session_factory).values())


def test_context_history_repair_uses_the_current_pointer_to_prove_unset_latest(
    tmp_path: Path,
):
    """Two drafts are ambiguous alone; a valid current pointer resolves them."""

    database_url, session_factory, page_id, head_id, draft_id = _unset_pointer_database(
        tmp_path, draft_count=2, current_names_draft=True
    )

    applied = _repair(database_url)
    assert applied.exit_code == 0, applied.output
    page_state, _versions = _history_snapshot(session_factory, page_id)
    assert page_state == (draft_id, head_id, draft_id)


def test_context_history_repair_refuses_multiple_unpointed_drafts(tmp_path: Path):
    """Ambiguity aborts atomically: exact no-mutation, including every row field."""

    database_url, session_factory, page_id, _head_id, _draft_id = (
        _unset_pointer_database(tmp_path, draft_count=2, unset_current=True)
    )
    before_state = _history_snapshot(session_factory, page_id)
    before = _preserved_history_evidence_snapshot(session_factory, page_id)
    dry_run = _repair(database_url, "--dry-run")
    applied = _repair(database_url)
    assert dry_run.exit_code == 1, dry_run.output
    assert "current_version_unset" in dry_run.stdout
    assert "latest_draft_unset_with_live_draft" in dry_run.stdout
    assert "blocking=2" in dry_run.stdout
    assert applied.exit_code == 2
    assert _history_snapshot(session_factory, page_id) == before_state
    assert _preserved_history_evidence_snapshot(session_factory, page_id) == before


def _unset_pointer_database(
    tmp_path: Path,
    *,
    draft_count: int,
    unset_current: bool = False,
    current_names_draft: bool = False,
):
    database_url, session_factory, workspace_id = _empty_database(tmp_path / "unset.db")
    with session_factory.begin() as session:
        page = _page(workspace_id, slug="unset")
        session.add(page)
        session.flush()
        head = _version(
            page.id,
            workspace_id=workspace_id,
            version_no=1,
            status="published_snapshot",
            graph_status="linear",
        )
        session.add(head)
        session.flush()
        drafts = _add_drafts(session, head, draft_count)
        page.current_published_version_id = head.id
        page.lifecycle_status = "published"
        if current_names_draft:
            page.current_version_id = drafts[0].id
        elif unset_current:
            page.current_version_id = None
        else:
            page.current_version_id = head.id
        # The defect under test: the draft pointer was never written.
        page.latest_draft_version_id = None
        ids = (page.id, head.id, drafts[0].id if drafts else None)
    return database_url, session_factory, *ids
