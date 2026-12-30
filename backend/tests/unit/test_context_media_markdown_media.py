from __future__ import annotations

from uuid import UUID

import pytest

import backend.context_media.domain.markdown_media as markdown_media_module
from backend.context_media.domain.markdown_media import (
    LegacyMarkdownMediaError,
    locate_legacy_markdown_media,
    scan_legacy_upload_references,
)
from backend.domain.rendered_markdown import markdown_math_mask

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
DIGEST = "a" * 64
OTHER_DIGEST = "b" * 64
LEGACY_URL = f"/api/v1/uploads/{WORKSPACE_ID}/{DIGEST}.png"
OTHER_LEGACY_URL = f"/api/v1/uploads/{WORKSPACE_ID}/{OTHER_DIGEST}.webp"
FOREIGN_WORKSPACE_ID = UUID("99999999-9999-9999-9999-999999999999")


def test_locates_inline_destination_and_preserves_angle_brackets_and_title() -> None:
    markdown = (
        f'\uc55e\ub9d0 ![nested [alt\\] text]](<{LEGACY_URL}> "a (title)") \ub4b7\ub9d0'
    )

    assert locate_legacy_markdown_media(markdown)[0].destination == LEGACY_URL


def test_reference_definition_records_all_full_collapsed_and_shortcut_uses() -> None:
    markdown = (
        "![one][Shared Label]\n"
        "![Shared   Label][]\n"
        "![shared label]\n\n"
        f"[SHARED label]: <{LEGACY_URL}> 'historical image'\n"
    )

    occurrences = locate_legacy_markdown_media(markdown)

    assert len(occurrences) == 1
    assert len(occurrences[0].usage_spans) == 3


@pytest.mark.parametrize(
    "markdown",
    [
        f"> ![image][ref]\n>\n> [ref]: <{LEGACY_URL}>\n",
        f"- ![image][ref]\n\n  [ref]: {LEGACY_URL}\n",
    ],
)
def test_reference_definitions_inside_commonmark_containers_are_located(
    markdown: str,
) -> None:
    assert locate_legacy_markdown_media(markdown)[0].destination == LEGACY_URL


def test_list_indentation_is_not_confused_with_an_indented_code_block() -> None:
    markdown = f"- list item\n\n    ![active image]({LEGACY_URL})\n"

    assert locate_legacy_markdown_media(markdown)[0].destination == LEGACY_URL


def test_ignores_code_examples_and_prose_exactly() -> None:
    markdown = (
        f"`![inline code]({LEGACY_URL})`\n\n"
        "````markdown\n"
        f"![fenced]({LEGACY_URL})\n"
        "```\n"
        "````\n\n"
        f"    ![indented]({LEGACY_URL})\n\n"
        f"Prose: {LEGACY_URL}\n"
    )

    assert locate_legacy_markdown_media(markdown) == ()


@pytest.mark.parametrize(
    ("markdown", "reason_code"),
    [
        (f"![broken]({LEGACY_URL}", "malformed_inline_image"),
        (f"![broken](<{LEGACY_URL})", "malformed_inline_image"),
        (
            f"![image][ref]\n\n[ref]: {LEGACY_URL} trailing garbage",
            "malformed_reference_definition",
        ),
    ],
)
def test_fails_closed_for_malformed_legacy_image_source(
    markdown: str,
    reason_code: str,
) -> None:
    with pytest.raises(LegacyMarkdownMediaError) as raised:
        locate_legacy_markdown_media(markdown)

    assert raised.value.reason_code == reason_code


@pytest.mark.parametrize(
    "destination",
    [
        f"/api/v1/uploads/{WORKSPACE_ID}/{DIGEST}.svg",
        f"/api/v1/uploads/not-a-workspace/{DIGEST}.png",
        OTHER_LEGACY_URL.replace(OTHER_DIGEST, OTHER_DIGEST.upper()),
    ],
)
def test_noncanonical_or_noneligible_routes_are_not_rewritten(destination: str) -> None:
    markdown = f"![image]({destination})"
    assert locate_legacy_markdown_media(markdown) == ()


