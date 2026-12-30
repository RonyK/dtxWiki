"""The YAML header of a Markdown document: where it is, what it says, one edit.

The header is the author's text. Reading never changes it, and a value that is
not YAML costs only itself: it reads as the text it is, and every other key
stays readable and editable. An edit writes the named keys anew and leaves the
lines of every other key, all comments and the key order alone; a header in an
unusual form first gets one key per line. Every reader of the header boundary
uses :func:`header_end_line`. ``pageFrontmatter.ts`` follows the same rules;
``header_edits.json`` holds both to the same results.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any

import yaml

_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
# JSON writes an emoji as two escapes, which only the Python loader takes.
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F]")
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
    r"(?:[&!]\S*[ \t]+)*"
    r"""(?:(?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*')[ \t]*"""
    r"""|(?:[^\s#\-?>|*&!%@`\[\]{}"',]|[-?](?=\S)).*?):(?:["""
    + re.escape(ECMASCRIPT_WHITESPACE)
    + r"""]|$)|\{|\?[ \t]"""
)
# `tags:[a]` is not YAML, but it is meant as a key and must not become body text.
_BARE_KEY_LINE = re.compile(
    r"""(?:"[^"]*"|'[^']*'|[^\s\d:"'#>|*&!%@`\[\]{},?\-][^\s:]*)[ \t]*:(?!//)"""
)
# `key: |` or `- >-`: the deeper lines below are text, whatever they say.
_BLOCK_SCALAR = re.compile(
    r"[:\-][ \t]+(?:[&!]\S*[ \t]+){0,2}[|>][-+0-9]{0,2}(?:[ \t]+#.*)?$"
)
_COMMENT = re.compile(r"#[^\r\n]*")
_OWN_COMMENT = re.compile(r"(?<=\n)[ \t]*#[^\r\n]*")
_FIRST_COMMENT = re.compile(r"[ \t]+#[^\r\n]*")
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n|$)")
_LABEL = re.compile(r"""\s*(?:"[^"]*"|'[^']*')\s*(?=,|$)|[^,]+""")
_BLOCK_INDICATOR = re.compile(r"[|>][-+0-9]*[ \t]*")
# YAML takes no longer key in front of a colon.
_MAX_KEY = 1000
_MAX_NODES = 20_000
# What aliases may add in any header, however short.
_ALIAS_ROOM = 10_000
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
    ``...`` that is not inside a block scalar, and holds a ``key:`` line or
    comments alone. Anything else, such as prose between two rules, is body.
    """
    # The indentation of the line that opened a block scalar.
    scalar: int | None = None
    has_key = has_content = has_comment = False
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
            is_header = has_key or (has_comment and not has_content)
            return index if is_header else None
        if text.startswith("#"):
            has_comment = True
            continue
        if _BLOCK_SCALAR.search(text):
            scalar = _indent(line)
        if not has_key:
            # A mapping may be indented as a whole, which its first line shows.
            key_line = line if has_content else text
            has_key = bool(_KEY_LINE.match(key_line) or _BARE_KEY_LINE.match(key_line))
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

    # None for null, and for a value that takes several lines.
    text: str | None
    start: int
    end: int
    # A list or a mapping, other than `a: b` in one line.
    nested: bool = False


@dataclass(frozen=True)
class HeaderEntry:
    """One top-level key. Offsets count from the start of the header text."""

    key: str
    # What stands before the colon in plain form: `key`, or `? key` and a new
    # line for a key that is a list or too long for one line.
    name: str
    value: Any
    # The characters of a scalar value; None for a list or a mapping.
    text: str | None
    start: int
    key_end: int
    value_start: int
    value_end: int
    # The entries of a list value; None when the value is not a list.
    items: tuple[HeaderItem, ...] | None = None
    block: bool = False
    # An unquoted or broken value as written.
    raw: str | None = None
    # The value is not YAML and was read as text.
    broken: bool = False
    # The value as text, a list or a mapping in one line. Cut where aliases
    # repeat too much. Only read_header_lines() fills it.
    line: str = ""


@dataclass(frozen=True)
class HeaderProblem:
    """What is not YAML in a header: its 1-based page row, a code and a detail."""

    row: int
    code: str
    detail: str


@dataclass(frozen=True)
class Header:
    entries: tuple[HeaderEntry, ...] = ()
    problem: HeaderProblem | None = None
    flow: bool = False
    # A value has an anchor, so that another key can repeat it.
    anchored: bool = False
    # The header with the characters of broken values replaced, so that YAML
    # can read it; every offset is the same.
    yaml: str = ""

    def get(self, key: str) -> HeaderEntry | None:
        """The entry of a key; the last one counts when it is written twice."""
        found = (entry for entry in reversed(self.entries) if entry.key == key)
        return next(found, None)

    @property
    def unreadable(self) -> bool:
        """Nothing could be read, not even key by key."""
        return self.problem is not None and not self.entries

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
    parts: tuple[_Node, ...] = ()
    is_alias: bool = False
    block: bool = False
    is_mapping: bool = False
    plain: bool = False


class _HeaderError(ValueError):
    def __init__(self, code: str, detail: str, index: int) -> None:
        super().__init__(detail)
        self.code, self.detail, self.index = code, detail, index


@lru_cache(maxsize=256)
def read_header(text: str) -> Header:
    """Read one header. The same text always gives the same (shared) result."""
    return _read_or_recover(text)


def read_header_lines(text: str) -> Header:
    """Read one header with ``HeaderEntry.line``, for search and for models.

    Apart from read_header(), which every use of a page goes through: these
    texts can be several times the header, so they are not made or kept there.
    """
    return _read_or_recover(text, lines=True)


def _read_or_recover(text: str, *, lines: bool = False) -> Header:
    header = _read(text, text, lines=lines)
    if header.problem is None or header.entries:
        return header
    masked = _mask(text)
    recovered = _read(masked, text, lines=lines)
    return replace(recovered, problem=header.problem) if recovered.entries else header


def _read(readable: str, text: str, *, lines: bool) -> Header:
    try:
        return _Reader(readable, text, lines=lines).read()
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


def _mask(text: str) -> str:
    """The text with every value that is not YAML by itself made plain text."""
    lines = [match for match in _LINE.finditer(text) if match[0]]
    content = [
        line
        for line in lines
        if (words := line[0].strip(ECMASCRIPT_WHITESPACE)) and words[0] != "#"
    ]
    indent = _indent(content[0][0]) if content else 0
    masked = list(text)
    # Where each key starts, where its colon is (0 for `? key`) and its line.
    keys: list[tuple[int, int, int]] = []
    stray = False
    for row, line in enumerate(content):
        start = line.start() + _indent(line[0])
        rest = line[0].rstrip("\r\n")[_indent(line[0]) :]
        if _indent(line[0]) > indent or (keys and re.match(r"[-:](?:\s|$)", rest)):
            if stray:
                masked[start] = "#"
            continue
        stray = False
        key = _KEY_LINE.match(rest)
        if re.match(r"\?(?:\s|$)", rest):
            keys.append((start, 0, row))
        elif key and _indent(line[0]) == indent and rest[0] != "{":
            colon = start + key.end() - (key[0][-1] != ":") - 1
            keys.append((start, colon, row))
        else:
            masked[start] = "#"  # belongs to no key
            stray = True
    anchors: dict[str, _Node] = {}
    for index, (start, colon, row) in enumerate(keys):
        last_key = index + 1 == len(keys)
        end = len(text) if last_key else keys[index + 1][0] - indent
        try:
            reader = _Reader("".join(masked[start - indent : end]), anchors=anchors)
            if len(reader.read().entries) == 1:
                continue
        except (yaml.YAMLError, _HeaderError):
            pass
        if not colon:
            for line in content[row : None if last_key else keys[index + 1][2]]:
                masked[line.start() + _indent(line[0])] = "#"
            continue
        value = "".join(masked[colon + 1 : end])
        while (last := value.rstrip().rfind("\n")) >= 0:
            # Comments and stray lines below the value are not part of it.
            if not value[last:].lstrip().startswith("#"):
                break
            value = value[:last]
        value = value.rstrip()
        blanks = len(value) - len(value.lstrip())
        masked[colon + 1 : colon + 1 + len(value)] = " " * blanks + "x" * (
            len(value) - blanks
        )
    return "".join(masked)


def _loader(text: str) -> type:
    # The C loader also counts no offset for a byte order mark.
    is_special = text.startswith(_BOM) or _SURROGATE_ESCAPE.search(text)
    return yaml.SafeLoader if is_special else _LOADER


def _row(text: str, index: int) -> int:
    return len(_NEWLINE.findall(text, 0, index)) + 2


class _Reader:
    """Compose YAML 1.2 core values together with their source ranges.

    PyYAML follows YAML 1.1 (``on`` is a boolean there) and its composed nodes
    lose where an alias was written, so values are built from its events.
    """

    def __init__(
        self,
        readable: str,
        text: str | None = None,
        anchors: dict[str, _Node] | None = None,
        *,
        lines: bool = False,
    ) -> None:
        self.readable = readable
        self.text = readable if text is None else text
        self.events = yaml.parse(readable, Loader=_loader(readable))
        self.anchors = {} if anchors is None else anchors
        self.repeated: HeaderProblem | None = None
        self.lines = lines
        # Aliases can repeat a long text: how much they may add to all lines.
        self.room = _ALIAS_ROOM + 2 * len(self.text)

    def read(self) -> Header:
        document = self._next()
        while not isinstance(document, yaml.DocumentStartEvent):
            if isinstance(document, yaml.StreamEndEvent):
                return Header(yaml=self.readable)  # nothing but comments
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
            self._broken(key, value)
            if self._is_broken(value)
            else HeaderEntry(
                key=_key(self.text, key),
                name=_key_name(self.text, key),
                value=value.value,
                text=value.text,
                start=key.start,
                key_end=key.end,
                value_start=value.start,
                value_end=value.end,
                items=value.items,
                block=value.block,
                raw=self.text[value.start : value.end] if value.plain else None,
                line=self._line(value) if self.lines else "",
            )
            for key, value in root.entries
        )
        return Header(
            entries, self.repeated, not root.block, bool(self.anchors), self.readable
        )

    def _is_broken(self, value: _Node) -> bool:
        written = slice(value.start, value.end)
        return self.text[written] != self.readable[written]

    def _broken(self, key: _Node, value: _Node) -> HeaderEntry:
        written = _NEWLINE.split(self.text[value.start : value.end])
        lines = [line.strip(ECMASCRIPT_WHITESPACE) for line in written]
        raw = "\n".join(line for line in lines if not line.startswith("#"))
        return HeaderEntry(
            key=_key(self.text, key),
            name=_key_name(self.text, key),
            value=_unquoted(raw),
            text=_unquoted(raw.partition("\n")[0]),
            start=key.start,
            key_end=key.end,
            value_start=value.start,
            value_end=value.end,
            raw=raw,
            broken=True,
        )

    def _line(self, node: _Node) -> str:
        """What is written in place is always whole; only aliases are cut."""
        words: list[str] = []
        # Not recursive: aliases can nest deeper than what is written.
        todo: list[tuple[_Node | str, bool]] = [(node, False)]
        while todo:
            part, repeated = todo.pop()
            if isinstance(part, str):
                text: str | None = part
            else:
                text = part.text
                repeated = repeated or part.is_alias
            if repeated:
                if self.room <= 0:
                    continue
                text = text and text[: self.room]
                self.room -= len(text or "") + 1
            if text is not None:
                words.append(text)
            elif isinstance(part, _Node):
                words.append("{" if part.is_mapping else "[")
                inside: list[tuple[_Node | str, bool]] = []
                for key, value in part.entries:
                    inside += [(", ", repeated), (key, repeated)]
                    inside += [(": ", repeated), (value, repeated)]
                for item in part.parts:
                    inside += [(", ", repeated), (item, repeated)]
                # What was opened is closed, with or without room.
                todo.append(("}" if part.is_mapping else "]", False))
                todo += reversed(inside[1:])
        return "".join(words)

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
                entries=target.entries,
                parts=target.parts,
                is_alias=True,
                is_mapping=target.is_mapping,
            )
        if isinstance(event, yaml.ScalarEvent):
            end = event.end_mark.index
            if event.style in {"|", ">"}:
                # The mark of a block scalar is past its trailing blank lines.
                end = start + len(self.text[start:end].rstrip())
            try:
                # Two escapes of one character become that character.
                pairs = event.value.encode("utf-16-le", "surrogatepass")
                event.value = pairs.decode("utf-16-le")
            except UnicodeDecodeError:
                raise _HeaderError(
                    "invalid", "incomplete Unicode escape", start
                ) from None
            plain = not event.style and event.tag is None
            value = _core_value(event)
            node = _Node(value, event.value, start, end, 1, plain=plain)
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
            items=tuple(self._item(node) for node in nodes),
            parts=tuple(nodes),
            block=block,
        )

    def _item(self, node: _Node) -> HeaderItem:
        text = None if node.plain and node.value is None else node.text
        written = self.text[node.start : node.end]
        nested = isinstance(node.value, dict | list)
        if nested and written[0] not in "[{*" and "\n" not in written:
            text, nested = written, False  # `a: b`
        return HeaderItem(text, node.start, node.end, nested)

    def _mapping(self, event: yaml.MappingStartEvent, depth: int) -> _Node:
        entries: list[tuple[_Node, _Node]] = []
        values: dict[str, Any] = {}
        while not isinstance(part := self._next(), yaml.MappingEndEvent):
            key = self._node(part, depth + 1)
            value = self._node(self._next(), depth + 1)
            name = _key(self.text, key)
            if name in values:
                if depth or event.flow_style:
                    raise _HeaderError("duplicate", name, key.start)
                if self.repeated is None:
                    row = _row(self.text, key.start)
                    self.repeated = HeaderProblem(row, "duplicate", name)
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


def _key_name(text: str, node: _Node) -> str:
    name = text[node.start : node.end] or '""'
    # An anchor or a tag has to stay on its key.
    if "\n" in name and node.text is not None and name[0] not in "&!":
        name = json.dumps(node.text, ensure_ascii=False)
    if node.text is not None and "\n" not in name and len(name) <= _MAX_KEY:
        return name
    return "? " + re.sub(r"\n[ \t]*(?=\S)", "\n  ", name) + "\n"


def _unquoted(text: str) -> str:
    """Text in one pair of quotes without them."""
    inner = text[1:-1]
    quoted = len(text) > 1 and text[0] == text[-1] and text[0] in "\"'"
    return inner if quoted and text[0] not in inner else text


def split_labels(raw: str) -> list[str]:
    """The entries of an unquoted `a, b`, or of a list that is not YAML."""
    if raw.startswith("-"):
        parts = [line[1:] for line in raw.split("\n") if line.startswith("-")]
    else:
        parts = _LABEL.findall(raw.removeprefix("[").removesuffix("]"))
    labels = [part.strip() for part in parts]
    return [_unquoted(label) for label in labels if not _NULL.fullmatch(label)]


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


@dataclass(frozen=True)
class _Comment:
    """``text`` includes the blanks before the ``#``."""

    start: int
    text: str
    # Nothing else stands on its line.
    alone: bool

    @property
    def line(self) -> str:
        return self.text.strip() + "\n"

    @property
    def tail(self) -> str:
        return self.text if self.text[0] in " \t" else " " + self.text


