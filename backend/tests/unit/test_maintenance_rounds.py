import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from backend.models.coverage import KnowledgeCoverageGap
from backend.models.delegated_task import ClientDelegatedTask
from backend.models.lint import LintFinding, LintRun
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.schemas.lint import LintRunCreateRequest
from backend.services.agent.client_round_state import (
    MAINTENANCE_STATE_KIND,
    ClientRoundStateCodec,
)
from backend.services.agent.coverage_service import record_coverage_gap
from backend.services.agent.delegated_tasks import create_task
from backend.services.agent.maintenance_rounds import (
    MAX_BATCH,
    TASK_BUILDERS,
    TASK_STAGERS,
    TASK_TOKEN_BUDGET,
    TASK_VALIDATORS,
    TRUNCATION_MARKER,
    _task_target_visible,
    lease_round,
    submit_answers,
)
from backend.services.lint.service import LintService

NOW = datetime(2026, 7, 12, 1, 0, tzinfo=UTC)


def _codec() -> ClientRoundStateCodec:
    return ClientRoundStateCodec(
        secret="maintenance-test-secret",
        kind=MAINTENANCE_STATE_KIND,
        now=lambda: NOW,
    )


def _workspace_id(session):
    return session.scalar(select(Workspace.id).where(Workspace.slug == "default"))


def _seed_gap(session, workspace_id, index: int) -> ClientDelegatedTask:
    gap = record_coverage_gap(
        session,
        workspace_id=workspace_id,
        query=f"missing concept {index}",
        surface="search_rest",
        tried_lanes=["entity", "keyword"],
        nearest_candidates=[],
    )
    assert gap is not None
    task = session.scalar(
        select(ClientDelegatedTask).where(ClientDelegatedTask.target_id == gap.id)
    )
    assert task is not None
    return task


def _seed_folder_task(session, workspace_id, *, long_children=False):
    folder = WorkspaceTreeNode(
        workspace_id=workspace_id,
        section="context",
        node_kind="folder",
        parent_id=None,
        sort_key="maintenance-folder",
        title="Maintenance Folder",
        slug="maintenance-folder",
        target_kind=None,
        target_id=None,
        visibility_status="visible",
    )
    session.add(folder)
    session.flush()
    if long_children:
        for index in range(200):
            session.add(
                WorkspaceTreeNode(
                    workspace_id=workspace_id,
                    section="context",
                    node_kind="folder",
                    parent_id=folder.id,
                    sort_key=f"{index:02d}",
                    title=f"Child {index} " + ("가나다라" * 17),
                    slug=f"child-{index}",
                    target_kind=None,
                    target_id=None,
                    visibility_status="visible",
                )
            )
    task = create_task(
        session,
        workspace_id=workspace_id,
        task_type="folder_nav_summary",
        target_kind="workspace_tree_node",
        target_id=folder.id,
        source="lint",
        fingerprint="missing_nav_summary",
        priority=50,
    )
    assert task is not None
    return task


def _maintenance_owner(wsid):
    from backend.policy.auth import ActorContext

    return ActorContext(
        actor_kind="system",
        actor_id="maintenance-owner",
        scopes=("*",),
        workspace_id=wsid,
        workspace_role="owner",
        role="owner",
        token_kind="system",
    )


def _library_item(session, wsid, name, *, trust="restricted"):
    from backend.models.library import LibraryItem

    item = LibraryItem(
        workspace_id=wsid,
        connector_type="upload",
        format_hint="pdf",
        uri=f"https://example.com/{name}.pdf",
        title=name,
        trust_level=trust,
        lifecycle_status="ready",
    )
    session.add(item)
    session.flush()
    return item


def _import_task(session, item, *, priority=10, version=None):
    return create_task(
        session,
        workspace_id=item.workspace_id,
        task_type="import_batch_classify",
        target_kind="library_item",
        target_id=item.id,
        source="import",
        fingerprint=str(version.id if version else item.id),
        payload={"library_item_version_id": str(version.id)} if version else None,
        priority=priority,
    )


