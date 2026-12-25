"""The YAML header of a Markdown document: where it is, what it says, one edit.

The header is the author's text. Reading never changes it, and an edit replaces
only the value it is asked to change, so comments, key order, quoting and keys
dtxWiki does not know stay as written. Every reader of the header boundary uses
:func:`header_end_line`; ``pageFrontmatter.ts`` follows the same rules.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import yaml

_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_BOM = "\ufeff"
_NEWLINE = re.compile(r"\r\n|\r|\n")
# What a browser's trim() removes. Pages are split the same way on both sides.
ECMASCRIPT_WHITESPACE = (
    "\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)
# `key:` at the start of a line. A `#` heading, a list item or a quote is prose.
_KEY_LINE = re.compile(
    r"""(?:(?:"[^"]*"|'[^']*')[ \t]*|[^\s#\-?>|*&!%@`\[\]{}"',].*?):(?:["""
    + re.escape(ECMASCRIPT_WHITESPACE)
    + r"""]|$)|\{"""
)
# `key: |` or `- >-`: the deeper lines below are text, whatever they say.
_BLOCK_SCALAR = re.compile(
    r"[:\-][ \t]+(?:[&!]\S*[ \t]+){0,2}[|>][-+0-9]{0,2}(?:[ \t]+#.*)?$"
)
_MAX_NODES = 20_000
_MAX_DEPTH = 64

_CORE_TAGS = {f"tag:yaml.org,2002:{name}" for name in ("null", "bool", "int", "float")}
_NULL = re.compile(r"~|null|Null|NULL|")
_BOOL = {"true": True, "True": True, "TRUE": True}
_BOOL |= {"false": False, "False": False, "FALSE": False}
_INT = re.compile(r"[-+]?[0-9]{1,300}|0o[0-7]{1,300}|0x[0-9a-fA-F]{1,300}")
_FLOAT = re.compile(r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]{1,3})?")
# Text every YAML reader takes as itself, also one that follows YAML 1.1.
_PLAIN = re.compile(r"[^\W\d_](?:[\w /.-]*[\w/.-])?")
_RESERVED = {"true", "false", "null", "yes", "no", "on", "off", "y", "n"}


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(ECMASCRIPT_WHITESPACE))


def header_end_line(lines: Iterable[str]) -> int | None:
    """0-based line that closes the header, or None when the page has none.

    A header opens on the first line with ``---``, closes at the next ``---`` or
    ``...`` that is not inside a block scalar, and holds at least one ``key:``
    line. Anything else, such as prose between two rules, is body.
    """
    # The indentation of the line that opened a block scalar.
    scalar: int | None = None
    has_key = has_content = False
    for index, line in enumerate(lines):
        text = line.strip(ECMASCRIPT_WHITESPACE)
        if index == 0:
            if text != "---":
                return None
            continue
        if not text or (scalar is not None and _indent(line) > scalar):
            continue
        scalar = None
        if text in {"---", "..."}:
            return index if has_key else None
        if text.startswith("#"):
            continue
        if _BLOCK_SCALAR.search(text):
            scalar = _indent(line)
        if not has_key:
            # A mapping may be indented as a whole, which its first line shows.
            has_key = _KEY_LINE.match(line if has_content else text) is not None
            has_content = True
    return None


def header_span(markdown: str) -> tuple[int, int, int] | None:
    """Offsets of the header text and of the text after its closing line."""
    starts = [0]

    def lines() -> Iterator[str]:
        for newline in _NEWLINE.finditer(markdown):
            line = markdown[starts[-1] : newline.start()]
            starts.append(newline.end())
            yield line
        last = markdown[starts[-1] :]
        starts.append(len(markdown))
        yield last

    end = header_end_line(lines())
    return None if end is None else (starts[1], starts[end], starts[end + 1])


@dataclass(frozen=True)
class HeaderItem:
    """One entry of a list value, as text and as written."""

    text: str | None
    start: int
    end: int


@dataclass(frozen=True)
class HeaderEntry:
    """One top-level key. Offsets count from the start of the header text."""

    key: str
    value: Any
    # The characters of a scalar value; None for a list or a mapping.
    text: str | None
    start: int
    value_start: int
    value_end: int
    # The entries of a list value; None when the value is not a list.
    items: tuple[HeaderItem, ...] | None = None
    block: bool = False


