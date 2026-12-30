import base64
import warnings
import zipfile
import zlib
from io import BytesIO

import pytest
from PIL import Image

import backend.services.library.formats as library_formats_module
from backend.services.library.formats import (
    FormatRegistry,
    LibraryFormatError,
    _hdf5_lookup3_checksum,
    _ogg_crc32,
    normalize_library_filename,
)
from backend.tests.fixtures.library_binary_samples import (
    VALID_HDF5_V0_WITH_DATASET,
    VALID_HDF5_V0_WITH_GROUP,
    VALID_HDF5_V0_WITH_GROUP_OFFSETS8_LENGTHS4,
    VALID_HDF5_V0_WITH_ORDERED_GROUPS,
    VALID_HDF5_V0_WITH_ROOT_ATTRIBUTES,
    VALID_HDF5_V0_WITH_UNWRITTEN_FILL_DATASET,
    VALID_HDF5_V3,
    VALID_HDF5_V3_128K_USERBLOCK_WITH_GROUP_SUFFIX,
    VALID_HDF5_V3_WITH_DATASET,
    VALID_HDF5_V3_WITH_FLOAT_DATASET,
    VALID_HDF5_V3_WITH_GROUP,
    VALID_HDF5_V3_WITH_UNWRITTEN_DATASET,
    VALID_HDF5_V3_WITH_UNWRITTEN_FILL_DATASET,
    VALID_HDF5_V3_WITH_V2_CONTINUATION,
    VALID_PARQUET_DATA_PAGE_V2_CRC,
    VALID_PARQUET_ONE_ROW,
    VALID_PARQUET_TWO_ROW_GROUPS,
    VALID_PARQUET_ZERO_ROWS_DICTIONARY_ONLY_ROW_GROUP,
    VALID_PARQUET_ZERO_ROWS_EMPTY_ROW_GROUP,
    VALID_PARQUET_ZERO_ROWS_ZERO_ROW_GROUPS,
)

_ONE_PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
    "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _png_with_ihdr(**overrides: int) -> bytes:
    payload = bytearray(_ONE_PIXEL_PNG)
    header = bytearray(payload[16:29])
    if "width" in overrides:
        header[0:4] = overrides["width"].to_bytes(4, "big")
    if "height" in overrides:
        header[4:8] = overrides["height"].to_bytes(4, "big")
    for name, index in (
        ("bit_depth", 8),
        ("color_type", 9),
        ("compression", 10),
        ("filter_method", 11),
        ("interlace", 12),
    ):
        if name in overrides:
            header[index] = overrides[name]
    payload[16:29] = header
    checksum = zlib.crc32(b"IHDR")
    checksum = zlib.crc32(header, checksum)
    payload[29:33] = (checksum & 0xFFFFFFFF).to_bytes(4, "big")
    return bytes(payload)


def _baseline_jpeg() -> bytes:
    image = Image.new("RGB", (24, 12), (20, 80, 160))
    output = BytesIO()
    try:
        image.save(output, format="JPEG", progressive=False)
        return output.getvalue()
    finally:
        image.close()


def _jpeg_with_frame(**overrides: int) -> bytes:
    payload = bytearray(_baseline_jpeg())
    marker = payload.index(b"\xff\xc0")
    frame = marker + 4
    if "marker" in overrides:
        payload[marker + 1] = overrides["marker"]
    if "precision" in overrides:
        payload[frame] = overrides["precision"]
    if "height" in overrides:
        payload[frame + 1 : frame + 3] = overrides["height"].to_bytes(2, "big")
    if "width" in overrides:
        payload[frame + 3 : frame + 5] = overrides["width"].to_bytes(2, "big")
    if "components" in overrides:
        payload[frame + 5] = overrides["components"]
    return bytes(payload)


_CONTENT_TYPES = (
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
    '  <Override PartName="/word/document.xml" ContentType="application/vnd.'
    'openxmlformats-officedocument.wordprocessingml.document.main+xml" />\n'
    "</Types>\n"
)
_WORD_DOCUMENT = """\
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" />
"""


def _latest_child_message_mutation(*, message_type: int, message_flags: int) -> bytes:
    payload = bytearray(VALID_HDF5_V3_WITH_GROUP)
    payload[186] = message_type
    payload[189] = message_flags
    payload[306:310] = _hdf5_lookup3_checksum(payload[179:306]).to_bytes(4, "little")
    return bytes(payload)


def _minimal_wav(
    *,
    audio_format: int = 1,
    byte_rate: int = 16_000,
    block_align: int = 2,
    bits_per_sample: int = 16,
) -> bytes:
    samples = b"\0\0" * 80
    fmt = (
        audio_format.to_bytes(2, "little")
        + (1).to_bytes(2, "little")
        + (8_000).to_bytes(4, "little")
        + byte_rate.to_bytes(4, "little")
        + block_align.to_bytes(2, "little")
        + bits_per_sample.to_bytes(2, "little")
    )
    body = b"fmt " + len(fmt).to_bytes(4, "little") + fmt
    body += b"data" + len(samples).to_bytes(4, "little") + samples
    return b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WAVE" + body


