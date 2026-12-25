import { describe, expect, it } from "vitest";

import {
  editHeader,
  entryYaml,
  headerFields,
  headerProperties,
  headerWithFields,
  headerWithText,
  parsePageDocument,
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

  it("changes only the value an edit names", () => {
    const { header } = parsePageDocument(AUTHORED);
    expect(editHeader(header, { title: "새 제목", tags: ["a", "b: c"], 담당팀: null })).toBe(header
      .replace("title: >-\n  Gross\n  margin", "title: 새 제목")
      .replace("  - 'it''s'", '  - "b: c"')
      .replace("담당팀: {이름: 플랫폼}\n", ""));
    expect(editHeader("---\ntype: # kind\n---\n", { type: "Metric" })).toBe("---\ntype: Metric # kind\n---\n");
    const sources = headerProperties(header)[2];
    expect(entryYaml(header, sources)).toBe("- id: plan\n  title: 'a: b'");
    expect(setHeaderYaml(header, "sources", entryYaml(header, sources))).toBe(header);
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

  it("reports the line of broken YAML and saves it as typed", () => {
    const header = headerWithText("type: M\nx: [1\ny: 2");
    expect(headerFields(header).problem).toMatchObject({ line: 2 });
    expect(headerFields("---\na: 1\na: 2\n---\n").problem).toEqual({ duplicate: "a", line: 2 });
    expect(headerWithFields(header, { aliases: [], tags: ["t"], type: "P" }, "T")).toBe(header);
  });

  it("leaves prose between thematic breaks and an unusable type alone", () => {
    const prose = "---\nA sentence.\n---\nBody";
    expect(parsePageDocument(prose)).toMatchObject({ body: prose, bodyStartLine: 1, header: "" });
    const listed = "---\ntype: [a, b]\ntitle: T\n---\n";
    expect(headerWithFields(listed, parsePageDocument(listed).metadata, "T")).toBe(listed);
  });
});
