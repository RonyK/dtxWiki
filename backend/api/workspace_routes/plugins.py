"""Which web plugins a workspace has on. Installing is the server's business."""

from pathlib import Path
from uuid import UUID

from sqlalchemy.orm import Session

from backend.api.admin_plugins import web_plugin_error_response, web_plugin_fields
from backend.api.deps import (
    RestActorDep,
    SessionFactoryDep,
    StaticRootDep,
    WorkspaceOwnerAccessDep,
)
from backend.api.rest_responses import REST_ERROR_RESPONSES
from backend.api.workspace_routes.common import create_workspace_router
from backend.schemas.common import RESTErrorBody
from backend.schemas.web_plugins import (
    WorkspacePluginsData,
    WorkspacePluginsResponse,
    WorkspacePluginUpdateRequest,
    WorkspacePluginView,
)
from backend.services.web_plugins import (
    WebPluginError,
    set_workspace_choice,
    workspace_web_plugins,
)

router = create_workspace_router()


def _listed(session: Session, static_root: Path, workspace_id: UUID) -> dict:
    return {
        "data": WorkspacePluginsData(
            plugins=[
                WorkspacePluginView(**web_plugin_fields(plugin), enabled=enabled)
                for plugin, enabled in workspace_web_plugins(
                    session, static_root, workspace_id
                )
            ]
        )
    }


@router.get(
    "/{workspace_id}/plugins",
    response_model=WorkspacePluginsResponse,
    responses=REST_ERROR_RESPONSES,
)
def list_workspace_plugins(
    workspace_id: UUID,
    _access: WorkspaceOwnerAccessDep,
    session_factory: SessionFactoryDep,
    static_root: StaticRootDep,
):
    with session_factory() as session:
        return _listed(session, static_root, workspace_id)


@router.patch(
    "/{workspace_id}/plugins/{plugin_id}",
    response_model=WorkspacePluginsResponse,
    responses={**REST_ERROR_RESPONSES, 409: {"model": RESTErrorBody}},
)
def update_workspace_plugin(
    workspace_id: UUID,
    plugin_id: str,
    request_body: WorkspacePluginUpdateRequest,
    _access: WorkspaceOwnerAccessDep,
    actor: RestActorDep,
    session_factory: SessionFactoryDep,
    static_root: StaticRootDep,
):
    try:
        set_workspace_choice(
            session_factory,
            static_root,
            workspace_id,
            plugin_id,
            enabled=request_body.enabled,
            actor=actor,
        )
    except WebPluginError as exc:
        return web_plugin_error_response(exc)
    with session_factory() as session:
        return _listed(session, static_root, workspace_id)
