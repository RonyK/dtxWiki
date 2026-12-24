"""The server administrator's plugin page.

Web plugins are installed, replaced and removed here while the server runs.
Python plugins are only listed: pip and DTXWIKI_PLUGINS decide which ones a
server starts with.
"""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, Request, UploadFile
from sqlalchemy.orm import Session, sessionmaker

from backend.api.auth import (
    require_recent_server_admin_reauthentication,
    require_server_admin,
)
from backend.api.deps import SessionFactoryDep, StaticRootDep
from backend.api.middleware.request_body_limit import BodyLimit, request_body_limit
from backend.api.rest_responses import REST_ERROR_RESPONSES
from backend.app.errors import build_rest_error_response
from backend.schemas.common import RESTErrorBody
from backend.schemas.web_plugins import (
    AdminPluginsData,
    AdminPluginsResponse,
    AdminPluginUpdateRequest,
    ServerPluginView,
    WebPluginView,
)
from backend.services.auth.session_service import (
    AuthenticatedUser,
    VerifiedRecentReauthentication,
)
from backend.services.web_plugins import (
    MAX_PACKAGE_BYTES,
    WebPlugin,
    WebPluginError,
    install_web_plugin,
    remove_web_plugin,
    set_always_on,
    web_plugins,
)

router = APIRouter(prefix="/admin/plugins", tags=["admin"])

_ERROR_RESPONSES = {
    **REST_ERROR_RESPONSES,
    409: {"model": RESTErrorBody},
    413: {"model": RESTErrorBody},
}
_MULTIPART_OVERHEAD_BYTES = 64 * 1024

RecentAdminDep = Annotated[
    VerifiedRecentReauthentication,
    Depends(require_recent_server_admin_reauthentication),
]


def web_plugin_fields(plugin: WebPlugin) -> dict:
    manifest = plugin.manifest
    return {
        "id": plugin.plugin_id,
        "name": manifest["name"],
        "version": manifest["version"],
        "author": manifest["author"],
        "license": manifest["license"],
        "languages": plugin.languages,
        "built_in": plugin.built_in,
        "always_on": plugin.always_on,
    }


def web_plugin_error_response(exc: WebPluginError):
    return build_rest_error_response(
        error_code=exc.error_code, message=str(exc), status_code=exc.status_code
    )


def _listed(
    session_factory: sessionmaker[Session], static_root: Path, request: Request
) -> dict:
    with session_factory() as session:
        plugins = web_plugins(session, static_root)
    return {
        "data": AdminPluginsData(
            plugins=[WebPluginView(**web_plugin_fields(plugin)) for plugin in plugins],
            server_plugins=[
                ServerPluginView(name=plugin.name, version=plugin.version)
                for plugin in request.app.state.plugin_registry.plugins
            ],
        )
    }


@router.get("", response_model=AdminPluginsResponse, responses=REST_ERROR_RESPONSES)
def admin_list_plugins(
    request: Request,
    session_factory: SessionFactoryDep,
    static_root: StaticRootDep,
    _: Annotated[AuthenticatedUser, Depends(require_server_admin)],
):
    return _listed(session_factory, static_root, request)


@router.post("", response_model=AdminPluginsResponse, responses=_ERROR_RESPONSES)
@request_body_limit(
    lambda _settings: BodyLimit(
        limit_bytes=MAX_PACKAGE_BYTES + _MULTIPART_OVERHEAD_BYTES,
        error_code="plugin_package_too_large",
        message=f"A plugin's zip must be {MAX_PACKAGE_BYTES} bytes or smaller.",
    )
)
def admin_install_plugin(
    request: Request,
    session_factory: SessionFactoryDep,
    static_root: StaticRootDep,
    admin: RecentAdminDep,
    file: Annotated[UploadFile, File()],
):
    """Install a plugin from its zip, or replace the version that is installed."""
    try:
        install_web_plugin(
            session_factory, static_root, file.file, admin_id=admin.user_id
        )
    except WebPluginError as exc:
        return web_plugin_error_response(exc)
    return _listed(session_factory, static_root, request)


@router.patch(
    "/{plugin_id}", response_model=AdminPluginsResponse, responses=_ERROR_RESPONSES
)
def admin_update_plugin(
    plugin_id: str,
    request_body: AdminPluginUpdateRequest,
    request: Request,
    session_factory: SessionFactoryDep,
    static_root: StaticRootDep,
    admin: RecentAdminDep,
):
    try:
        with session_factory.begin() as session:
            set_always_on(
                session,
                static_root,
                plugin_id,
                always_on=request_body.always_on,
                admin_id=admin.user_id,
            )
    except WebPluginError as exc:
        return web_plugin_error_response(exc)
    return _listed(session_factory, static_root, request)


@router.delete(
    "/{plugin_id}", response_model=AdminPluginsResponse, responses=_ERROR_RESPONSES
)
def admin_remove_plugin(
    plugin_id: str,
    request: Request,
    session_factory: SessionFactoryDep,
    static_root: StaticRootDep,
    admin: RecentAdminDep,
):
    """Remove an installed plugin and its files; built-in ones cannot be."""
    try:
        remove_web_plugin(session_factory, plugin_id, admin_id=admin.user_id)
    except WebPluginError as exc:
        return web_plugin_error_response(exc)
    return _listed(session_factory, static_root, request)
