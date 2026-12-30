from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import replace
from typing import Any

import pytest

from backend.models.workspace import default_library_policy
from backend.services.conversion.converter_registry import (
    ConverterRegistry,
    ConverterRegistryError,
    build_converter_registry,
)
from backend.services.library.capabilities import LibraryCapabilityService
from backend.services.library.formats import FormatRegistry
from backend.spi.conversion import (
    CONVERSION_OUTPUT_SCHEMA_VERSION,
    CONVERTER_SPI_VERSION,
    ConverterDescriptor,
)


class _Plugin:
    def __init__(self, descriptor: ConverterDescriptor) -> None:
        self._descriptor = descriptor

    def descriptor(self) -> ConverterDescriptor:
        return self._descriptor

    def probe(self, _request):  # pragma: no cover - registry protocol stub
        raise AssertionError("not called")

    def convert(self, _request):  # pragma: no cover - registry protocol stub
        raise AssertionError("not called")


class _HealthPlugin(_Plugin):
    def __init__(
        self,
        descriptor: ConverterDescriptor,
        health: tuple[bool, str | None],
    ) -> None:
        super().__init__(descriptor)
        self._health = health

    def healthcheck(self) -> tuple[bool, str | None]:
        return self._health


def _digest(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _descriptor(
    converter_id: str,
    *,
    priority: int = 100,
    execution_mode: str = "builtin",
    deterministic: bool = True,
) -> ConverterDescriptor:
    return ConverterDescriptor(
        converter_id=converter_id,
        converter_version="1.2.3",
        spi_version=CONVERTER_SPI_VERSION,
        formats=frozenset({"test-format"}),
        media_types=frozenset({"application/x-test"}),
        priority=priority,
        execution_mode=execution_mode,  # type: ignore[arg-type]
        network_required=False,
        deterministic=deterministic,
        license_expression="Apache-2.0",
        source_url="https://example.test/converter",
        capabilities=frozenset({"markdown"}),
        distribution_digest=(
            _digest(converter_id) if execution_mode != "builtin" else None
        ),
    )


def _manifest(**overrides: Any) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "enabled": True,
        "converter_id": "vendor.pdf",
        "converter_version": "4.5.0",
        "spi_version": CONVERTER_SPI_VERSION,
        "output_schema_version": CONVERSION_OUTPUT_SCHEMA_VERSION,
        "formats": ["pdf"],
        "media_types": ["application/pdf"],
        "priority": 50,
        "execution_mode": "subprocess",
        "network_required": False,
        "network_approved": False,
        "deterministic": True,
        "license_expression": "MIT",
        "license_approved": True,
        "source_url": "https://example.test/vendor-pdf",
        "capabilities": ["markdown", "locations"],
        "distribution_digest": _digest("vendor-pdf-artifact"),
        "sbom_sha256": _digest("vendor-pdf-sbom"),
        "sbom_approved": True,
        "signature_approved": True,
        "signature_identity": "sigstore:vendor@example.test",
        "sandbox_profile": "oci-network-none-v1",
        "sandbox_approved": True,
        "command": [sys.executable, "-m", "vendor_pdf_host"],
    }
    manifest.update(overrides)
    return manifest


def test_capability_catalog_separates_policy_intent_from_runtime_readiness() -> None:
    service = LibraryCapabilityService(
        format_registry=FormatRegistry(),
        converter_registry=build_converter_registry(),
        ingest_enabled=True,
        conversion_enabled=True,
        instance_hard_cap_bytes=50_000_000,
    )

    payload = service.project(default_library_policy())
    formats = {item["format_id"]: item for item in payload["formats"]}

    assert formats["mp4"]["policy_enabled"] is True
    assert formats["mp4"]["admission_state"] == "ready"
    assert formats["mp4"]["upload"] is True
    assert formats["mp4"]["conversion_state"] == "stored_unconverted"
    assert formats["doc"]["policy_enabled"] is True
    assert formats["doc"]["admission_state"] == "validator_unavailable"
    assert formats["doc"]["upload"] is False