def _minimal_mp3() -> bytes:
    # MPEG-1 Layer III, 128 kbps, 44.1 kHz: one complete 417-byte frame.
    return bytes.fromhex("fffb9064") + b"\0" * 413


def _minimal_ogg(packet: bytes | None = None) -> bytes:
    packet = packet or (
        b"OpusHead"
        + bytes((1, 1))
        + b"\0\0"
        + (48_000).to_bytes(4, "little")
        + b"\0\0\0"
    )
    header = bytearray(
        b"OggS"
        + bytes((0, 0x06))
        + b"\0" * 8
        + (1).to_bytes(4, "little")
        + (0).to_bytes(4, "little")
        + b"\0" * 4
        + bytes((1,))
    )
    page = header + bytes((len(packet),)) + packet
    page[22:26] = _ogg_crc32(page).to_bytes(4, "little")
    return bytes(page)


def _mp4_box(box_type: bytes, payload: bytes) -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + box_type + payload


def _minimal_mp4(codec: bytes = b"avc1") -> bytes:
    ftyp = _mp4_box(b"ftyp", b"isom" + b"\0" * 4 + b"isom")
    handler = _mp4_box(b"hdlr", b"\0" * 8 + b"vide" + b"\0" * 4)
    assert len(codec) == 4
    sample = (16).to_bytes(4, "big") + codec + b"\0" * 8
    sample_table = _mp4_box(b"stsd", b"\0" * 4 + (1).to_bytes(4, "big") + sample)
    track = _mp4_box(
        b"trak",
        _mp4_box(
            b"mdia",
            handler + _mp4_box(b"minf", _mp4_box(b"stbl", sample_table)),
        ),
    )
    return ftyp + _mp4_box(b"moov", track) + _mp4_box(b"mdat", b"\0")


def _ebml_element(identifier: bytes, payload: bytes) -> bytes:
    assert len(payload) < 127
    return identifier + bytes((0x80 | len(payload),)) + payload


def _minimal_webm(codec: bytes = b"V_VP9") -> bytes:
    header_payload = _ebml_element(bytes.fromhex("4282"), b"webm")
    header = bytes.fromhex("1a45dfa3") + bytes((0x80 | len(header_payload),))
    header += header_payload
    track = _ebml_element(bytes.fromhex("83"), b"\x01")
    track += _ebml_element(bytes.fromhex("86"), codec)
    tracks = _ebml_element(bytes.fromhex("ae"), track)
    segment_payload = _ebml_element(bytes.fromhex("1654ae6b"), tracks)
    segment_payload += _ebml_element(bytes.fromhex("1f43b675"), b"\0")
    segment = bytes.fromhex("18538067") + bytes((0x80 | len(segment_payload),))
    return header + segment + segment_payload


def _compact_unsigned_varint(value: int) -> bytes:
    encoded = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        encoded.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(encoded)


def _deeply_nested_parquet(depth: int) -> bytes:
    def group(name: bytes) -> bytes:
        return (
            b"\x35\x00"
            + b"\x18"
            + _compact_unsigned_varint(len(name))
            + name
            + b"\x15\x02\x00"
        )

    root = b"\x48\x06schema\x15\x02\x00"
    nested = b"".join(group(f"g{index}".encode()) for index in range(depth))
    leaf = b"\x15\x02\x25\x00\x18\x01v\x00"
    schema_size = depth + 2
    schema_header = b"\xfc" + _compact_unsigned_varint(schema_size)
    metadata = (
        b"\x15\x02"
        + b"\x19"
        + schema_header
        + root
        + nested
        + leaf
        + b"\x16\x00"
        + b"\x19\x0c"
        + b"\x00"
    )
    return b"PAR1" + metadata + len(metadata).to_bytes(4, "little") + b"PAR1"