@lru_cache(maxsize=16)
def _marks(text: str) -> tuple[tuple[_Comment, ...], tuple[int, ...]]:
    """The comments, and the offset after each colon that ends a key."""
    readable = read_header(text).yaml or text
    found: list[_Comment] = []
    colons: list[int] = []
    at = 0

    def note(match: re.Match[str], after: int) -> None:
        start = match.start()
        while start > after and text[start - 1] in " \t":
            start -= 1
        alone = start == 0 or text[start - 1] == "\n"
        found.append(_Comment(start, text[start : match.end()].rstrip(), alone))

    for token in yaml.scan(readable, Loader=_loader(readable)):
        start = token.start_mark.index
        # Between two tokens there are only blanks and comments.
        for match in _COMMENT.finditer(readable, at, max(at, start)):
            note(match, at)
        if isinstance(token, yaml.ValueToken):
            colons.append(token.end_mark.index)
        elif isinstance(token, yaml.ScalarToken) and token.style in {"|", ">"}:
            header = _BLOCK_INDICATOR.match(readable, start)
            if header and (comment := _COMMENT.match(readable, header.end())):
                note(comment, start)
        at = max(at, token.end_mark.index)
    for match in _COMMENT.finditer(readable, at):
        note(match, at)
    for entry in read_header(text).entries:
        if entry.broken:
            # YAML saw no comments in a value that is not YAML.
            after = text.index(":", entry.key_end) + 1
            if first := _FIRST_COMMENT.match(text, after):
                found.append(_Comment(after, first[0].rstrip(), False))
            for own in _OWN_COMMENT.finditer(text, after, entry.value_end):
                found.append(_Comment(own.start(), own[0].rstrip(), True))
    found.sort(key=lambda item: item.start)
    return tuple(found), tuple(colons)