def test_descriptor_is_snapshotted_once_and_selection_is_deterministic() -> None:
    lower = _Plugin(_descriptor("vendor.lower", priority=10))
    higher = _Plugin(_descriptor("vendor.higher", priority=20))
    registry = ConverterRegistry((lower, higher))

    lower._descriptor = replace(lower._descriptor, priority=999)

    assert [item.converter_id for item in registry.select_chain("test-format")] == [
        "vendor.higher",
        "vendor.lower",
    ]
    assert [
        item.converter_id
        for item in registry.select_chain(
            "test-format", preferred_ids=("vendor.lower",)
        )
    ] == ["vendor.lower", "vendor.higher"]


def test_ready_only_chain_skips_unhealthy_higher_priority_provider() -> None:
    unhealthy = _HealthPlugin(
        _descriptor("vendor.unhealthy", priority=200, execution_mode="subprocess"),
        (False, "converter_health_unavailable"),
    )
    healthy = _HealthPlugin(
        _descriptor("vendor.healthy", execution_mode="subprocess"),
        (True, None),
    )
    registry = ConverterRegistry((unhealthy, healthy))

    assert [
        item["converter_id"]
        for item in registry.provider_chain_snapshot(
            "test-format",
            ready_only=True,
        )
    ] == ["vendor.healthy"]


def test_nondeterministic_provider_is_visible_but_never_ready_or_selected() -> None:
    plugin = _Plugin(_descriptor("vendor.nondeterministic", deterministic=False))
    registry = ConverterRegistry((plugin,))

    health = {item.converter_id: item for item in registry.health()}
    assert health["vendor.nondeterministic"].enabled is True
    assert health["vendor.nondeterministic"].ready is False
    assert registry.select_chain("test-format") == ()


def test_capabilities_store_nondeterministic_only_format_unconverted() -> None:
    nondeterministic_pdf = replace(
        _descriptor("vendor.nondeterministic-pdf", deterministic=False),
        formats=frozenset({"pdf"}),
        media_types=frozenset({"application/pdf"}),
    )
    deterministic_pdf = replace(
        _descriptor("vendor.deterministic-pdf"),
        formats=frozenset({"pdf"}),
        media_types=frozenset({"application/pdf"}),
    )

    def pdf_capability(descriptor: ConverterDescriptor) -> dict[str, Any]:
        service = LibraryCapabilityService(
            format_registry=FormatRegistry(),
            converter_registry=ConverterRegistry((_Plugin(descriptor),)),
            ingest_enabled=True,
            conversion_enabled=True,
            instance_hard_cap_bytes=50_000_000,
        )
        return next(
            item
            for item in service.project(default_library_policy())["formats"]
            if item["format_id"] == "pdf"
        )

    blocked = pdf_capability(nondeterministic_pdf)
    available = pdf_capability(deterministic_pdf)

    assert blocked["upload"] is True
    assert blocked["conversion"] == "stored_unconverted"
    assert available["upload"] is True
    assert available["conversion"] == "available"


def test_priority_collision_rejects_registration_without_partial_mutation() -> None:
    first = _Plugin(_descriptor("vendor.first"))
    registry = ConverterRegistry((first,))

    with pytest.raises(ConverterRegistryError):
        registry.register(_Plugin(_descriptor("vendor.second")))

    assert [item.converter_id for item in registry.health()] == ["vendor.first"]


def test_duplicate_converter_id_is_rejected() -> None:
    registry = ConverterRegistry((_Plugin(_descriptor("vendor.same")),))

    with pytest.raises(ConverterRegistryError):
        registry.register(_Plugin(_descriptor("vendor.same", priority=200)))


@pytest.mark.parametrize(
    "mutator",
    [
        lambda value: replace(value, converter_version="latest"),
        lambda value: replace(value, formats=frozenset({"TEST"})),
        lambda value: replace(value, media_types=frozenset({"not-a-mime"})),
        lambda value: replace(value, capabilities=frozenset({"shell"})),
        lambda value: replace(value, source_url="http://example.test/source"),
    ],
)
def test_descriptor_runtime_literals_are_strict(mutator) -> None:
    descriptor = mutator(_descriptor("vendor.strict"))

    with pytest.raises(ConverterRegistryError):
        ConverterRegistry((_Plugin(descriptor),))