@pytest.mark.parametrize(
    ("filename", "media_type", "payload", "expected_codec"),
    [
        (
            "compressed.wav",
            "audio/wav",
            _minimal_wav(
                audio_format=0x55,
                byte_rate=8_000,
                block_align=1,
                bits_per_sample=0,
            ),
            "wave-format-0x0055",
        ),
        ("other.ogg", "audio/ogg", _minimal_ogg(b"Speex   \x01"), "unknown"),
        ("other.mp4", "video/mp4", _minimal_mp4(b"zzzz"), ["zzzz"]),
        ("other.webm", "video/webm", _minimal_webm(b"V_TEST"), ["V_TEST"]),
    ],
)
def test_media_admission_does_not_use_browser_codec_allowlist(
    tmp_path,
    filename,
    media_type,
    payload,
    expected_codec,
):
    source = tmp_path / filename
    source.write_bytes(payload)

    result = FormatRegistry().detect(
        source,
        filename=filename,
        declared_media_type=media_type,
    )

    detected_codec = result.container.get("codec", result.container.get("codecs"))
    assert detected_codec == expected_codec
    assert result.container["valid"] is True


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        ("truncated.mp3", _minimal_mp3()[:-1]),
        ("truncated.ogg", _minimal_ogg()[:-1]),
        ("truncated.wav", _minimal_wav()[:-1]),
        ("truncated.mp4", _minimal_mp4()[:-1]),
        ("truncated.webm", _minimal_webm()[:-1]),
    ],
)
def test_media_validators_reject_truncated_containers(tmp_path, filename, payload):
    source = tmp_path / filename
    source.write_bytes(payload)

    with pytest.raises(LibraryFormatError) as raised:
        FormatRegistry().detect(
            source,
            filename=filename,
            declared_media_type="application/octet-stream",
        )

    assert raised.value.code == "library_container_invalid"


def test_valid_media_cannot_be_spoofed_as_text(tmp_path):
    source = tmp_path / "spoofed.txt"
    source.write_bytes(_minimal_mp3())

    with pytest.raises(LibraryFormatError) as raised:
        FormatRegistry().detect(
            source,
            filename=source.name,
            declared_media_type="text/plain",
        )

    assert raised.value.code == "library_format_mismatch"


@pytest.mark.parametrize(
    ("filename", "declared_media_type", "expected_format", "detected_media_type"),
    [
        (
            "source.xhtml",
            "application/xhtml+xml",
            "html",
            "text/html",
        ),
        ("source.mjs", "application/javascript", "javascript", "text/javascript"),
    ],
)
def test_active_source_extensions_are_explicit_text_backed_builtins(
    tmp_path,
    filename,
    declared_media_type,
    expected_format,
    detected_media_type,
):
    source = tmp_path / filename
    source.write_bytes(
        b"<script>notExecuted()</script>\n```mermaid\ngraph TD;A-->B\n```\n"
    )

    result = FormatRegistry().detect(
        source,
        filename=filename,
        declared_media_type=declared_media_type,
    )

    assert result.format_id == expected_format
    assert result.detected_media_type == detected_media_type


def test_binary_data_formats_require_their_real_signature(tmp_path):
    source = tmp_path / "fake.hdf"
    source.write_bytes(b"hello world")

    with pytest.raises(LibraryFormatError):
        FormatRegistry().detect(
            source,
            filename=source.name,
            declared_media_type="application/octet-stream",
        )


def test_ambiguous_hdf_extension_routes_only_after_signature(tmp_path):
    hdf5 = tmp_path / "data.hdf"
    hdf5.write_bytes(VALID_HDF5_V3)
    hdf4 = tmp_path / "legacy.hdf"
    hdf4.write_bytes(b"\x0e\x03\x13\x01" + b"\0" * 32)

    registry = FormatRegistry()
    assert (
        registry.detect(hdf5, filename=hdf5.name, declared_media_type=None).format_id
        == "hdf5"
    )
    assert (
        registry.detect(hdf4, filename=hdf4.name, declared_media_type=None).format_id
        == "hdf4"
    )


@pytest.mark.parametrize(
    ("filename", "payload", "format_id"),
    [
        (
            "earliest-group-offsets8-lengths4.h5",
            VALID_HDF5_V0_WITH_GROUP_OFFSETS8_LENGTHS4,
            "hdf5",
        ),
        (
            "earliest-unwritten-fill-dataset.h5",
            VALID_HDF5_V0_WITH_UNWRITTEN_FILL_DATASET,
            "hdf5",
        ),
        ("earliest-continuation.h5", VALID_HDF5_V0_WITH_ROOT_ATTRIBUTES, "hdf5"),
        (
            "latest-unwritten-fill-dataset.h5",
            VALID_HDF5_V3_WITH_UNWRITTEN_FILL_DATASET,
            "hdf5",
        ),
        ("latest-float-dataset.h5", VALID_HDF5_V3_WITH_FLOAT_DATASET, "hdf5"),
        (
            "latest-v2-continuation.h5",
            VALID_HDF5_V3_WITH_V2_CONTINUATION,
            "hdf5",
        ),
        (
            "zero-rows-empty-row-group.parquet",
            VALID_PARQUET_ZERO_ROWS_EMPTY_ROW_GROUP,
            "parquet",
        ),
        (
            "zero-rows-dictionary-only-row-group.parquet",
            VALID_PARQUET_ZERO_ROWS_DICTIONARY_ONLY_ROW_GROUP,
            "parquet",
        ),
        ("data-page-v2-crc.parquet", VALID_PARQUET_DATA_PAGE_V2_CRC, "parquet"),
        ("row-groups.parquet", VALID_PARQUET_TWO_ROW_GROUPS, "parquet"),
    ],
)
def test_detector_accepts_real_structurally_valid_binary_data(
    tmp_path, filename, payload, format_id
):
    source = tmp_path / filename
    source.write_bytes(payload)

    result = FormatRegistry().detect(
        source, filename=filename, declared_media_type=None
    )

    assert result.format_id == format_id


