"""Reading page metadata from the YAML header and editing it in place."""

from backend.utils.frontmatter_header import edit_header, header_span, read_header
from backend.utils.page_frontmatter import parse_page_frontmatter, public_page_body


class TestParse:
    def test_pages_without_frontmatter_pass_through_unchanged(self) -> None:
        body = "# Heading\n\nFirst paragraph.\n"

        result = parse_page_frontmatter(body)

        assert result.has_frontmatter is False
        assert result.body == body
        assert result.page_type is None
        assert result.tags is None

    def test_thematic_break_at_start_is_not_treated_as_frontmatter(self) -> None:
        # `---` followed by a heading, no closing `---`, must remain in body.
        body = "---\n# Real heading\n\nBody."

        result = parse_page_frontmatter(body)

        assert result.has_frontmatter is False
        assert result.body == body

    def test_inline_tags_parsed(self) -> None:
        body = (
            "---\n"
            "title: T\n"
            "slug: t\n"
            "type: decision\n"
            "tags: [alpha, beta]\n"
            'aliases: ["Launch Plan", "Release Brief"]\n'
            "---\n"
            "Body."
        )

        result = parse_page_frontmatter(body)

        assert result.has_frontmatter is True
        assert result.page_type == "decision"
        assert result.tags == ["alpha", "beta"]
        assert result.aliases == ["Launch Plan", "Release Brief"]
        assert result.body == "Body."

    def test_block_lists_parsed(self) -> None:
        body = (
            "---\n"
            "title: T\n"
            "slug: t\n"
            "type: overview\n"
            "tags:\n"
            "  - alpha\n"
            "  - beta\n"
            "aliases:\n"
            "  - Launch Plan\n"
            "  - release brief\n"
            "---\n"
            "Body."
        )

        result = parse_page_frontmatter(body)

        assert result.tags == ["alpha", "beta"]
        assert result.aliases == ["Launch Plan", "release brief"]
        assert result.body == "Body."

    def test_type_is_any_one_line_text_and_round_trips(self) -> None:
        for raw, expected in {
            "BigQuery Table": "BigQuery Table",
            "회의록": "회의록",
            "Metric # note": "Metric",
            '"Q&A: draft"': "Q&A: draft",
            "[a, b]": None,
            "2026": None,
            "": None,
        }.items():
            result = parse_page_frontmatter(f"---\ntype: {raw}\n---\n")
            assert result.page_type == expected, raw
            assert result.type_ignored is (expected is None), raw
            if expected is not None:
                saved = edit_header("Body", {"type": expected})
                assert parse_page_frontmatter(saved).page_type == expected, raw


class TestEdit:
    def test_an_edit_changes_only_the_value_it_names(self) -> None:
        source = (
            "---\n"
            "# owner note\n"
            "title: >-  # folded\n"
            "  Gross\n"
            "  margin\n"
            "# about the list\n"
            "tags: # why\n"
            "  - a # first\n"
            "  # second\n"
            "  - 'it''s'\n"
            "담당팀: {이름: 플랫폼}\n"
            "note: |\n"
            "  ---\n"
            "  kept\n"
            "---\n"
            "Body.\n"
        )
        parsed = parse_page_frontmatter(source)
        assert (parsed.title, parsed.tags) == ("Gross margin", ["a", "it's"])
        assert parsed.header.values["note"] == "---\nkept\n"

        edited = edit_header(
            source, {"title": "새 제목", "tags": ["a", "b: c"], "type": "Metric"}
        )

        assert edited == source.replace(
            "title: >-  # folded\n  Gross\n  margin\n", "title: 새 제목  # folded\n"
        ).replace("  - 'it''s'\n", '  - "b: c"\n').replace(
            "---\n# owner", "---\ntype: Metric\n# owner", 1
        )
        emptied = edit_header(source, {"tags": []})
        assert "tags: # why\n  []\n  # second\n" in emptied

    def test_a_header_that_cannot_change_alone_is_left_as_written(self) -> None:
        # The alias would lose its anchor; the others cannot be read at all.
        for header in ("type: &k M\nx: *k\n", "type: M\nx: [\n", "type: M\ntype: N\n"):
            assert edit_header(f"---\n{header}---\n", {"type": "P"}) is None, header
        assert read_header("type: M\nx: [\n").values == {}
        # Prose between two rules is body, not a header.
        prose = "---\nA sentence.\n---\nBody.\n"
        assert header_span(prose) is None
        # Published pages never showed it to anonymous readers.
        assert public_page_body(prose) == "Body.\n"


class TestScalars:
    def test_parses_legacy_json_escaped_unicode_scalars(self) -> None:
        markdown = "\n".join(
            [
                "---",
                r'tags: ["\ud55c\uae00\ud0dc\uadf8"]',
                r'aliases: ["\uacbd\ub85c\\docs"]',
                "---",
                "",
                "Body.",
            ]
        )

        parsed = parse_page_frontmatter(markdown)

        assert parsed.tags == ["한글태그"]
        assert parsed.aliases == ["경로\\docs"]
