import json
from dataclasses import replace

import anyio
import pytest
from fastapi import UploadFile
from starlette.requests import ClientDisconnect

from backend.api import context_media_upload_limits as upload_limits
from backend.context_media.domain import CONTEXT_MEDIA_UPLOAD_POLICY


def _small_policy(**updates):
    values = {
        "max_upload_bytes": 64,
        "max_request_body_bytes": 512,
        "max_multipart_parts": 2,
        "max_headers_per_part": 4,
        "max_header_line_bytes": 128,
        "spool_memory_bytes": 32,
    }
    values.update(updates)
    return replace(CONTEXT_MEDIA_UPLOAD_POLICY, **values)


def _receive(*chunks):
    messages = enumerate(chunks)

    async def receive():
        index, chunk = next(messages)
        if chunk is None:
            return {"type": "http.disconnect"}
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": index + 1 < len(chunks),
        }

    return receive


def _read(headers, *chunks, **limits):
    return anyio.run(
        lambda: upload_limits._read_bounded_upload_body(
            {"headers": headers}, _receive(*chunks), policy=_small_policy(**limits)
        )
    )


def test_pathological_content_length_is_rejected_without_integer_conversion() -> None:
    body, response = _read([(b"content-length", b"9" * 10_000)])

    assert body is None
    assert response.status_code == 400
    assert json.loads(response.body)["error_code"] == "validation_failed"


def test_duplicate_content_type_is_rejected_before_reading() -> None:
    headers = [
        (b"content-type", b"multipart/form-data; boundary=first"),
        (b"content-type", b"multipart/form-data; boundary=second"),
    ]
    body, response = _read(headers)

    assert body is None
    assert response.status_code == 400


_MULTIPART = [(b"content-type", b"multipart/form-data; boundary=bounded")]


def test_upload_route_rejects_chunked_overflow_before_fastapi_form_parser(
    monkeypatch,
) -> None:
    async def upload(file: UploadFile):
        pytest.fail("oversized upload reached endpoint")

    route = upload_limits.ContextMediaUploadRoute(
        "/workspaces/{workspace_id}/context/pages/{page_id}/media",
        upload,
        methods=["POST"],
    )
    monkeypatch.setattr(
        upload_limits,
        "_CONTEXT_MEDIA_UPLOAD_POLICY",
        _small_policy(max_request_body_bytes=8),
    )

    def unexpected_raw_parse(*args, **kwargs):
        pytest.fail("oversized upload reached raw multipart validation")

    monkeypatch.setattr(
        upload_limits, "_validate_multipart_envelope", unexpected_raw_parse
    )

    async def unexpected_parse(*args, **kwargs):
        pytest.fail("oversized upload reached form parser")

    monkeypatch.setattr("starlette.formparsers.MultiPartParser.parse", unexpected_parse)
    sent = []

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "headers": _MULTIPART}
    anyio.run(route.handle, scope, _receive(b"12345678", b"9"), send)

    assert sent[0]["status"] == 413


def _multipart(*parts):
    body = b"".join(b"--bounded\r\n" + part + b"\r\n" for part in parts)
    return body + b"--bounded--\r\n"


_FIELD = b'Content-Disposition: form-data; name="file"'


def test_valid_bounded_multipart_is_replayed_byte_for_byte() -> None:
    raw = _multipart(
        b'Content-Disposition: form-data; name="marker_uuid"\r\n\r\nmarker',
        _FIELD + b'; filename="a.png"\r\nContent-Type: image/png\r\n\r\nsmall-png',
    )
    headers = [*_MULTIPART, (b"content-length", str(len(raw)).encode())]
    body, response = _read(headers, raw[:37], raw[37:])

    assert response is None

    async def replay() -> bytes:
        chunks: list[bytes] = []
        while True:
            message = await body.receive()
            chunks.append(message["body"])
            if not message["more_body"]:
                break
        await body.close()
        return b"".join(chunks)

    assert anyio.run(replay) == raw


def _assert_multipart_limit(raw, **limits):
    body, response = _read(_MULTIPART, raw, **limits)
    assert body is None
    assert response.status_code == 413
    assert json.loads(response.body)["error_code"] == "request_too_large"


def test_multipart_part_size_is_bounded_before_fastapi_parsing() -> None:
    _assert_multipart_limit(_multipart(_FIELD + b"\r\n\r\n12345"), max_upload_bytes=4)


def test_multipart_header_line_is_bounded_before_fastapi_parsing() -> None:
    part = _FIELD + b'; filename="' + b"a" * 140 + b'"\r\n\r\nx'
    _assert_multipart_limit(_multipart(part))


def test_multipart_headers_per_part_are_bounded_before_fastapi_parsing() -> None:
    part = _FIELD + b"\r\nX-One: 1\r\nX-Two: 2\r\nX-Three: 3\r\nX-Four: 4\r\n\r\nx"
    _assert_multipart_limit(_multipart(part))


def test_rolled_spools_close_after_stream_structure_and_disconnect_rejections(
    monkeypatch,
) -> None:
    real_spooled_temporary_file = upload_limits.SpooledTemporaryFile
    spools = []

    def tracked_spool(*args, **kwargs):
        spool = real_spooled_temporary_file(*args, **kwargs)
        spools.append(spool)
        return spool

    monkeypatch.setattr(upload_limits, "SpooledTemporaryFile", tracked_spool)
    body, response = _read(
        [], b"12345678", b"9", max_request_body_bytes=8, spool_memory_bytes=1
    )
    assert body is None
    assert response.status_code == 413
    assert spools.pop().closed

    parts = [
        f'Content-Disposition: form-data; name="field{index}"\r\n\r\nx'.encode()
        for index in range(3)
    ]
    _assert_multipart_limit(_multipart(*parts), spool_memory_bytes=1)
    assert spools.pop().closed

    with pytest.raises(ClientDisconnect):
        _read([], b"12", None, spool_memory_bytes=1)
    assert spools.pop().closed