def test_hdf5_detector_supports_bounded_direct_userblock_probes(tmp_path):
    source = tmp_path / "userblock.h5"
    source.write_bytes(
        (b"\x00" * (128 * 1024)) + VALID_HDF5_V3_128K_USERBLOCK_WITH_GROUP_SUFFIX
    )

    result = FormatRegistry().detect(
        source, filename=source.name, declared_media_type=None
    )

    assert result.format_id == "hdf5"


def test_hdf5_detector_ignores_undefined_key_storage_in_empty_legacy_tree(tmp_path):
    payload = bytearray(VALID_HDF5_V0_WITH_GROUP)
    payload[864:872] = b"unused!!"
    source = tmp_path / "empty-tree-unused-key.h5"
    source.write_bytes(payload)

    result = FormatRegistry().detect(
        source, filename=source.name, declared_media_type=None
    )

    assert result.format_id == "hdf5"


def _assert_invalid_hdf5(tmp_path, payload):
    source = tmp_path / "attack.h5"
    source.write_bytes(payload)

    with pytest.raises(LibraryFormatError) as raised:
        FormatRegistry().detect(source, filename=source.name, declared_media_type=None)

    assert raised.value.code == "library_container_invalid"


@pytest.mark.parametrize(
    "payload",
    [
        b"\x89HDF\r\n\x1a\n\x03",
        VALID_HDF5_V3[:-1],
        VALID_HDF5_V3[:44] + bytes([VALID_HDF5_V3[44] ^ 1]) + VALID_HDF5_V3[45:],
    ],
)
def test_hdf5_detector_rejects_tiny_truncated_and_bad_checksum_payloads(
    tmp_path, payload
):
    _assert_invalid_hdf5(tmp_path, payload)


def test_hdf5_detector_requires_a_group_anchor_after_valid_root_checksum(tmp_path):
    payload = bytearray(VALID_HDF5_V3)
    payload[55:175] = b"\x00" * 120
    payload[175:179] = _hdf5_lookup3_checksum(payload[48:175]).to_bytes(4, "little")
    _assert_invalid_hdf5(tmp_path, payload)


def test_hdf5_detector_rejects_zeroed_reachable_child_object_headers(tmp_path):
    payload = bytearray(VALID_HDF5_V0_WITH_GROUP)
    payload[800:840] = b"\x00" * 40
    _assert_invalid_hdf5(tmp_path, payload)


@pytest.mark.parametrize(
    ("message_type", "message_flags"),
    [
        (0xFE, 0x00),
        (0x02, 0x02),
    ],
)
def test_hdf5_detector_rejects_unknown_or_invalid_reachable_message_headers(
    tmp_path, message_type, message_flags
):
    _assert_invalid_hdf5(
        tmp_path,
        _latest_child_message_mutation(
            message_type=message_type, message_flags=message_flags
        ),
    )


def test_hdf5_detector_fail_closes_chunked_layout_until_index_traversal_exists(
    tmp_path,
):
    payload = bytearray(VALID_HDF5_V3_WITH_DATASET)
    payload[238] = 0x02
    payload[443:447] = _hdf5_lookup3_checksum(payload[179:443]).to_bytes(4, "little")
    _assert_invalid_hdf5(tmp_path, payload)


def test_hdf5_detector_rejects_raw_storage_allocation_overlaps(tmp_path):
    payload = bytearray(VALID_HDF5_V0_WITH_DATASET)
    # Raw data starts in the allocated but unused tail of the group tree.
    payload[898:906] = (200).to_bytes(8, "little")
    _assert_invalid_hdf5(tmp_path, payload)


@pytest.mark.parametrize(
    ("offset", "value"),
    [(247, 79), (239, 0xFE)],
    ids=["logical_size_mismatch", "partial_undefined_address"],
)
def test_hdf5_detector_rejects_invalid_unwritten_contiguous_layouts(
    tmp_path, offset, value
):
    payload = bytearray(VALID_HDF5_V3_WITH_UNWRITTEN_DATASET)
    payload[offset] = value
    payload[443:447] = _hdf5_lookup3_checksum(payload[179:443]).to_bytes(4, "little")
    _assert_invalid_hdf5(tmp_path, payload)


def test_hdf5_detector_rejects_overlapping_float_fields(tmp_path):
    payload = bytearray(VALID_HDF5_V3_WITH_FLOAT_DATASET)
    payload[227] = 0  # Exponent overlaps the mantissa.
    payload[443:447] = _hdf5_lookup3_checksum(payload[179:443]).to_bytes(4, "little")
    _assert_invalid_hdf5(tmp_path, payload)


