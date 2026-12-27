import io
import json
import zipfile
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.data_dir import data_dir
from backend.app.main import create_app
from backend.app.settings import Settings
from backend.models.user import User
from backend.policy.rbac import grant_workspace_membership
from backend.services.admin.server_admin_service import grant_server_admin
from backend.services.admin.user_admin_service import UserAdminService
from backend.services.auth.credential_hashing import CredentialHasher
from backend.services.web_plugins import WebPluginError, install_web_plugin
from backend.tests.integration.test_public_pages import _make_page

ADMIN = "/api/v1/admin/plugins"


def _manifest(plugin_id: str, language: str, version: str = "1.0.0") -> dict:
    return {
        "manifest": 1,
        "id": plugin_id,
        "version": version,
        "name": plugin_id.split(".")[1].title(),
        "author": "",
        "license": "",
        "contributes": [
            {
                "point": "dtxwiki.diagram.renderer",
                "contract": 1,
                "rendererId": plugin_id,
                "languages": [language],
                "entry": "index.js",
                "themes": language == "mermaid",
            }
        ],
    }


def _zip(manifest: dict, *, root: str = "", files: dict[str, str] | None = None):
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr(f"{root}plugin.json", json.dumps(manifest))
        for name, text in (files or {"index.js": "export default 1;"}).items():
            archive.writestr(f"{root}{name}", text)
    package.seek(0)
    return package


def _static_root(tmp_path):
    """A web UI build with one built-in plugin."""
    package = tmp_path / "assets" / "plugins" / "aa"
    package.mkdir(parents=True)
    (package / "index.js").write_text("export default {}", encoding="utf-8")
    built_in = {"digest": "aa", "manifest": _manifest("dtxwiki.mermaid", "mermaid")}
    (tmp_path / "plugins.json").write_text(
        json.dumps({"plugins": [built_in]}), encoding="utf-8"
    )
    return tmp_path


def _admin_client(page_service, tmp_path) -> TestClient:
    factory = page_service.session_factory
    app = create_app(
        settings=Settings(
            database_url="sqlite+pysqlite:///:memory:",
            session_secret="web-plugin-integration-secret",
            session_cookie_secure=False,
        ),
        page_service=page_service,
        static_root=_static_root(tmp_path),
    )
    admin = UserAdminService(factory, CredentialHasher()).add_user(
        email="operator@example.com", password="admin-password"
    )
    with factory.begin() as session:
        grant_server_admin(session, admin.user_id)
    client = TestClient(app)
    login = client.post(
        "/api/v1/auth/login",
        json={"email": "operator@example.com", "password": "admin-password"},
    )
    assert login.status_code == 200, login.text
    return client


def test_admin_installs_a_plugin_and_each_workspace_turns_it_on(page_service, tmp_path):
    client = _admin_client(page_service, tmp_path)
    [workspace] = client.get("/api/v1/workspaces").json()["data"]["workspaces"]
    workspace_url = f"/api/v1/workspaces/{workspace['id']}"

    def install(version: str, text: str):
        package = _zip(
            _manifest("acme.nomnoml", "nomnoml", version),
            root="nomnoml/",
            files={"index.js": text},
        )
        return client.post(ADMIN, files={"file": ("nomnoml.zip", package)})

    def drawn():
        diagrams = client.get(workspace_url).json()["data"]["diagrams"]
        return {item["languages"][0]: item["module_url"] for item in diagrams}

    def choose(plugin_id: str, enabled: bool):
        return client.patch(
            f"{workspace_url}/plugins/{plugin_id}", json={"enabled": enabled}
        )

    assert drawn() == {"mermaid": "/ext/_web/aa/index.js"}
    installed = install("1.0.0", "one")
    assert installed.status_code == 200, installed.text
    assert drawn().keys() == {"mermaid"}

    assert choose("acme.nomnoml", True).status_code == 200
    first = drawn()["nomnoml"]
    # A public page's reader has no session.
    visitor = TestClient(client.app)
    served = visitor.get(first)
    assert served.text == "one"
    assert "javascript" in served.headers["content-type"]
    assert served.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert visitor.get("/ext/_web/aa/index.js").status_code == 200

    # The replaced version stays for tabs that are open, until the next one.
    install("1.1.0", "two")
    assert visitor.get(drawn()["nomnoml"]).text == "two"
    assert visitor.get(first).text == "one"
    install("1.1.0", "fixed")
    assert visitor.get(drawn()["nomnoml"]).text == "fixed"
    assert visitor.get(first).status_code == 404

    # Always on overrides a workspace; without it, the workspace decides.
    assert choose("dtxwiki.mermaid", False).status_code == 409
    client.patch(f"{ADMIN}/dtxwiki.mermaid", json={"always_on": False})
    assert "mermaid" in drawn()
    choose("dtxwiki.mermaid", False)
    assert drawn().keys() == {"nomnoml"}

    assert client.delete(f"{ADMIN}/dtxwiki.mermaid").status_code == 404
    assert client.delete(f"{ADMIN}/acme.nomnoml").status_code == 200
    assert drawn() == {}
    assert list((data_dir() / "plugins").iterdir()) == []


