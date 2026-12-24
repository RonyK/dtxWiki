import emojiUrl from "@plantuml/core/emoji.js?url";
import openIconicUrl from "@plantuml/core/openiconic.js?url";
import engineUrl from "@plantuml/core/plantuml.js?url";
import themesUrl from "@plantuml/core/themes.js?url";

export type PlantUmlEngine = {
  renderToString(
    lines: string[],
    onSuccess: (svg: string) => void,
    onError: (message: string) => void,
    options?: { dark?: boolean; maxSvgSize?: number },
  ): void;
};

type StdlibLoader = (
  name: string,
  ok: () => void,
  fail: (message?: string) => void,
) => boolean;

// The engine is one prebuilt module, so it ships as its own same-origin file
// rather than a bundle chunk. So do the files it asks for by name: each one
// sets a global the engine reads (`!theme`, `<:emoji:>`, `<&icon>`).
const COMPANION_FILES = new Map([
  ["emoji.js", emojiUrl],
  ["openiconic.js", openIconicUrl],
  ["themes.js", themesUrl],
]);

let engine: Promise<PlantUmlEngine> | null = null;

export function loadPlantUmlEngine() {
  if (!engine) {
    installStdlibLoader();
    engine = (import(/* @vite-ignore */ engineUrl) as Promise<PlantUmlEngine>).catch(
      (error: unknown) => {
        engine = null;
        throw error;
      },
    );
  }
  return engine;
}

// The engine asks this loader for its companion files and for standard
// library bundles (`!include <C4/C4_Context>`). The loader answers every
// request: when it returns false the engine adds a page-relative <script> for
// the name instead. Bundles are not shipped, so their includes fail in the
// diagram. URL and file includes never reach it: the engine has no network or
// file access, and no PLANTUML_FILE_LOADER is set.
function installStdlibLoader() {
  const scope = globalThis as typeof globalThis & { PLANTUML_STDLIB_LOADER?: StdlibLoader };
  scope.PLANTUML_STDLIB_LOADER = (name, ok, fail) => {
    const url = COMPANION_FILES.get(name);
    if (url === undefined) {
      fail(`${name} is not available`);
    } else {
      import(/* @vite-ignore */ url).then(
        () => ok(),
        (error: unknown) => fail(error instanceof Error ? error.message : String(error)),
      );
    }
    return true;
  };
}
