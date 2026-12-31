import os
from time import perf_counter

import pytest

import backend.services.context.editing as context_editing_module
import backend.utils.block_identity as block_identity_module
from backend.schemas.context_edit import (
    DeleteBlockOperation,
    InsertAfterOperation,
    InsertRowOperation,
    ReplaceBlockOperation,
    ReplaceTextOperation,
)
from backend.schemas.page import BODY_MD_MAX_LENGTH
from backend.services.context.editing import (
    ContextEditError,
    EditResolutionContext,
    apply_operations,
    apply_operations_with_block_map,
    block_operation_provenance,
)
from backend.utils.block_identity import compute_block_map_with_ids
from backend.utils.block_map import compute_blocks
from backend.utils.markdown_outline import parse_outline

pytestmark = pytest.mark.unit


def _seed(body: str) -> list[dict]:
    return compute_block_map_with_ids(
        body, previous_body_md=None, previous_block_map=None
    )


def _block(block_map: list[dict], kind: str) -> dict:
    return next(entry for entry in block_map if entry["kind"] == kind)


def _apply_and_check_map(body, block_map, op):
    applied = apply_operations_with_block_map(
        body, None, [op], block_map=block_map, identity_seed="equivalence"
    )
    assert applied.predicted_block_map is not None
    assert applied.predicted_block_map.value == compute_block_map_with_ids(
        applied.body,
        previous_body_md=body,
        previous_block_map=block_map,
        operation_provenance=block_operation_provenance(applied.edits),
        identity_seed="equivalence",
    )
    return applied.body


@pytest.mark.parametrize(
    "body",
    [
        "---\ntitle: Demo\n---\n\n# Heading\n\nparagraph\n",
        "# Heading\r\rparagraph\r\r- one\r- two",
        "| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n",
        "- first\n\n  continuation\n\n- second\n\nlast\n",
    ],
)
def test_gap_hash_fast_path_reconstructs_parser_coordinates_without_parsing(body):
    block_map = _seed(body)
    context = EditResolutionContext(body=body, block_map=block_map)

    fast = context._fast_blocks_from_map()

    assert fast == compute_blocks(body)


def test_replace_block_swaps_content_and_keeps_the_rest_untouched():
    body = "# Root\n\n## Child\n\nfirst\n\nsecond\n"
    block_map = _seed(body)
    target = _block(block_map, "p")

    op = ReplaceBlockOperation(
        op="replace_block",
        block=target["id"],
        expected=target["hash"],
        content="edited",
    )
    new_body = _apply_and_check_map(body, block_map, op)

    assert new_body == "# Root\n\n## Child\n\nedited\n\nsecond\n"


def test_replace_block_rejects_an_unknown_block_id():
    body = "# Title\n\nfirst\n"
    block_map = _seed(body)

    op = ReplaceBlockOperation(
        op="replace_block", block="b_doesnotexist", expected="0" * 64, content="edited"
    )
    with pytest.raises(ContextEditError) as excinfo:
        apply_operations(body, None, [op], block_map=block_map)
    assert excinfo.value.error_code == "block_not_found"


def test_insert_after_adds_a_new_top_level_block():
    body = "# Title\n\nfirst\n\nsecond\n"
    block_map = _seed(body)
    target = _block(block_map, "p")  # "first"

    op = InsertAfterOperation(
        op="insert_after",
        block=target["id"],
        expected=target["hash"],
        content="inserted",
    )
    new_body = _apply_and_check_map(body, block_map, op)

    assert new_body == "# Title\n\nfirst\n\ninserted\n\nsecond\n"


def test_insert_after_the_last_block_appends_at_document_end():
    body = "# Title\n\nfirst\n"
    block_map = _seed(body)
    target = _block(block_map, "p")

    op = InsertAfterOperation(
        op="insert_after", block=target["id"], expected=target["hash"], content="second"
    )
    new_body, _ = apply_operations(body, None, [op], block_map=block_map)

    assert new_body == "# Title\n\nfirst\n\nsecond\n"


def test_delete_block_removes_exactly_the_target():
    body = "# Title\n\nfirst\n\nsecond\n"
    block_map = _seed(body)
    target = _block(block_map, "p")  # "first"

    op = DeleteBlockOperation(
        op="delete_block", block=target["id"], expected=target["hash"]
    )
    new_body = _apply_and_check_map(body, block_map, op)

    assert "first" not in new_body
    assert "second" in new_body
    assert "# Title" in new_body


def test_insert_row_adds_a_new_row_after_the_target():
    body = "# Root\n\n| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n\nend\n"
    block_map = _seed(body)
    table = _block(block_map, "table")
    first_row = table["rows"][0]

    op = InsertRowOperation(
        op="insert_row",
        row=first_row["id"],
        expected=first_row["hash"],
        content="| 9 | 9 |",
    )
    new_body = _apply_and_check_map(body, block_map, op)

    assert new_body == (
        "# Root\n\n| a | b |\n|---|---|\n| 1 | 2 |\n| 9 | 9 |\n| 3 | 4 |\n\nend\n"
    )