def test_workspace_theme_colours_its_pages_and_the_public_ones(page_service, tmp_path):
    client = _admin_client(page_service, tmp_path)
    page = _make_page(page_service, "drawn", published=True, public=True)
    with page_service.session_factory.begin() as session:
        owner = session.scalar(select(User).where(User.email == "operator@example.com"))
        grant_workspace_membership(
            session, user_id=owner.id, workspace_id=page.workspace_id, role="owner"
        )
    workspace_url = f"/api/v1/workspaces/{page.workspace_id}"
    names = "surface ink line border node nodeAlt cluster clusterBorder note"
    night = dict.fromkeys([*names.split(), "noteBorder", "noteInk"], "#101820")
    night["series"] = ["#f2aa4c"] * 8

    def install(theme_id: str, theme_for: str = "dtxwiki.mermaid"):
        manifest = _manifest("acme.colours", "")
        manifest["contributes"] = [
            {
                "point": "dtxwiki.diagram.theme",
                "contract": 1,
                "themeId": name,
                "name": name.title(),
                "plugin": "dtxwiki.mermaid",
                "colors": night,
            }
            for name in (theme_id, "other")
        ]
        package = _zip(manifest, files={"LICENSE": "CC0"})
        return client.post(
            ADMIN,
            files={"file": ("colours.zip", package)},
            data={"theme_for": theme_for},
        ).status_code

    def choose(url: str, theme_id: str | None):
        chosen = client.patch(f"{url}/dtxwiki.mermaid", json={"theme_id": theme_id})
        assert chosen.status_code == 200, chosen.text

    def themes():
        member = client.get(workspace_url).json()["data"]
        reader = TestClient(client.app).get("/api/v1/public/w/default/pages/drawn")
        return [
            item["theme"]
            for shown in (member, reader.json()["data"])
            for item in shown["diagrams"]
        ]

    # A theme is one plugin's, so it is not added to another.
    assert install("night", theme_for="dtxwiki.plantuml") == 409
    assert install("night") == 200
    assert themes() == [None, None]

    # The server's theme is that of a workspace until it chooses for itself.
    choose(ADMIN, "acme.colours/night")
    assert themes() == [night, night]
    choose(f"{workspace_url}/plugins", "default")
    assert themes() == [None, None]
    choose(f"{workspace_url}/plugins", "acme.colours/night")
    choose(ADMIN, None)
    assert themes() == [night, night]

    # One theme of a package can go without the others.
    other = {"theme_id": "acme.colours/other"}
    assert client.delete(f"{ADMIN}/acme.colours", params=other).status_code == 200
    assert themes() == [night, night]

    # A version without the theme ends the choice: a later one with it is new.
    assert install("day") == install("night") == 200
    assert themes() == [None, None]


def test_install_refuses_a_package_it_cannot_use(session_factory, tmp_path):
    static_root = _static_root(tmp_path)
    good = _manifest("acme.nomnoml", "nomnoml")
    refused = {
        "outside its folder": (
            _zip(good, files={"index.js": "", "a/b\\..\\c.js": ""}),
            "plugin_package_invalid",
        ),
        "language taken": (
            _zip(_manifest("acme.other", "mermaid")),
            "plugin_language_taken",
        ),
    }
    for reason, (package, error_code) in refused.items():
        with pytest.raises(WebPluginError) as caught:
            install_web_plugin(session_factory, static_root, package, admin_id=uuid4())
        assert caught.value.error_code == error_code, reason
    assert not (data_dir() / "plugins").exists()