@dataclass(frozen=True)
class HeaderProblem:
    """Why a header has no values: its 1-based page row, a code and a detail."""

    row: int
    code: str
    detail: str


@dataclass(frozen=True)
class Header:
    entries: tuple[HeaderEntry, ...] = ()
    problem: HeaderProblem | None = None
    flow: bool = False

    def get(self, key: str) -> HeaderEntry | None:
        return next((entry for entry in self.entries if entry.key == key), None)

    @property
    def values(self) -> dict[str, Any]:
        return {entry.key: entry.value for entry in self.entries}


@dataclass(frozen=True)
class _Node:
    value: Any
    text: str | None
    start: int
    end: int
    size: int
    items: tuple[HeaderItem, ...] | None = None
    entries: tuple[tuple[_Node, _Node], ...] = ()
    block: bool = False
    is_mapping: bool = False


class _HeaderError(ValueError):
    def __init__(self, code: str, detail: str, index: int) -> None:
        super().__init__(detail)
        self.code, self.detail, self.index = code, detail, index


@lru_cache(maxsize=256)
def read_header(text: str) -> Header:
    """Read one header. The same text always gives the same (shared) result."""
    try:
        return _Reader(text).read()
    except _HeaderError as exc:
        problem = HeaderProblem(_row(text, exc.index), exc.code, exc.detail)
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        # A bracket or quote left open is noticed later than it is written.
        if exc.context and ("flow" in exc.context or "quoted" in exc.context):
            mark = exc.context_mark or mark
        problem = HeaderProblem(
            mark.line + 2 if mark else 2, "invalid", exc.problem or "invalid YAML"
        )
    except yaml.YAMLError:
        problem = HeaderProblem(2, "invalid", "invalid YAML")
    return Header(problem=problem)


def _row(text: str, index: int) -> int:
    return len(_NEWLINE.findall(text, 0, index)) + 2


