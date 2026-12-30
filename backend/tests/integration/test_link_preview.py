"""The editor may use source pins only after the source is readable."""

from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.models.context import ContextPage, ContextPageVersion, PageLink
from backend.tests.conftest import authenticate_test_client_in_workspace


def test_link_preview_checks_source_before_projection_and_never_saves(page_service):
    client = TestClient(
        create_app(
            settings=Settings(database_url="sqlite+pysqlite:///:memory:"),
            page_service=page_service,
        )
    )
    workspace_id = authenticate_test_client_in_workspace(
        client, page_service.session_factory
    )
    source_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/context/pages",
        json={"title": "Private preview source", "body_md": "Original  \nbody\n"},
    )
    assert source_response.status_code == 201, source_response.text
    source = source_response.json()["data"]
    ref = f"/p/{workspace_id}/{source['id']}///?view=source#section"
    citation_href = f"/p/{workspace_id}/{source['id']}#missing-section"
    # Budget exception: a readable edit route must retain its action.
    edit_href = (
        f"/workspaces/{workspace_id}/context/pages/{source['id']}"
        "/%65dit/?view=source#section"
    )
    # The landing must stay session-relative.
    landing_href = "/context?view=source#section"
    buffer = (
        f"[Draft]({ref})  \nUnsaved\n@cite{{{citation_href}}}\n"
        f"[Edit]({edit_href})\n"
        f"[Context]({landing_href})\n"
    )
    request = {
        "body_md": buffer,
        "source_page_id": source["id"],
        "source_version_id": source["version_id"],
        "request_id": "exact-buffer-1",
    }
    url = f"/api/v1/workspaces/{workspace_id}/link-targets/preview"
    preview = client.post(url, json=request)
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["source_page_id"] == source["id"]
    assert data["source_version_id"] == source["version_id"]
    assert data["request_id"] == request["request_id"]
    assert data["workspace_id"] == workspace_id
    [citation] = data["references"]
    assert citation["target_id"] == source["id"]
    assert citation["title"] == source["title"]
    assert citation["state"] == "unpublished"
    assert citation["href"] == citation_href
    assert citation["location"] == "Context / Inbox"
    assert citation["location_warning"] == "fragment_unavailable"
    start = buffer.index("@cite{")
    end = start + len(f"@cite{{{citation_href}}}")
    assert citation["occurrences"] == [
        {"href": citation_href, "start": start, "end": end}
    ]
    assert data["link_targets"] == [
        {"locator": ref,
         "href": f"/p/{workspace_id}/{source['id']}?view=source#section",
         "state": "ok", "target_page_id": source["id"]},
        {"locator": edit_href,
         "href": f"/workspaces/{workspace_id}/context/pages/{source['id']}"
                 "/edit?view=source#section",
         "state": "ok", "target_page_id": source["id"]},
        {"locator": landing_href, "href": landing_href,
         "state": "ok", "target_page_id": None},
    ]
    # An address the save would make permanent previews as that document.
    converted = client.post(url, json={
        **request, "body_md": f"@cite{{/p/{source['id']}}}",
        "request_id": "convert",
    })
    assert converted.status_code == 200, converted.text
    [short] = converted.json()["data"]["references"]
    assert short["target_id"] == source["id"]
    assert short["occurrences"][0]["href"] == f"/p/{source['id']}"
    with page_service.session_factory() as session:
        version = session.get(ContextPageVersion, UUID(source["version_id"]))
        assert version.body_md == source["body_md"]
        assert version.content_hash == source["content_hash"]
        from backend.models.document_reference import (
            ContextDocumentReference,
            ContextPublishedCitation,
        )

        assert session.scalar(select(ContextDocumentReference.id)) is None
        assert session.scalar(select(ContextPublishedCitation.id)) is None

    # An arbitrary buffer only uses pins from the selected source version.
    # Other readable editing versions cannot supply its mappings.
    private_locator = "[[private-mapping]]"
    with page_service.session_factory.begin() as session:
        private_version = ContextPageVersion(
            workspace_id=UUID(workspace_id),
            page_id=UUID(source["id"]),
            version_no=2,
            body_md=private_locator,
            content_hash="a" * 64,
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id="another-author",
            version_status="draft",
        )
        session.add(private_version)
        session.get(ContextPage, UUID(source["id"])).title = "Foreign private title"
        session.flush()
        session.add(
            PageLink(
                workspace_id=UUID(workspace_id),
                source_page_id=UUID(source["id"]),
                source_version_id=private_version.id,
                target_page_id=UUID(source["id"]),
                target_slug="private-mapping",
                locator_key="wikilink:private-mapping",
                link_syntax="wikilink",
            )
        )
    probe = client.post(url, json={**request, "body_md": private_locator})
    assert probe.status_code == 200, probe.text
    [target] = probe.json()["data"]["link_targets"]
    assert target["state"] == "unavailable"
    assert target["href"] is target["target_page_id"] is None

    # A second author's mutable page title must not leak into preview.
    ambiguous_title = client.post(url, json=request)
    assert ambiguous_title.status_code == 200, ambiguous_title.text
    assert ambiguous_title.json()["data"]["references"][0]["title"] == source["slug"]
    assert "Foreign private title" not in ambiguous_title.text

    # Budget exception: deny an archived source before using its pins.
    with page_service.session_factory.begin() as session:
        session.get(ContextPage, UUID(source["id"])).lifecycle_status = "archived"
    private_source = client.post(url, json=request)
    assert private_source.status_code == 404
    assert private_source.json()["error_code"] == "not_found"