@pytest.mark.parametrize(
    "mutation",
    [
        "superblock_extension",
        "undersized_collection",
        "continuation_checksum",
        "unordered_symbols",
    ],
)
def test_hdf5_detector_rejects_unvalidated_metadata(tmp_path, mutation):
    if mutation == "superblock_extension":
        payload = bytearray(VALID_HDF5_V3_WITH_GROUP)
        payload[20:28] = (48).to_bytes(8, "little")
        payload[44:48] = _hdf5_lookup3_checksum(payload[:44]).to_bytes(4, "little")
    elif mutation == "unordered_symbols":
        payload = bytearray(VALID_HDF5_V0_WITH_ORDERED_GROUPS)
        payload[1512:1520] = (16).to_bytes(8, "little")
        payload[1552:1560] = (8).to_bytes(8, "little")
    else:
        payload = bytearray(VALID_HDF5_V3_WITH_V2_CONTINUATION)
        if mutation == "continuation_checksum":
            payload[320] ^= 1
        else:
            payload[2056:2064] = (40).to_bytes(8, "little")
    _assert_invalid_hdf5(tmp_path, payload)


def test_hdf5_detector_rejects_forged_legacy_root_tree_siblings(tmp_path):
    payload = bytearray(VALID_HDF5_V0_WITH_GROUP)
    payload[144:152] = (840).to_bytes(8, "little")
    _assert_invalid_hdf5(tmp_path, payload)


def test_hdf5_detector_rejects_forged_legacy_group_tree_key(tmp_path):
    payload = bytearray(VALID_HDF5_V0_WITH_ORDERED_GROUPS)
    # Matching text at a different heap offset is not the last symbol's key.
    payload[752:760] = b"charlie\x00"
    payload[176:184] = (40).to_bytes(8, "little")
    _assert_invalid_hdf5(tmp_path, payload)


def test_hdf5_detector_preserves_known_fail_if_unknown_message_flag(tmp_path):
    source = tmp_path / "known-message-fail-if-unknown.h5"
    source.write_bytes(
        _latest_child_message_mutation(message_type=0x02, message_flags=0x80)
    )

    result = FormatRegistry().detect(
        source, filename=source.name, declared_media_type=None
    )

    assert result.format_id == "hdf5"


def test_hdf5_detector_rejects_v2_continuation_cycle(tmp_path):
    payload = bytearray(VALID_HDF5_V3_WITH_V2_CONTINUATION)
    payload[314] = 0x10
    payload[315:317] = (16).to_bytes(2, "little")
    payload[318:326] = (310).to_bytes(8, "little")
    payload[326:334] = (67).to_bytes(8, "little")
    payload[373:377] = _hdf5_lookup3_checksum(payload[310:373]).to_bytes(4, "little")
    _assert_invalid_hdf5(tmp_path, payload)


def _assert_rejected(source, code="library_container_invalid"):
    with pytest.raises(LibraryFormatError) as raised:
        FormatRegistry().detect(source, filename=source.name, declared_media_type=None)

    assert raised.value.code == code


def _assert_invalid_parquet(tmp_path, payload):
    source = tmp_path / "attack.parquet"
    source.write_bytes(payload)
    _assert_rejected(source)


def test_parquet_detector_rejects_13_byte_stop_only_footer(tmp_path):
    _assert_invalid_parquet(tmp_path, b"PAR1\x00\x01\x00\x00\x00PAR1")


def test_parquet_detector_rejects_zeroed_referenced_page_stream(tmp_path):
    payload = bytearray(VALID_PARQUET_ONE_ROW)
    payload[4:54] = b"\x00" * 50
    _assert_invalid_parquet(tmp_path, payload)


def test_parquet_detector_verifies_page_crc_when_writer_supplies_it(tmp_path):
    payload = bytearray(VALID_PARQUET_DATA_PAGE_V2_CRC)
    metadata_start = len(payload) - 8 - int.from_bytes(payload[-8:-4], "little")
    payload[metadata_start - 1] ^= 1
    _assert_invalid_parquet(tmp_path, payload)


def test_parquet_detector_rejects_unknown_page_encoding_enum(tmp_path):
    payload = bytearray(VALID_PARQUET_ONE_ROW)
    payload[14] = 0x7E
    _assert_invalid_parquet(tmp_path, payload)