def test_lease_round_skips_restricted_import_task_for_unprivileged_actor(
    session_factory,
):
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        task = _import_task(session, _library_item(session, wsid, "restricted-import"))
        editor = _maintenance_editor(wsid)
        assert _task_target_visible(session, task, _maintenance_owner(wsid)) is True

        round_ = lease_round(
            session, workspace_id=wsid, codec=_codec(), actor=editor, now=NOW
        )
        session.refresh(task)
        assert task.id not in {card.task_id for card in round_.tasks}
        # Skipped, NOT expired — still available for a higher-privileged actor.
        assert task.status == "pending"


def test_task_target_visible_gates_folder_task_with_restricted_child(session_factory):
    from backend.services.workspace.tree_service import (
        create_tree_node,
        ensure_primary_tree_placement,
    )

    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        context_root = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == wsid,
                WorkspaceTreeNode.section == "knowledge",
            )
        ) or session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == wsid,
                WorkspaceTreeNode.parent_id.is_(None),
                WorkspaceTreeNode.node_kind == "folder",
            )
        )
        folder = create_tree_node(
            session,
            workspace_id=wsid,
            section=context_root.section,
            node_kind="folder",
            parent_id=context_root.id,
            title="Summary Folder",
            slug="summary-folder",
            actor_kind="human",
            actor_id="owner",
        )
        item = _library_item(session, wsid, "restricted-child")
        ensure_primary_tree_placement(
            session=session,
            workspace_id=wsid,
            target_kind="library_item",
            target_id=item.id,
            title=item.title,
            section=context_root.section,
            parent_id=folder.id,
            default_parent_slug=folder.slug,
            actor_kind="human",
            actor_id="owner",
        )
        task = create_task(
            session,
            workspace_id=wsid,
            task_type="folder_nav_summary",
            target_kind="workspace_tree_node",
            target_id=folder.id,
            source="lint",
            fingerprint="h04:folder-restricted-child",
            priority=10,
        )
        assert _task_target_visible(session, task, _maintenance_editor(wsid)) is False
        assert _task_target_visible(session, task, _maintenance_owner(wsid)) is True


def _coverage_task(session, wsid, candidates):
    gap = KnowledgeCoverageGap(
        workspace_id=wsid,
        query_norm="deployment secrets",
        surface="ask",
        tried_lanes=["keyword"],
        nearest_candidates=candidates,
        status="open",
    )
    session.add(gap)
    session.flush()
    return create_task(
        session,
        workspace_id=wsid,
        task_type="coverage_gap_review",
        target_kind="coverage_gap",
        target_id=gap.id,
        source="coverage_gap",
        fingerprint=str(gap.id),
        priority=10,
    )


def test_task_target_visible_gates_coverage_gap_with_restricted_candidate(
    session_factory,
):
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        item = _library_item(session, wsid, "restricted-candidate")
        task = _coverage_task(
            session,
            wsid,
            [{"id": str(item.id), "kind": "library_item", "title": item.title}],
        )
        assert _task_target_visible(session, task, _maintenance_editor(wsid)) is False
        assert _task_target_visible(session, task, _maintenance_owner(wsid)) is True


def test_coverage_candidate_dangling_agent_fails_closed(session_factory):
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        task = _coverage_task(
            session,
            wsid,
            [{"id": str(uuid4()), "kind": "agent_page", "title": "Deleted"}],
        )
        assert _task_target_visible(session, task, _maintenance_editor(wsid)) is False


def _maintenance_editor(wsid):
    from backend.policy.auth import ActorContext

    return ActorContext(
        actor_kind="mcp_client",
        actor_id="maintenance-editor",
        scopes=("mcp:write",),
        workspace_id=wsid,
        workspace_role="editor",
        role="editor",
        token_kind="mcp_client",
    )


