import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";

import { initTheme, setThemePreference } from "..";

const SRC = join(process.cwd(), "src");
const THEMES = join(SRC, "styles", "themes");

function cssFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return cssFiles(path);
    return name.endsWith(".css") ? [path] : [];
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

    const literals = cssFiles(SRC)
      .filter((path) => !path.startsWith(THEMES))
      .flatMap((path) => {
        const found = paintedCss(readFileSync(path, "utf8"))
          .match(/#[0-9a-f]{3,8}\b|\b(?:rgba?|hsla?|oklch)\(|\b(?:white|black)\b(?!-)/gi);
        return found ? [`${relative(SRC, path)}: ${found.join(", ")}`] : [];
      });
    expect(literals).toEqual([]);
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

    setThemePreference("dark");
    expect(theme()).toBe("dark");
    expect(window.localStorage.getItem("dtxwiki.uiTheme")).toBe("dark");
    onSystemChange();
    expect(theme()).toBe("dark");
    initTheme();
    expect(theme()).toBe("dark");

    setThemePreference("system");
    expect(theme()).toBe("light");
    expect(window.localStorage.getItem("dtxwiki.uiTheme")).toBeNull();
    vi.unstubAllGlobals();
  });
});
