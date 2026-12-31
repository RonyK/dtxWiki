"""Bounded, resumable presentation of a prepared Context combine candidate."""

import json
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal

from backend.schemas.page import ContextCombineDiff, ContextCombineDiffLine

_MAX_DIFF_ROWS = 60
_MAX_DIFF_BYTES = 24 * 1024
_MAX_FRAGMENT_BYTES = 1536
_CURSOR_JSON_RESERVE = 64
_MAX_EXACT_LINES = 2_000
_MAX_EXACT_LINE_PAIRS = 250_000
_MAX_EXACT_CODE_POINTS = 128_000
_MAX_ANCHOR_LINES = 50_000


@dataclass(frozen=True)
class _Range:
    side: Literal["before", "after"]
    start: int
    end: int


def _changed_ranges(before, after):
    shared = min(len(before), len(after))
    prefix = 0
    while prefix < shared and before[prefix] == after[prefix]:
        prefix += 1
    suffix = 0
    while suffix < shared - prefix and before[-suffix - 1] == after[-suffix - 1]:
        suffix += 1
    end_before, end_after = len(before) - suffix, len(after) - suffix
    before_count, after_count = end_before - prefix, end_after - prefix

    def ranges(i, j, k, end):
        if i < j:
            yield _Range("before", i, j)
        if k < end:
            yield _Range("after", k, end)

    # Pure insertion/deletion needs no matching, even when its range is large.
    if not before_count or not after_count:
        return "line", list(ranges(prefix, end_before, prefix, end_after))
    if (
        before_count + after_count <= _MAX_EXACT_LINES
        and before_count * after_count <= _MAX_EXACT_LINE_PAIRS
    ):
        left, right = before[prefix:end_before], after[prefix:end_after]
        if sum(map(len, left)) + sum(map(len, right)) <= _MAX_EXACT_CODE_POINTS:
            changed = []
            for tag, i, j, k, end in SequenceMatcher(
                None, left, right, autojunk=False
            ).get_opcodes():
                if tag != "equal":
                    changed.extend(
                        ranges(i + prefix, j + prefix, k + prefix, end + prefix)
                    )
            return "line", changed
    if before_count + after_count > _MAX_ANCHOR_LINES:
        return "range", list(ranges(prefix, end_before, prefix, end_after))

    def unique_positions(lines, end):
        positions = {}
        for position in range(prefix, end):
            text = lines[position]
            if text:
                positions[text] = -1 if text in positions else position
        return positions

    # Every anchor occurs once on both sides and matches exact text. Keep its
    # neighbors as ranges unless they have their own ordered matching anchors.
    left_positions = unique_positions(before, end_before)
    right_positions = unique_positions(after, end_after)
    changed = []
    left_start = right_start = prefix
    for text, left_index in left_positions.items():
        right_index = right_positions.get(text, -1)
        if left_index >= left_start and right_index >= right_start:
            changed.extend(ranges(left_start, left_index, right_start, right_index))
            left_start, right_start = left_index + 1, right_index + 1
    changed.extend(ranges(left_start, end_before, right_start, end_after))
    return "range", changed


def _read_cursor(cursor, ranges, bodies):
    if cursor is None:
        return 0, ranges[0].start if ranges else 0, 0
    try:
        version, *position = cursor.split(".")
        group, line, offset = map(int, position)
        current = ranges[group]
        if (
            version == "1"
            and group >= 0
            and current.start <= line < current.end
            and 0 <= offset < max(1, len(bodies[current.side][line]))
        ):
            return group, line, offset
    except (IndexError, ValueError):
        pass
    raise ValueError("invalid combine diff cursor")


def _json_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def _next_fragment(side, line, text, offset, budget):
    # Compute the actual encoded bound, including JSON escapes and UTF-8.
    row = {"side": side, "line": line + 1, "column": offset + 1, "text": ""}
    if _json_size(row) > budget:
        return None, 0, 0
    if not text:
        return row, 0, _json_size(row)
    low, high = 1, min(len(text) - offset, budget)
    fit = 0
    while low <= high:
        middle = (low + high) // 2
        row["text"] = text[offset : offset + middle]
        if _json_size(row) <= budget:
            fit = middle
            low = middle + 1
        else:
            high = middle - 1
    if not fit:
        return None, 0, 0
    row["text"] = text[offset : offset + fit]
    return row, fit, _json_size(row)


def build_combine_diff(
    before: str,
    after: str,
    *,
    cursor: str | None,
    result_hash: str | None,
    metadata_changes: list[str],
    references_changed: bool,
) -> ContextCombineDiff:
    """Page changed lines or the coarse changed ranges, leaving full bytes intact."""
    body_by_side = {
        "before": before.split("\n") if before else [],
        "after": after.split("\n") if after else [],
    }
    granularity, ranges = _changed_ranges(body_by_side["before"], body_by_side["after"])
    page = ContextCombineDiff(
        result_hash=result_hash,
        granularity=granularity,
        body_changed=bool(ranges),
        metadata_changes=metadata_changes,
        references_changed=references_changed,
        lines=[],
        next_cursor=None,
    )
    group, line, offset = _read_cursor(cursor, ranges, body_by_side)
    available = _MAX_DIFF_BYTES - _json_size(page.model_dump()) - _CURSOR_JSON_RESERVE
    while group < len(ranges) and len(page.lines) < _MAX_DIFF_ROWS:
        current = ranges[group]
        text = body_by_side[current.side][line]
        row, length, encoded = _next_fragment(
            current.side, line, text, offset, min(_MAX_FRAGMENT_BYTES, available - 1)
        )
        if row is None:
            break
        available -= encoded + 1
        page.lines.append(ContextCombineDiffLine.model_validate(row))
        offset += length
        if offset == len(text):
            offset = 0
            line += 1
            if line == current.end:
                group += 1
                if group < len(ranges):
                    line = ranges[group].start
    if group < len(ranges):
        page.next_cursor = f"1.{group}.{line}.{offset}"
    return page
