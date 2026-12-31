import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import type { Plugin } from "vite";

const BOOT_SOURCE = "src/shared/theme/boot.js";
const BOOT_FILE = path.resolve(path.dirname(fileURLToPath(import.meta.url)), BOOT_SOURCE);

/**
 * Runs src/shared/theme/boot.js before the first paint, so a saved theme that
 * differs from the OS never flashes the other one. The app's module bundle
 * runs only after the page has painted, and the CSP allows same-origin script
 * files but not inline script, so the build writes the file to the assets
 * folder under a content hash and loads it with a plain, blocking <script> in
 * <head>.
 */
export function themeBoot(): Plugin {
  let src = "";
  let assetName: string | null = null;
  return {
    name: "dtxwiki-theme-boot",
    configResolved(config) {
      if (config.command === "serve") {
        src = `${config.base}${BOOT_SOURCE}`;
        return;
      }
      const hash = createHash("sha256").update(readFileSync(BOOT_FILE)).digest("hex").slice(0, 8);
      assetName = `${config.build.assetsDir}/theme-boot-${hash}.js`;
      src = `${config.base}${assetName}`;
    },
    generateBundle() {
      if (assetName) this.emitFile({ type: "asset", fileName: assetName, source: readFileSync(BOOT_FILE, "utf8") });
    },
    transformIndexHtml() {
      return [{ tag: "script", attrs: { src }, injectTo: "head" }];
    },
  };
}