def _add_published_page(session, wsid, *, slug, title, body, lifecycle="published"):
    from backend.models.context import ContextPage, ContextPageVersion

    page = ContextPage(
        workspace_id=wsid,
        slug=slug,
        title=title,
        page_type="concept",
        lifecycle_status=lifecycle,
    )
    session.add(page)
    session.flush()
    version = ContextPageVersion(
        workspace_id=wsid,
        page_id=page.id,
        body_md=body,
        content_hash=f"hash-{slug}",
        actor_type="human",
        created_by_actor_kind="human",
        created_by_actor_id="tester",
        version_status="published_snapshot",
    )
    session.add(version)
    session.flush()
    page.current_published_version_id = version.id
    session.flush()
    return page, version


def test_task_target_visible_gates_archived_import_item(session_factory):
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        item = _library_item(session, wsid, "import", trust="trusted")
        task = _import_task(session, item)
        editor = _maintenance_editor(wsid)
        assert _task_target_visible(session, task, editor) is True
        item.lifecycle_status = "archived"
        session.flush()
        assert _task_target_visible(session, task, editor) is False


def _meta_task(session, page, version):
    return create_task(
        session,
        workspace_id=page.workspace_id,
        task_type="page_meta_refresh",
        target_kind="context_page",
        target_id=page.id,
        source="lint",
        fingerprint=str(version.id),
        payload={"published_version_id": str(version.id)},
        priority=10,
    )


def test_task_target_visible_gates_archived_context_page_task(session_factory):
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        page, version = _add_published_page(
            session, wsid, slug="archived-meta", title="Meta", body="secret body"
        )
        task = _meta_task(session, page, version)
        editor = _maintenance_editor(wsid)
        assert _task_target_visible(session, task, editor) is True
        page.lifecycle_status = "archived"
        session.flush()
        assert _task_target_visible(session, task, editor) is False


def test_task_target_visible_gates_near_duplicate_archived_candidate(session_factory):
    # Codex round-7: near_duplicate_verdict embeds BOTH the target page and the
    # payload candidate page. An archived candidate must block the task even when
    # the target page is visible.
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        page, _ = _add_published_page(
            session, wsid, slug="dup-primary", title="Primary", body="primary body"
        )
        archived_candidate, _ = _add_published_page(
            session,
            wsid,
            slug="dup-archived",
            title="Archived Candidate",
            body="archived candidate body",
            lifecycle="archived",
        )
        editor = _maintenance_editor(wsid)

        task = create_task(
            session,
            workspace_id=wsid,
            task_type="near_duplicate_verdict",
            target_kind="context_page",
            target_id=page.id,
            source="lint",
            fingerprint="r7:near-dup-archived",
            payload={"candidate_page_id": str(archived_candidate.id)},
            priority=10,
        )

        assert _task_target_visible(session, task, editor) is False


def test_build_page_meta_refresh_expires_superseded_version(session_factory):
    # Codex round-8: page_meta fingerprint = published version id, so a republish
    # leaves the old version's task pending. The builder must not emit the
    # superseded version's body — return None so lease_round expires it.
    from backend.models.context import ContextPageVersion

    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        page, v1 = _add_published_page(
            session, wsid, slug="meta-superseded", title="Meta", body="v1 secret"
        )
        stale_task = _meta_task(session, page, v1)
        # Republish: V2 becomes the head; the V1 task stays pending.
        v1.version_status = "superseded_snapshot"
        session.flush()
        v2 = ContextPageVersion(
            workspace_id=wsid,
            page_id=page.id,
            version_no=2,
            body_md="v2 sanitized",
            content_hash="hash-meta-v2",
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id="tester",
            version_status="published_snapshot",
        )
        session.add(v2)
        session.flush()
        page.current_published_version_id = v2.id
        session.flush()

        head_task = _meta_task(session, page, v2)

        # lease_round expires the stale task (builder None) and leases the head.
        round_ = lease_round(
            session,
            workspace_id=wsid,
            codec=_codec(),
            actor=_maintenance_editor(wsid),
            now=NOW,
        )
        session.refresh(stale_task)
        assert stale_task.status == "expired"
        assert head_task.id in {card.task_id for card in round_.tasks}