def test_insert_row_rejects_an_unknown_row_id():
    body = "| a | b |\n|---|---|\n| 1 | 2 |\n"
    block_map = _seed(body)

    op = InsertRowOperation(
        op="insert_row", row="r_doesnotexist", expected="0" * 64, content="| 3 | 4 |"
    )
    with pytest.raises(ContextEditError) as excinfo:
        apply_operations(body, None, [op], block_map=block_map)
    assert excinfo.value.error_code == "row_not_found"


def test_replace_block_rejects_content_that_expands_to_multiple_blocks():
    body = "# Title\n\nfirst\n"
    block_map = _seed(body)
    target = _block(block_map, "p")
    op = ReplaceBlockOperation(
        op="replace_block",
        block=target["id"],
        expected=target["hash"],
        content="one\n\ntwo",
    )

    with pytest.raises(ContextEditError) as excinfo:
        apply_operations(body, None, [op], block_map=block_map)

    assert excinfo.value.error_code == "operation_unsupported"


def test_insert_row_rejects_content_that_expands_to_multiple_rows():
    body = "| a | b |\n|---|---|\n| 1 | 2 |\n"
    block_map = _seed(body)
    target = _block(block_map, "table")["rows"][0]
    op = InsertRowOperation(
        op="insert_row",
        row=target["id"],
        expected=target["hash"],
        content="| 3 | 4 |\n| 5 | 6 |",
    )

    with pytest.raises(ContextEditError) as excinfo:
        apply_operations(body, None, [op], block_map=block_map)

    assert excinfo.value.error_code == "operation_unsupported"


def test_block_operation_preserves_bare_cr_coordinates_and_newline_style():
    body = "# Title\r\rfirst\r\rsecond"
    block_map = _seed(body)
    target = _block(block_map, "p")
    op = ReplaceBlockOperation(
        op="replace_block",
        block=target["id"],
        expected=target["hash"],
        content="edited",
    )

    new_body, _ = apply_operations(body, None, [op], block_map=block_map)

    assert new_body == "# Title\r\redited\r\rsecond"


def test_one_megabyte_twenty_op_prefix_map_benchmark_beats_full_reparse_by_work(
    monkeypatch,
    record_property,
    request,
):
    """Pin §13.6's two paths to deterministic parser-work measurements."""

    enforce_latency_budget = os.environ.get("DTXWIKI_TEST_BENCHMARKS") == "1"
    if enforce_latency_budget and hasattr(request.config, "workerinput"):
        pytest.fail(
            "DTXWIKI_TEST_BENCHMARKS=1 under pytest-xdist: run wall-clock "
            "budgets serially with `make test-backend-benchmarks`",
            pytrace=False,
        )

    blocks = [f"block-{index} " + ("x" * 180) for index in range(5_000)]
    body = "\n\n".join(blocks)
    body += "x" * (BODY_MD_MAX_LENGTH - len(body) - 5_000)
    block_map = _seed(body)
    operations = [
        InsertAfterOperation(
            op="insert_after",
            block=block_map[index]["id"],
            expected=block_map[index]["hash"],
            content=f"inserted-{index}",
        )
        for index in range(100, 4_100, 200)
    ]

    prefix_parser_inputs: list[int] = []
    prefix_map_inputs: list[int] = []
    authoritative_parser_inputs: list[int] = []
    real_compute_blocks = block_identity_module.compute_blocks
    real_blocks_from_map = context_editing_module.blocks_from_persisted_map

    def count_prefix_parse(source: str):
        prefix_parser_inputs.append(len(source))
        return real_compute_blocks(source)

    def count_map_analysis(source: str, stored_map: list[dict]):
        prefix_map_inputs.append(len(source))
        return real_blocks_from_map(source, stored_map)

    monkeypatch.setattr(block_identity_module, "compute_blocks", count_prefix_parse)
    monkeypatch.setattr(
        context_editing_module,
        "blocks_from_persisted_map",
        count_map_analysis,
    )
    prefix_started = perf_counter()
    applied = apply_operations_with_block_map(
        body,
        None,
        operations,
        block_map=block_map,
        identity_seed="comparative-benchmark",
    )
    prefix_elapsed = perf_counter() - prefix_started
    assert applied.predicted_block_map is not None

    def count_authoritative_parse(source: str):
        authoritative_parser_inputs.append(len(source))
        return real_compute_blocks(source)

    monkeypatch.setattr(
        block_identity_module,
        "compute_blocks",
        count_authoritative_parse,
    )
    authoritative_started = perf_counter()
    authoritative = compute_block_map_with_ids(
        applied.body,
        previous_body_md=body,
        previous_block_map=block_map,
        operation_provenance=block_operation_provenance(applied.edits),
        identity_seed="comparative-benchmark",
    )
    authoritative_elapsed = perf_counter() - authoritative_started

    assert applied.predicted_block_map.value == authoritative
    assert prefix_map_inputs == [len(body)]
    assert max(prefix_parser_inputs) < 2_000
    assert sum(prefix_parser_inputs) < 20_000
    assert sum(authoritative_parser_inputs) > 1_900_000
    # Ordinary runs prove parser work even when other workers share the CPU.
    # The same fixture's latency budgets belong to the explicit serial lane.
    if enforce_latency_budget:
        assert prefix_elapsed < 3.0
        assert authoritative_elapsed < 10.0

    record_property("latency_budget_enforced", enforce_latency_budget)
    record_property("fixture_chars", len(body))
    record_property("operation_count", len(operations))
    record_property("prefix_map_analysis_calls", len(prefix_map_inputs))
    record_property("prefix_local_parse_calls", len(prefix_parser_inputs))
    record_property("prefix_local_parse_chars", sum(prefix_parser_inputs))
    record_property(
        "authoritative_full_parse_calls",
        len(authoritative_parser_inputs),
    )
    record_property(
        "authoritative_full_parse_chars",
        sum(authoritative_parser_inputs),
    )
    record_property("prefix_elapsed_ms", round(prefix_elapsed * 1_000, 3))
    record_property(
        "authoritative_elapsed_ms",
        round(authoritative_elapsed * 1_000, 3),
    )