def test_duplicate_reference_definition_uses_commonmark_first_definition() -> None:
    markdown = f"![image][ref]\n\n[ref]: {LEGACY_URL}\n[REF]: {OTHER_LEGACY_URL}\n"

    occurrences = locate_legacy_markdown_media(markdown)

    assert len(occurrences) == 1
    assert occurrences[0].destination == LEGACY_URL


@pytest.mark.parametrize(
    "collision",
    [
        "![authored](https://reconcile.invalid/legacy-occurrence-0-0)",
        "[decoded](https://reconcile.invalid/legacy&#45;occurrence-0-0)",
    ],
)
def test_service_scan_sentinels_do_not_collide_with_authored_urls(
    collision: str,
) -> None:
    markdown = f"![legacy]({LEGACY_URL})\n{collision}"

    occurrences = scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert len(occurrences) == 1
    assert occurrences[0].destination == LEGACY_URL


def test_service_scan_distinguishes_foreign_workspace_from_ambiguity() -> None:
    with pytest.raises(LegacyMarkdownMediaError) as foreign:
        scan_legacy_upload_references(
            f"![image]({LEGACY_URL})",
            FOREIGN_WORKSPACE_ID,
        )
    assert foreign.value.reason_code == "legacy_workspace_mismatch"

    shared = f"![image][same] [link][same]\n\n[same]: {LEGACY_URL}\n"
    with pytest.raises(LegacyMarkdownMediaError) as ambiguous:
        scan_legacy_upload_references(shared, WORKSPACE_ID)
    assert ambiguous.value.reason_code == "legacy_markdown_ambiguous"


def test_service_scan_rejects_raw_html_but_not_raw_html_in_code() -> None:
    raw_html = f'<IMG alt="legacy" SRC="{LEGACY_URL}">'
    with pytest.raises(LegacyMarkdownMediaError) as unsupported:
        scan_legacy_upload_references(raw_html, WORKSPACE_ID)
    assert unsupported.value.reason_code == "unsupported_legacy_media_syntax"

    code = f"`{raw_html}`\n\n```html\n{raw_html}\n```\n"
    assert scan_legacy_upload_references(code, WORKSPACE_ID) == ()


