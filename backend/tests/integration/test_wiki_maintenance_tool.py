import json
from uuid import UUID

from sqlalchemy import select

from backend.app.container import ToolCallContext, assemble
from backend.app.settings import Settings
from backend.mcp import maintenance_tools
from backend.mcp.router import dispatch
from backend.mcp.scopes import visible_tool_names
from backend.models.delegated_task import ClientDelegatedTask
from backend.models.lint import LintFinding
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.services.agent.client_round_state import (
    MAINTENANCE_STATE_KIND,
    ClientRoundStateCodec,
)
from backend.services.agent.delegated_tasks import create_task
from backend.services.context.body_preparer import BodyPreparer


def _workspace_id(page_service):
    with page_service.session_factory() as session:
        return session.scalar(select(Workspace.id).where(Workspace.slug == "default"))


class _ProtocolOnlyProvider:
    """Structural DatabaseProvider with no concrete-provider reach-through."""

    def __init__(self, session_factory):
        self._session_factory = session_factory

    def control_session_factory(self):
        return self._session_factory

    def session_for(self, _workspace_id):
        return self._session_factory


def _seed_folder_task(page_service, workspace_id, suffix, *, overview=False):
    with page_service.session_factory.begin() as session:
        folder = WorkspaceTreeNode(
            workspace_id=workspace_id,
            section="context",
            node_kind="folder",
            parent_id=None,
            sort_key=f"maintenance-{suffix}",
            title=f"Maintenance {suffix}",
            slug=f"maintenance-{suffix}",
            target_kind=None,
            target_id=None,
            visibility_status="visible",
        )
        session.add(folder)
        session.flush()
        if overview:
            session.add_all(
                WorkspaceTreeNode(
                    workspace_id=workspace_id,
                    section="context",
                    node_kind="folder",
                    parent_id=folder.id,
                    sort_key=f"child-{index}",
                    title=f"Child {index}",
                    slug=f"overview-{suffix}-child-{index}",
                    target_kind=None,
                    target_id=None,
                    visibility_status="visible",
                )
                for index in range(5)
            )
            session.flush()
        task = create_task(
            session,
            workspace_id=workspace_id,
            task_type="folder_overview_draft" if overview else "folder_nav_summary",
            target_kind="workspace_tree_node",
            target_id=folder.id,
            source="lint",
            fingerprint="missing_overview" if overview else "missing_nav_summary",
            priority=50,
        )
        return task.id


def _round_trip(page_service, actor, workspace_id, wire, answer=None):
    first = dispatch(
        "wiki_maintenance",
        {"workspace_id": str(workspace_id), "wire": wire, "budget": 1},
        actor=actor,
        page_service=page_service,
    )
    if wire == "stable":
        task_id = first.maintenance_tasks[0]["task_id"]
        token = first.resume_token
    else:
        request = first.input_required["inputRequests"][0]
        task_id = request["id"]
        token = first.input_required["requestState"]
    second = dispatch(
        "wiki_maintenance",
        {
            "workspace_id": str(workspace_id),
            "wire": wire,
            "resume_token": token,
            "input_responses": {
                task_id: answer
                or {
                    "nav_summary": "Implementation belongs here; policy does not.",
                    "negative_cues": ["Policy belongs elsewhere."],
                }
            },
        },
        actor=actor,
        page_service=page_service,
    )
    return first, second, UUID(task_id)


def test_preview_and_stable_yield_identical_domain_effects(
    page_service,
    mcp_default_actor,
    monkeypatch,
):
    settings = Settings(
        session_secret="maintenance-secret",
        mcp_preview_2026_07_28=True,
    )
    monkeypatch.setattr(maintenance_tools, "get_settings", lambda: settings)
    actor = mcp_default_actor(scopes=("mcp:write",))
    workspace_id = _workspace_id(page_service)
    _seed_folder_task(page_service, workspace_id, "stable")
    stable_first, stable_second, stable_task_id = _round_trip(
        page_service, actor, workspace_id, "stable"
    )
    _seed_folder_task(page_service, workspace_id, "preview")
    preview_first, preview_second, preview_task_id = _round_trip(
        page_service, actor, workspace_id, "mrtr_preview"
    )

    assert stable_first.wire_contract == "stable_2025_11_25"
    assert preview_first.wire_contract == "mrtr_preview_2026_07_28"
    assert stable_second.staged == [stable_task_id]
    assert preview_second.staged == [preview_task_id]
    with page_service.session_factory() as session:
        tasks = session.scalars(
            select(ClientDelegatedTask).where(
                ClientDelegatedTask.id.in_([stable_task_id, preview_task_id])
            )
        ).all()
        findings = session.scalars(
            select(LintFinding).where(
                LintFinding.fingerprint.in_(
                    [f"cdt:{stable_task_id}", f"cdt:{preview_task_id}"]
                )
            )
        ).all()
    assert {task.status for task in tasks} == {"staged"}
    assert {finding.rule_id for finding in findings} == {
        "maintenance.nav_summary_suggestion"
    }
    normalized = []
    for finding in findings:
        action = json.loads(finding.suggested_action)
        action.pop("task_id")
        normalized.append(action)
    assert normalized[0] == normalized[1]


