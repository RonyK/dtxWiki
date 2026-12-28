from uuid import uuid4

from backend.services import web_plugins
from backend.services.web_plugins import (
    DIAGRAM_RENDERER_POINT,
    DiagramTheme,
    WebPlugin,
    WorkspacePlugin,
)


def test_theme_follows_the_workspace_then_the_server(monkeypatch, tmp_path):
    names = "surface ink line border node nodeAlt cluster clusterBorder note"
    colours = dict.fromkeys([*names.split(), "noteBorder", "noteInk"], "#101820")
    colours["series"] = ["#f2aa4c"] * 8
    themes = [
        DiagramTheme(f"acme.colours/{name}", name, "acme.draw", {**colours, "ink": ink})
        for name, ink in (("day", "#111111"), ("night", "#eeeeee"))
    ]
    renderer = {
        "point": DIAGRAM_RENDERER_POINT,
        "contract": 1,
        "entry": "index.js",
    }
    manifest = {
        "id": "acme.draw",
        "name": "Draw",
        "contributes": [
            {
                **renderer,
                "rendererId": "acme.themed",
                "languages": ["themed"],
                "themes": True,
            },
            {**renderer, "rendererId": "acme.plain", "languages": ["plain"]},
        ],
    }

    def inks(server: str | None, workspace: str | None):
        plugin = WebPlugin(manifest, "/ext", False, True, server)
        shown = WorkspacePlugin(plugin, True, themes, workspace)
        monkeypatch.setattr(web_plugins, "workspace_web_plugins", lambda *_: [shown])
        renderers = web_plugins.diagram_renderers(None, tmp_path, uuid4())
        return [item.theme and item.theme.ink for item in renderers]

    day, night = (theme.theme_id for theme in themes)
    # Only the renderer that takes themes gets the colours.
    assert inks(day, None) == ["#111111", None]
    assert inks(day, night) == ["#eeeeee", None]
