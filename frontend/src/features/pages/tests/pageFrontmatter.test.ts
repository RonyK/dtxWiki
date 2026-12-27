import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import {
  editHeader,
  entryYaml,
  headerFields,
  headerProperties,
  headerText,
  headerWithFields,
  parsePageDocument,
  readHeader,
  setHeaderText,
  setHeaderYaml,
} from "../pageFrontmatter";

const AUTHORED = `---
# owner note
type: "BigQuery Table" # kind
title: >-
  Gross
  margin
tags: # why
  - a # first
  # second
  - 'it''s'
담당팀: {이름: 플랫폼}
version: 1.10
sources:
  - id: plan
    title: 'a: b'
note: |
  ---
  kept
---

# Body
`;

describe("page header", () => {
  it("reads the page's fields and every other property, and saves an unchanged page as written", () => {
    const { body, header, metadata } = parsePageDocument(AUTHORED);
    expect(body).toBe("# Body\n");
    expect(metadata).toEqual({ aliases: [], tags: ["a", "it's"], type: "BigQuery Table" });
    expect(headerWithFields(header, metadata, "Gross margin") + body).toBe(AUTHORED);
    expect(headerProperties(header).map((entry) => [entry.key, entry.display])).toEqual([
      ["담당팀", { fields: [["이름", "플랫폼"]] }],
      ["version", "1.10"],
      ["sources", { items: [{ fields: [["id", "plan"], ["title", "a: b"]] }] }],
      ["note", "---\nkept\n"],
    ]);
  });

  it("writes the same header as the server", () => {
    const cases: Array<{ document: string; changes: Record<string, string | string[]>; expected: string }> =
      JSON.parse(readFileSync("../shared/fixtures/header_edits.json", "utf-8"));
    for (const { document, changes, expected } of cases) {
      expect(editHeader(parsePageDocument(document).header, changes)).toBe(parsePageDocument(expected).header);
    }
  });

  it("takes every edit in every form of header and keeps the rest and the comments", () => {
    for (const yaml of [
      "type: d\ntags: [a, b] # keep\nowner: Kim\nid: 007\n",
      "{type: d, tags: [a, b], owner: Kim, # keep\n  id: 007}\n",
      "  type: d\n  tags:\n  - a # keep\n  - b\n  owner: Kim\n  id: 007\n",
      "type: d\ntags: [ # keep\n  a, b\n]\n? owner\n\n: Kim\nid: 007\n",
      "type: d\ntags: [a, b]\nowner: &unused >- # keep\n  Kim\nid: 007\n",
    ]) {
      const header = `---\n${yaml}---\n`;
      const edits: Array<[key: string, said: unknown, edited: string | null]> = [
        ["type", "Metric", editHeader(header, { type: "Metric" })],
        ["tags", ["a", "c"], editHeader(header, { tags: ["a", "c"] })],
        ["tags", [], editHeader(header, { tags: [] })],
        ["description", "one\ntwo", editHeader(header, { description: "one\ntwo" })],
        ["owner", undefined, editHeader(header, { owner: null })],
        ["owner", "Lee", setHeaderText(header, "owner", "Lee")],
      ];
      for (const [key, said, edited] of edits) {
        const { entries } = readHeader(headerText(edited ?? ""));
        expect(entries.find((entry) => entry.key === key)?.value, yaml).toEqual(said);
        expect(entries.find((entry) => entry.key === "id")?.text, yaml).toBe("007");
        expect(edited, yaml).toContain("# keep");
      }
    }
  });

  it("edits one property as YAML", () => {
    const { header } = parsePageDocument(AUTHORED);
    const sources = headerProperties(header)[2];
    expect(entryYaml(header, sources)).toBe("- id: plan\n  title: 'a: b'");
    expect(setHeaderYaml(header, "sources", entryYaml(header, sources))).toBe(header);
    // The box holds the comments too, so each keystroke replaces the last one.
    const typed = ["[a] # n", "[a] # no", "[a]"].reduce((text, yaml) => setHeaderYaml(text, "x", yaml) ?? "failed", "---\nx: [a] # key\n---\n");
    expect(typed).toBe("---\nx: [a]\n---\n");
  });

  it("writes typed text as the author would, and refuses what cannot be read back", () => {
    let header = "";
    for (const [name, text] of [["건수", "3"], ["메모", "a: b # c"], ["긴 글", "one\n\ntwo"], ["빈 값", ""]]) {
      header = setHeaderText(header, name, text) ?? "failed";
    }
    expect(header).toBe('---\n건수: 3\n메모: "a: b # c"\n긴 글: |-\n  one\n\n  two\n빈 값: \n---\n');
    expect(setHeaderYaml(header, "건수", "[1")).toBeNull();
    // The alias would lose its anchor.
    expect(editHeader("---\ntype: &k M\nx: *k\n---\n", { type: "P" })).toBeNull();
  });

  it("reads and edits every other key when a value is not YAML", () => {
    const header = "---\ntitle: Release: notes\nowner: @kim\ntags: red, blue # c\ntype: guide\n---\n";
    expect(headerFields(header)).toMatchObject({ problem: { line: 1 }, tags: ["red", "blue"], title: "Release: notes", type: "guide" });
    expect(editHeader(header, { tags: ["red", "x"] })).toBe(header.replace("red, blue # c", "# c\n  - red\n  - x"));
    expect(editHeader(header, { title: "Release: 2" })).toBe(header.replace("Release: notes", '"Release: 2"'));
    expect(headerFields("---\na: 1\na: 2\n---\n").problem).toEqual({ duplicate: "a", line: 2 });
    const flow = "---\n{x: [1\n---\n";
    expect(headerWithFields(flow, { aliases: [], tags: ["t"], type: "P" }, "T")).toBe(flow);
  });

  it("leaves prose between thematic breaks and an unusable type alone", () => {
    const prose = "---\nA sentence.\n---\nBody";
    expect(parsePageDocument(prose)).toMatchObject({ body: prose, bodyStartLine: 1, header: "" });
    const listed = "---\ntype: [a, b]\ntitle: T\n---\n";
    expect(headerWithFields(listed, parsePageDocument(listed).metadata, "T")).toBe(listed);
  });
});