@pytest.mark.parametrize(
    "raw_html",
    [
        (
            '<video poster="'
            f'{LEGACY_URL.replace("/api/v1/uploads/", "/discard/../api/v1/uploads/")}'
            '"></video>'
        ),
        (
            '<video src="'
            f'{LEGACY_URL.replace("/api/v1/", "/api/\nv1/")}'
            '"></video>'
        ),
        (
            '<source srcset="data:image/png;base64,AAAA 1x, '
            f'{LEGACY_URL.replace("/", "\\")} 2x">'
        ),
        f'<a href="https:///wiki.example{LEGACY_URL}">download</a>',
        f'<img alt="diagram" longdesc="{LEGACY_URL}" src="/safe.png">',
        f'<math><mtext href="{LEGACY_URL}">download</mtext></math>',
    ],
    ids=(
        "literal-dot-segments",
        "browser-stripped-newline",
        "backslash-srcset-candidate",
        "raw-anchor-absolute-runtime-origin",
        "raw-image-longdesc",
        "raw-mathml-href",
    ),
)
def test_service_scan_rejects_browser_reachable_raw_html_aliases(
    raw_html: str,
) -> None:
    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(raw_html, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


@pytest.mark.parametrize(
    "raw_html",
    [
        f'<img src="https://wiki.example{LEGACY_URL}\x01">',
        f'<source srcset="{LEGACY_URL}\x1f 2x">',
    ],
)
def test_raw_html_urls_strip_browser_c0_controls_at_the_edges(
    raw_html: str,
) -> None:
    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(raw_html, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


@pytest.mark.parametrize("source", [f"\ufeff{LEGACY_URL}", f"{LEGACY_URL}\u00a0"])
def test_raw_image_source_uses_ecmascript_trim_policy(source: str) -> None:
    raw_html = f'<img src="{source}">'

    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(raw_html, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


@pytest.mark.parametrize(
    "raw_html",
    [
        f'<img src="/safe.png?next={LEGACY_URL}">',
        f'<img src="/safe.png#{LEGACY_URL}">',
        f'<source srcset="/safe.png {LEGACY_URL}, /second-safe.png 2x">',
        f'<source srcset="{LEGACY_URL}\u00a0 1x">',
        f'<img poster="{LEGACY_URL}">',
        f'<audio src="{LEGACY_URL}"></audio>',
        f'<source src="{LEGACY_URL}">',
        f'<img srcset="{LEGACY_URL}">',
        f'<img src="//wiki.example{LEGACY_URL}">',
        f'<img src="{f"https://wiki.example{LEGACY_URL}".replace("/", "\\")}">',
        f'<img src="http://wiki.example{LEGACY_URL}">',
        f'<video src="http://wiki.example{LEGACY_URL}"></video>',
    ],
    ids=(
        "query-only",
        "fragment-only",
        "descriptor-text",
        "non-ascii-srcset-url-whitespace",
        "invalid-image-poster",
        "sanitized-audio-tag",
        "sanitized-source-src",
        "sanitized-image-srcset",
        "constrained-image-scheme-relative",
        "constrained-image-backslash-authority",
        "sanitized-image-http-src",
        "sanitized-video-http-src",
    ),
)
def test_service_scan_avoids_raw_html_route_false_positives(raw_html: str) -> None:
    assert scan_legacy_upload_references(raw_html, WORKSPACE_ID) == ()


@pytest.mark.parametrize(
    "raw_html",
    [
        f'<img src="https:////wiki.example{LEGACY_URL}">',
        f'<video poster="//wiki.example{LEGACY_URL}"></video>',
        f'<a href="https:api/v1/uploads/{WORKSPACE_ID}/{DIGEST}.png">root</a>',
        (
            '<source srcset="'
            f'{f"https://wiki.example{LEGACY_URL}".replace("/", "\\")} 2x">'
        ),
    ],
    ids=(
        "absolute-many-slash-runtime-origin",
        "scheme-relative-runtime-origin",
        "same-scheme-relative-runtime-origin",
        "absolute-backslash-runtime-origin",
    ),
)
def test_service_scan_rejects_authority_urls_that_may_be_same_origin(
    raw_html: str,
) -> None:
    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(raw_html, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


def test_descriptor_free_srcset_candidate_does_not_hide_following_alias() -> None:
    encoded_local = LEGACY_URL.replace(
        "/api/v1/uploads/",
        "/api%2Fv1%2Fuploads%2F",
    )
    raw_html = f'<source srcset="/safe.png, {encoded_local} 2x">'

    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(raw_html, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


@pytest.mark.parametrize(
    "markdown",
    [
        f"![query]({LEGACY_URL}?download=1)",
        f"![fragment]({LEGACY_URL}#fragment)",
        f"[download][legacy]\n\n[legacy]: {LEGACY_URL}\n",
    ],
)
def test_service_scan_rejects_rendered_nonrewritable_legacy_destinations(
    markdown: str,
) -> None:
    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


@pytest.mark.parametrize(
    "markdown",
    [
        f"[scheme-relative](//wiki.example{LEGACY_URL})",
        (
            "![encoded absolute](https://wiki.example"
            f'{LEGACY_URL.replace("/api/v1/uploads/", "/api%2Fv1%2Fuploads%2F")})'
        ),
    ],
)
def test_service_scan_rejects_authority_urls_that_may_be_same_origin_markdown(
    markdown: str,
) -> None:
    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


@pytest.mark.parametrize(
    "markdown",
    [
        f"![scheme-relative](//wiki.example{LEGACY_URL})",
        f"![same-scheme single slash](https:{LEGACY_URL})",
        f"![http](http://wiki.example{LEGACY_URL})",
    ],
)
def test_service_scan_matches_frontend_image_source_constraints(
    markdown: str,
) -> None:
    assert scan_legacy_upload_references(markdown, WORKSPACE_ID) == ()


@pytest.mark.parametrize(
    "destination",
    [
        LEGACY_URL.replace("/api/v1/uploads/", "/api%2Fv1%2Fuploads%2F"),
        LEGACY_URL.replace("/api/v1/uploads/", "/api/v1/./uploads/"),
        LEGACY_URL.replace("/api/", "/discard/%2e%2e/api/"),
    ],
)
def test_service_scan_rejects_legacy_routes_after_url_normalization(
    destination: str,
) -> None:
    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(f"![image]({destination})", WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


def test_service_scan_does_not_normalize_dot_segments_created_by_asgi_decode(
) -> None:
    destination = (
        "/discard%2F..%2Fapi%2Fv1%2Fuploads%2F"
        f"{WORKSPACE_ID}%2F{DIGEST}.png"
    )

    assert (
        scan_legacy_upload_references(f"![image]({destination})", WORKSPACE_ID)
        == ()
    )


@pytest.mark.parametrize(
    "markdown",
    [
        f"*Emphasized https://wiki.example{LEGACY_URL}*",
        f"Prose http://wiki.example{LEGACY_URL}.",
        (
            "Prose https://wiki.example"
            f'{LEGACY_URL.replace("/api/v1/uploads/", "/api%2Fv1%2Fuploads%2F")}'
        ),
    ],
)
def test_service_scan_rejects_gfm_autolink_literals_to_legacy_route(
    markdown: str,
) -> None:
    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


@pytest.mark.parametrize("prefix", ["0", "_"])
def test_gfm_autolink_can_start_after_digit_or_underscore(prefix: str) -> None:
    markdown = f"{prefix}https://wiki.example{LEGACY_URL} tail"

    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


@pytest.mark.parametrize("prefix", ["0", "é", "９"])
def test_gfm_www_autolink_cannot_start_after_alphanumeric(prefix: str) -> None:
    """GFM does not open a `www.` autolink after a letter or digit."""

    markdown = f"{prefix}www.wiki.example{LEGACY_URL} tail"

    assert scan_legacy_upload_references(markdown, WORKSPACE_ID) == ()


def test_gfm_www_autolink_can_start_after_underscore() -> None:
    markdown = f"_www.wiki.example{LEGACY_URL} tail"

    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


def test_gfm_autolink_stops_before_bom_whitespace() -> None:
    markdown = f"https://wiki.example{LEGACY_URL}\ufefftail"

    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


@pytest.mark.parametrize(
    "markdown",
    [
        f'https://wiki.example"{LEGACY_URL} tail',
        f'"https://wiki.example{LEGACY_URL}" tail',
    ],
)
def test_gfm_autolink_literal_is_not_truncated_by_a_quote(markdown: str) -> None:
    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


@pytest.mark.parametrize("suffix", ["](", ")]["])
def test_gfm_resource_tail_stops_before_closing_bracket(suffix: str) -> None:
    markdown = f")https://wiki.example{LEGACY_URL}{suffix}'"

    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


def test_gfm_literal_inside_invalid_angle_autolink_stays_visible() -> None:
    markdown = f"<https://wiki.example{LEGACY_URL} >"

    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


def test_service_scan_applies_gfm_trailing_named_entity_rules() -> None:
    markdown = f"https://wiki.example{LEGACY_URL}&period;"

    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


@pytest.mark.parametrize("suffix", ["`", "}"])
def test_service_scan_preserves_gfm_literal_suffixes_kept_in_href(
    suffix: str,
) -> None:
    markdown = f"https://wiki.example{LEGACY_URL}{suffix}"

    assert scan_legacy_upload_references(markdown, WORKSPACE_ID) == ()


@pytest.mark.parametrize(
    "markdown",
    [
        f"Prose https://wiki.example{LEGACY_URL.replace('.png', r'\.png')}",
        f"Prose https://wiki.example{LEGACY_URL.replace('.png', '&period;png')}",
    ],
)
def test_service_scan_preserves_raw_gfm_url_spelling(markdown: str) -> None:
    assert scan_legacy_upload_references(markdown, WORKSPACE_ID) == ()


@pytest.mark.parametrize(
    "markdown",
    [
        f"![encoded](https://wiki.example{LEGACY_URL.replace('.png', '%5C.png')})",
        (
            "![encoded entity](https://wiki.example"
            f"{LEGACY_URL.replace('.png', '%26%2346%3Bpng')})"
        ),
    ],
)
def test_service_scan_does_not_decode_url_path_twice(markdown: str) -> None:
    assert scan_legacy_upload_references(markdown, WORKSPACE_ID) == ()


def test_gfm_literal_in_unquoted_html_attribute_is_browser_visible() -> None:
    markdown = f"<a data-x=https://wiki.example{LEGACY_URL} >body</a>"

    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


def test_gfm_detection_keeps_raw_occurrences_position_bound() -> None:
    absolute = f"https://wiki.example{LEGACY_URL}"
    encoded_period = absolute.replace(".png", "&#46;png")
    markdown = f'[safe](/safe "{absolute}")\n\n{encoded_period}'

    assert scan_legacy_upload_references(markdown, WORKSPACE_ID) == ()


def test_dollar_heavy_source_context_uses_bounded_parser_calls(monkeypatch) -> None:
    parse_calls = 0
    original_parse = markdown_media_module.MarkdownIt.parse

    def counted_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return original_parse(*args, **kwargs)

    monkeypatch.setattr(markdown_media_module.MarkdownIt, "parse", counted_parse)
    markdown = " ".join(f"${value}$" for value in range(400))

    masked = markdown_math_mask(markdown)

    assert masked.count(1) == sum(len(f"${value}$") for value in range(400))
    assert parse_calls <= 4


def test_many_legacy_gfm_literals_share_one_visibility_batch(monkeypatch) -> None:
    parse_calls = 0
    original_parse = markdown_media_module.MarkdownIt.parse

    def counted_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return original_parse(*args, **kwargs)

    monkeypatch.setattr(markdown_media_module.MarkdownIt, "parse", counted_parse)
    visible = f"https://wiki.example{LEGACY_URL}"
    hidden = f"https://wiki.example{OTHER_LEGACY_URL}"
    markdown = "\n".join([visible] * 200 + [f"`{hidden}`"] * 200)

    identities = markdown_media_module._gfm_legacy_autolink_identities(markdown)

    assert {(identity.sha256, identity.extension) for identity in identities} == {
        (DIGEST, "png")
    }
    assert parse_calls <= 5


def _assert_visible_legacy_link(markdown: str) -> None:
    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


def _assert_hidden_legacy_media(markdown: str) -> None:
    assert scan_legacy_upload_references(markdown, WORKSPACE_ID) == ()


@pytest.mark.parametrize(
    "markdown",
    [
        f"$![image]({LEGACY_URL})$",
        f"$[download]({LEGACY_URL})$",
        f"$<https://wiki.example{LEGACY_URL}>$",
        f"$$\nhttps://wiki.example{LEGACY_URL}\n$$",
        f"$$\n![image]({LEGACY_URL})\n$",
        f"$$$\n<img src=\"{LEGACY_URL}\">\n$$",
        f"$$meta\nhttps://wiki.example{LEGACY_URL}\n$$$",
        f"> $$\n> ![image]({LEGACY_URL})\n> $$$",
        f"- $$\n  [download]({LEGACY_URL})\n  $$",
    ],
)
def test_remark_math_destinations_are_not_inventory_or_rewrite_references(
    markdown: str,
) -> None:
    _assert_hidden_legacy_media(markdown)


def test_longer_dollar_run_does_not_hide_visible_gfm_legacy_link() -> None:
    markdown = f"$https://wiki.example{LEGACY_URL} $$"
    _assert_visible_legacy_link(markdown)


@pytest.mark.parametrize(
    "markdown",
    [
        f"> - $$\n> - https://wiki.example{LEGACY_URL}\n> - $$",
        f"prefix $\n\nhttps://wiki.example{LEGACY_URL}\n\nsuffix $",
        (
            "<details>\n$$\n"
            f'<img src="{LEGACY_URL}">\n'
            "$$\n</details>"
        ),
        (
            "| code `a\\|b` $ | second |\n"
            "| --- | --- |\n"
            f"| https://wiki.example{LEGACY_URL} | $ |"
        ),
    ],
)
def test_math_delimiters_cannot_cross_visible_markdown_blocks(markdown: str) -> None:
    _assert_visible_legacy_link(markdown)


@pytest.mark.parametrize(
    "markdown",
    [
        (
            '<a title="$" href="'
            f'https://wiki.example{LEGACY_URL}">x</a> tail $'
        ),
        f'[safe](/safe "$") https://wiki.example{LEGACY_URL} $',
        f"[safe](/safe?x=$) https://wiki.example{LEGACY_URL} $",
        f'![safe](/safe.png "$") https://wiki.example{LEGACY_URL} $',
        f"https://safe.invalid/$ https://wiki.example{LEGACY_URL} $",
    ],
)
def test_non_text_dollars_cannot_hide_visible_legacy_link(markdown: str) -> None:
    _assert_visible_legacy_link(markdown)


@pytest.mark.parametrize(
    "markdown",
    [
        f"prefix `\n\nhttps://wiki.example{LEGACY_URL}\n\nsuffix `",
        f'[safe](/safe "`") https://wiki.example{LEGACY_URL} `',
        (
            "<div>\n`\n"
            f'<a href="https://wiki.example{LEGACY_URL}">x</a>\n'
            "`\n</div>"
        ),
        (
            "| first ` | x |\n"
            "| --- | --- |\n"
            f"| https://wiki.example{LEGACY_URL} | ` |"
        ),
    ],
)
def test_code_delimiters_cannot_cross_live_markdown_contexts(markdown: str) -> None:
    _assert_visible_legacy_link(markdown)


@pytest.mark.parametrize(
    "markdown",
    [
        f"- $$\n  - $$$\n  ![image]({LEGACY_URL})\n  $$$",
        f"> $$\n> > $$$\n> [download]({LEGACY_URL})\n> $$$",
    ],
)
def test_flow_math_content_container_markers_are_not_closing_fences(
    markdown: str,
) -> None:
    _assert_hidden_legacy_media(markdown)


@pytest.mark.parametrize(
    "markdown",
    [
        f"-\t$$\n\tinside\n\t$$\nhttps://wiki.example{LEGACY_URL}",
        (
            "123456789. $$\n           inside\n           $$\n"
            f"           https://wiki.example{LEGACY_URL}"
        ),
        (
            "> - $$\n> \tinside\n> \t$$\n"
            f">   https://wiki.example{LEGACY_URL}"
        ),
        (
            "- > $$\n  > inside\n  > $$\n"
            f"  > https://wiki.example{LEGACY_URL}"
        ),
    ],
)
def test_flow_math_uses_commonmark_container_indentation(markdown: str) -> None:
    _assert_visible_legacy_link(markdown)


def test_escaped_dollar_before_inline_math_close_remains_math_content() -> None:
    markdown = f"$![image]({LEGACY_URL})\\$"

    assert scan_legacy_upload_references(markdown, WORKSPACE_ID) == ()


def test_inventory_fails_closed_for_unknown_reverse_proxy_path_prefix() -> None:
    markdown = f"[legacy](https://alias.example/unknown-prefix{LEGACY_URL})"

    with pytest.raises(LegacyMarkdownMediaError) as raised:
        scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert raised.value.reason_code == "unsupported_legacy_media_syntax"


def test_bom_prefixed_known_frontmatter_is_hidden_like_the_page_renderer() -> None:
    markdown = (
        "\ufeff---\n"
        f'title: "![hidden]({LEGACY_URL})"\n'
        "---\n\n"
        "Visible body"
    )

    _assert_hidden_legacy_media(markdown)


def test_bom_frontmatter_rebase_preserves_original_source_offsets() -> None:
    markdown = (
        "\ufeff---\n"
        "title: Visible legacy\n"
        "---\n\n"
        f"![visible]({LEGACY_URL})"
    )

    occurrences = scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert len(occurrences) == 1
    assert occurrences[0].destination_span.text(markdown) == LEGACY_URL
    assert occurrences[0].destination_span.char_start == markdown.index(LEGACY_URL)


def test_non_crlf_separators_do_not_create_hidden_frontmatter() -> None:
    separator = "\u2028"
    absolute = f"https://wiki.example{LEGACY_URL}"
    markdown = separator.join(("---", f"title: {absolute}", "---", "visible"))
    _assert_visible_legacy_link(markdown)


@pytest.mark.parametrize("delimiter", ["opening", "closing"])
def test_python_only_whitespace_does_not_hide_frontmatter_like_javascript(
    delimiter: str,
) -> None:
    padding = "\u0085"
    absolute = f"https://wiki.example{LEGACY_URL}"
    opening = f"{padding}---{padding}" if delimiter == "opening" else "---"
    closing = f"{padding}---{padding}" if delimiter == "closing" else "---"
    markdown = f"{opening}\ntitle: {absolute}\n{closing}\nvisible"
    _assert_visible_legacy_link(markdown)


def test_python_only_whitespace_does_not_create_known_frontmatter_key() -> None:
    absolute = f"https://wiki.example{LEGACY_URL}"
    markdown = f"---\ntitle\u0085:\u0085{absolute}\n---\nvisible"
    _assert_visible_legacy_link(markdown)


@pytest.mark.parametrize("padding", ["\u00a0", "\ufeff"])
def test_ecmascript_whitespace_keeps_frontmatter_hidden(padding: str) -> None:
    markdown = (
        f"{padding}---{padding}\n"
        f"title{padding}:{padding}https://wiki.example{LEGACY_URL}\n"
        f"{padding}---{padding}\nvisible"
    )
    _assert_hidden_legacy_media(markdown)


def test_service_scan_ignores_gfm_autolinks_in_code_and_safe_url_components(
) -> None:
    absolute = f"https://wiki.example{LEGACY_URL}"
    markdown = (
        f"`{absolute}`\n\n"
        f"```text\n{absolute}\n```\n\n"
        f"Safe https://wiki.example/safe.png?next={LEGACY_URL}\n"
        f'[safe](/safe "{absolute}")\n'
        f"[{absolute}](https://wiki.example/safe)\n"
        f"![{absolute}](/safe.png)\n"
        f'<span title="{absolute}">safe</span>\n'
    )

    assert scan_legacy_upload_references(markdown, WORKSPACE_ID) == ()


def test_page_frontmatter_is_not_scanned_as_rendered_content() -> None:
    frontmatter_line = f'note: \'<img src="{LEGACY_URL}">\''
    markdown = f"---\ntitle: Clean\n{frontmatter_line}\n---\n\n# Body"
    _assert_hidden_legacy_media(markdown)


def test_frontmatter_stripping_rebases_rewrite_spans_to_original_source() -> None:
    markdown = (
        "---\r\n"
        "title: Diagram\r\n"
        "custom: preserve\r\n"
        "---\r\n\r\n"
        f"앞 ![image]({LEGACY_URL}) 뒤"
    )

    occurrences = scan_legacy_upload_references(markdown, WORKSPACE_ID)

    assert len(occurrences) == 1
    occurrence = occurrences[0]
    assert occurrence.destination_span.text(markdown) == LEGACY_URL
