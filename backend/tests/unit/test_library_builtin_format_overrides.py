import pytest
from sqlalchemy import select

from backend.models.workspace import Workspace, default_library_policy
from backend.policy.auth import ActorContext
from backend.schemas.read import LibraryCapabilitiesPayload
from backend.services.conversion.converter_registry import build_converter_registry
from backend.services.library.capabilities import LibraryCapabilityService
from backend.services.library.formats import FormatRegistry
from backend.services.library.policy import LibraryFamilyPolicyService
from backend.services.workspace.settings_service import (
    SettingsPolicyUpdateRejected,
    SettingsService,
)


def _owner(workspace_id):
    return ActorContext(
        actor_kind="human",
        actor_id="owner",
        token_kind="session",
        scopes=("workspace-admin",),
        workspace_id=workspace_id,
        workspace_role="owner",
        role="owner",
    )


def test_sparse_override_normalizes_aliases_and_rejects_unsafe_extensions():
    service = LibraryFamilyPolicyService()
    assert (
        service.coerce_builtin_format_overrides({"pdf": {"extensions": [" PDF "]}})
        == {}
    )
    overrides = service.coerce_builtin_format_overrides(
        {"pdf": {"extensions": ["paper", ".PDFX"]}}
    )
    assert overrides == {"pdf": {"extensions": [".paper", ".pdfx"]}}

    with pytest.raises(ValueError) as unsafe:
        service.coerce_builtin_format_overrides({"pdf": {"extensions": [".exe"]}})
    assert getattr(unsafe.value, "code", None) == (
        "library_builtin_format_extension_unsafe"
    )


def test_capabilities_project_effective_and_package_aliases_with_preset_snapshot():
    policy = default_library_policy()
    policy["builtin_format_overrides"] = {"docx": {"extensions": [".word", ".docx2"]}}
    policy["format_families"] = [
        {
            "family_id": "documents",
            "name": "Documents",
            "origin": "preset",
            "preset_id": "document",
            "preset_revision": 1,
            "format_ids": ["docx", "xlsx"],
            "max_upload_bytes": None,
            "preset_baseline": {
                "preset_id": "document",
                "preset_revision": 1,
                "format_ids": ["docx", "xlsx"],
                "format_extensions": {
                    "docx": [".docx"],
                    "xlsx": [".xlsx"],
                },
            },
        }
    ]
    projected = LibraryCapabilitiesPayload.model_validate(
        LibraryCapabilityService(
            format_registry=FormatRegistry(),
            converter_registry=build_converter_registry(),
            ingest_enabled=True,
            conversion_enabled=True,
            instance_hard_cap_bytes=50_000_000,
        ).project(policy)
    )

    assert set(projected.families[0].extensions) >= {".word", ".docx2", ".xlsx"}
    assert projected.families[0].preset_baseline is not None
    assert projected.families[0].preset_baseline.format_extensions == {
        "docx": [".docx"],
        "xlsx": [".xlsx"],
    }
    document_preset = next(
        item for item in projected.family_presets if item.preset_id == "document"
    )
    assert document_preset.format_extensions["docx"] == [".docx"]


def _library_updates(session):
    service = SettingsService()
    workspace_id = session.scalar(
        select(Workspace.id).where(Workspace.slug == "default")
    )
    before = service.get_policies(
        control_session=session,
        workspace_session=session,
        workspace_id=workspace_id,
    ).library

    def update(revision, **changes):
        return service.update_policy_batch(
            control_session=session,
            workspace_session=session,
            workspace_id=workspace_id,
            actor=_owner(workspace_id),
            group="library",
            changes=changes,
            expected_revision=revision,
        ).library

    return update, before.revision


def test_same_cas_builtin_transfers_reject_and_two_revisions_release_then_claim(
    session_factory,
):
    with session_factory.begin() as session:
        update, revision = _library_updates(session)
        pdf = {"pdf": {"extensions": [".paper"]}}
        custom = [
            {
                "format_id": "custom-pdf-alias",
                "display_name": "PDF alias",
                "extensions": [".pdf"],
            }
        ]
        with pytest.raises(SettingsPolicyUpdateRejected) as custom_rejected:
            update(revision, builtin_format_overrides=pdf, custom_formats=custom)
        assert (
            custom_rejected.value.error_code
            == "library_format_extension_transfer_requires_release"
        )

        docx = {"docx": {"extensions": [".word"]}}
        released = update(revision, builtin_format_overrides={**docx, **pdf})
        office = {**docx, "xlsx": {"extensions": [".xlsx", ".docx"]}}
        claimed = update(
            released.revision,
            builtin_format_overrides={**office, **pdf},
            custom_formats=custom,
        )

        assert claimed.policy["builtin_format_overrides"]["xlsx"] == {
            "extensions": [".xlsx", ".docx"]
        }
        assert claimed.policy["custom_formats"][0]["extensions"] == [".pdf"]

        with pytest.raises(SettingsPolicyUpdateRejected) as reverse_rejected:
            update(claimed.revision, builtin_format_overrides=office, custom_formats=[])
        assert (
            reverse_rejected.value.error_code
            == "library_format_extension_transfer_requires_release"
        )


def test_workspace_override_survives_family_removal_and_explicit_restore_clears_it(
    session_factory,
):
    with session_factory.begin() as session:
        update, revision = _library_updates(session)
        overrides = {"docx": {"extensions": [".word"]}}
        family = {
            "family_id": "documents",
            "name": "Documents",
            "origin": "preset",
            "preset_id": "document",
            "preset_revision": 1,
        }
        configured = update(
            revision, builtin_format_overrides=overrides, format_families=[family]
        )
        snapshot = configured.policy["format_families"][0]

        removed = update(configured.revision, format_families=[])
        assert removed.policy["builtin_format_overrides"] == overrides

        restored = update(
            removed.revision, builtin_format_overrides={}, format_families=[snapshot]
        )
        assert restored.policy["builtin_format_overrides"] == {}
        assert (
            restored.policy["format_families"][0]["preset_baseline"]
            == snapshot["preset_baseline"]
        )
