from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Barrier
from uuid import uuid4

from fastapi import UploadFile
from sqlalchemy import func, select

from backend.app.container import assemble
from backend.app.db import make_engine, make_session_factory
from backend.app.settings import Settings
from backend.library_media.ports import LibraryLogicalQuotaExceededError
from backend.models.base import Base
from backend.models.library import LibraryItemVersion, LibraryLogicalQuotaUsage
from backend.services.workspace.settings_service import (
    normalized_library_policy,
    settings_policy_revision,
)
from backend.tests.conftest import seed_default_workspace


def test_concurrent_distinct_digest_quota_race_has_one_atomic_winner(
    tmp_path: Path,
) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'library-quota-race.sqlite'}"
    engine = make_engine(database_url)
    session_factory = make_session_factory(engine)
    Base.metadata.create_all(engine)

    first_content = b"# Quota race A\n"
    second_content = b"# Quota race B\n"
    assert len(first_content) == len(second_content)
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        session.flush()
        workspace_id = workspace.id
        policy = normalized_library_policy(workspace.library_policy)

    settings = Settings(
        database_url=database_url,
        session_secret="library-atomicity-test-secret",
        library_blob_root=str(tmp_path / "library-blobs"),
    )
    services = assemble(
        settings,
        session_factory=session_factory,
    ).get_services()
    with session_factory.begin() as session:
        services.library_logical_quota_factory(session).ensure_capacity(
            workspace_id,
            quota_kind="source",
            additional_bytes=0,
        )
        usage = session.get(
            LibraryLogicalQuotaUsage,
            {"workspace_id": workspace_id, "quota_kind": "source"},
        )
        assert usage is not None
        usage.limit_bytes = len(first_content)
    policy_revision = settings_policy_revision("library", policy)
    upload_limit = settings.library_upload_hard_cap_bytes
    start_capacity_decision = Barrier(2, timeout=10)

    def upload(filename: str, content: bytes):
        actor_id = str(uuid4())
        operation_id = uuid4()
        try:
            with session_factory.begin() as session:
                locked_policy: dict | None = None

                def ensure_source_capacity(
                    detection,
                    digest: str,
                    byte_size: int,
                ) -> None:
                    nonlocal locked_policy
                    start_capacity_decision.wait()
                    binary_registration = services.library_binary_registration
                    locked_policy = binary_registration.ensure_source_quota_capacity(
                        session=session,
                        workspace_id=workspace_id,
                        existing_item_id=None,
                        upload_operation_id=operation_id,
                        sha256=digest,
                        byte_size=byte_size,
                        expected_policy_revision=policy_revision,
                    )

                accepted = asyncio.run(
                    services.library_upload_admission_for_session(
                        session, workspace_id
                    ).admit(
                        UploadFile(BytesIO(content)),
                        workspace_id=workspace_id,
                        filename=filename,
                        declared_media_type="text/markdown",
                        max_bytes=upload_limit,
                        enabled_formats=frozenset({"markdown"}),
                        converter_formats=frozenset({"markdown"}),
                        allow_store_without_converter=True,
                        upload_operation_id=operation_id,
                        actor_kind="human",
                        actor_id=actor_id,
                        before_install=ensure_source_capacity,
                    )
                )
                assert locked_policy is not None
                services.library_binary_registration.register(
                    session=session,
                    workspace_id=workspace_id,
                    accepted=accepted,
                    actor_kind="human",
                    actor_id=actor_id,
                    upload_operation_id=operation_id,
                )
                return None
        except LibraryLogicalQuotaExceededError:
            return sha256(content).hexdigest()

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = (
                executor.submit(upload, "race-a.md", first_content),
                executor.submit(upload, "race-b.md", second_content),
            )
            outcomes = [future.result(timeout=20) for future in futures]

        assert outcomes.count(None) == 1
        rejected_digest = next(digest for digest in outcomes if digest is not None)
        with session_factory() as session:
            versions = session.scalar(
                select(func.count()).select_from(LibraryItemVersion)
            )
            assert versions == 1
            usage = session.get(
                LibraryLogicalQuotaUsage,
                {"workspace_id": workspace_id, "quota_kind": "source"},
            )
        assert usage is not None
        assert usage.charged_bytes == len(first_content)
        stored_files = [
            path
            for path in Path(settings.library_blob_root).rglob("*")
            if path.is_file()
        ]
        assert len(stored_files) == 1
        assert rejected_digest not in str(stored_files[0])
    finally:
        engine.dispose()
