import json
from copy import deepcopy

import pytest
from sqlalchemy import select

from backend.catalog.library_family_presets.repository import (
    LibraryFamilyPresetCatalogRepository,
)
from backend.models.workspace import Workspace, default_library_policy
from backend.policy.auth import ActorContext
from backend.schemas.read import LibraryCapabilitiesPayload
from backend.services.conversion.converter_registry import build_converter_registry
from backend.services.library.capabilities import LibraryCapabilityService
from backend.services.library.formats import FormatRegistry
from backend.services.library.policy import (
    LibraryFamilyPolicyError,
    LibraryFamilyPolicyService,
)
from backend.services.workspace.settings_service import (
    SettingsPolicyUpdateRejected,
    SettingsService,
    library_upload_limit_bytes,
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


def _family_policy_with_catalog(tmp_path, *, document_revision: int | None):
    resource_root = tmp_path / str(document_revision)
    resource_root.mkdir()
    preset = {
        "preset_id": "document",
        "revision": document_revision,
        "name": "Documents",
        "description": "Document formats.",
        "format_ids": ["docx", "xlsx"],
    }
    if document_revision == 2:
        preset["format_ids"].append("pptx")
    elif document_revision is None:
        preset.update(preset_id="image", revision=1, name="Images", format_ids=["jpeg"])
    (resource_root / "catalog.v1.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "catalog_revision": (
                    "2026-08-10.1" if document_revision == 1 else "2026-08-10.2"
                ),
                "presets": [preset],
            }
        ),
        encoding="utf-8",
    )
    return LibraryFamilyPolicyService(
        preset_catalog=LibraryFamilyPresetCatalogRepository(
            resource_root=resource_root
        ),
    )


def test_extension_input_owns_the_complete_canonical_format():
    policy = LibraryFamilyPolicyService()

    families = policy.coerce_families(
        [{"family_id": "photos", "name": "Photos", "extensions": [" JPG "]}]
    )

    assert families[0]["format_ids"] == ["jpeg"]
    assert policy.configured_family_payloads(families)[0]["extensions"] == [
        ".jpg",
        ".jpeg",
    ]


@pytest.mark.parametrize(
    ("extension", "code"),
    [
        ("exe", "library_family_extension_unsupported"),
        (".hdf", "library_family_extension_ambiguous"),
        ("../docx", "library_family_extension_invalid"),
    ],
)
def test_extension_resolution_fails_closed(extension, code):
    with pytest.raises(LibraryFamilyPolicyError) as rejected:
        LibraryFamilyPolicyService().resolve_extension(extension)

    assert rejected.value.code == code


def _document_family():
    return {
        "family_id": "docs",
        "name": "Docs",
        "preset_id": "document",
        "preset_revision": 1,
    }


def test_preset_membership_customization_retains_immutable_baseline():
    policy = LibraryFamilyPolicyService()
    customized = policy.coerce_families_for_update(
        [{**_document_family(), "extensions": [".docx"]}],
        existing_families=[],
    )[0]

    assert customized["format_ids"] == ["docx"]
    assert customized["origin"] == "preset"
    assert set(customized["preset_baseline"]["format_ids"]) > {"docx"}


@pytest.mark.parametrize(
    ("existing_family", "forgery"),
    [(False, "format_ids"), (True, "format_extensions")],
)
def test_client_cannot_forge_preset_baseline(existing_family, forgery):
    policy = LibraryFamilyPolicyService()
    copied = policy.coerce_families_for_update(
        [_document_family()], existing_families=[]
    )[0]
    forged = deepcopy(copied["preset_baseline"])
    if forgery == "format_ids":
        forged["format_ids"] = ["docx"]
        forged["format_extensions"] = {"docx": [".docx"]}
    else:
        forged["format_extensions"]["docx"] = [".forged-docx"]

    with pytest.raises(LibraryFamilyPolicyError) as rejected:
        policy.coerce_families_for_update(
            [{**copied, "preset_baseline": forged, "format_ids": ["docx"]}],
            existing_families=[copied] if existing_family else [],
        )
    assert rejected.value.code == "library_family_preset_baseline_conflict"


def test_capability_projection_reports_effective_family_limit():
    policy = default_library_policy()
    policy["format_families"] = [
        {
            "family_id": "office",
            "name": "Office",
            "origin": "custom",
            "format_ids": ["docx", "xlsx"],
            "max_upload_bytes": 5_000_000,
        }
    ]
    service = LibraryCapabilityService(
        format_registry=FormatRegistry(),
        converter_registry=build_converter_registry(),
        ingest_enabled=True,
        conversion_enabled=True,
        instance_hard_cap_bytes=50_000_000,
    )

    projected = LibraryCapabilitiesPayload.model_validate(service.project(policy))

    family = projected.families[0]
    assert family.effective_max_upload_bytes == 5_000_000
    assert family.upload_limiting_source == "family"


