import json
from hashlib import sha256
from uuid import uuid4

import httpx
from typer.testing import CliRunner

from backend.cli.main import app


def test_upload_images_resumes_a_file_when_the_response_was_lost(tmp_path, monkeypatch):
    workspace_id, page_id, version_id = (str(uuid4()) for _ in range(3))
    image = tmp_path / "example.png"
    content = b"original local file bytes"
    image.write_bytes(content)
    manifest = tmp_path / "uploads.json"
    token = "dtxw_cli_test_credential"
    monkeypatch.setenv("DTXWIKI_CLI_TEST_TOKEN", token)
    args = [
        "context",
        "upload-images",
        "--url",
        "https://wiki.example",
        "--workspace",
        workspace_id,
        "--page",
        page_id,
        "--version",
        version_id,
        "--manifest",
        str(manifest),
        "--token-env",
        "DTXWIKI_CLI_TEST_TOKEN",
    ]
    markers = []

    def handle(request):
        assert request.headers["Authorization"] == f"Bearer {token}"
        if request.method == "GET":
            return httpx.Response(200, json={"data": {"exact_draft_upload": True}})
        assert request.headers["X-DTX-Context-Upload-Target"] == "exact-draft"
        marker = json.loads(manifest.read_text())["images"][0]["marker_uuid"]
        wire = request.read()
        assert all(
            part in wire for part in (marker.encode(), version_id.encode(), content)
        )
        markers.append(marker)
        if len(markers) == 1:
            raise httpx.ReadError("Simulate a lost upload response", request=request)
        return httpx.Response(
            200,
            json={
                "data": {
                    "asset_id": marker,
                    "page_id": page_id,
                    "version_id": version_id,
                    "editing_revision": 1,
                    "content_hash": "a" * 64,
                    "logical_ref": f"dtx-media://asset/{marker}",
                    "content_url": f"/api/v1/media/{marker}/content",
                    "mime": "image/png",
                    "bytes": len(content),
                    "sha256": sha256(content).hexdigest(),
                }
            },
        )

    make_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: make_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    runner = CliRunner()
    interrupted = runner.invoke(app, [*args, str(image)])
    assert interrupted.exit_code == 1, interrupted.output
    assert (
        json.loads(interrupted.stdout)["files"][0]["error"] == "upload_outcome_unknown"
    )

    resumed = runner.invoke(app, args)
    assert resumed.exit_code == 0, resumed.output
    assert markers == [markers[0], markers[0]]
    assert json.loads(resumed.stdout)["files"][0]["logical_ref"] == (
        f"dtx-media://asset/{markers[0]}"
    )
    assert token not in resumed.output + interrupted.output + manifest.read_text()

    image.write_bytes(b"a different local file")
    changed = runner.invoke(app, [*args, str(image)])
    assert changed.exit_code == 2, changed.output
    assert "image_changed_since_preparation" in changed.stderr
    assert len(markers) == 2