def test_assembled_settings_sign_preview_round_trip_with_protocol_provider(
    page_service,
    mcp_default_actor,
):
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        session_secret="assembled-maintenance-secret",
        mcp_preview_2026_07_28=True,
    )
    provider = _ProtocolOnlyProvider(page_service.session_factory)
    container = assemble(
        settings,
        db=provider,
        page_service=page_service,
    )
    actor = mcp_default_actor(scopes=("mcp:write",))
    workspace_id = _workspace_id(page_service)
    task_id = _seed_folder_task(page_service, workspace_id, "assembled-settings")
    tool_context = ToolCallContext(
        actor=actor,
        db=provider,
        page_service=page_service,
        services=container.get_services(),
    )

    first = dispatch(
        "wiki_maintenance",
        {
            "workspace_id": str(workspace_id),
            "wire": "mrtr_preview",
            "budget": 1,
        },
        tool_context=tool_context,
    )
    request = first.input_required["inputRequests"][0]
    assert request["id"] == str(task_id)
    claims = ClientRoundStateCodec(
        secret="assembled-maintenance-secret",
        kind=MAINTENANCE_STATE_KIND,
    ).verify(
        first.input_required["requestState"],
        workspace_id=workspace_id,
    )
    assert claims.task_ids == (task_id,)

    second = dispatch(
        "wiki_maintenance",
        {
            "workspace_id": str(workspace_id),
            "wire": "mrtr_preview",
            "resume_token": first.input_required["requestState"],
            "input_responses": {
                str(task_id): {
                    "nav_summary": "Implementation belongs here; policy does not.",
                    "negative_cues": ["Policy belongs elsewhere."],
                }
            },
        },
        tool_context=tool_context,
    )

    assert second.staged == [task_id]


def test_overview_draft_preserves_actor_provenance(
    page_service,
    mcp_default_actor,
    monkeypatch,
):
    prepared_provenances = []
    prepare = BodyPreparer.prepare

    def record_prepare(self, input, ctx):
        prepared_provenances.append(ctx.actor_provenance)
        return prepare(self, input, ctx)

    monkeypatch.setattr(BodyPreparer, "prepare", record_prepare)
    monkeypatch.setattr(
        maintenance_tools,
        "get_settings",
        lambda: Settings(session_secret="maintenance-secret"),
    )
    actor = mcp_default_actor(scopes=("mcp:write",))
    workspace_id = _workspace_id(page_service)
    task_id = _seed_folder_task(page_service, workspace_id, "stable", overview=True)
    _, result, returned_id = _round_trip(
        page_service,
        actor,
        workspace_id,
        "stable",
        {
            "title": "Maintenance Overview",
            "outline": ["Purpose", "Sources", "Navigation"],
            "body_md": "# Maintenance Overview\n\nA review-only overview draft.",
        },
    )
    assert returned_id == task_id
    assert result.staged == [task_id]
    assert set(prepared_provenances) == {actor.provenance}


def test_preview_flag_off_returns_stable_shape_and_warning(
    page_service,
    mcp_default_actor,
    monkeypatch,
):
    monkeypatch.setattr(
        maintenance_tools,
        "get_settings",
        lambda: Settings(
            session_secret="maintenance-secret",
            mcp_preview_2026_07_28=False,
        ),
    )
    actor = mcp_default_actor(scopes=("mcp:write",))
    workspace_id = _workspace_id(page_service)
    _seed_folder_task(page_service, workspace_id, "fallback")

    result = dispatch(
        "wiki_maintenance",
        {"workspace_id": str(workspace_id), "wire": "mrtr_preview"},
        actor=actor,
        page_service=page_service,
    )

    assert result.wire_contract == "stable_2025_11_25"
    assert result.input_required is None
    assert result.maintenance_tasks
    assert [warning.code for warning in result.envelope.warnings] == [
        "mrtr_preview_unavailable"
    ]


def test_wiki_maintenance_requires_write_scope(page_service, mcp_default_actor):
    workspace_id = _workspace_id(page_service)
    read_actor = mcp_default_actor(scopes=("mcp:read",))

    assert "wiki_maintenance" not in visible_tool_names(read_actor)
    result = dispatch(
        "wiki_maintenance",
        {"workspace_id": str(workspace_id)},
        actor=read_actor,
        page_service=page_service,
    )
    assert result.envelope.error_code == "scope_denied"


def test_wiki_maintenance_rejects_tampered_state_without_mutation(
    page_service,
    mcp_default_actor,
    monkeypatch,
):
    monkeypatch.setattr(
        maintenance_tools,
        "get_settings",
        lambda: Settings(session_secret="maintenance-secret"),
    )
    actor = mcp_default_actor(scopes=("mcp:write",))
    workspace_id = _workspace_id(page_service)
    task_id = _seed_folder_task(page_service, workspace_id, "tampered")
    first = dispatch(
        "wiki_maintenance",
        {"workspace_id": str(workspace_id)},
        actor=actor,
        page_service=page_service,
    )
    token = first.resume_token
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")

    rejected = dispatch(
        "wiki_maintenance",
        {
            "workspace_id": str(workspace_id),
            "resume_token": tampered,
            "input_responses": {str(task_id): {"nav_summary": "Valid summary"}},
        },
        actor=actor,
        page_service=page_service,
    )

    assert rejected.envelope.error_code == "client_state_invalid"
    with page_service.session_factory() as session:
        task = session.get(ClientDelegatedTask, task_id)
        assert task.status == "leased"
        assert session.scalar(select(LintFinding)) is None
