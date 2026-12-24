"""Diagram renderers a workspace's pages are drawn with.

A web plugin is a package of static files: `plugin.json` and the ES module it
names. The browser imports the module from `/ext/_web/<digest>/`; the server
never runs any of it.
"""

from __future__ import annotations

import json
from pathlib import Path

from backend.schemas.read import DiagramRendererView

WEB_PLUGIN_PATH = "/ext/_web"
DIAGRAM_RENDERER_POINT = "dtxwiki.diagram.renderer"

# Written by the frontend build (frontend/diagramPlugins.ts). The packages sit
# under assets/, so the deploy script keeps those of earlier builds for tabs
# that are still open; the list names the current ones.
PLUGIN_LIST_FILE = "plugins.json"
PACKAGES_DIRECTORY = Path("assets") / "plugins"


def diagram_renderers(static_root: Path) -> list[DiagramRendererView]:
    """The built-in renderers, on in every workspace.

    Empty when the web UI has not been built: diagrams then show their source.
    """
    try:
        listed = json.loads(
            (static_root / PLUGIN_LIST_FILE).read_text(encoding="utf-8")
        )
    except FileNotFoundError:
        return []
    return [
        DiagramRendererView(
            renderer_id=contribution["rendererId"],
            label=plugin["manifest"]["name"],
            contract=contribution["contract"],
            languages=contribution["languages"],
            module_url=f"{WEB_PLUGIN_PATH}/{plugin['digest']}/{contribution['entry']}",
        )
        for plugin in listed["plugins"]
        for contribution in plugin["manifest"]["contributes"]
        if contribution["point"] == DIAGRAM_RENDERER_POINT
    ]