@pytest.mark.parametrize(
    ("sample", "offset"),
    [
        (VALID_PARQUET_ZERO_ROWS_EMPTY_ROW_GROUP, 58),
        (VALID_PARQUET_ZERO_ROWS_ZERO_ROW_GROUPS, 34),
        (VALID_PARQUET_ZERO_ROWS_DICTIONARY_ONLY_ROW_GROUP, 12),
    ],
    ids=["nonzero_empty_chunk", "rows_without_groups", "nonzero_empty_dictionary"],
)
def test_parquet_detector_rejects_malformed_empty_metadata(tmp_path, sample, offset):
    payload = bytearray(sample)
    payload[offset] = 0x02
    _assert_invalid_parquet(tmp_path, payload)


@pytest.mark.parametrize("mutation", ["schema_path", "schema_type", "chunk_overlap"])
def test_parquet_detector_rejects_cross_structure_metadata_conflicts(
    tmp_path, mutation
):
    if mutation == "chunk_overlap":
        payload = bytearray(VALID_PARQUET_TWO_ROW_GROUPS)
        metadata_start = len(payload) - 8 - int.from_bytes(payload[-8:-4], "little")
        marker = b"\x26\xf8\x03"
        # Move the second chunk start from 252 to 240, overlapping the first.
        offset = payload.index(marker, metadata_start) + 1
        payload[offset : offset + 2] = b"\xe0\x03"
    else:
        payload = bytearray(VALID_PARQUET_ONE_ROW)
        if mutation == "schema_path":
            schema_name_offset = payload.index(b"value")
            payload[schema_name_offset] = ord("x")
        else:
            schema_marker = b"\x15\x04\x25\x02\x18\x05value"
            schema_marker_offset = payload.index(schema_marker)
            payload[schema_marker_offset + 1] = 0x02
    _assert_invalid_parquet(tmp_path, payload)


def test_parquet_detector_bounds_schema_group_depth(tmp_path):
    _assert_invalid_parquet(tmp_path, _deeply_nested_parquet(40))


@pytest.mark.parametrize(
    "overrides",
    (
        {"width": 32_769},
        {"width": 10_000, "height": 5_000},
        {"bit_depth": 4, "color_type": 2},
        {"compression": 1},
        {"filter_method": 1},
        {"interlace": 1},
    ),
)
def test_png_admission_rejects_unsafe_source_preview_profiles(
    tmp_path,
    overrides: dict[str, int],
):
    source = tmp_path / "unsafe.png"
    source.write_bytes(_png_with_ihdr(**overrides))
    _assert_rejected(source)


@pytest.mark.parametrize(
    "overrides",
    (
        {"width": 32_769},
        {"width": 10_000, "height": 5_000},
        {"precision": 12},
        {"components": 4},
        {"marker": 0xC2},
    ),
)
def test_jpeg_admission_rejects_unsafe_source_preview_profiles(
    tmp_path,
    overrides: dict[str, int],
):
    source = tmp_path / "unsafe.jpg"
    source.write_bytes(_jpeg_with_frame(**overrides))
    _assert_rejected(source)


def test_ooxml_requires_expected_container_members(tmp_path):
    generic = tmp_path / "generic.docx"
    with zipfile.ZipFile(generic, "w") as archive:
        archive.writestr("payload.txt", "not OOXML")

    with pytest.raises(LibraryFormatError) as raised:
        FormatRegistry().detect(
            generic,
            filename=generic.name,
            declared_media_type="application/zip",
        )
    assert raised.value.code == "unsupported_library_archive"


def test_filename_normalization_strips_paths_and_rejects_controls():
    assert normalize_library_filename(r"C:\fake\notes.md") == "notes.md"
    with pytest.raises(LibraryFormatError):
        normalize_library_filename("bad\x00name.md")


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        ("fake.pdf", b"%PDF-not-a-real-document"),
        ("fake.jpg", b"\xff\xd8\xff"),
        ("fake.parquet", b"PAR1PAR1"),
    ],
)
def test_detector_rejects_truncated_magic_only_payloads(tmp_path, filename, payload):
    source = tmp_path / filename
    source.write_bytes(payload)

    with pytest.raises(LibraryFormatError) as raised:
        FormatRegistry().detect(
            source,
            filename=filename,
            declared_media_type="application/octet-stream",
        )

    assert raised.value.code == "library_container_invalid"


def test_text_requires_utf8_or_bom_marked_utf16(tmp_path):
    source = tmp_path / "binary.txt"
    source.write_bytes(b"\x80\x81")

    with pytest.raises(LibraryFormatError) as raised:
        FormatRegistry().detect(source, filename=source.name, declared_media_type=None)

    assert raised.value.code == "library_text_encoding_unsupported"

    source.write_bytes("hello".encode("utf-16"))
    assert (
        FormatRegistry()
        .detect(source, filename=source.name, declared_media_type="text/plain")
        .format_id
        == "text"
    )


def test_text_admission_rejects_binary_like_controls(tmp_path):
    source = tmp_path / "binary-like.txt"
    source.write_bytes("\x01\x02\x03".encode("utf-16"))
    _assert_rejected(source, "library_format_mismatch")


