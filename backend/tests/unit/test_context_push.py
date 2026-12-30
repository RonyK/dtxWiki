import pytest

from backend.schemas.context_edit import (
    DeleteBlockOperation,
    InsertAfterOperation,
    InsertRowOperation,
    ReplaceBlockOperation,
)
from backend.services.context.push import (
    changed_ids_between_maps,
    hash_map,
    target_ids_for_operations,
)
from backend.utils.block_identity import compute_block_map_with_ids

pytestmark = pytest.mark.unit


def test_changed_ids_distinguish_hard_breaks_from_equivalent_markdown():
    base_body = "caf\u00e9\ncontinued\n\nbeta\n"
    head_body = "caf\u00e9  \ncontinued\n\nbeta\n"
    base_map = compute_block_map_with_ids(
        base_body, previous_body_md=None, previous_block_map=None
    )
    head_map = compute_block_map_with_ids(
        head_body, previous_body_md=base_body, previous_block_map=base_map
    )
    target = base_map[0]
    assert head_map[0]["hash"] == target["hash"]
    assert changed_ids_between_maps(
        base_map, head_map, base_body_md=base_body, candidate_body_md=head_body
    ) == frozenset({target["id"]})

    equivalent_body = "cafe\u0301\r\ncontinued\r\n\r\nbeta\r\n"
    equivalent_map = compute_block_map_with_ids(
        equivalent_body, previous_body_md=base_body, previous_block_map=base_map
    )
    assert not changed_ids_between_maps(
        base_map,
        equivalent_map,
        base_body_md=base_body,
        candidate_body_md=equivalent_body,
    )


def test_target_ids_for_operations_collects_block_and_row_ids():
    ops = [
        ReplaceBlockOperation(
            op="replace_block", block="b_1", expected="0" * 64, content="y"
        ),
        InsertAfterOperation(
            op="insert_after", block="b_2", expected="0" * 64, content="y"
        ),
        DeleteBlockOperation(op="delete_block", block="b_3", expected="0" * 64),
        InsertRowOperation(
            op="insert_row", row="r_1", expected="0" * 64, content="| a |"
        ),
    ]
    assert target_ids_for_operations(ops) == frozenset({"b_1", "b_2", "b_3", "r_1"})


def test_hash_map_includes_both_block_and_row_ids():
    block_map = [
        {
            "id": "b_1",
            "kind": "table",
            "hash": "th",
            "lines": 3,
            "rows": [{"id": "r_1", "hash": "rh1"}, {"id": "r_2", "hash": "rh2"}],
        }
    ]
    assert hash_map(block_map) == {"b_1": "th", "r_1": "rh1", "r_2": "rh2"}