class _Reader:
    """Compose YAML 1.2 core values together with their source ranges.

    PyYAML follows YAML 1.1 (``on`` is a boolean there) and its composed nodes
    lose where an alias was written, so values are built from its events.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.events = yaml.parse(text, Loader=_LOADER)
        self.anchors: dict[str, _Node] = {}

    def read(self) -> Header:
        document = self._next()
        while not isinstance(document, yaml.DocumentStartEvent):
            if isinstance(document, yaml.StreamEndEvent):
                raise _HeaderError("invalid", "expected key: value lines", 0)
            document = self._next()
        root = self._node(self._next(), 0)
        if not isinstance(self._next(), yaml.DocumentEndEvent) or not isinstance(
            self._next(), yaml.StreamEndEvent
        ):
            raise _HeaderError("invalid", "expected one document", root.end)
        if not root.is_mapping:
            raise _HeaderError("invalid", "expected key: value lines", root.start)
        if root.size > _MAX_NODES:
            raise _HeaderError("invalid", "too many values", 0)
        entries = tuple(
            HeaderEntry(
                key=_key(self.text, key),
                value=value.value,
                text=value.text,
                start=key.start,
                value_start=value.start,
                value_end=value.end,
                items=value.items,
                block=value.block,
            )
            for key, value in root.entries
        )
        return Header(entries, flow=not root.block)

    def _next(self) -> yaml.Event:
        return next(self.events)

    def _node(self, event: yaml.Event, depth: int) -> _Node:
        start = event.start_mark.index
        if depth > _MAX_DEPTH:
            raise _HeaderError("invalid", "nested too deeply", start)
        if isinstance(event, yaml.AliasEvent):
            target = self.anchors.get(event.anchor)
            if target is None:
                raise _HeaderError("invalid", f"unknown alias *{event.anchor}", start)
            return _Node(
                target.value,
                target.text,
                start,
                event.end_mark.index,
                target.size,
                items=target.items,
            )
        if isinstance(event, yaml.ScalarEvent):
            end = event.end_mark.index
            if event.style in {"|", ">"}:
                # The mark of a block scalar is past its trailing blank lines.
                end = start + len(self.text[start:end].rstrip())
            node = _Node(_core_value(event), event.value, start, end, 1)
        elif isinstance(event, yaml.SequenceStartEvent):
            node = self._sequence(event, depth)
        else:
            node = self._mapping(event, depth)
        if event.anchor:
            self.anchors[event.anchor] = node
        return node

    def _sequence(self, event: yaml.SequenceStartEvent, depth: int) -> _Node:
        nodes: list[_Node] = []
        while not isinstance(part := self._next(), yaml.SequenceEndEvent):
            nodes.append(self._node(part, depth + 1))
        start, block = event.start_mark.index, not event.flow_style
        return _Node(
            [node.value for node in nodes],
            None,
            start,
            nodes[-1].end if block and nodes else part.end_mark.index,
            1 + self._size(nodes, start),
            items=tuple(HeaderItem(n.text, n.start, n.end) for n in nodes),
            block=block,
        )

    def _mapping(self, event: yaml.MappingStartEvent, depth: int) -> _Node:
        entries: list[tuple[_Node, _Node]] = []
        values: dict[str, Any] = {}
        while not isinstance(part := self._next(), yaml.MappingEndEvent):
            key = self._node(part, depth + 1)
            value = self._node(self._next(), depth + 1)
            name = _key(self.text, key)
            if name in values:
                raise _HeaderError("duplicate", name, key.start)
            values[name] = value.value
            entries.append((key, value))
        start, block = event.start_mark.index, not event.flow_style
        return _Node(
            values,
            None,
            start,
            entries[-1][1].end if block and entries else part.end_mark.index,
            1 + self._size([node for pair in entries for node in pair], start),
            entries=tuple(entries),
            block=block,
            is_mapping=True,
        )

    def _size(self, nodes: Sequence[_Node], start: int) -> int:
        # Aliases repeat a value in the result: count what they expand to.
        size = sum(node.size for node in nodes)
        if size > _MAX_NODES:
            raise _HeaderError("invalid", "too many values", start)
        return size


def _key(text: str, node: _Node) -> str:
    return node.text if node.text is not None else text[node.start : node.end]


def _core_value(event: yaml.ScalarEvent) -> Any:
    value: str = event.value
    if not event.implicit[0] and event.tag not in _CORE_TAGS:
        return value  # quoted, a block scalar or another explicit tag
    if _NULL.fullmatch(value):
        return None
    if value in _BOOL:
        return _BOOL[value]
    if _INT.fullmatch(value):
        return int(value, 0) if value[:2] in {"0o", "0x"} else int(value)
    if _FLOAT.fullmatch(value):
        number = float(value)
        return number if abs(number) != float("inf") else value
    return value


def render_scalar(text: str) -> str:
    if _PLAIN.fullmatch(text) and text.lower() not in _RESERVED:
        return text
    return json.dumps(text, ensure_ascii=False)


def render_value(value: str | Sequence[str]) -> str:
    if isinstance(value, str):
        return render_scalar(value)
    return f"[{', '.join(render_scalar(item) for item in value)}]"


def edit_header(markdown: str, changes: Mapping[str, str | list[str]]) -> str | None:
    """Give keys new values and leave every other character as written.

    Returns None when that cannot be done without changing something else, for
    example in an unreadable header or when another value repeats the edited
    one through an alias.
    """
    if not changes:
        return markdown
    span = header_span(markdown)
    if span is None:
        bom = _BOM if markdown.startswith(_BOM) else ""
        rows = [f"{key}: {render_value(value)}" for key, value in changes.items()]
        return bom + "\n".join(["---", *rows, "---", ""]) + markdown[len(bom) :]
    start, end, _body = span
    text = markdown[start:end]
    header = read_header(text)
    if header.problem is not None:
        return None
    edited = text
    added: list[str] = []
    replacements: list[tuple[int, int, str]] = []
    for key, value in changes.items():
        entry = header.get(key)
        if entry is None:
            added.append(f"{key}: {render_value(value)}")
        else:
            replacement = _replacement(text, entry, value)
            if replacement is None:
                return None
            replacements.append(replacement)
    for first, last, new in sorted(replacements, reverse=True):
        edited = edited[:first] + new + edited[last:]
    if added and header.flow:
        brace = edited.index("{") + 1
        separator = ", " if header.entries else ""
        edited = edited[:brace] + ", ".join(added) + separator + edited[brace:]
    elif added:
        newline = markdown[markdown.index("---") + 3 : start].lstrip(
            ECMASCRIPT_WHITESPACE.replace("\n", "").replace("\r", "")
        )
        # A mapping indented as a whole takes its new keys at the same depth.
        first_key = header.entries[0].start if header.entries else 0
        lead = text[_line_start(text, first_key) : first_key]
        edited = "".join(lead + row + newline for row in added) + edited
    after = read_header(edited)
    if after.problem is not None or header_span(
        markdown[:start] + edited + markdown[end:]
    ) != (start, start + len(edited), start + len(edited) + _body - end):
        return None
    for key, value in header.values.items():
        if key not in changes and not _same(after.values.get(key), value):
            return None
    if len(after.entries) != len(header.entries) + len(added):
        return None
    for key, value in changes.items():
        entry = after.get(key)
        if entry is None:
            return None
        if isinstance(value, str):
            if entry.value != value:
                return None
        elif [item.text for item in entry.items or ()] != list(value):
            return None
    return markdown[:start] + edited + markdown[end:]


def _same(left: Any, right: Any) -> bool:
    return json.dumps(left) == json.dumps(right)


def _replacement(
    text: str, entry: HeaderEntry, value: str | list[str]
) -> tuple[int, int, str] | None:
    if isinstance(value, str):
        # A value the author quoted stays quoted.
        old = text[entry.value_start : entry.value_end]
        quoted = old.startswith(('"', "'"))
        new = json.dumps(value, ensure_ascii=False) if quoted else render_scalar(value)
        # A block scalar's own comment sits inside the replaced range.
        if comment := re.match(r"[|>][-+0-9]*([ \t]+#[^\r\n]*)", old):
            new += comment[1]
    elif entry.block and entry.items:
        return _block_list(text, entry, value)
    elif _has_inner_comment(text, entry):
        return None
    else:
        new = f"[{', '.join(_items(text, entry, value))}]"
    if entry.value_start and text[entry.value_start - 1] == ":":
        new = " " + new
    return entry.value_start, entry.value_end, new


def _block_list(
    text: str, entry: HeaderEntry, value: Sequence[str]
) -> tuple[int, int, str]:
    """One entry per line: an entry that stays keeps its lines, and the comment
    lines between entries stay whichever entries go."""
    items = entry.items or ()
    starts = [_line_start(text, item.start) for item in items]
    last = _NEWLINE.search(text, entry.value_end)
    stop = last.start() if last else len(text)
    newline = _NEWLINE.search(text)
    separator = newline[0] if newline else "\n"
    written: dict[str | None, str] = {}
    comments = ""
    for item, start, end in zip(items, starts, [*starts[1:], stop], strict=True):
        own = _NEWLINE.search(text, item.end)
        split = min(own.end(), end) if own else end
        after = text[split:end].rstrip("\r\n")
        if item.text in value and item.text not in written:
            line = text[start:split].rstrip("\r\n")
            if not line.lstrip(" \t").startswith("- "):
                line = f"- {render_scalar(item.text)}"
            written[item.text] = comments + line + (separator + after if after else "")
            comments = ""
        elif after:
            comments += after + separator
    first = starts[0]
    indent = text[first : first + len(text[first:]) - len(text[first:].lstrip(" \t"))]
    lines = [
        written.get(item) or f"{indent}- {render_scalar(item)}" for item in value
    ] or [f"{indent or '  '}[]"]
    if comments:
        lines.append(comments.rstrip("\r\n"))
    return first, stop, separator.join(lines)


def _has_inner_comment(text: str, entry: HeaderEntry) -> bool:
    """A comment between the entries of a list written in brackets."""
    items = entry.items or ()
    ends = [entry.value_start, *(item.end for item in items)]
    starts = [*(item.start for item in items), entry.value_end]
    return any(
        "#" in text[end:start] for end, start in zip(ends, starts, strict=True) if items
    )


def _line_start(text: str, index: int) -> int:
    return max(text.rfind("\n", 0, index), text.rfind("\r", 0, index)) + 1


def _items(text: str, entry: HeaderEntry, value: Sequence[str]) -> list[str]:
    """Entries that stay keep their own spelling."""
    written = {
        item.text: text[item.start : item.end]
        for item in entry.items or ()
        if item.text is not None
    }
    return [
        written[item]
        if item in written and not _NEWLINE.search(written[item])
        else render_scalar(item)
        for item in value
    ]
