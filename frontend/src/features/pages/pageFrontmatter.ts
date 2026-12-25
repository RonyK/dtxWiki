import { isAlias, isCollection, isMap, isScalar, isSeq, parseDocument, visit, type Node } from "yaml";

/**
 * The YAML header of a page: where it is, what it says and one edit of it.
 *
 * The header is the author's text and the one place its values live. An edit
 * replaces only the value it names, so comments, order, quoting and keys
 * dtxWiki does not know stay as written. The rules match `frontmatter_header.py`;
 * the server decides what is stored.
 */

/** Any one-line text; the author's own word for the kind of document. */
export type PageType = string;

export const DEFAULT_PAGE_TYPE = "document";
export const PAGE_TYPE_MAX_LENGTH = 256;
export const DESCRIPTION_KEY = "description";

/**
 * Header keys that are not listed as further properties: those with an input
 * of their own, and the two that dtxWiki used to write into every page.
 */
const FIELD_KEYS = ["title", "type", "tags", "aliases", DESCRIPTION_KEY, "slug", "icon"];

export type PageMetadata = {
  type: PageType;
  tags: string[];
  aliases: string[];
};

export type ParsedPageDocument = {
  body: string;
  /** The 1-based source line `body` starts on (1 when nothing was stripped). */
  bodyStartLine: number;
  /** Everything before `body`, exactly as written; "" without a header. */
  header: string;
  metadata: PageMetadata;
};

/** A value as its author spelled it: `1.10` stays "1.10". */
export type HeaderDisplay = string | { items: HeaderDisplay[] } | { fields: Array<[string, HeaderDisplay]> };

export type HeaderEntry = {
  key: string;
  value: unknown;
  display: HeaderDisplay;
  /** The characters of a scalar value; null for a list or a mapping. */
  text: string | null;
  /** The entries of a list value; null when the value is not a list. */
  items: Array<{ text: string | null; start: number; end: number }> | null;
  block: boolean;
  start: number;
  /** Just after the colon that ends the key. */
  keyEnd: number;
  valueStart: number;
  valueEnd: number;
  /** The end of the entry's last line, including its line break. */
  end: number;
};

export type HeaderProblem = { line: number; duplicate: string | null };

export type PageHeader = {
  entries: HeaderEntry[];
  problem: HeaderProblem | null;
  /** Written as one `{key: value}` mapping instead of one key per line. */
  flow: boolean;
};

export type HeaderValue = string | string[];