def test_lease_round_scans_past_hidden_high_priority_tasks(session_factory):
    # Codex round-8/9: hidden high-priority tasks must not starve visible tasks
    # behind them. lease_round walks the pending queue past skipped tasks (up to
    # MAX_LEASE_SCAN) rather than capping the SQL window at the batch budget.
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        editor = _maintenance_editor(wsid)
        # MAX_BATCH restricted imports the editor cannot see, all higher priority
        # (lower number) than the one visible task.
        for index in range(MAX_BATCH):
            item = _library_item(session, wsid, f"hidden-{index}")
            _import_task(session, item, priority=1)
        # One visible task, lower priority, queued behind all the hidden ones.
        visible_task = create_task(
            session,
            workspace_id=wsid,
            task_type="golden_query_candidates",
            target_kind="workspace",
            target_id=wsid,
            source="lint",
            fingerprint="r8:visible-golden",
            payload={"existing_golden": [], "page_samples": [], "k": 5},
            priority=50,
        )

        round_ = lease_round(
            session, workspace_id=wsid, codec=_codec(), actor=editor, now=NOW
        )

        # The visible task is leased despite MAX_BATCH hidden tasks ahead of it.
        assert visible_task.id in {card.task_id for card in round_.tasks}


def test_build_import_classify_expires_superseded_version(session_factory):
    from backend.models.library import (
        LibraryArtifactConversionDetail,
        LibraryItemVersion,
    )
    from backend.tests.utils.workspace_graph_corpora import _add_library_artifact

    def _add_completed_version(session, item, version_no, index_text):
        version = LibraryItemVersion(
            workspace_id=item.workspace_id,
            library_item_id=item.id,
            version_no=version_no,
            content_hash=f"h{version_no}",
            raw_storage_ref=f"inline://raw{version_no}",
            processing_status="completed",
        )
        session.add(version)
        session.flush()
        artifact = _add_library_artifact(
            session,
            workspace_id=item.workspace_id,
            library_item_version_id=version.id,
            fixture_key="maintenance",
        )
        artifact.conversion_detail = LibraryArtifactConversionDetail(
            is_complete=True,
            index_text=index_text,
        )
        version.selected_conversion_attempt_id = artifact.attempt_id
        session.flush()
        return version

    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        item = _library_item(session, wsid, "import-superseded", trust="trusted")
        v1 = _add_completed_version(session, item, 1, "v1 secret body")
        item.current_version_id = v1.id
        session.flush()

        stale_task = _import_task(session, item, version=v1)
        build = TASK_BUILDERS["import_batch_classify"]
        # While V1 is the current version, the task builds normally.
        assert build(session, stale_task) is not None

        # Refresh: V2 becomes the current version; the V1 task stays pending.
        v2 = _add_completed_version(session, item, 2, "v2 sanitized body")
        item.current_version_id = v2.id
        session.flush()

        # The superseded-version task must not emit V1's body.
        assert build(session, stale_task) is None
        # A task can also outlive its deleted item.
        stale_task.target_id = uuid4()
        assert build(session, stale_task) is None


