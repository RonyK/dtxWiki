"""One real transactional lifecycle for the lint system writer."""

from uuid import uuid4

import pytest
from sqlalchemy import event, func, select

from backend.models.audit import AuditEvent
from backend.models.change import ChangeOperation, ChangeSet
from backend.models.context import (
    ContextCitation,
    ContextClaim,
    ContextPage,
    ContextPageVersion,
)
from backend.models.lint import LintFinding
from backend.models.mcp_trace import MCPWriteIdempotency
from backend.models.review import ReviewItem
from backend.models.workspace import Workspace
from backend.services.citation.document_references import document_references_hash
from backend.services.context.link_targets import markdown_link_targets
from backend.services.context.links import editor_link_actor
from backend.services.context.page_service import refresh_page_links
from backend.services.lint import LintRegistry
from backend.services.lint.fix_writer import LintFixWriter
from backend.services.lint.service import LintService
from backend.services.read.index_refs import format_index_ref
from backend.utils.content_hash import content_hash


def test_lint_fix_writer_keeps_edits_cas_retries_and_rollback_atomic(page_service):
    # Exception to the ordinary unit-first budget: existing writer matrices do
    # not execute queued lint, hold real page locks, replay durable receipts,
    # or compose begin/save/submit/publish inside a caller-owned transaction.
    # One page lifecycle covers distinct failures: pipeline+reference copying,
    # duplicate retries, a live edit, a changed head, outer rollback, and an
    # explicit auto-approval veto. These cannot be proved by mocked sessions.
    # PR1 adds two logical DB paths within this lifecycle: mixed published
    # and draft-only links, and a fresh no-op claim. These need real lifecycle
    # and durable receipt checks as explained below; they are budget
    # exceptions, not zero cases because this function exists.
    registry = LintRegistry.builtin()
    writer = LintFixWriter(lint_registry=registry)
    target = page_service.write_page(
        workspace_slug="default",
        slug="lint-target",
        title="Lint Target",
        body_md="# Lint Target",
        actor_kind="human",
        actor_id="author",
        actor_provenance="browser_session",
    )
    workspace_id = target.workspace_id
    # One additional DB input covers B3: the same published source contains
    # one safely fixable link and visible draft-only destinations. A pure
    # resolver test cannot expose the begin/save/submit context transition.
    draft_target = page_service.write_page(
        workspace_slug="default",
        slug="lint-draft-target",
        title="Lint Draft Target",
        body_md="# Lint Draft Target\n",
        actor_kind="human",
        actor_id="author",
        actor_provenance="browser_session",
        as_draft=True,
    )
    draft_links = (
        "[Draft](/context/lint-draft-target.md)\n"
        f"[Draft ref](/p/{workspace_id}/{draft_target.id})\n"
    )
    missing_id = uuid4()

    def legacy_source(base=None, *, suffix=""):
        with page_service.session_factory.begin() as session:
            workspace = session.get(Workspace, workspace_id)
            workspace.lint_policy = {
                "link_fix_mode": "suggest",
                "format_fix_mode": "suggest",
            }
            workspace.auto_fix_enabled = False
        body_md = (
            f"# Lint Source\n\n[Target](/workspaces/{workspace_id}"
            f"/context/pages/{target.id})\n \n"
            + draft_links
            + f"[Missing](/p/{workspace_id}/{missing_id})\n"
            + "\nEvidence line  \ncontinues here.\n"
            + suffix
        )
        if base is None:
            page = page_service.write_page(
                workspace_slug="default",
                slug="lint-source",
                title="Lint Source",
                body_md=body_md,
                actor_kind="human",
                actor_id="author",
                actor_provenance="browser_session",
                as_draft=True,
            )
        else:
            base = page_service.begin_context_edit(
                page_id=base.id,
                workspace_id=workspace_id,
                actor_kind="human",
                actor_id="author",
                actor_provenance="browser_session",
                from_version_id=base.version_id,
                idempotency_key=f"lint-fixture-begin:{base.version_id}",
            )
            page = page_service.autosave_page(
                page_id=base.id,
                workspace_id=workspace_id,
                title="Lint Source",
                body_md=body_md,
                actor_kind="human",
                actor_id="author",
                actor_provenance="browser_session",
                base_version_id=base.version_id,
                base_content_hash=base.content_hash,
                version_id=base.version_id,
                expected_editing_revision=base.editing_revision,
                idempotency_key=f"lint-legacy-source:{base.version_id}",
            )
        with page_service.session_factory.begin() as session:
            # Seed legacy bytes before publication: changing a published body
            # would correctly fail the exact-Git check when lint replaces it.
            # Authored saves normalize exact refs even in suggest mode, while
            # this lifecycle exercises a pre-normalization snapshot.
            stored_page = session.get(ContextPage, page.id)
            stored = session.get(ContextPageVersion, page.version_id)
            stored.body_md = stored.body_md.replace(
                f"/p/{workspace_id}/{draft_target.id}",
                format_index_ref("context", draft_target.id),
            )
            stored.content_hash = content_hash(stored.body_md)
            refresh_page_links(session, page=stored_page, version=stored)
            page = page.model_copy(
                update={
                    "body_md": stored.body_md,
                    "content_hash": stored.content_hash,
                }
            )
            references_hash = document_references_hash(session, stored)
        published = page_service.publish_draft(
            page_id=page.id,
            version_id=page.version_id,
            reason="publish legacy lint fixture",
            publish_despite_findings=False,
            actor_kind="human",
            actor_id="author",
            actor_provenance="browser_session",
            expected_content_hash=page.content_hash,
            expected_references_hash=references_hash,
        )
        with page_service.session_factory.begin() as session:
            workspace = session.get(Workspace, workspace_id)
            workspace.lint_policy = {"link_fix_mode": "auto"}
            workspace.auto_fix_enabled = True
        return published.page

    source = legacy_source()
    with page_service.session_factory.begin() as session:
        claim = ContextClaim(
            workspace_id=workspace_id,
            page_version_id=source.version_id,
            claim_text="Lint Source",
            location_in_page={"kind": "whole_page"},
            created_by_actor_type="human",
        )
        session.add(claim)
        session.flush()
        source_claim_id = claim.id
        citation = ContextCitation(
            workspace_id=workspace_id,
            target_kind="context_claim",
            target_id=claim.id,
            citation_type="context_page",
            cited_context_page_version_id=target.version_id,
            verification_status="verified",
            created_via="cite_tool",
            location={"kind": "whole_page"},
            snippet="Original cited evidence",
        )
        session.add(citation)
    with page_service.session_factory.begin() as session:
        locks = []

        def capture_lock(execute_state):
            statement = execute_state.statement
            lock = getattr(statement, "_for_update_arg", None)
            columns = getattr(statement, "column_descriptions", ())
            if lock is not None and columns:
                entity = columns[0].get("entity")
                if entity in (ContextPage, Workspace):
                    locks.append((entity, lock.read, lock.key_share, lock.nowait))

        event.listen(session, "do_orm_execute", capture_lock)
        try:
            run = LintService(lint_registry=registry).execute_queued_run(
                session, workspace_id=workspace_id, run_id=None, trigger_type="manual"
            )
        finally:
            event.remove(session, "do_orm_execute", capture_lock)
        # Both maintenance locks refuse contention. NO KEY UPDATE permits
        # ordinary writers' Workspace FK checks before lint tries the Page.
        assert locks[:2] == [
            (Workspace, False, True, True),
            (ContextPage, False, False, True),
        ]
        assert all(not read for entity, read, _, _ in locks if entity is Workspace)
        run_id = run.id
    with page_service.session_factory() as session:
        page = session.get(ContextPage, source.id)
        fixed_id = page.current_published_version_id
        assert fixed_id != source.version_id
        fixed = session.get(ContextPageVersion, fixed_id)
        assert fixed.body_md == (
            source.body_md.replace(
                f"/workspaces/{workspace_id}/context/pages/{target.id}",
                f"/p/{workspace_id}/{target.id}",
            ).replace("\n \n", "\n\n")
        )
        assert draft_links in fixed.body_md
        # Budget exception: one READ input reuses this published source and
        # draft target. Its author can open the retained ref, while maintenance
        # must preserve it. Writer-only checks cannot detect a READ/fix gate.
        draft_ref = format_index_ref("context", draft_target.id)
        reader_targets = {
            entry.locator: entry
            for entry in markdown_link_targets(
                session,
                body=f"[Draft]({draft_ref})\n",
                workspace_id=workspace_id,
                source_page_id=page.id,
                source_version_id=fixed.id,
                source_is_published=True,
                actor=editor_link_actor("human", "author", workspace_id=workspace_id),
            )
        }
        assert reader_targets[draft_ref].href == (
            f"/p/{workspace_id}/{draft_target.id}"
        )
        assert page.latest_draft_version_id is None
        copied_claim = session.scalar(
            select(ContextClaim).where(ContextClaim.page_version_id == fixed_id)
        )
        assert copied_claim.id != source_claim_id
        copied_citation = session.scalar(
            select(ContextCitation).where(
                ContextCitation.target_kind == "context_claim",
                ContextCitation.target_id == copied_claim.id,
            )
        )
        assert copied_citation.cited_context_page_version_id == target.version_id
        assert copied_citation.verification_status == "verified"
        assert copied_citation.snippet == "Original cited evidence"
        audit = session.scalar(
            select(AuditEvent).where(
                AuditEvent.action == "page.lint_autofix",
                AuditEvent.target_id == source.id,
            )
        )
        assert audit.payload["source"] == "lint.autofix"
        assert audit.payload["module_fix_counts"]["links"] == 1
        assert audit.payload["module_fix_counts"]["format"] >= 1
        # Reconciliation uses actual current findings: a repaired locator
        # resolves immediately, while another unavailable destination remains.
        noncanonical = list(
            session.scalars(
                select(LintFinding).where(
                    LintFinding.target_id == source.id,
                    LintFinding.rule_id == "link.internal-noncanonical",
                )
            )
        )
        assert noncanonical and all(row.status == "fixed" for row in noncanonical)
        assert (
            session.scalar(
                select(LintFinding.id).where(
                    LintFinding.target_id == source.id,
                    LintFinding.rule_id == "link.unresolved",
                    LintFinding.status == "open",
                )
            )
            is not None
        )
        fixed_count = session.scalar(
            select(func.count())
            .select_from(ContextPageVersion)
            .where(ContextPageVersion.page_id == source.id)
        )
    with page_service.session_factory.begin() as session:
        replay = writer.fix_page(
            session,
            workspace_id=workspace_id,
            run_id=run_id,
            page_id=source.id,
            base_version_id=source.version_id,
            base_content_hash=source.content_hash,
        )
        assert replay.state == "fixed" and replay.version_id == fixed_id
        # The repaired state of this same DB lifecycle has no trigger change.
        # Check a fresh request as well as the completed receipt above: mocked
        # planning cannot prove that its durable idempotency claim is absent.
        no_change_run_id = uuid4()
        locks.clear()
        event.listen(session, "do_orm_execute", capture_lock)
        try:
            no_change = writer.fix_page(
                session,
                workspace_id=workspace_id,
                run_id=no_change_run_id,
                page_id=source.id,
                base_version_id=fixed_id,
                base_content_hash=fixed.content_hash,
            )
        finally:
            event.remove(session, "do_orm_execute", capture_lock)
        # Direct repairs need the same order without a queued batch pre-lock.
        assert locks[:2] == [
            (Workspace, False, True, True),
            (ContextPage, False, False, True),
        ]
        assert no_change.state == "skipped"
        assert (
            session.scalar(
                select(MCPWriteIdempotency.id).where(
                    MCPWriteIdempotency.idempotency_key
                    == f"lint-fix:{no_change_run_id}:{source.id}:{fixed_id}"
                )
            )
            is None
        )
        LintService(lint_registry=registry).execute_queued_run(
            session, workspace_id=workspace_id, run_id=run_id, trigger_type="manual"
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(ContextPageVersion)
                .where(ContextPageVersion.page_id == source.id)
            )
            == fixed_count
        )

    base = page_service.read_page(page_id=source.id)
    busy_base = legacy_source(base)
    changed = legacy_source(busy_base, suffix="\nA later human change.\n")

    def transaction_counts(session):
        # All effects of this one page lifecycle belong to the same workspace.
        # A caught error or outer rollback must not orphan any of these rows.
        return {
            model.__tablename__: session.scalar(
                select(func.count())
                .select_from(model)
                .where(model.workspace_id == workspace_id)
            )
            for model in (
                ContextPageVersion,
                ContextClaim,
                ContextCitation,
                ChangeSet,
                ChangeOperation,
                ReviewItem,
                AuditEvent,
                MCPWriteIdempotency,
            )
        }

    with page_service.session_factory.begin() as session:
        stale = writer.fix_page(
            session,
            workspace_id=workspace_id,
            run_id=uuid4(),
            page_id=source.id,
            base_version_id=busy_base.version_id,
            base_content_hash=busy_base.content_hash,
        )
        assert stale.state == "skipped"
        assert (
            session.get(ContextPage, source.id).current_published_version_id
            == changed.version_id
        )
        version_count = session.scalar(
            select(func.count())
            .select_from(ContextPageVersion)
            .where(ContextPageVersion.page_id == source.id)
        )
        before_replay = transaction_counts(session)
        # The completed run cannot become a new sweep after a later human edit
        # reintroduces the same fixable locator. A fresh run is required.
        completed = LintService(lint_registry=registry).execute_queued_run(
            session, workspace_id=workspace_id, run_id=run_id, trigger_type="manual"
        )
        assert completed.id == run_id
        assert transaction_counts(session) == before_replay
        assert (
            session.get(ContextPage, source.id).current_published_version_id
            == changed.version_id
        )

    rollback_run_id = uuid4()
    with pytest.raises(RuntimeError, match="rollback caller"):
        with page_service.session_factory.begin() as session:
            result = writer.fix_page(
                session,
                workspace_id=workspace_id,
                run_id=rollback_run_id,
                page_id=source.id,
                base_version_id=changed.version_id,
                base_content_hash=changed.content_hash,
            )
            assert result.state == "fixed"
            raise RuntimeError("rollback caller")
    with page_service.session_factory.begin() as session:
        assert (
            session.get(ContextPage, source.id).current_published_version_id
            == changed.version_id
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(ContextPageVersion)
                .where(ContextPageVersion.page_id == source.id)
            )
            == version_count
        )
        assert transaction_counts(session) == before_replay
        assert (
            session.scalar(
                select(MCPWriteIdempotency.id).where(
                    MCPWriteIdempotency.idempotency_key
                    == f"lint-fix:{rollback_run_id}:{source.id}:{changed.version_id}"
                )
            )
            is None
        )
        workspace = session.get(Workspace, workspace_id)
        workspace.lint_policy = {
            "link_fix_mode": "auto",
            "auto_approve_link_fixes": False,
        }
        session.get(ContextPage, source.id).page_type = "decision"
    # A person's unpublished shared draft survives maintenance: the fix
    # rewrites the whole published body, so it goes into a draft of its own.
    shared = page_service.begin_context_edit(
        page_id=source.id,
        workspace_id=workspace_id,
        actor_kind="human",
        actor_id="author",
        actor_provenance="browser_session",
        idempotency_key="lint-shared-draft-begin",
    )
    shared = page_service.autosave_page(
        page_id=source.id,
        workspace_id=workspace_id,
        title=shared.title,
        body_md=shared.body_md + "\nUnpublished shared text.\n",
        actor_kind="human",
        actor_id="author",
        actor_provenance="browser_session",
        base_version_id=shared.version_id,
        base_content_hash=shared.content_hash,
        version_id=shared.version_id,
        expected_editing_revision=shared.editing_revision,
        idempotency_key="lint-shared-draft-save",
    )
    with page_service.session_factory.begin() as session:
        reviewed = writer.fix_page(
            session,
            workspace_id=workspace_id,
            run_id=uuid4(),
            page_id=source.id,
            base_version_id=changed.version_id,
            base_content_hash=changed.content_hash,
        )
        assert reviewed.state == "review"
        assert reviewed.version_id != shared.version_id
        assert "Unpublished shared text." in (
            session.get(ContextPageVersion, shared.version_id).body_md
        )
        page = session.get(ContextPage, source.id)
        assert page.current_published_version_id == changed.version_id
        assert page.latest_draft_version_id is None
        lint_draft = session.get(ContextPageVersion, reviewed.version_id)
        human_draft = session.get(ContextPageVersion, shared.version_id)
        assert lint_draft.version_status == "draft"
        assert lint_draft.last_saved_at > human_draft.last_saved_at
        reader = editor_link_actor("human", "author", workspace_id=workspace_id)
        _, selected = page_service.resolve_page_version_for_read(
            session, page_id=source.id, actor=reader, for_edit=True
        )
        assert selected.id == shared.version_id
        _, named = page_service.resolve_page_version_for_read(
            session,
            page_id=source.id,
            version_id=lint_draft.id,
            actor=reader,
            for_edit=True,
        )
        assert named.id == lint_draft.id
        review = session.scalar(
            select(ReviewItem)
            .join(
                ChangeOperation,
                ChangeOperation.change_set_id == ReviewItem.change_set_id,
            )
            .where(
                ReviewItem.review_type == "context_update",
                ChangeOperation.target_id == source.id,
                ChangeOperation.diff_ref
                == f"context_page_version:{reviewed.version_id}",
            )
        )
        assert review.status == "pending"
        assert review.risk_signals["decision_page_type"] is True
        assert review.risk_signals["human_review_required"] is True

    # A pending new draft must not hide a defect that remains in the published
    # version. The same R3 multi-version reconciliation handles this re-run.
    with page_service.session_factory.begin() as session:
        LintService(lint_registry=registry).execute_queued_run(
            session, workspace_id=workspace_id, run_id=None, trigger_type="manual"
        )
        assert (
            session.scalar(
                select(LintFinding.id).where(
                    LintFinding.target_id == source.id,
                    LintFinding.rule_id == "link.internal-noncanonical",
                    LintFinding.status == "open",
                )
            )
            is not None
        )
