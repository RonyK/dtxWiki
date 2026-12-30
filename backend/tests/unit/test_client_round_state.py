from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from backend.services.agent.client_round_state import (
    MAINTENANCE_STATE_KIND,
    RERANK_STATE_KIND,
    ClientRoundStateCodec,
    ClientRoundStateError,
)

NOW = datetime(2026, 7, 12, tzinfo=UTC)


def _codec(kind=MAINTENANCE_STATE_KIND, now=NOW):
    return ClientRoundStateCodec(
        secret="test-secret",
        kind=kind,
        ttl_seconds=900,
        now=lambda: now,
    )


def test_client_round_state_rejects_tampered_payload():
    workspace_id = uuid4()
    token = _codec().issue(workspace_id=workspace_id, task_ids=[uuid4()])
    payload, signature = token.split(".")
    payload = payload[:-1] + ("A" if payload[-1] != "A" else "B")

    with pytest.raises(ClientRoundStateError, match="client_state_invalid"):
        _codec().verify(f"{payload}.{signature}", workspace_id=workspace_id)


def test_client_round_state_rejects_expired_token():
    workspace_id = uuid4()
    codec = _codec()
    token = codec.issue(workspace_id=workspace_id, task_ids=[])
    claims = codec.verify(token, workspace_id=workspace_id)
    assert claims.expires_at - claims.issued_at == 900

    with pytest.raises(ClientRoundStateError, match="client_state_expired"):
        _codec(now=NOW + timedelta(seconds=901)).verify(
            token,
            workspace_id=workspace_id,
        )


def test_client_round_state_rejects_cross_kind_and_workspace_tokens():
    workspace_id = uuid4()
    token = _codec().issue(workspace_id=workspace_id, task_ids=[uuid4()])

    with pytest.raises(ClientRoundStateError, match="client_state_invalid"):
        _codec(RERANK_STATE_KIND).verify(token, workspace_id=workspace_id)
    with pytest.raises(ClientRoundStateError, match="client_state_invalid"):
        _codec().verify(token, workspace_id=uuid4())
