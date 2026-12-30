from __future__ import annotations

from importlib import import_module

policy_migration = import_module(
    "backend.migrations.revision_modules.v0_1.efcbcf724889_core_schema.library_policy"
)


def test_v2_downgrade_preserves_workspace_limit_on_reupgrade():
    upgraded = policy_migration._upgrade_policy(
        {
            "policy_schema_version": 2,
            "max_upload_bytes": 5_000_000,
            "format_overrides": {
                "docx": 42_000_000,
            },
            "format_families": [
                {
                    "family_id": "documents",
                    "name": "Documents",
                    "origin": "custom",
                    "format_ids": ["docx", "xlsx"],
                    "max_upload_bytes": 45_000_000,
                },
            ],
        }
    )

    assert upgraded["max_upload_bytes"] == 5_000_000
    assert upgraded["format_overrides"] == {}
    assert upgraded["format_families"] == []
