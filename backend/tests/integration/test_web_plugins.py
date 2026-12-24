import io
import json
import zipfile
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.data_dir import data_dir
from backend.app.main import create_app
from backend.app.settings import Settings
from backend.services.admin.server_admin_service import grant_server_admin
from backend.services.admin.user_admin_service import UserAdminService
from backend.services.auth.credential_hashing import CredentialHasher
from backend.services.web_plugins import WebPluginError, install_web_plugin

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


def test_admin_installs_a_plugin_and_each_workspace_turns_it_on(page_service, tmp_path):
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
    visitor = TestClient(app)
    served = visitor.get(first)
    assert (served.text, served.headers["cache-control"]) == ("one", "no-cache")
    assert "javascript" in served.headers["content-type"]
    built_in = visitor.get("/ext/_web/aa/index.js")
    assert built_in.headers["cache-control"] == "public, max-age=31536000, immutable"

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


def test_install_refuses_a_package_it_cannot_use(session_factory, tmp_path):
    static_root = _static_root(tmp_path)
    good = _manifest("acme.nomnoml", "nomnoml")
    refused = {
        "not a zip": (io.BytesIO(b"text"), "plugin_package_invalid"),
        "outside its folder": (
            _zip(good, files={"index.js": "", "a/b\\..\\c.js": ""}),
            "plugin_package_invalid",
        ),
        "path too long": (
            _zip(good, files={"index.js": "", f"{'a' * 300}.js": ""}),
            "plugin_package_invalid",
        ),
        "same renderer twice": (
            _zip({**good, "contributes": good["contributes"] * 2}),
            "plugin_package_invalid",
        ),
        "no entry": (_zip(good, files={"main.js": ""}), "plugin_package_invalid"),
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