def _docx(tmp_path, *members, manifest=_CONTENT_TYPES, document=_WORD_DOCUMENT):
    source = tmp_path / "document.docx"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("[Content_Types].xml", manifest)
        archive.writestr("word/document.xml", document)
        for name, content in members:
            archive.writestr(name, content)
    return source


def _relationship_docx(tmp_path, target="styles.xml", *, kind="styles", mode=None):
    mode_attr = "" if mode is None else f' TargetMode="{mode}"'
    relationships = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/'
        'package/2006/relationships"><Relationship Id="r1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        f'relationships/{kind}" Target="{target}"{mode_attr} /></Relationships>'
    )
    return _docx(
        tmp_path,
        ("word/styles.xml", "<styles />"),
        ("word/_rels/document.xml.rels", relationships),
    )


@pytest.mark.parametrize("member", ["../outside.txt", "/absolute.txt", "C:drive.txt"])
def test_ooxml_rejects_unsafe_archive_members(tmp_path, member):
    _assert_rejected(_docx(tmp_path, (member, "unsafe")))


def test_ooxml_rejects_invalid_xml_and_external_relationships(tmp_path):
    _assert_rejected(_docx(tmp_path, document="<w:document"))
    # A URL would be rejected independently of TargetMode.
    _assert_rejected(_relationship_docx(tmp_path, mode="External"))


def test_xml_admission_rejects_utf16_dtd_and_entity_declarations(tmp_path):
    unsafe_xml = (
        '<?xml version="1.0" encoding="utf-16"?>'
        '<!DOCTYPE document [<!ENTITY payload "expanded">]>'
        "<document>&payload;</document>"
    ).encode("utf-16")
    standalone = tmp_path / "unsafe.hwpml"
    standalone.write_bytes(unsafe_xml)
    _assert_rejected(standalone)


def test_xml_admission_rejects_unknown_encoding_fail_closed(tmp_path):
    unknown_encoding = b'<?xml version="1.0" encoding="x-unknown"?><document />'
    _assert_rejected(_docx(tmp_path, document=unknown_encoding))


def test_hwpml_admission_rejects_oversized_xml_before_parsing(tmp_path, monkeypatch):
    monkeypatch.setattr(library_formats_module, "_MAX_XML_BYTES", 32)
    source = tmp_path / "oversized.hwpml"
    source.write_text(f"<document>{'x' * 32}</document>", encoding="utf-8")
    _assert_rejected(source, "library_container_limit")


@pytest.mark.parametrize(
    ("limit_name", "limit", "payload"),
    [
        ("_MAX_XML_DEPTH", 3, "<document><a><b><c /></b></a></document>"),
        ("_MAX_XML_NODES", 3, "<document><a /><b /><c /></document>"),
        ("_MAX_XML_ATTRIBUTES", 2, '<document a="1" b="2" c="3" />'),
        (
            "_MAX_XML_ATTRIBUTES_PER_ELEMENT",
            2,
            '<document a="1" b="2" c="3" />',
        ),
        (
            "_MAX_XML_ATTRIBUTE_BYTES",
            12,
            '<document attribute="oversized" />',
        ),
        ("_MAX_XML_TEXT_BYTES", 5, "<document>abc<child />def</document>"),
    ],
    ids=[
        "deep-tree",
        "wide-tree",
        "attribute-count",
        "wide-attribute-element",
        "attribute-name-and-value-bytes",
        "text-and-tail-bytes",
    ],
)
def test_hwpml_admission_rejects_xml_structure_limits(
    tmp_path,
    monkeypatch,
    limit_name: str,
    limit: int,
    payload: str,
):
    monkeypatch.setattr(library_formats_module, limit_name, limit)
    source = tmp_path / "hostile.hwpml"
    source.write_text(payload, encoding="utf-8")
    _assert_rejected(source, "library_container_limit")


@pytest.mark.parametrize("budget", ["bytes", "nodes"])
def test_ooxml_admission_enforces_cumulative_package_xml_budget(
    tmp_path,
    monkeypatch,
    budget: str,
):
    extra_xml = "<styles><style /><style /></styles>"
    if budget == "bytes":
        required_bytes = len(_CONTENT_TYPES.encode()) + len(_WORD_DOCUMENT.encode())
        monkeypatch.setattr(
            library_formats_module,
            "_MAX_OOXML_XML_BYTES",
            required_bytes,
        )
    else:
        monkeypatch.setattr(library_formats_module, "_MAX_OOXML_XML_NODES", 5)
    source = _docx(tmp_path, ("word/styles.xml", extra_xml))
    _assert_rejected(source, "library_container_limit")


def test_ooxml_admission_preserves_benign_unreferenced_xml_parts(tmp_path):
    styles = '<styles xmlns="urn:example"><style id="normal">Visible</style></styles>'
    source = _docx(tmp_path, ("word/styles.xml", styles))
    assert FormatRegistry().detect(
        source, filename=source.name, declared_media_type=None
    ).format_id == "docx"


