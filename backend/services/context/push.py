"""Block and row addressing shared by Context edits and stale-page warnings."""

from __future__ import annotations

from backend.schemas.context_edit import (
    DeleteBlockOperation,
    EditOperation,
    InsertAfterOperation,
    InsertRowOperation,
    ReplaceBlockOperation,
)
from backend.utils.block_map import compute_blocks
from backend.utils.content_hash import same_authored_markdown
from backend.utils.markdown_parser import parse_markdown


def target_ids_for_operations(operations: list[EditOperation]) -> frozenset[str] | None:
    """The block/row ids `operations` names, or None if any operation
    cannot be addressed at that granularity."""
    ids: set[str] = set()
    for op in operations:
        if isinstance(
            op, (ReplaceBlockOperation, InsertAfterOperation, DeleteBlockOperation)
        ):
            ids.add(op.block)
        elif isinstance(op, InsertRowOperation):
            ids.add(op.row)
        else:
            return None
    return frozenset(ids)


def hash_map(block_map: list[dict]) -> dict[str, str]:
    """id -> hash for every block AND every table row in one block map --
    the unified space `target_ids_for_operations` addresses into."""
    hashes: dict[str, str] = {}
    for entry in block_map:
        hashes[entry["id"]] = entry["hash"]
        for row in entry.get("rows") or ():
            hashes[row["id"]] = row["hash"]
    return hashes


def changed_ids_between_maps(
    base_block_map: list[dict],
    candidate_block_map: list[dict],
    *,
    base_body_md: str | None = None,
    candidate_body_md: str | None = None,
) -> frozenset[str]:
    """Supplement map deltas with authored text when both bodies are available.

    The persisted hash deliberately ignores trailing spaces. Authored text
    distinguishes Markdown hard breaks while retaining NFC/newline equivalence.
    """
    base_hashes = hash_map(base_block_map)
    candidate_hashes = hash_map(candidate_block_map)
    changed = {
        target_id
        for target_id in base_hashes.keys() | candidate_hashes.keys()
        if base_hashes.get(target_id) != candidate_hashes.get(target_id)
    }
    if (
        base_body_md is not None
        and candidate_body_md is not None
        and not same_authored_markdown(base_body_md, candidate_body_md)
    ):
        base_text = _text_by_id(base_body_md, base_block_map)
        candidate_text = _text_by_id(candidate_body_md, candidate_block_map)
        for target_id in base_hashes.keys() & candidate_hashes.keys():
            before, after = base_text.get(target_id), candidate_text.get(target_id)
            if (
                before is None
                or after is None
                or before[0] != after[0]
                or not same_authored_markdown(before[3], after[3])
            ):
                changed.add(target_id)
    return frozenset(changed)


def _text_by_id(
    body_md: str, block_map: list[dict]
) -> dict[str, tuple[str, int, int, str]]:
    """id -> (kind, 1-indexed line_start, 1-indexed line_end, raw text) for
    every block AND row `body_md`/`block_map` together describe. Line span
    and text are computed fresh (never persisted -- section 2.1), the same
    way read_structure_map does; row entries reuse their parent table's
    span (a row has no line span of its own worth reporting separately)."""
    lookup: dict[str, tuple[str, int, int, str]] = {}
    fresh_blocks = compute_blocks(body_md)
    if len(fresh_blocks) != len(block_map):
        return lookup
    parsed = parse_markdown(body_md)
    for stored, fresh in zip(block_map, fresh_blocks, strict=True):
        line_start, line_end = fresh.line_start + 1, fresh.line_end + 1
        char_start = parsed.char_offset(fresh.line_start)
        last_line_index = max(fresh.line_start, fresh.line_end - 1)
        char_end = parsed.lines[last_line_index].content_char_end
        text = body_md[char_start:char_end]
        lookup[stored["id"]] = (stored["kind"], line_start, line_end, text)
        for row_index, row in enumerate(stored.get("rows") or ()):
            # Persisted table rows are exactly the tbody rows, in source
            # order. Report the row itself rather than duplicating the whole
            # parent table in every row-level conflict.
            row_line = fresh.line_start + 2 + row_index
            row_text = (
                parsed.lines[row_line].text if row_line < fresh.line_end else text
            )
            lookup[row["id"]] = (
                "table_row",
                row_line + 1 if row_line < fresh.line_end else line_start,
                row_line + 1 if row_line < fresh.line_end else line_end,
                row_text,
            )
    return lookup
