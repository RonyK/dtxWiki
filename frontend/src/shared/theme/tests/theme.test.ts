import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";

import { sourceHighlightStyle } from "../../../features/pages/editorTheme";
import { initTheme, setThemePreference } from "..";

const SRC = join(process.cwd(), "src");
const THEMES = join(SRC, "styles", "themes");

function sourceFiles(dir: string, extension: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return name === "tests" ? [] : sourceFiles(path, extension);
    return name.endsWith(extension) && !name.includes(".stories.") ? [path] : [];
  });
}

function tokenNames(css: string) {
  return new Set([...css.matchAll(/^\s*(--[a-z0-9-]+)\s*:/gm)].map((match) => match[1]));
}

// Drops comments, mask images (alpha, not colour) and forced-colours blocks,
// which name system colours on purpose.
function paintedCss(css: string) {
  let text = css.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(?:-webkit-)?mask-image:[^;]*;/g, "");
  let start = text.indexOf("@media (forced-colors: active)");
  while (start !== -1) {
    let depth = 0;
    let end = text.indexOf("{", start);
    for (; end < text.length; end += 1) {
      if (text[end] === "{") depth += 1;
      if (text[end] === "}" && --depth === 0) break;
    }
    text = text.slice(0, start) + text.slice(end + 1);
    start = text.indexOf("@media (forced-colors: active)");
  }
  return text;
}

describe("colour themes", () => {
  it("define one token list and hold every colour the app paints", () => {
    const light = tokenNames(readFileSync(join(THEMES, "light.css"), "utf8"));
    const dark = tokenNames(readFileSync(join(THEMES, "dark.css"), "utf8"));
    expect([...dark].sort()).toEqual([...light].sort());

    const literals = sourceFiles(SRC, ".css")
      .filter((path) => !path.startsWith(THEMES))
      .flatMap((path) => {
        const found = paintedCss(readFileSync(path, "utf8"))
          .match(/#[0-9a-f]{3,8}\b|%23[0-9a-f]{3,8}\b|\b(?:rgba?|hsla?|oklch)\(|\b(?:white|black)\b(?!-)/gi);
        return found ? [`${relative(SRC, path)}: ${found.join(", ")}`] : [];
      });
    // Inline SVG and style colours in components, and CodeMirror's palette.
    const componentLiterals = sourceFiles(SRC, ".tsx").flatMap((path) => {
      const found = readFileSync(path, "utf8")
        .match(/\b(?:fill|stroke|stopColor|floodColor|color|background)\s*[=:]\s*["'](?:#[0-9a-f]{3,8}|white|black)["']/gi);
      return found ? [`${relative(SRC, path)}: ${found.join(", ")}`] : [];
    });
    const syntaxLiterals = sourceHighlightStyle.specs
      .map((spec) => spec.color)
      .filter((color) => typeof color === "string" && !color.startsWith("var("));
    expect([...literals, ...componentLiterals, ...syntaxLiterals]).toEqual([]);
  });

  it("follows the OS until a choice is made, then keeps the choice", () => {
    let systemDark = true;
    let onSystemChange = () => {};
    vi.stubGlobal("matchMedia", () => ({
      get matches() { return systemDark; },
      addEventListener: (_type: string, listener: () => void) => { onSystemChange = listener; },
      removeEventListener: () => {},
    }));
    window.localStorage.clear();
    const theme = () => document.documentElement.dataset.theme;

    initTheme();
    expect(theme()).toBe("dark");
    systemDark = false;
    onSystemChange();
    expect(theme()).toBe("light");

    // boot.js applies the same saved choice before the app module runs.
    const boot = () => new Function(readFileSync(join(SRC, "shared", "theme", "boot.js"), "utf8"))();

    setThemePreference("dark");
    expect(theme()).toBe("dark");
    expect(window.localStorage.getItem("dtxwiki.uiTheme")).toBe("dark");
    document.documentElement.dataset.theme = "light";
    boot();
    expect(theme()).toBe("dark");
    onSystemChange();
    expect(theme()).toBe("dark");
    initTheme();
    expect(theme()).toBe("dark");

    setThemePreference("system");
    expect(theme()).toBe("light");
    expect(window.localStorage.getItem("dtxwiki.uiTheme")).toBeNull();
    systemDark = true;
    boot();
    expect(theme()).toBe("dark");
    vi.unstubAllGlobals();
  });
});
