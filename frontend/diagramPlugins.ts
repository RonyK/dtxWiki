import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { build, normalizePath, type Plugin, type Rollup } from "vite";

const FRONTEND_ROOT = path.dirname(fileURLToPath(import.meta.url));
const PLUGINS_ROOT = path.resolve(FRONTEND_ROOT, "plugins");

// Files the web UI build emits for the backend (backend/services/web_plugins.py):
// the packages under assets/, so a deploy keeps the previous ones for tabs
// that are still open, and the list of the current ones beside index.html.
const PACKAGES_DIRECTORY = "assets/plugins";
const PLUGIN_LIST_FILE = "plugins.json";
const DEV_STATIC_ROOT = process.env.DTXWIKI_STATIC_ROOT
  ?? path.resolve(FRONTEND_ROOT, "../backend/static");

type PackageFile = { name: string; content: string | Uint8Array };

/**
 * Builds every package under frontend/plugins/ into an ES module of its own.
 * They ship with the web UI but are not part of its bundle: the app imports
 * one from /ext/_web/<digest>/ when a page uses it. `sources` receives the
 * files they are built from, for the third-party notices.
 *
 * The dev server builds them too, into the backend's static root: the backend
 * lists and serves them there as it does in an installed copy.
 */
export function diagramPlugins(sources: Set<string>): Plugin {
  return {
    name: "dtxwiki-diagram-plugins",
    async generateBundle() {
      for (const { name, content } of await buildPlugins(sources)) {
        this.emitFile({ type: "asset", fileName: name, source: content });
      }
    },
    async configureServer(server) {
      if (process.env.VITEST) {
        return;
      }
      const deploy = async () => {
        for (const { name, content } of await buildPlugins(sources)) {
          const file = path.join(DEV_STATIC_ROOT, name);
          mkdirSync(path.dirname(file), { recursive: true });
          // Renamed into place: the backend may be reading the list.
          writeFileSync(`${file}.tmp`, content);
          renameSync(`${file}.tmp`, file);
        }
      };
      let deployed = deploy();
      await deployed;
      server.watcher.add(PLUGINS_ROOT);
      server.watcher.on("change", (file) => {
        // The plugins also compile in a few of the app's own modules.
        if (file.startsWith(PLUGINS_ROOT + path.sep) || sources.has(normalizePath(file))) {
          // One at a time, so the last change is the one that stays.
          deployed = deployed.then(deploy).then(
            () => server.ws.send({ type: "full-reload" }),
            (error: unknown) => server.config.logger.error(String(error)),
          );
        }
      });
    },
  };
}

/** Every file to serve, named from the static root; the list comes last. */
async function buildPlugins(sources: Set<string>): Promise<PackageFile[]> {
  const served: PackageFile[] = [];
  const plugins = [];
  for (const directory of pluginDirectories()) {
    const manifest = readFileSync(path.join(directory, "plugin.json"), "utf-8");
    const files: PackageFile[] = [
      { name: "plugin.json", content: manifest },
      ...await buildPackage(directory, sources),
    ];
    const digest = packageDigest(files);
    served.push(...files.map(({ name, content }) => ({
      name: `${PACKAGES_DIRECTORY}/${digest}/${name}`,
      content,
    })));
    plugins.push({ digest, manifest: JSON.parse(manifest) as unknown });
  }
  served.push({
    name: PLUGIN_LIST_FILE,
    content: `${JSON.stringify({ plugins }, null, 2)}\n`,
  });
  return served;
}

function pluginDirectories() {
  return readdirSync(PLUGINS_ROOT)
    .sort()
    .map((name) => path.join(PLUGINS_ROOT, name))
    .filter((directory) => existsSync(path.join(directory, "plugin.json")));
}

async function buildPackage(directory: string, sources: Set<string>): Promise<PackageFile[]> {
  const result = await build({
    configFile: false,
    root: directory,
    // Chunks and assets are found relative to the module that names them.
    base: "./",
    publicDir: false,
    logLevel: "warn",
    plugins: [
      {
        name: "dtxwiki-plugin-sources",
        generateBundle() {
          for (const id of this.getModuleIds()) {
            sources.add(id);
          }
        },
      },
    ],
    build: {
      write: false,
      chunkSizeWarningLimit: 800,
      rollupOptions: {
        input: path.join(directory, "index.ts"),
        preserveEntrySignatures: "strict",
        output: {
          entryFileNames: "index.js",
          chunkFileNames: "chunks/[name]-[hash].js",
          assetFileNames: "assets/[name]-[hash][extname]",
        },
      },
    },
  });
  const { output } = result as Rollup.RollupOutput;
  return output.map((file) => {
    if (file.type === "chunk") {
      return { name: file.fileName, content: file.code };
    }
    for (const name of file.originalFileNames) {
      sources.add(path.resolve(directory, name));
    }
    return { name: file.fileName, content: file.source };
  });
}

/** One name for exactly these files: a change to any of them gives a new address. */
function packageDigest(files: readonly PackageFile[]) {
  const digest = createHash("sha256");
  for (const { name, content } of [...files].sort((a, b) => (a.name < b.name ? -1 : 1))) {
    digest.update(`${name}\0${createHash("sha256").update(content).digest("hex")}\n`);
  }
  return digest.digest("hex");
}