const KEY_LINE = /^(?:(?:(?:"[^"]*"|'[^']*')[ \t]*|[^\s#\-?>|*&!%@`[\]{}"',].*?):(?:\s|$)|\{)/;
/** `key: |` or `- >-`: the deeper lines below are text, whatever they say. */
const BLOCK_SCALAR = /[:-][ \t]+(?:[&!]\S*[ \t]+){0,2}[|>][-+0-9]{0,2}(?:[ \t]+#.*)?$/;
const PLAIN = /^\p{L}(?:[\p{L}\p{N}_ /.-]*[\p{L}\p{N}_/.-])?$/u;
const RESERVED = new Set(["true", "false", "null", "yes", "no", "on", "off", "y", "n"]);
const EMPTY_HEADER: PageHeader = { entries: [], problem: null, flow: false };

function isDelimiter(line: string) {
  return /^(?:---|\.\.\.)[ \t\r]*$/.test(line);
}

function indentOf(line: string) {
  return line.length - line.trimStart().length;
}

/** Offsets of the header text and of the text after its closing line. */
function headerSpan(markdown: string): [start: number, end: number, body: number] | null {
  const start = markdown.indexOf("\n") + 1;
  if (start === 0 || markdown.slice(0, start).trim() !== "---") return null;
  let hasKey = false;
  let hasContent = false;
  // The indentation of the line that opened a block scalar.
  let scalar: number | null = null;
  for (let at = start; at <= markdown.length;) {
    const newline = markdown.indexOf("\n", at);
    const next = newline < 0 ? markdown.length : newline + 1;
    const line = markdown.slice(at, newline < 0 ? markdown.length : newline);
    const text = line.trim();
    if (text && (scalar === null || indentOf(line) <= scalar)) {
      scalar = null;
      if (text === "---" || text === "...") return hasKey ? [start, at, next] : null;
      if (!text.startsWith("#")) {
        if (BLOCK_SCALAR.test(text)) scalar = indentOf(line);
        // A mapping may be indented as a whole, which its first line shows.
        hasKey ||= KEY_LINE.test(hasContent ? line : text);
        hasContent = true;
      }
    }
    if (newline < 0) return null;
    at = next;
  }
  return null;
}

/** The YAML between the delimiters of a header taken from `parsePageDocument`. */
export function headerText(header: string): string {
  const span = headerSpan(header);
  return span ? header.slice(span[0], span[1]) : "";
}

/** A header holding this YAML. Pasted delimiter lines are not part of it. */
export function headerWithText(text: string): string {
  const lines = text.replace(/\r\n?/g, "\n").replace(/^\uFEFF/, "").split("\n").filter((line) => !isDelimiter(line));
  const yaml = lines.join("\n");
  return yaml.trim() ? `---\n${yaml}\n---\n` : "";
}

export function readHeader(text: string): PageHeader {
  if (!text.trim()) return EMPTY_HEADER;
  const lineAt = (offset: number) => text.slice(0, offset).split("\n").length;
  const failed = (offset: number, duplicate: string | null = null): PageHeader =>
    ({ entries: [], problem: { line: lineAt(offset), duplicate }, flow: false });
  const document = parseDocument(text, { version: "1.2", schema: "core", merge: false, prettyErrors: false, logLevel: "silent" });
  const error = document.errors[0];
  if (error) {
    const duplicate = error.code === "DUPLICATE_KEY" ? /^[^:\n]*/.exec(text.slice(error.pos[0]))?.[0].trim() ?? null : null;
    // A bracket or quote left open is noticed later than it is written: name the key it is under.
    const open = /^Flow |closing/.test(error.message) && isMap(document.contents)
      ? document.contents.items.map((pair) => (pair.key as Node | null)?.range?.[0] ?? 0).filter((start) => start < error.pos[0]).pop()
      : undefined;
    return failed(open ?? error.pos[0], duplicate);
  }
  const root = document.contents;
  if (!isMap(root)) return failed(0);
  // 1 and "1" are one name wherever these values are read as JSON.
  let repeated: Node | null = null;
  visit(document, { Map: (_, map) => {
    const names = map.items.map((pair) => isScalar(pair.key) ? scalarText(pair.key) : null);
    const index = names.findIndex((name, at) => name !== null && names.indexOf(name) < at);
    if (index >= 0) repeated ??= map.items[index].key as Node;
  } });
  if (repeated) return failed((repeated as Node).range?.[0] ?? 0, scalarText(repeated));
  let values: Map<unknown, unknown>;
  try {
    values = document.toJS({ mapAsMap: true }) as Map<unknown, unknown>;
    JSON.stringify(document.toJS());
  } catch {
    return failed(0);
  }
  const jsValues = [...values.values()];
  const entries = root.items.map((pair, index): HeaderEntry => {
    const key = pair.key as Node;
    const [keyStart, keyEnd] = key.range ?? [0, 0];
    const node = pair.value as Node | null;
    const [from, to] = node?.range ?? [keyEnd, keyEnd];
    // An anchor or a tag belongs to the value but not to its range.
    const colon = text.indexOf(":", keyEnd);
    const written = colon < 0 ? from : colon + 1 + (/^[ \t]*/.exec(text.slice(colon + 1))?.[0].length ?? 0);
    // An empty value stands right after its colon, before any comment.
    const empty = colon >= 0 && from === to && !/[&!]/.test(text[written] ?? "");
    const start = empty ? colon + 1 : /[&!]/.test(text[written] ?? "") && written < from ? written : from;
    const block = isCollection(node) ? !node.flow : false;
    const trimmed = block || (isScalar(node) && node.type?.startsWith("BLOCK"));
    const end = empty ? start : trimmed ? start + text.slice(start, to).trimEnd().length : to;
    const newline = text.indexOf("\n", end);
    const resolved = (item: unknown) => isAlias(item) ? item.resolve(document) : item;
    const displayOf = (item: unknown): HeaderDisplay => {
      const at = resolved(item);
      if (isSeq(at)) return { items: at.items.map(displayOf) };
      if (isMap(at)) return { fields: at.items.map((field) => [String(displayOf(field.key)), displayOf(field.value)]) };
      return isScalar(at) ? scalarText(at) : "";
    };
    const target = resolved(node);
    return {
      key: isScalar(key) ? scalarText(key) : text.slice(keyStart, keyEnd),
      value: plainValue(jsValues[index]),
      display: displayOf(target),
      text: isScalar(target) ? scalarText(target) : null,
      items: isSeq(target)
        ? target.items.map((item) => {
          const child = item as Node;
          const scalar = resolved(child);
          return { text: isScalar(scalar) ? scalarText(scalar) : null, start: child.range?.[0] ?? 0, end: child.range?.[1] ?? 0 };
        })
        : null,
      block,
      start: keyStart,
      keyEnd: colon < 0 ? keyEnd : colon + 1,
      valueStart: start,
      valueEnd: end,
      end: newline < 0 ? text.length : newline + 1,
    };
  });
  return { entries, problem: null, flow: Boolean(root.flow) };
}

/** A scalar's own characters: `2024` is the text "2024", not a number. */
function scalarText(node: { value: unknown; source?: string }): string {
  return typeof node.value === "string" ? node.value : node.source ?? "";
}

function plainValue(value: unknown): unknown {
  if (value instanceof Map) return Object.fromEntries([...value].map(([key, item]) => [String(key), plainValue(item)]));
  return Array.isArray(value) ? value.map(plainValue) : value;
}

function entryText(entry: HeaderEntry | undefined): string | null {
  return entry && entry.value !== null ? entry.text?.trim() || null : null;
}

function entryType(entry: HeaderEntry | undefined): string | null {
  const text = typeof entry?.value === "string" ? entry.value.trim() : "";
  return text && !text.includes("\n") ? text : null;
}

function entryLabels(entry: HeaderEntry | undefined): string[] | null {
  if (!entry) return null;
  if (entry.items) return entry.items.flatMap((item) => item.text ?? []);
  const text = entryText(entry);
  return text === null ? [] : [text];
}

/** What a header states for the page's own fields, read as the server does; null where it says nothing. */
export function headerFields(header: string) {
  const { entries, problem } = readHeader(headerText(header));
  const find = (key: string) => entries.find((entry) => entry.key === key);
  const tags = entryLabels(find("tags"));
  const aliases = entryLabels(find("aliases"));
  return {
    problem,
    title: entryText(find("title")),
    type: entryType(find("type")),
    tags: tags && dedupe(tags.map((tag) => tag.trim()), (tag) => tag),
    aliases: aliases && dedupe(
      aliases.map((alias) => [...alias.trim().replace(/\s+/g, " ")].slice(0, 80).join("")),
      (alias) => alias.toLowerCase(),
    ).slice(0, 32),
    description: entryText(find(DESCRIPTION_KEY)),
  };
}

/** The header's keys that have no input of their own, in the author's order. */
export function headerProperties(header: string): HeaderEntry[] {
  return readHeader(headerText(header)).entries.filter((entry) => !FIELD_KEYS.includes(entry.key));
}

/** Whether a new property can take this name. */
export function propertyNameIsFree(header: string, name: string): boolean {
  return !FIELD_KEYS.includes(name) && !hasKey(header, name);
}

/** How many characters of a page its header takes, delimiters included. */
export function headerLength(markdown: string): number {
  return headerSpan(markdown)?.[2] ?? 0;
}

export function parsePageDocument(markdown: string, fallback: Partial<PageMetadata> = {}): ParsedPageDocument {
  const defaults: PageMetadata = {
    type: fallback.type?.trim() || DEFAULT_PAGE_TYPE,
    tags: fallback.tags ?? [],
    aliases: fallback.aliases ?? [],
  };
  const text = markdown.replace(/\r\n?/g, "\n");
  const span = headerSpan(text);
  if (!span) return { body: markdown, bodyStartLine: 1, header: "", metadata: defaults };
  // One blank line after the closing delimiter belongs to the header.
  const bodyStart = span[2] + (text[span[2]] === "\n" ? 1 : 0);
  const header = text.slice(0, bodyStart);
  const fields = headerFields(header);
  return {
    body: text.slice(bodyStart),
    bodyStartLine: header.split("\n").length,
    header,
    metadata: {
      type: fields.type ?? defaults.type,
      tags: fields.tags ?? defaults.tags,
      aliases: fields.aliases ?? defaults.aliases,
    },
  };
}

/** The header with the page's own values brought in, as it is saved. */
export function headerWithFields(header: string, metadata: PageMetadata, title: string): string {
  const fields = headerFields(header);
  // An unreadable header is saved as typed, never half-rewritten.
  if (fields.problem) return header;
  const changes: Record<string, HeaderValue> = {};
  const name = title.trim();
  // An input writes its key itself; here only a key the header lacks is added.
  if (!hasKey(header, "type")) changes.type = metadata.type;
  if (name && name !== fields.title) changes.title = name;
  if (metadata.tags.length > 0 && !hasKey(header, "tags")) changes.tags = metadata.tags;
  if (metadata.aliases.length > 0 && !hasKey(header, "aliases")) changes.aliases = metadata.aliases;
  return editHeader(header, changes) ?? header;
}

function hasKey(header: string, key: string) {
  return readHeader(headerText(header)).entries.some((entry) => entry.key === key);
}

function sameList(left: string[], right: string[]) {
  return left.length === right.length && left.every((item, index) => item === right[index]);
}

/**
 * Give keys new values (null removes a key) and leave the rest as written.
 * Returns null when that is impossible without changing something else.
 */
export function editHeader(header: string, changes: Record<string, HeaderValue | null>, place: "top" | "end" = "top"): string | null {
  // One `{key: value}` mapping has no place for a value of several lines.
  const { flow } = readHeader(headerText(header));
  return writeHeader(header, Object.entries(changes).map(([key, value]) => ({
    key,
    write: (entry, text) => entry ? replacement(text, entry, value, flow) : value === null ? null : `${renderKey(key)}: ${renderValue(value, flow)}\n`,
    matches: (entry) => value === null
      ? !entry
      : typeof value === "string"
        ? entry?.value === value
        : sameList(entry?.items?.map((item) => item.text ?? "") ?? [], value),
  })), place);
}

/** Set one key to YAML the author typed; null when the result cannot be read. */
export function setHeaderYaml(header: string, key: string, yaml: string): string | null {
  const value = yaml.replace(/\r\n?/g, "\n").replace(/^\n+|\s+$/g, "");
  const old = readHeader(headerText(header)).entries.find((entry) => entry.key === key);
  // The comment on the key's own line stays, wherever the value starts.
  const comment = old ? /^[ \t]*(?:[|>][-+0-9]*[ \t]+)?(#[^\n]*)/.exec(headerText(header).slice(old.keyEnd))?.[1] : undefined;
  const annotated = (text: string) => comment ? text.replace(/^.*/, (line) => `${line} ${comment}`) : text;
  const inline = annotated(` ${value.replace(/\n(?=.)/g, "\n  ")}`);
  const below = annotated(`\n${value.replace(/^(?=.)/gm, "  ")}`);
  const nested = value.includes("\n") && !/^[[{|>"']/.test(value);
  for (const written of nested ? [below, inline] : [inline, below]) {
    const result = writeHeader(header, [{
      key,
      write: (entry) => entry
        ? [entry.keyEnd, entry.valueEnd, written]
        : `${renderKey(key)}:${written}\n`,
      matches: (entry) => {
        // An anchor defined by another key can only be read in place.
        const alone = readHeader(`x:${written}\n`);
        return entry !== undefined && (alone.problem !== null || said(entry) === said(alone.entries[0]));
      },
    }], "end");
    if (result !== null) return result;
  }
  return null;
}

/** Set one key to text the author typed: `3` is written as is, `a: b` as a string. */
export function setHeaderText(header: string, key: string, text: string): string | null {
  const find = (from: string) => readHeader(headerText(from)).entries.find((entry) => entry.key === key);
  if (typeof find(header)?.value !== "string") {
    const plain = text.includes("\n") ? null : setHeaderYaml(header, key, text);
    if (plain !== null && find(plain)?.text === text) return plain;
  }
  return editHeader(header, { [key]: text }, "end");
}

/** The YAML of one value, without the indentation it has inside the header. */
export function entryYaml(header: string, entry: HeaderEntry): string {
  const text = headerText(header);
  const lineStart = text.lastIndexOf("\n", entry.valueStart - 1) + 1;
  const lead = text.slice(lineStart, entry.valueStart);
  const indent = entry.block && !lead.trim() ? lead.length : 0;
  const lines = text.slice(entry.valueStart, entry.valueEnd).split("\n");
  const inner = indent || Math.min(...lines.slice(1).filter((line) => line.trim()).map((line) => line.length - line.trimStart().length), 2);
  return lines.map((line, index) => index === 0 ? line : line.slice(Math.min(inner, line.length - line.trimStart().length))).join("\n");
}

/** What a value says, told apart where numbers or JSON would not: 1 and "1", .nan and null. */
function said(entry: HeaderEntry): string {
  return JSON.stringify([entry.value, entry.display]);
}

type HeaderChange = {
  key: string;
  /** Text to add for a new key, or the range and text to replace. */
  write: (entry: HeaderEntry | undefined, text: string) => string | [number, number, string] | null;
  matches: (entry: HeaderEntry | undefined) => boolean;
};

function writeHeader(header: string, changes: HeaderChange[], place: "top" | "end"): string | null {
  if (changes.length === 0) return header;
  const span = headerSpan(header);
  const text = span ? header.slice(span[0], span[1]) : "";
  const before = readHeader(text);
  if (before.problem) return null;
  const replacements: Array<[number, number, string]> = [];
  let added = "";
  for (const change of changes) {
    const written = change.write(before.entries.find((entry) => entry.key === change.key), text);
    if (typeof written === "string") added += written;
    else if (written) replacements.push(written);
  }
  let edited = text;
  for (const [start, end, value] of replacements.sort((left, right) => right[0] - left[0])) {
    edited = edited.slice(0, start) + value + edited.slice(end);
  }
  if (added && before.flow) {
    const brace = edited.indexOf("{") + 1;
    const fields = added.trimEnd().replace(/\n/g, ", ");
    edited = `${edited.slice(0, brace)}${fields}${before.entries.length > 0 ? ", " : ""}${edited.slice(brace)}`;
  } else {
    // A mapping indented as a whole takes its new keys at the same depth.
    const first = before.entries[0]?.start ?? 0;
    const lead = text.slice(text.lastIndexOf("\n", first - 1) + 1, first);
    if (lead) added = added.replace(/^(?=.)/gm, lead);
    edited = place === "top" ? added + edited : edited + added;
  }
  const after = readHeader(edited);
  const named = new Set(changes.map((change) => change.key));
  const kept = (entries: HeaderEntry[]) => JSON.stringify(entries.filter((entry) => !named.has(entry.key)).map((entry) => [entry.key, said(entry)]));
  if (after.problem || kept(after.entries) !== kept(before.entries)) return null;
  if (!changes.every((change) => change.matches(after.entries.find((entry) => entry.key === change.key)))) return null;
  if (!edited.trim()) return "";
  const result = span ? header.slice(0, span[0]) + edited + header.slice(span[1]) : `---\n${edited}---\n`;
  const written = headerSpan(result);
  return written && result.slice(written[0], written[1]) === edited ? result : null;
}

function replacement(text: string, entry: HeaderEntry, value: HeaderValue | null, flow: boolean): [number, number, string] | null {
  if (value === null) return [entry.start, entry.end, ""];
  let written: string;
  if (typeof value === "string") {
    const old = text.slice(entry.valueStart, entry.valueEnd);
    // A value the author quoted stays quoted, and a block scalar keeps its comment.
    written = /^["']/.test(old) && !value.includes("\n") ? JSON.stringify(value) : renderScalar(value, flow);
    const comment = /^[|>][-+0-9]*([ \t]+#[^\n]*)/.exec(old)?.[1] ?? "";
    written = written.replace(/^.*/, (line) => line + comment);
  } else if (entry.block && entry.items?.length) {
    return blockList(text, entry, value);
  } else if (hasInnerComment(text, entry)) {
    return null;
  } else {
    const kept = new Map((entry.items ?? []).map((item) => [item.text, text.slice(item.start, item.end)]));
    written = `[${value.map((item) => {
      const own = kept.get(item);
      return own && !own.includes("\n") ? own : renderScalar(item, true);
    }).join(", ")}]`;
  }
  return [entry.valueStart, entry.valueEnd, text[entry.valueStart - 1] === ":" ? ` ${written}` : written];
}

/** One entry per line: an entry that stays keeps its lines, and the comment lines between entries stay whichever entries go. */
function blockList(text: string, entry: HeaderEntry, value: string[]): [number, number, string] {
  const items = entry.items ?? [];
  const starts = items.map((item) => text.lastIndexOf("\n", item.start - 1) + 1);
  const newline = text.indexOf("\n", entry.valueEnd);
  const stop = newline < 0 ? text.length : newline;
  const indent = /^[ \t]*/.exec(text.slice(starts[0]))?.[0] ?? "";
  const kept = new Map<string | null, string>();
  let comments = "";
  items.forEach((item, index) => {
    const end = starts[index + 1] ?? stop;
    const lineEnd = text.indexOf("\n", item.end);
    const split = lineEnd < 0 ? end : Math.min(lineEnd + 1, end);
    const after = text.slice(split, end).replace(/\n+$/, "");
    if (item.text !== null && value.includes(item.text) && !kept.has(item.text)) {
      const line = text.slice(starts[index], split).replace(/\n+$/, "");
      const own = line.trimStart().startsWith("- ") ? line : `${indent}- ${renderScalar(item.text)}`;
      kept.set(item.text, comments + own + (after && `\n${after}`));
      comments = "";
    } else if (after) comments += `${after}\n`;
  });
  const lines = value.map((item) => kept.get(item) ?? `${indent}- ${renderScalar(item)}`);
  if (lines.length === 0) lines.push(`${indent || "  "}[]`);
  if (comments) lines.push(comments.trimEnd());
  return [starts[0], stop, lines.join("\n")];
}

/** A comment between the entries of a list written in brackets. */
function hasInnerComment(text: string, entry: HeaderEntry) {
  const items = entry.items ?? [];
  return items.length > 0 && [...items, null].some((item, index) =>
    text.slice(items[index - 1]?.end ?? entry.valueStart, item?.start ?? entry.valueEnd).includes("#"));
}

function renderScalar(value: string, flow = false): string {
  // Several lines of text stay lines instead of one escaped string.
  if (!flow && /^\S.*\n(?:.*\n)*.*\S$/.test(value) && !/[^\P{C}\n]/u.test(value)) return `|-\n${value.replace(/^(?=.)/gm, "  ")}`;
  return PLAIN.test(value) && !RESERVED.has(value.toLowerCase()) ? value : JSON.stringify(value);
}

function renderKey(key: string): string {
  return /^[\p{L}\p{N}_][\p{L}\p{N}_ .-]*$/u.test(key) && !RESERVED.has(key.toLowerCase()) ? key : JSON.stringify(key);
}

function renderValue(value: HeaderValue, flow: boolean): string {
  return typeof value === "string" ? renderScalar(value, flow) : `[${value.map((item) => renderScalar(item, true)).join(", ")}]`;
}

function dedupe(values: string[], keyOf: (value: string) => string) {
  const seen = new Set<string>();
  return values.filter((value) => {
    const key = keyOf(value);
    if (!value || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}