@pytest.mark.parametrize(
    "member", ["word/externalLinks/externalLink1.xml", "word/payload.exe"]
)
def test_ooxml_admission_rejects_active_member_parts_and_suffixes(tmp_path, member):
    _assert_rejected(_docx(tmp_path, (member, "<payload />")))


def test_ooxml_admission_rejects_active_content_types(tmp_path):
    content_type = "application/vnd.ms-word.document.macroEnabled.main+xml"
    manifest = _CONTENT_TYPES.replace(
        "</Types>",
        '  <Override PartName="/word/active.bin" '
        f'ContentType="{content_type}" />\n</Types>',
    )
    source = _docx(tmp_path, ("word/active.bin", b"not executed"), manifest=manifest)
    _assert_rejected(source)


@pytest.mark.parametrize(
    ("member_name", "member_xml"),
    [
        (
            "xl/workbook.xml",
            """
            <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
              <definedNames><definedName name="ExternalData">
                WEBSERVICE(&quot;https://example.invalid/data&quot;)
              </definedName></definedNames>
            </workbook>
            """,
        ),
        (
            "xl/worksheets/sheet1.xml",
            """
            <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
              <sheetData><row><c><f>cmd|'/c calc'!A0</f></c></row></sheetData>
            </worksheet>
            """,
        ),
        (
            "xl/worksheets/sheet1.xml",
            """
            <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
              <sheetData><row><c><f>_xlfn.IMAGE(&quot;https://example.invalid/image&quot;)</f></c></row></sheetData>
            </worksheet>
            """,
        ),
        (
            "xl/worksheets/sheet1.xml",
            """
            <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
              <sheetData><row><c><f>SUM('[Book.xlsx]Sheet1'!A1)</f></c></row></sheetData>
            </worksheet>
            """,
        ),
    ],
    ids=["defined-name-webservice", "cell-dde", "cell-image", "cell-external-workbook"],
)
def test_xlsx_admission_rejects_external_capable_formulas(
    tmp_path, member_name, member_xml
):
    manifest = """
        <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
          <Override PartName="/xl/workbook.xml"
            ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
        </Types>
    """
    workbook = """
        <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" />
    """
    source = tmp_path / "external-formula.xlsx"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("[Content_Types].xml", manifest)
        archive.writestr(
            "xl/workbook.xml",
            member_xml if member_name == "xl/workbook.xml" else workbook,
        )
        if member_name != "xl/workbook.xml":
            archive.writestr(member_name, member_xml)
    _assert_rejected(source)


def test_ooxml_admission_rejects_active_relationship_types(tmp_path):
    _assert_rejected(_relationship_docx(tmp_path, kind="attachedTemplate"))


@pytest.mark.parametrize(
    "target",
    [
        "https%253A%252F%252Fexample.test%252Fpayload",
        "//example.test/payload",
        "styles.xml?download=1",
        "styles.xml#fragment",
        "styles.xml%2500ignored",
        "..%252F..%252Fescape.xml",
        "..\\..\\escape.xml",
        "/absolute.xml",
    ],
    ids=[
        "double-encoded-url",
        "network-path",
        "query",
        "fragment",
        "double-encoded-nul",
        "double-encoded-root-escape",
        "backslash-root-escape",
        "absolute-path",
    ],
)
def test_ooxml_admission_rejects_unsafe_internal_relationship_targets(target):
    # A dangling target would give the same error code at the package boundary.
    with pytest.raises(LibraryFormatError) as raised:
        library_formats_module._resolve_ooxml_relationship_target(
            "word/_rels/document.xml.rels", target
        )
    assert raised.value.code == "library_container_invalid"


def test_ooxml_admission_rejects_dangling_internal_relationship_target(tmp_path):
    _assert_rejected(_relationship_docx(tmp_path, "missing.xml", mode="Internal"))


def test_ooxml_admission_rejects_invalid_relationship_mode(tmp_path):
    _assert_rejected(_relationship_docx(tmp_path, mode="internal"))


def test_ooxml_admission_preserves_benign_internal_relationships(tmp_path):
    source = _relationship_docx(tmp_path)
    assert FormatRegistry().detect(
        source, filename=source.name, declared_media_type=None
    ).format_id == "docx"


def test_ooxml_rejects_duplicate_members(tmp_path):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        duplicate = _docx(tmp_path, ("word/document.xml", _WORD_DOCUMENT))
    _assert_rejected(duplicate)


@pytest.mark.parametrize(
    "filename", ["NUL.txt", "notes.txt.", "stream:payload.txt", "safe\u202efile.txt"]
)
def test_filename_rejects_windows_and_bidi_ambiguities(filename):
    with pytest.raises(LibraryFormatError):
        normalize_library_filename(filename)