def test_build_golden_query_drops_archived_and_stale_samples(session_factory):
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        archived, _ = _add_published_page(
            session,
            wsid,
            slug="golden-archived",
            title="Archived Title",
            body="b",
            lifecycle="archived",
        )
        renamed, _ = _add_published_page(
            session, wsid, slug="golden-renamed", title="Current Title", body="b"
        )

        task = create_task(
            session,
            workspace_id=wsid,
            task_type="golden_query_candidates",
            target_kind="workspace",
            target_id=wsid,
            source="lint",
            fingerprint="r9:golden-samples",
            payload={
                "existing_golden": [
                    {
                        "query": "refund policy",
                        "expected": ["/context/secret-archived.md"],
                        "lane": "entity",
                    }
                ],
                "k": 5,
                "page_samples": [
                    {"page_id": str(archived.id), "title": "Archived Title"},
                    {"page_id": str(renamed.id), "title": "Stale Old Title"},
                    {"title": "Legacy No Id"},
                ],
            },
            priority=10,
        )

        card = TASK_BUILDERS["golden_query_candidates"](session, task)
        assert card is not None
        body = card.untrusted_context
        assert "refund policy" not in body
        assert "/context/secret-archived.md" not in body
        assert "Archived Title" not in body
        assert "Legacy No Id" not in body
        assert "Stale Old Title" not in body
        assert "Current Title" in body


def test_task_target_visible_gates_stale_contradiction_hidden_source(session_factory):
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        dependent, _ = _add_published_page(
            session, wsid, slug="sc-dep", title="Dependent", body="b"
        )
        source, _ = _add_published_page(
            session, wsid, slug="sc-src", title="Source", body="b"
        )
        editor = _maintenance_editor(wsid)

        task = create_task(
            session,
            workspace_id=wsid,
            task_type="stale_contradiction_check",
            target_kind="context_page",
            target_id=dependent.id,
            source="publish",
            fingerprint="r10:live-src",
            payload={"published_page_id": str(source.id)},
            priority=10,
        )

        assert _task_target_visible(session, task, editor) is True
        source.lifecycle_status = "archived"
        session.flush()
        assert _task_target_visible(session, task, editor) is False


def _lease(session, workspace_id, *, budget=MAX_BATCH):
    return lease_round(
        session, workspace_id=workspace_id, codec=_codec(), budget=budget, now=NOW
    )


def _submit(session, round_, answers, *, now=NOW):
    return submit_answers(
        session,
        workspace_id=round_.workspace_id,
        resume_token=round_.resume_token,
        answers=answers,
        codec=_codec(),
        actor_kind="mcp_client",
        actor_id="client-1",
        now=now,
    )


