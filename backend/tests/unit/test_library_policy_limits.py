import pytest
from sqlalchemy import select

from backend.models.workspace import (
    Workspace,
    default_library_policy,
)
from backend.policy.auth import ActorContext
from backend.services.workspace.settings_service import (
    SettingsPolicyUpdateRejected,
    SettingsService,
    library_upload_limit_bytes,
    library_upload_limit_sources,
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


def test_format_overrides_family_without_changing_unrelated_limits():
    policy = default_library_policy()
    policy["format_families"] = [
        {
            "family_id": "large-documents",
            "name": "Large documents",
            "origin": "custom",
            "format_ids": ["docx", "xlsx"],
            "max_upload_bytes": 45_000_000,
        }
    ]

    assert library_upload_limit_bytes(policy, format_id="docx") == 45_000_000
    assert library_upload_limit_sources(policy, format_id="docx") == {
        "family": 45_000_000
    }
    policy["format_overrides"] = {"docx": 35_000_000}
    assert library_upload_limit_bytes(policy, format_id="docx") == 35_000_000
    assert library_upload_limit_sources(policy, format_id="docx") == {
        "format": 35_000_000
    }
    assert library_upload_limit_bytes(policy, format_id="pdf") == 20_000_000


def test_exact_preference_may_exceed_workspace_bound_but_not_instance_cap():
    policy = default_library_policy()
    policy["format_overrides"] = {"mp4": 300_000_000}

    assert library_upload_limit_sources(
        policy,
        format_id="mp4",
        instance_hard_cap_bytes=200_000_000,
    ) == {
        "format": 300_000_000,
        "instance": 200_000_000,
    }
    assert (
        library_upload_limit_bytes(
            policy,
            format_id="mp4",
            instance_hard_cap_bytes=200_000_000,
        )
        == 200_000_000
    )


@pytest.fixture
def library_settings(session_factory):
    service = SettingsService()
    with session_factory.begin() as session:
        workspace_id = session.scalar(
            select(Workspace.id).where(Workspace.slug == "default")
        )
        yield (
            service,
            dict(
                control_session=session,
                workspace_session=session,
                workspace_id=workspace_id,
            ),
        )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("format_overrides", {"exe": 1_000}),
        ("format_overrides.pdf", "1000"),
        ("allow_store_without_converter", 1),
    ],
)
def test_settings_rejects_invalid_policy_fields(
    library_settings,
    key,
    value,
):
    service, args = library_settings
    with pytest.raises(SettingsPolicyUpdateRejected):
        service.update_policy(
            **args,
            actor=_owner(args["workspace_id"]),
            group="library",
            key=key,
            value=value,
        )


def test_settings_separates_workspace_and_format_preference_ceilings(
    library_settings,
):
    service, args = library_settings
    before = service.get_policies(**args).library
    updated = service.update_policy_batch(
        **args,
        actor=_owner(args["workspace_id"]),
        group="library",
        changes={"format_overrides": {"mp4": 300_000_000}},
        expected_revision=before.revision,
    ).library
    assert updated.policy["format_overrides"] == {"mp4": 300_000_000}

    with pytest.raises(SettingsPolicyUpdateRejected):
        service.update_policy_batch(
            **args,
            actor=_owner(args["workspace_id"]),
            group="library",
            changes={"max_upload_bytes": 50_000_001},
            expected_revision=updated.revision,
        )


def test_library_batch_rejection_does_not_partially_mutate_policy(library_settings):
    service, args = library_settings
    before = service.get_policies(**args).library

    with pytest.raises(SettingsPolicyUpdateRejected):
        service.update_policy_batch(
            **args,
            actor=_owner(args["workspace_id"]),
            group="library",
            changes={
                "max_upload_bytes": 7_000_000,
                "format_overrides.exe": 2_000_000,
            },
            expected_revision=before.revision,
        )

    after = service.get_policies(**args).library
    assert after == before
