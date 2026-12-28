from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.schemas.common import RESTResponseBase
from backend.schemas.read import DiagramColours


class WebPluginView(BaseModel):
    """A plugin that runs in the browser, as the settings pages list it."""

    id: str
    name: str
    version: str
    author: str
    license: str
    # Empty for a package of themes.
    languages: list[str]
    # Whether it draws in the colours of a theme.
    takes_themes: bool
    built_in: bool
    always_on: bool

    model_config = ConfigDict(extra="forbid")


class DiagramThemeView(BaseModel):
    id: str
    name: str
    colours: DiagramColours

    model_config = ConfigDict(extra="forbid")


class AdminPluginView(WebPluginView):
    # The themes it brings, and the plugin they are for.
    themes: list[DiagramThemeView]
    theme_for: str | None
    # The theme of the workspaces that chose none; null is the plugin's own look.
    theme_id: str | None


class ServerPluginView(BaseModel):
    """A Python plugin this server was started with (DTXWIKI_PLUGINS)."""

    name: str
    version: str

    model_config = ConfigDict(extra="forbid")


class AdminPluginsData(BaseModel):
    plugins: list[AdminPluginView]
    server_plugins: list[ServerPluginView]

    model_config = ConfigDict(extra="forbid")


class AdminPluginsResponse(RESTResponseBase):
    data: AdminPluginsData

    model_config = ConfigDict(extra="forbid")


class _PartialUpdate(BaseModel):
    """What is left out stays as it is."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"minProperties": 1})

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        return self


# It can be left out, but it has no default to name in the schema.
_OPTIONAL = Field(default=False, json_schema_extra=lambda schema: schema.pop("default"))


class AdminPluginUpdateRequest(_PartialUpdate):
    """What is left out stays; a null `theme_id` is the plugin's own look."""

    always_on: bool = _OPTIONAL
    theme_id: str | None = None


class WorkspacePluginView(WebPluginView):
    enabled: bool
    themes: list[DiagramThemeView]
    # One of `themes`, "default" for the plugin's own look, or null for the
    # server's choice.
    theme_id: str | None
    # The server's choice; null is the plugin's own look.
    server_theme_id: str | None


class WorkspacePluginsData(BaseModel):
    plugins: list[WorkspacePluginView]

    model_config = ConfigDict(extra="forbid")


class WorkspacePluginsResponse(RESTResponseBase):
    data: WorkspacePluginsData

    model_config = ConfigDict(extra="forbid")


class WorkspacePluginUpdateRequest(_PartialUpdate):
    """What is left out stays; a null `theme_id` is the server's choice."""

    enabled: bool = _OPTIONAL
    theme_id: str | None = None
