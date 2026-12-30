from uuid import uuid4

from backend.app.settings import Settings
from backend.mcp.maintenance_wire import (
    StableWireAdapter,
    select_adapter,
)
from backend.services.agent.maintenance_rounds import (
    UNTRUSTED_CONTEXT_NOTICE,
    DelegatedTaskCard,
    MaintenanceRound,
)


def _round():
    card = DelegatedTaskCard(
        task_id=uuid4(),
        task_type="folder_nav_summary",
        target_kind="workspace_tree_node",
        target_id=uuid4(),
        instruction="Write a summary.",
        untrusted_context=f"{UNTRUSTED_CONTEXT_NOTICE}\nFolder title: Payments",
        response_schema={"type": "object"},
        estimated_tokens=12,
        truncated=False,
    )
    return MaintenanceRound(
        workspace_id=uuid4(),
        tasks=(card,),
        resume_token="signed-state",
        remaining_pending=3,
    )


def test_stable_wire_shape_is_completion_fallback():
    rendered = StableWireAdapter().render_round(_round())

    assert set(rendered) == {
        "wire_contract",
        "maintenance_tasks",
        "instructions",
        "resume_token",
        "remaining_pending",
    }
    assert set(rendered["maintenance_tasks"][0]) == {
        "task_id",
        "task_type",
        "instruction",
        "untrusted_context",
        "response_schema",
    }


def test_preview_wire_shape_is_isolated_to_input_required_block():
    adapter, warnings = select_adapter(
        Settings(mcp_preview_2026_07_28=True), "mrtr_preview"
    )
    assert warnings == []
    rendered = adapter.render_round(_round())

    assert set(rendered) == {
        "wire_contract",
        "input_required",
        "remaining_pending",
    }
    assert set(rendered["input_required"]) == {"inputRequests", "requestState"}
    request = rendered["input_required"]["inputRequests"][0]
    assert set(request) == {
        "id",
        "kind",
        "taskType",
        "instruction",
        "untrustedContext",
        "responseSchema",
    }
    assert request["untrustedContext"].startswith(UNTRUSTED_CONTEXT_NOTICE)