def test_empty_artifact_distribution_digest_is_rejected() -> None:
    descriptor = replace(
        _descriptor("vendor.external", execution_mode="subprocess"),
        distribution_digest=hashlib.sha256(b"").hexdigest(),
    )

    with pytest.raises(ConverterRegistryError):
        ConverterRegistry((_Plugin(descriptor),))


def test_ready_input_limit_is_fail_closed_across_provider_chain() -> None:
    high_priority_unbounded = _Plugin(_descriptor("vendor.unbounded", priority=300))
    medium = _Plugin(
        replace(
            _descriptor("vendor.medium", priority=200),
            max_input_bytes=20_000_000,
        )
    )
    strict = _Plugin(
        replace(
            _descriptor("vendor.strict-limit", priority=100),
            max_input_bytes=10_000_000,
        )
    )
    registry = ConverterRegistry((high_priority_unbounded, medium, strict))

    assert registry.ready_input_limit("test-format") == 10_000_000


def test_valid_external_manifest_requires_all_explicit_gates() -> None:
    registry = build_converter_registry(
        external_manifests_json=json.dumps([_manifest()]),
        os_sandboxed=True,
    )

    selected = registry.select_chain("pdf")
    assert [item.converter_id for item in selected] == ["vendor.pdf"]
    assert selected[0].distribution_digest == _digest("vendor-pdf-artifact")
    health = {item.converter_id: item for item in registry.health()}
    assert health["vendor.pdf"].ready is False
    assert "pdf" not in registry.ready_formats()


def test_network_manifest_requires_instance_and_manifest_approval() -> None:
    raw = json.dumps([_manifest(network_required=True, network_approved=True)])
    with pytest.raises(ConverterRegistryError):
        build_converter_registry(
            external_manifests_json=raw,
            os_sandboxed=True,
            network_allowed=False,
        )

    registry = build_converter_registry(
        external_manifests_json=raw,
        os_sandboxed=True,
        network_allowed=True,
    )
    assert registry.select_chain("pdf") == ()
    assert registry.select_chain("pdf", allow_network=True)[0].converter_id == (
        "vendor.pdf"
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"enabled": "false"},
        {"deterministic": 1},
        {"priority": "50"},
        {"spi_version": "9.0"},
        {"output_schema_version": "9.0"},
        {"execution_mode": "sidecar"},
        {"sandbox_approved": False},
        {"sandbox_profile": "python-timeout"},
        {"license_approved": False},
        {"license_expression": "NOASSERTION"},
        {"sbom_approved": False},
        {"sbom_sha256": "0" * 64},
        {"signature_approved": False},
        {"signature_identity": ""},
        {"distribution_digest": "bundled:dtxwiki"},
        {"command": ["relative-host"]},
        {"source_url": "https://user:secret@example.test"},
        {"source_url": "https://example.test/source?token=secret"},
    ],
)
def test_external_manifest_rejects_ambiguous_or_unapproved_values(
    overrides: dict[str, Any],
) -> None:
    with pytest.raises(ConverterRegistryError):
        build_converter_registry(
            external_manifests_json=json.dumps([_manifest(**overrides)]),
            os_sandboxed=True,
        )


def test_external_manifest_requires_os_sandbox_and_rejects_unknown_fields() -> None:
    raw = json.dumps([_manifest()])
    with pytest.raises(ConverterRegistryError):
        build_converter_registry(external_manifests_json=raw)

    manifest = _manifest()
    manifest["command_template"] = "secret {filename}"
    with pytest.raises(ConverterRegistryError) as caught:
        build_converter_registry(
            external_manifests_json=json.dumps([manifest]),
            os_sandboxed=True,
        )
    assert "secret" not in str(caught.value)