def _comments(text: str, start: int, end: int) -> tuple[_Comment, ...]:
    found = _marks(text)[0]
    first = bisect_left(found, start, key=lambda item: item.start)
    return found[first : bisect_left(found, end, key=lambda item: item.start)]


def _value_range(text: str, entry: HeaderEntry) -> tuple[int, int, int]:
    """After the colon, and the value's start and end."""
    colons = _marks(text)[1]
    index = bisect_right(colons, entry.key_end)
    if index < len(colons) and colons[index] <= entry.value_start:
        return colons[index], entry.value_start, entry.value_end
    # `{a, b}` and `? a` have a key alone.
    return entry.key_end, entry.key_end, entry.key_end


def _line_start(text: str, index: int) -> int:
    return text.rfind("\n", 0, index) + 1


def _line_end(text: str, index: int) -> int:
    newline = text.find("\n", index)
    return len(text) if newline < 0 else newline + 1


def plain_header(text: str) -> str | None:
    """The same header with every key as ``key: value`` at the start of a line.

    One ``{key: value}`` mapping, a mapping indented as a whole and ``? key``
    are rewritten; any other header is returned as it is. Editing and merging
    see this one form. None when the header cannot take it.
    """
    source = text.replace("\r\n", "\n")
    header = read_header(source)
    if header.unreadable:
        return None
    plain = _one_key_per_line(source, header)
    if plain == source:
        return text
    if _says(plain) != _says(source):
        return None
    return plain.replace("\n", "\r\n") if source != text else plain


