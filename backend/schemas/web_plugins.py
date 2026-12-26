from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.schemas.common import RESTResponseBase


class WebPluginView(BaseModel):
    """A plugin that runs in the browser, as the settings pages list it."""

    id: str
    name: str
    version: str
    author: str
    license: str
    # Empty for a plugin that only brings themes.
    languages: list[str]
    # The names of the themes it brings.
    themes: list[str]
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


class DiagramThemeView(BaseModel):
    id: str
    name: str

    model_config = ConfigDict(extra="forbid")


class WorkspacePluginView(WebPluginView):
    enabled: bool
    # The theme its diagrams are drawn in; null is its own look.
    theme_id: str | None
    # The installed themes this plugin can use, whichever plugin brings them.
    available_themes: list[DiagramThemeView]


class WorkspacePluginsData(BaseModel):
    plugins: list[WorkspacePluginView]

    model_config = ConfigDict(extra="forbid")


class WorkspacePluginsResponse(RESTResponseBase):
    data: WorkspacePluginsData

    model_config = ConfigDict(extra="forbid")


class WorkspacePluginUpdateRequest(BaseModel):
    """What is left out stays as it is; a null `theme_id` is the default theme."""

    enabled: bool = Field(
        default=False, json_schema_extra=lambda schema: schema.pop("default")
    )
    theme_id: str | None = None

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _changes_something(self) -> "WorkspacePluginUpdateRequest":
        if not self.model_fields_set:
            raise ValueError("enabled or theme_id is required")
        return self
