from pydantic import BaseModel, ConfigDict

from backend.schemas.common import RESTResponseBase


class WebPluginView(BaseModel):
    """A plugin that runs in the browser, as the settings pages list it."""

    id: str
    name: str
    version: str
    author: str
    license: str
    languages: list[str]
    built_in: bool
    always_on: bool

    model_config = ConfigDict(extra="forbid")


class ServerPluginView(BaseModel):
    """A Python plugin this server was started with (DTXWIKI_PLUGINS)."""

    name: str
    version: str

    model_config = ConfigDict(extra="forbid")


class AdminPluginsData(BaseModel):
    plugins: list[WebPluginView]
    server_plugins: list[ServerPluginView]

    model_config = ConfigDict(extra="forbid")


class AdminPluginsResponse(RESTResponseBase):
    data: AdminPluginsData

    model_config = ConfigDict(extra="forbid")


class AdminPluginUpdateRequest(BaseModel):
    always_on: bool

    model_config = ConfigDict(extra="forbid")


class WorkspacePluginView(WebPluginView):
    enabled: bool


class WorkspacePluginsData(BaseModel):
    plugins: list[WorkspacePluginView]

    model_config = ConfigDict(extra="forbid")


class WorkspacePluginsResponse(RESTResponseBase):
    data: WorkspacePluginsData

    model_config = ConfigDict(extra="forbid")


class WorkspacePluginUpdateRequest(BaseModel):
    enabled: bool

    model_config = ConfigDict(extra="forbid")
