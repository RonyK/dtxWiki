from io import BytesIO

import pytest
from PIL import Image

from backend.context_media.domain import MAX_CONTEXT_IMAGE_DIMENSION
from backend.services.context import image_validation
from backend.services.context.image_validation import (
    ContextImageValidationError,
    validate_context_image,
)


def test_context_image_validation_decodes_static_jpeg() -> None:
    content = _image_bytes("JPEG", size=(7, 5))
    validated = validate_context_image(content, declared_media_type="image/jpeg")

    assert (validated.width, validated.height) == (7, 5)
    assert validated.frame_count == 1
    assert validated.total_pixels == 35


@pytest.mark.parametrize(
    ("image_format", "media_type"),
    (
        ("PNG", "image/png"),
        ("JPEG", "image/jpeg"),
        ("GIF", "image/gif"),
        ("WEBP", "image/webp"),
    ),
)
def test_context_image_validation_rejects_truncation_and_trailing_polyglot(
    image_format: str,
    media_type: str,
) -> None:
    content = _image_bytes(image_format)

    # A second JPEG EOI must not hide bytes after the first image.
    trailing = content + b"<script>polyglot</script>"
    if image_format == "JPEG":
        trailing += b"\xff\xd9"
    for invalid in (content[:-2], trailing):
        with pytest.raises(ContextImageValidationError) as captured:
            validate_context_image(invalid, declared_media_type=media_type)
        assert captured.value.reason_code == "container_boundary_invalid"


def test_context_image_validation_rejects_invalid_webp_chunk_boundary() -> None:
    content = bytearray(_image_bytes("WEBP"))
    first_chunk_size = int.from_bytes(content[16:20], "little")
    content[16:20] = (first_chunk_size + 4).to_bytes(4, "little")

    with pytest.raises(ContextImageValidationError) as captured:
        validate_context_image(bytes(content), declared_media_type="image/webp")

    assert captured.value.reason_code == "container_boundary_invalid"


def test_context_image_validation_rejects_declared_type_mismatch() -> None:
    with pytest.raises(ContextImageValidationError) as captured:
        validate_context_image(_image_bytes("PNG"), declared_media_type="image/jpeg")

    assert captured.value.reason_code == "container_boundary_invalid"


def test_context_image_validation_rejects_dimension_limit_before_pixel_load() -> None:
    content = _image_bytes("PNG", size=(MAX_CONTEXT_IMAGE_DIMENSION + 1, 1))

    with pytest.raises(ContextImageValidationError) as captured:
        validate_context_image(content, declared_media_type="image/png")

    assert captured.value.reason_code == "dimension_limit_exceeded"


def test_context_image_validation_rejects_animated_png() -> None:
    content = _animated_image_bytes("PNG")

    with pytest.raises(ContextImageValidationError) as captured:
        validate_context_image(content, declared_media_type="image/png")

    assert captured.value.reason_code == "frame_count_exceeded"


@pytest.mark.parametrize(
    ("image_format", "media_type"),
    (("GIF", "image/gif"), ("WEBP", "image/webp")),
)
def test_context_image_validation_fully_decodes_supported_animations(
    image_format: str,
    media_type: str,
) -> None:
    validated = validate_context_image(
        _animated_image_bytes(image_format),
        declared_media_type=media_type,
    )

    assert validated.frame_count == 2
    assert validated.total_pixels == 8


# Two 4x3 frames with only the second frame's compressed pixels overwritten.
@pytest.mark.parametrize(
    ("media_type", "corrupted"),
    (
        ("image/gif", bytes.fromhex(
            "47494638396104000300810000ff000000000000000000000021ff0b4e455453"
            "43415045322e30030100000021f904000a0000002c0000000004000300000808"
            "0001081c485060400021f904010a0001002c0000000004000300810000ff0000"
            "000000000000000808ffffffffffffffff003b"
        )),
        ("image/webp", bytes.fromhex(
            "524946468400000057454250565038580a00000002000000030000020000414e"
            "494d06000000000000000000414e4d4628000000000000000000030000020000"
            "640000025650384c0f0000002f038000000710fd8ffe0722a2ff0100414e4d46"
            "28000000000000000000030000020000640000005650384c0f0000002f038000"
            "00ffffffffffffffffffff00"
        )),
    ),
)
def test_context_image_validation_rejects_corrupt_later_frame_with_valid_boundary(
    media_type: str, corrupted: bytes
) -> None:
    # The first frame still decodes; corruption is isolated to the later frame.
    with Image.open(BytesIO(corrupted)) as decoded:
        decoded.seek(0)
        decoded.load()
        decoded.seek(1)
        with pytest.raises(OSError):
            decoded.load()

    with pytest.raises(ContextImageValidationError) as captured:
        validate_context_image(corrupted, declared_media_type=media_type)

    assert captured.value.reason_code == "decoder_rejected"


def test_context_image_validation_enforces_frame_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(image_validation, "MAX_CONTEXT_IMAGE_FRAMES", 2)

    with pytest.raises(ContextImageValidationError) as captured:
        validate_context_image(
            _animated_image_bytes("GIF", frame_count=3),
            declared_media_type="image/gif",
        )

    assert captured.value.reason_code == "frame_count_exceeded"


def test_context_image_validation_enforces_aggregate_frame_pixels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(image_validation, "MAX_CONTEXT_IMAGE_TOTAL_PIXELS", 7)

    with pytest.raises(ContextImageValidationError) as captured:
        validate_context_image(
            _animated_image_bytes("WEBP"),
            declared_media_type="image/webp",
        )

    assert captured.value.reason_code == "total_pixel_limit_exceeded"


def _image_bytes(image_format: str, *, size: tuple[int, int] = (3, 2)) -> bytes:
    buffer = BytesIO()
    mode = "RGB" if image_format in {"JPEG", "WEBP"} else "RGBA"
    save_options = {"lossless": True} if image_format == "WEBP" else {}
    Image.new(mode, size, "teal").save(buffer, format=image_format, **save_options)
    return buffer.getvalue()


def _animated_image_bytes(
    image_format: str,
    *,
    frame_count: int = 2,
) -> bytes:
    mode = "RGB" if image_format == "WEBP" else "RGBA"
    colors = ("red", "blue", "green")
    frames = [
        Image.new(mode, (2, 2), color) for color in colors[:frame_count]
    ]
    buffer = BytesIO()
    save_options = {"lossless": True} if image_format == "WEBP" else {}
    frames[0].save(
        buffer,
        format=image_format,
        save_all=True,
        append_images=frames[1:],
        duration=100,
        loop=0,
        **save_options,
    )
    return buffer.getvalue()