def _one_key_per_line(text: str, header: Header) -> str:
    if header.flow:
        return _without_braces(text, header)
    if not header.entries:
        return text
    first = text[_line_start(text, header.entries[0].start) :]
    if indent := len(first) - len(first.lstrip(" ")):
        text = re.sub(rf"(?m)^ {{1,{indent}}}", "", text)
        header = read_header(text)
    parts: list[str] = []
    at = 0
    for entry in header.entries:
        start = _line_start(text, entry.start)
        if text[start : entry.start].strip() != "?" or entry.name.endswith("\n"):
            continue
        colon, value_start, _end = _value_range(text, entry)
        parts.append(text[at:start])
        parts += [item.line for item in _comments(text, start, colon)]
        parts.append(f"{entry.name}:")
        at = colon
        if entry.block and "\n" not in text[colon:value_start]:
            # `: - a` holds its list on the line of the colon.
            parts.append("\n" + " " * (value_start - _line_start(text, value_start)))
            at = value_start
    return "".join([*parts, text[at:]])


def _without_braces(text: str, header: Header) -> str:
    parts: list[str] = []
    at = 0
    for index, entry in enumerate(header.entries):
        rest = header.entries[index + 1 : index + 2]
        following = rest[0].start if rest else len(text)
        _colon, start, end = _value_range(text, entry)
        parts += [item.line for item in _comments(text, at, start)]
        value = re.sub(r"\n[ \t]*(?=\S)", "\n  ", text[start:end])
        beside = _comments(text, end, min(_line_end(text, end), following))
        tail = "".join(item.tail for item in beside)
        parts.append(f"{entry.name}:{value and ' ' + value}{tail}\n")
        at = beside[-1].start + 1 if beside else end
    return "".join([*parts, *(item.line for item in _comments(text, at, len(text)))])