def test_replace_block_is_isolated_from_a_directly_adjacent_neighbor():
    """A heading can be followed on the very next line by a paragraph. A
    paragraph written in its place would lazily absorb that neighbour, so the
    replacement is padded with the blank line that keeps both blocks."""

    body = "# Heading\nparagraph\n"
    block_map = _seed(body)
    heading = _block(block_map, "h1")
    operation = ReplaceBlockOperation(
        op="replace_block",
        block=heading["id"],
        expected=heading["hash"],
        content="replacement paragraph",
    )

    result, _edits = apply_operations(body, None, [operation], block_map=block_map)

    assert result == "replacement paragraph\n\nparagraph\n"
    assert [block.kind for block in compute_blocks(result)] == ["p", "p"]


def test_replace_block_that_reparses_a_neighbor_is_a_reflow_error():
    """Padding cannot help when the new block claims what follows it: a list
    item takes the indented block after it as a continuation."""

    body = "Para\n\n    indented code\n"
    block_map = _seed(body)
    paragraph = _block(block_map, "p")
    operation = ReplaceBlockOperation(
        op="replace_block",
        block=paragraph["id"],
        expected=paragraph["hash"],
        content="- item",
    )

    with pytest.raises(ContextEditError) as excinfo:
        apply_operations(body, None, [operation], block_map=block_map)

    assert excinfo.value.error_code == "block_reflow"
    assert excinfo.value.details


def test_block_operations_reject_mixed_address_types_and_overlapping_targets():
    body = "# Title\n\nfirst\n"
    block_map = _seed(body)
    target = _block(block_map, "p")
    replace_block = ReplaceBlockOperation(
        op="replace_block",
        block=target["id"],
        expected=target["hash"],
        content="edited",
    )

    with pytest.raises(ContextEditError) as mixed:
        apply_operations(
            body,
            parse_outline(body),
            [
                replace_block,
                ReplaceTextOperation(
                    op="replace_text",
                    old_text="Title",
                    new_text="Heading",
                ),
            ],
            block_map=block_map,
        )
    assert mixed.value.error_code == "operation_unsupported"

    with pytest.raises(ContextEditError) as overlapping:
        apply_operations(
            body,
            parse_outline(body),
            [replace_block, replace_block],
            block_map=block_map,
        )
    assert overlapping.value.error_code == "operations_overlap"


def test_two_touching_replaced_blocks_share_one_separator():
    """Each replace_block pads itself against its original neighbours, so a
    batch that replaces two blocks which touch must not leave two blank lines
    at their seam."""

    body = "# Title\nText right under the heading.\n\nTail paragraph."
    block_map = _seed(body)
    first, second = block_map[0], block_map[1]
    operations = [
        ReplaceBlockOperation(
            op="replace_block",
            block=first["id"],
            expected=first["hash"],
            content="Plain paragraph now.",
        ),
        ReplaceBlockOperation(
            op="replace_block",
            block=second["id"],
            expected=second["hash"],
            content="Second paragraph now.",
        ),
    ]

    result, _edits = apply_operations(body, None, operations, block_map=block_map)

    assert result == (
        "Plain paragraph now.\n\nSecond paragraph now.\n\nTail paragraph."
    )
