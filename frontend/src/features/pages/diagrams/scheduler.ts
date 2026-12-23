// Diagram engines run on the main thread, and a render that has started runs
// to its end. In the editor's live preview, renders therefore start only once
// the whole body has been still for a second, one at a time, and a figure's
// newer source replaces its waiting one. A render already running is not
// stopped: a large diagram can still hold the page for as long as it takes,
// and a render that never settles (an engine import that never ends) holds
// the queue. Readers never wait: they render as soon as a figure mounts.
const LIVE_IDLE_MS = 1000;
const CACHE_LIMIT = 32;

type Job = {
  canceled: boolean;
  owner: object;
  waitForIdle: boolean;
  run: () => Promise<string>;
  resolve: (svg: string) => void;
  reject: (error: unknown) => void;
};

/** A waiting render that its figure replaced or no longer needs. */
export class DiagramRenderSuperseded extends Error {}

let queue: Job[] = [];
// Taken from the queue, its run not started yet (it starts a microtask later).
let starting: Job | null = null;
let running = false;
let lastEditAt = Number.NEGATIVE_INFINITY;
let timer: ReturnType<typeof setTimeout> | null = null;
const cache = new Map<string, string>();

/** The live body changed: waiting renders wait a full second again. */
export function noteDiagramEdit() {
  lastEditAt = Date.now();
}

/**
 * Queue a live-preview render for `owner`, replacing the one it has waiting.
 * `waitForIdle` is false for a figure's first render, which starts as soon as
 * no other render is running.
 */
export function requestDiagramRender(
  owner: object,
  waitForIdle: boolean,
  run: () => Promise<string>,
) {
  cancelDiagramRender(owner);
  if (waitForIdle) {
    noteDiagramEdit();
  }
  return new Promise<string>((resolve, reject) => {
    queue.push({ canceled: false, owner, waitForIdle, run, resolve, reject });
    pump();
  });
}

export function cancelDiagramRender(owner: object) {
  if (starting?.owner === owner) {
    starting.canceled = true;
  }
  const dropped = queue.filter((job) => job.owner === owner);
  queue = queue.filter((job) => job.owner !== owner);
  for (const job of dropped) {
    job.reject(new DiagramRenderSuperseded());
  }
  if (queue.length === 0 && timer !== null) {
    clearTimeout(timer);
    timer = null;
  }
}

function pump() {
  if (timer !== null) {
    clearTimeout(timer);
    timer = null;
  }
  if (running) {
    return;
  }
  const idleIn = lastEditAt + LIVE_IDLE_MS - Date.now();
  const index = queue.findIndex((job) => !job.waitForIdle || idleIn <= 0);
  if (index === -1) {
    if (queue.length > 0) {
      timer = setTimeout(pump, idleIn);
    }
    return;
  }
  const [job] = queue.splice(index, 1);
  running = true;
  starting = job;
  void Promise.resolve()
    .then(() => {
      starting = null;
      if (job.canceled) {
        throw new DiagramRenderSuperseded();
      }
      return job.run();
    })
    .then(job.resolve, job.reject)
    .finally(() => {
      running = false;
      pump();
    });
}

/** A sanitised result rendered earlier under `key`; reading it keeps it longest. */
export function cachedDiagramSvg(key: string) {
  const svg = cache.get(key);
  if (svg !== undefined) {
    cache.delete(key);
    cache.set(key, svg);
  }
  return svg;
}

export function cacheDiagramSvg(key: string, svg: string) {
  cache.delete(key);
  cache.set(key, svg);
  if (cache.size > CACHE_LIMIT) {
    cache.delete(cache.keys().next().value as string);
  }
}