def header_comments(text: str) -> list[str]:
    return sorted(item.line for item in _marks(text)[0])


def _says(text: str, without: Iterable[str] = ()) -> tuple[Any, ...] | None:
    """The keys in order with their values, and the comments, as comparable text."""
    header = read_header(text)
    if header.unreadable:
        return None
    return (
        [
            (entry.key, json.dumps(entry.value))
            for entry in header.entries
            if entry.key not in without
        ],
        header_comments(text),
    )


def edit_header(markdown: str, changes: Mapping[str, str | list[str]]) -> str | None:
    """Give keys new values; every other key and all comments stay.

    Only the edited keys are written anew, in a header that has one key per
    line. Returns None when that is impossible: nothing in the header is
    readable, or another value repeats the edited one through an alias.
    """
    if not changes:
        return markdown
    span = header_span(markdown)
    if span is None:
        bom = _BOM if markdown.startswith(_BOM) else ""
        rows = "".join(_entry_lines("", None, *change) for change in changes.items())
        return f"{bom}---\n{rows}---\n{markdown[len(bom) :]}"
    start, end, body = span
    newline = "\r\n" if "\r\n" in markdown[:body] else "\n"
    source = markdown[start:end].replace("\r\n", "\n")
    text = plain_header(source)
    if text is None:
        return None
    before = read_header(text)
    added = ""
    written: list[tuple[int, int, str]] = []
    for key, value in changes.items():
        entry = before.get(key)
        lines = _entry_lines(text, entry, key, value)
        if entry is None:
            added += lines
        else:
            last = _line_end(text, _value_range(text, entry)[2])
            written.append((_line_start(text, entry.start), last, lines))
    for first, last, lines in sorted(written, reverse=True):
        text = text[:first] + lines + text[last:]
    text = added + text
    if _says(text, changes) != _says(source, changes):
        return None
    after = read_header(text)
    for key, value in changes.items():
        entry = after.get(key)
        if (
            entry is None
            or entry.broken
            or value
            != (
                entry.value
                if isinstance(value, str)
                else [item.text for item in entry.items or ()]
            )
        ):
            return None
    text = text.replace("\n", newline)
    edited = markdown[:start] + text + markdown[end:]
    close = start + len(text)
    return edited if header_span(edited) == (start, close, close + body - end) else None