@pytest.mark.parametrize(
    ("replacement_revision", "selection_error"),
    [
        (None, "library_family_preset_not_found"),
        (2, "library_family_preset_revision_conflict"),
    ],
    ids=("preset-removed", "preset-advanced"),
)
def test_saved_preset_snapshot_survives_catalog_change(
    session_factory,
    tmp_path,
    monkeypatch,
    replacement_revision,
    selection_error,
):
    original_policy = _family_policy_with_catalog(
        tmp_path,
        document_revision=1,
    )
    original_settings = SettingsService(library_family_policy=original_policy)
    with session_factory.begin() as session:
        workspace_id = session.scalar(
            select(Workspace.id).where(Workspace.slug == "default")
        )
        before = original_settings.get_policies(
            control_session=session,
            workspace_session=session,
            workspace_id=workspace_id,
        ).library
        family = {
            **_document_family(),
            "origin": "preset",
            "format_ids": ["docx", "xlsx"],
            "max_upload_bytes": 5_000_000,
        }
        saved = original_settings.update_policy_batch(
            control_session=session,
            workspace_session=session,
            workspace_id=workspace_id,
            actor=_owner(workspace_id),
            group="library",
            changes={"format_families": [family]},
            expected_revision=before.revision,
        ).library

    replacement_policy = _family_policy_with_catalog(
        tmp_path,
        document_revision=replacement_revision,
    )
    monkeypatch.setattr(
        "backend.services.workspace.settings_service.get_default_library_family_policy_service",
        lambda: replacement_policy,
    )
    replacement_settings = SettingsService(library_family_policy=replacement_policy)
    with session_factory.begin() as session:
        current = replacement_settings.get_policies(
            control_session=session,
            workspace_session=session,
            workspace_id=workspace_id,
        ).library

        assert current == saved
        baseline = current.policy["format_families"][0]["preset_baseline"]
        assert baseline["format_ids"] == ["docx", "xlsx"]

        def update(revision, replacement):
            return replacement_settings.update_policy_batch(
                control_session=session,
                workspace_session=session,
                workspace_id=workspace_id,
                actor=_owner(workspace_id),
                group="library",
                changes={"format_families": [replacement]},
                expected_revision=revision,
            ).library

        modified = update(current.revision, {**family, "format_ids": ["docx"]})
        modified_family = modified.policy["format_families"][0]
        assert modified_family["format_ids"] == ["docx"]
        assert modified_family["preset_baseline"] == baseline

        restored = update(
            modified.revision, {**modified_family, "format_ids": baseline["format_ids"]}
        )
        assert restored.policy["format_families"] == saved.policy["format_families"]

        with pytest.raises(SettingsPolicyUpdateRejected) as rejected:
            update(restored.revision, {**family, "family_id": "documents-reselected"})
        assert rejected.value.error_code == selection_error


def test_family_conflict_rejects_the_complete_cas_batch(session_factory):
    service = SettingsService()
    with session_factory.begin() as session:
        workspace_id = session.scalar(
            select(Workspace.id).where(Workspace.slug == "default")
        )
        before = service.get_policies(
            control_session=session,
            workspace_session=session,
            workspace_id=workspace_id,
        ).library
        with pytest.raises(SettingsPolicyUpdateRejected) as rejected:
            service.update_policy_batch(
                control_session=session,
                workspace_session=session,
                workspace_id=workspace_id,
                actor=_owner(workspace_id),
                group="library",
                changes={
                    "max_upload_bytes": 7_000_000,
                    "format_families": [
                        {"family_id": "one", "name": "One", "extensions": [".jpg"]},
                        {"family_id": "two", "name": "Two", "extensions": [".jpeg"]},
                    ],
                },
                expected_revision=before.revision,
            )
        assert rejected.value.error_code == "library_family_format_conflict"

        after = service.get_policies(
            control_session=session,
            workspace_session=session,
            workspace_id=workspace_id,
        ).library
        assert after == before


def test_family_limit_above_workspace_is_a_valid_override(
    session_factory,
):
    service = SettingsService()
    with session_factory.begin() as session:
        workspace_id = session.scalar(
            select(Workspace.id).where(Workspace.slug == "default")
        )
        before = service.get_policies(
            control_session=session,
            workspace_session=session,
            workspace_id=workspace_id,
        ).library
        updated = service.update_policy_batch(
            control_session=session,
            workspace_session=session,
            workspace_id=workspace_id,
            actor=_owner(workspace_id),
            group="library",
            changes={
                "max_upload_bytes": 7_000_000,
                "format_families": [
                    {
                        "family_id": "office",
                        "name": "Office",
                        "extensions": [".docx", ".xlsx"],
                        "max_upload_bytes": 80_000_000,
                    }
                ],
            },
            expected_revision=before.revision,
        ).library
        assert updated.policy["max_upload_bytes"] == 7_000_000
        limit = library_upload_limit_bytes(updated.policy, format_id="docx")
        assert limit == 80_000_000