def test_lease_round_orders_tasks_and_caps_at_eight(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        tasks = [_seed_gap(session, workspace_id, index) for index in range(10)]
        for index, task in enumerate(tasks):
            task.priority = 100 - index
            task.created_at = NOW + timedelta(seconds=index)

        round_ = _lease(session, workspace_id, budget=20)

        assert [card.task_id for card in round_.tasks] == [
            task.id for task in reversed(tasks[2:])
        ]
        assert round_.remaining_pending == 2


def test_lease_round_reclaims_expired(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        registered = _seed_gap(session, workspace_id, 1)
        registered.status = "leased"
        registered.lease_expires_at = NOW - timedelta(seconds=1)
        round_ = _lease(session, workspace_id)

        assert [card.task_id for card in round_.tasks] == [registered.id]
        assert round_.remaining_pending == 0


def test_lease_round_expires_task_whose_target_is_already_resolved(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        task = _seed_gap(session, workspace_id, 2)
        gap = session.get(KnowledgeCoverageGap, task.target_id)
        gap.status = "resolved"

        round_ = _lease(session, workspace_id)

        assert round_.tasks == ()
        assert task.status == "expired"
        assert round_.remaining_pending == 0


def test_lease_round_excludes_guarded_update_contention_loser(
    session_factory,
    monkeypatch,
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        _seed_gap(session, workspace_id, 1)
        build = TASK_BUILDERS["coverage_gap_review"]

        def racing_builder(session, task):
            card = build(session, task)
            task.status = "leased"
            session.flush()
            return card

        monkeypatch.setitem(TASK_BUILDERS, "coverage_gap_review", racing_builder)
        round_ = _lease(session, workspace_id)

        assert round_.tasks == ()


def test_invalid_answer_returns_task_to_pending_without_finding(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        task = _seed_folder_task(session, workspace_id)
        round_ = _lease(session, workspace_id)
        outcome = _submit(
            session,
            round_,
            {str(task.id): {"nav_summary": "x" * 161}},
        )

        assert outcome.staged == ()
        assert outcome.rejected == ((task.id, "invalid_answer"),)
        assert task.status == "pending"
        assert session.scalar(select(func.count(LintFinding.id))) == 0


def test_generated_answer_string_limits_match_wire_schema_contract():
    page_meta = TASK_VALIDATORS["page_meta_refresh"]
    overview = TASK_VALIDATORS["folder_overview_draft"]
    golden = TASK_VALIDATORS["golden_query_candidates"]

    description = {"nav_description": "Valid description."}
    assert page_meta({**description, "aliases": ["a" * 80]}) is not None
    assert page_meta({**description, "aliases": ["a" * 81]}) is None
    draft = {
        "title": "Overview",
        "outline": ["a" * 201, "Second", "Third"],
        "body_md": "# Overview",
    }
    assert overview(draft) is None

    candidate = {
        "query": "valid query",
        "expected_kind": "context_page",
        "expected_id": "00000000-0000-4000-8000-000000000001",
    }
    assert golden({"queries": [{**candidate, "query": "q" * 2049}]}) is None
    assert golden({"queries": [{**candidate, "expected_id": "invalid"}]}) is None
    assert golden({"queries": [{**candidate, "expected_kind": []}]}) is None


def test_valid_answer_stages_finding_and_replay_is_rejected(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        task = _seed_folder_task(session, workspace_id)
        round_ = _lease(session, workspace_id)
        answer = {
            "nav_summary": "Deployment implementation; policy belongs elsewhere.",
            "negative_cues": ["Billing policy belongs in /policy."],
        }
        answers = {str(task.id): answer}
        outcome = _submit(session, round_, answers)
        replay = _submit(session, round_, answers)
        finding = session.scalar(select(LintFinding))

        assert outcome.staged == (task.id,)
        assert task.status == "staged"
        assert task.result_ref == f"lint_finding:{finding.id}"
        assert replay.rejected == ((task.id, "task_not_leased"),)
        action = json.loads(finding.suggested_action)
        assert action["source"] == "client_llm"
        assert action["task_id"] == str(task.id)


def test_answer_for_task_outside_signed_batch_is_rejected(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        signed_task = _seed_gap(session, workspace_id, 21)
        outside_task = _seed_gap(session, workspace_id, 22)
        signed_task.priority = 1
        outside_task.priority = 2
        round_ = _lease(session, workspace_id, budget=1)
        dismissal = {
            "verdict": "dismiss",
            "rationale": "Out of scope.",
            "proposal": None,
        }
        outcome = _submit(
            session,
            round_,
            {str(signed_task.id): dismissal, str(outside_task.id): dismissal},
        )

        assert outcome.staged == (signed_task.id,)
        assert (outside_task.id, "not_in_batch") in outcome.rejected
        assert outside_task.status == "pending"
        gap = session.get(KnowledgeCoverageGap, signed_task.target_id)
        assert gap.status == "dismissed"
        assert gap.resolved_at == NOW
        finding = session.scalar(select(LintFinding))
        assert finding.rule_id == "maintenance.coverage_gap_verdict"


@pytest.mark.parametrize("failure_stage", ["stager", "validator"])
def test_task_exception_does_not_abort_valid_sibling(
    session_factory,
    monkeypatch,
    failure_stage,
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        task = _seed_folder_task(session, workspace_id)
        sibling = _seed_gap(session, workspace_id, 77)
        round_ = _lease(session, workspace_id)
        task_id = task.id

    def fail_step(*_args, **_kwargs):
        raise RuntimeError(f"{failure_stage} failed")

    monkeypatch.setitem(
        TASK_STAGERS if failure_stage == "stager" else TASK_VALIDATORS,
        "folder_nav_summary",
        fail_step,
    )
    with session_factory.begin() as session:
        outcome = _submit(
            session,
            round_,
            {
                str(task_id): {"nav_summary": "Valid summary"},
                str(sibling.id): {
                    "verdict": "dismiss",
                    "rationale": "Out of scope.",
                    "proposal": None,
                },
            },
        )
        assert outcome.staged == (sibling.id,)
        assert outcome.rejected == ((task_id, "staging_failed"),)
    with session_factory() as session:
        task = session.get(ClientDelegatedTask, task_id)
        sibling = session.get(ClientDelegatedTask, sibling.id)
        assert task.status == "pending"
        assert task.lease_expires_at is None
        assert sibling.status == "staged"
        assert sibling.lease_expires_at is None
        assert session.scalar(select(func.count(LintFinding.id))) == 1


def test_stager_failure_without_sibling_does_not_leave_empty_lint_run(
    session_factory,
    monkeypatch,
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        task = _seed_folder_task(session, workspace_id)
        round_ = _lease(session, workspace_id)

    def fail_stager(*_args, **_kwargs):
        raise RuntimeError("staging failed")

    monkeypatch.setitem(TASK_STAGERS, "folder_nav_summary", fail_stager)
    with session_factory.begin() as session:
        outcome = _submit(
            session,
            round_,
            {str(task.id): {"nav_summary": "Valid summary"}},
        )

        assert outcome.rejected == ((task.id, "staging_failed"),)
        assert session.scalar(select(func.count(LintRun.id))) == 0


def test_expired_submission_returns_task_to_pending_immediately(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        task = _seed_folder_task(session, workspace_id)
        round_ = _lease(session, workspace_id)
        outcome = _submit(
            session,
            round_,
            {str(task.id): {"nav_summary": "Valid summary"}},
            now=NOW + timedelta(seconds=901),
        )

        assert outcome.staged == ()
        assert outcome.rejected == ((task.id, "lease_expired"),)
        assert task.status == "pending"
        assert task.lease_expires_at is None


def test_coverage_gap_stages_selected_augmentation(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        page_id = uuid4()
        augment_task = _seed_gap(session, workspace_id, 100)
        augment_round = _lease(session, workspace_id)
        augmentation = _submit(
            session,
            augment_round,
            {
                str(augment_task.id): {
                    "verdict": "augment_existing",
                    "rationale": "Extend the selected page.",
                    "page_id": str(page_id),
                }
            },
        )
        augment_finding = session.scalar(
            select(LintFinding).where(
                LintFinding.fingerprint == f"cdt:{augment_task.id}"
            )
        )
        action = json.loads(augment_finding.suggested_action)
        assert augmentation.staged == (augment_task.id,)
        assert action["page_id"] == str(page_id)
        assert action["stable_url"] == f"/p/{workspace_id}/{page_id}"
        assert (augment_finding.target_type, augment_finding.target_id) == (
            "knowledge_coverage_gap",
            augment_task.target_id,
        )


def test_maintenance_finding_survives_regular_lint_reconciliation(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        task = _seed_folder_task(session, workspace_id)
        round_ = _lease(session, workspace_id)
        _submit(
            session,
            round_,
            {str(task.id): {"nav_summary": "A valid navigation summary."}},
        )
        finding = session.scalar(select(LintFinding))
        LintService().run_lint(
            session=session,
            workspace_id=workspace_id,
            request=LintRunCreateRequest(),
            actor_kind="system",
            actor_id="maintenance-test",
            rules=[],
        )

        assert finding.status == "open"


def test_untrusted_context_is_truncated_to_token_budget(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        _seed_folder_task(session, workspace_id, long_children=True)
        round_ = _lease(session, workspace_id)

        assert round_.tasks[0].truncated is True
        assert round_.tasks[0].estimated_tokens <= TASK_TOKEN_BUDGET
        assert round_.tasks[0].untrusted_context.endswith(TRUNCATION_MARKER)