def _entry_lines(
    text: str, entry: HeaderEntry | None, key: str, value: str | list[str]
) -> str:
    """One key with its new value and the comments that stood in the old one."""
    if entry is None:
        name, comments, old, last = render_scalar(key), (), "", 0
    else:
        name, old = entry.name, text[entry.value_start : entry.value_end]
        last = _line_end(text, _value_range(text, entry)[2])
        # A list as a key can hold comments, which stay in it.
        found = _comments(text, entry.start, last)
        comments = tuple(c for c in found if c.text.strip() not in name)
    if isinstance(value, str):
        # A value the author quoted stays quoted.
        quoted = old.startswith(('"', "'"))
        new = json.dumps(value, ensure_ascii=False) if quoted else render_scalar(value)
        tail, above = _tail(comments)
        return f"{''.join(item.line for item in above)}{name}: {new}{tail}\n"
    wanted = set(value)
    items = entry.items or () if entry else ()
    if entry and items and not entry.value_start <= items[0].start < entry.value_end:
        items = ()  # an alias: its entries stand in another key
    list_end = entry.value_end if entry and not entry.block else last
    first = items[0].start if items else list_end
    own = [item for item in comments if first <= item.start < list_end]
    tail, above = _tail(
        [item for item in comments if not first <= item.start < list_end]
    )
    if not value:
        lines = "".join(item.line for item in [*above, *own])
        return f"{lines}{name}: []{tail}\n"
    indent = "  "
    if entry and entry.block and items:
        indent = text[_line_start(text, first) : first].partition("-")[0]
    lines = [f"{name}:{tail}\n", *(indent + item.line for item in above)]
    kept: dict[str, str] = {}
    waiting = ""
    for index, item in enumerate(items):
        following = items[index + 1].start if index + 1 < len(items) else list_end
        notes = _comments(text, item.start, min(following, list_end))
        beside = [
            note for note in notes if item.end <= note.start < _line_end(text, item.end)
        ]
        below = "".join(indent + note.line for note in notes if note not in beside)
        if item.text in wanted and item.text not in kept:
            written = text[item.start : item.end]
            # A tag, an anchor or a second line belongs to the old place.
            if written.startswith(("!", "&")) or "\n" in written:
                written = render_scalar(item.text)
            tails = "".join(note.tail for note in beside)
            kept[item.text] = f"{waiting}{indent}- {written}{tails}\n{below}"
            waiting = ""
        else:
            waiting += "".join(indent + note.line for note in beside) + below
    lines += [kept.get(item) or f"{indent}- {render_scalar(item)}\n" for item in value]
    return "".join([*lines, waiting])


def _tail(comments: Sequence[_Comment]) -> tuple[str, list[_Comment]]:
    """The comment that stays beside the key, and those on lines of their own."""
    beside = next((item for item in comments if not item.alone), None)
    return beside.tail if beside else "", [c for c in comments if c is not beside]
