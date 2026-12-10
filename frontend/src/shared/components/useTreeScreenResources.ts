import { useCallback, useLayoutEffect, useReducer, useRef, useState } from "react";

import type { TreeListData, TreeNodePayload } from "../api/workspace";
import { replaceTreeNode } from "./treeNodeActions";
import {
  resolveExpandedNodeIds,
  writeExpandedNodeIdsToStorage,
  type TreeExpansionStorageKey,
} from "./treeRouteState";

/**
 * One owner for the data a TreeRail screen shows: its tree, its overview
 * list, and the reads the screen declares (route, detail, History, auxiliary
 * data). Every read registers a ticket before it starts, and its answer lands
 * only while that ticket is still the resource's latest one. A late,
 * superseded, or other-scope answer therefore never replaces newer data, and
 * each resource lands on its own: a failed list does not hold back the tree.
 *
 * Writes end when the server confirms them. The screen then reports what the
 * write changed with `confirmedChange`, which applies complete returned records and
 * re-reads what the write made stale. A later read failure is that resource's
 * error and Retry, never the write's.
 */

export type PageWindow<Row> = Readonly<{
  rows: readonly Row[];
  nextCursor: string | null;
  hasMore: boolean;
  total: number | null;
}>;

/** The server caps every overview list request at 100 rows. */
export const LIST_REQUEST_LIMIT = 100;

type BaseValues<Row> = { tree: TreeListData; list: PageWindow<Row> };
export type ScreenValues<Row, Extra extends object> = Omit<Extra, "tree" | "list"> & BaseValues<Row>;
export type Slot<V> = Extract<keyof V, string>;
type ReadValue<V> = <K extends Slot<V>>(slot: K) => V[K] | null;

export type ReadContext<V> = {
  /** Whether this read is still the latest one for its resource. */
  isCurrent(): boolean;
  /** Whether this read appends to the previous window. */
  append: boolean;
  /**
   * Another resource's current value: its pending read, its answer, or a new
   * read. If that resource is read again, this read starts again with it.
   */
  need<K extends Slot<V>>(slot: K): Promise<V[K]>;
};

export type ReadConfig<V, T> = {
  /** Identifies the data; a new key reads afresh, null reads nothing. */
  key: string | null;
  /** The target this read belongs to, so a write can invalidate it by id. */
  target?: string | null;
  /** Canonical target in an accepted answer when its route uses a locator. */
  resolvedTarget?(value: T): string | null;
  /** Version in an accepted answer, for recovery scoped to a specific version. */
  resolvedVersion?(value: T): string | undefined;
  /** A successful replacement read of this target can settle its writes. */
  settlesWrites?: boolean;
  /** What this read shows once a confirmed write removed its target. */
  removed?(id: string): T;
  /** Enables this key based on an accepted value of an independently keyed slot. */
  enabled?(value: ReadValue<V>): boolean;
  load(context: ReadContext<V>, previous: T | null): Promise<T>;
};

export type ReadConfigs<V> = {
  [K in Exclude<Slot<V>, "tree" | "list">]: ReadConfig<V, V[K]>;
};

export type ReadState<T> = Readonly<{
  value: T | null;
  status: "idle" | "pending" | "ready" | "error";
  error: unknown;
  /** Changes only when a read successfully commits. */
  revision: number;
}>;

export type Origin = Readonly<{
  /** Same owner lifetime: authority, workspace and section, still mounted. */
  sameScope(): boolean;
  /** Same visit as when the action started; A → B → A is a new visit. */
  sameVisit(): boolean;
}>;

type KnownChange<V, K extends Slot<V> = Slot<V>> = K extends string
  ? Readonly<{ slot: K; key: string; value: V[K] }>
  : never;

type SettlementTarget = Readonly<{ targetId: string; versionId?: string }>;
type PendingSettlement = { afterGeneration: number; pendingSlots: Set<string>; requiredVersionId?: string };
export type SettlementReads = readonly string[] | void;

function matchesSettlement(entry: SettlementTarget, targetId: string, versionId?: string) {
  return entry.targetId === targetId && (versionId === undefined || entry.versionId === undefined || entry.versionId === versionId);
}

export type RunTargetWrite = <T>(
  origin: Origin,
  targetId: string,
  versionId: string | undefined,
  request: () => Promise<T>,
  onConfirmed: (result: T) => SettlementReads,
  /** Handle a rejection and name the reads needed to recover the locked target and version. */
  onRejected?: (error: unknown) => SettlementReads,
) => Promise<void>;

export type ScreenChange<V> = Readonly<{
  invalidate?: readonly ("tree" | "list")[];
  /** Re-read these resources of the target, if the screen still reads them. */
  target?: Readonly<{
    id: string;
    invalidate: readonly Slot<V>[];
    /** Let a redirect start this read at its destination key. */
    defer?: Slot<V>;
  }>;
  /**
   * Targets that are gone (deleted, or answered as unavailable): their reads
   * end with their removal, and the tree and list no longer show them. A
   * write names them as known when it was sent, so a tree read in the
   * meantime cannot lose them.
   */
  removedTargets?: readonly string[];
  insertedNode?: TreeNodePayload;
  updatedNode?: TreeNodePayload;
  removedNodeIds?: readonly string[];
  /** A node or target changed by the write; its ancestor path is opened and stored. */
  revealNodeId?: string;
  /** A complete returned record, scoped to the writing visit or the matching open read. */
  known?: KnownChange<V> & { currentOnly?: boolean; expectedVersion?: string | null };
}>;

export type RefreshRun =
  | Readonly<{ id: number; status: "running" }>
  | Readonly<{ id: number; status: "settled"; announce: boolean }>;

type ResourceRecord = {
  key: string | null;
  generation: number;
  revision: number;
  value: unknown;
  status: ReadState<unknown>["status"];
  error: unknown;
};

type Reveal = {
  id: string;
  minGeneration: number;
  /** A confirmed creation can be resolved against the tree already on screen. */
  creation?: { parentId?: string | null };
};

type Expansion = {
  workspaceId: string;
  section: TreeExpansionStorageKey;
  initialized: boolean;
  ids: string[];
  storedIds: string[];
  /** Counts changes after initialization; only those are stored. */
  changes: number;
  reveals: Reveal[];
};

type ScopeInput = { key: string; workspaceId: string; section: TreeExpansionStorageKey };

type State = {
  scope: string;
  records: Record<string, ResourceRecord>;
  append: { pending: boolean; error: unknown };
  expansion: Expansion;
  refreshRun: RefreshRun | null;
};

type Action =
  | { type: "scope"; scope: ScopeInput }
  | { type: "start"; slot: string; key: string; generation: number; seed: { value: unknown } | null; background: boolean }
  | { type: "stop"; slot: string }
  | {
      type: "settle";
      slot: string;
      key: string;
      generation: number;
      ok: boolean;
      value?: unknown;
      error?: unknown;
      background?: boolean;
      initialExpansion?: string[];
      initialStoredExpansion?: string[];
    }
  | { type: "appendStart" }
  | { type: "appendSettle"; key: string; generation: number; cursor: string; value?: PageWindow<unknown>; error?: unknown }
  | { type: "patch"; slots: ReadonlyArray<{ slot: string; key: string; value: unknown; ready?: boolean }> }
  | { type: "reveal"; reveal: Reveal }
  | { type: "route"; visit: boolean; revealId: string | null; param: string | null | undefined }
  | { type: "expanded"; ids: string[] }
  | { type: "run"; run: RefreshRun };

const EMPTY_RECORD: ResourceRecord = { key: null, generation: 0, revision: 0, value: null, status: "idle", error: null };

function emptyState(scope: ScopeInput): State {
  return {
    scope: scope.key,
    records: {},
    append: { pending: false, error: null },
    expansion: {
      workspaceId: scope.workspaceId,
      section: scope.section,
      initialized: false,
      ids: [],
      storedIds: [],
      changes: 0,
      reveals: [],
    },
    refreshRun: null,
  };
}

function sameIds(left: string[], right: string[]) {
  return left.length === right.length && left.every((id, index) => id === right[index]);
}

function resolvedAncestorPath(nodes: readonly TreeNodePayload[], parentId: string | null | undefined) {
  if (parentId === undefined) return null;
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const path = new Set<string>();
  while (parentId !== null) {
    const parent = byId.get(parentId);
    if (!parent || path.has(parentId)) return null;
    path.add(parentId);
    parentId = parent.parent_id;
  }
  return [...path].reverse();
}

/** Opens each resolvable path and adds confirmed write paths to the stored baseline. */
function applyReveals(state: State, reveals: Reveal[]): State {
  const record = state.records.tree;
  const tree = (record?.value as TreeListData | null | undefined) ?? null;
  const expansion = state.expansion;
  let next = expansion.ids;
  const stored = new Set(expansion.storedIds);
  const pending: Reveal[] = [];
  for (const reveal of reveals) {
    if (!tree || !expansion.initialized) {
      pending.push(reveal);
      continue;
    }
    const fresh = record.revision >= reveal.minGeneration;
    if (reveal.minGeneration === 0) {
      if (tree.nodes.some((node) => node.id === reveal.id || node.target_id === reveal.id)) {
        next = resolveExpandedNodeIds(tree.nodes, next.join(","), reveal.id, { defaultMode: "none" });
      } else {
        pending.push(reveal);
      }
      continue;
    }
    if (!fresh && !reveal.creation) {
      pending.push(reveal);
      continue;
    }
    // Accepted residual: if another editor moved the parent before this tree
    // read, the early path saves its old ancestors; they stay valid folders and
    // the user can collapse them.
    const node = tree.nodes.find((node) => node.id === reveal.id) ??
      tree.nodes.find((node) => node.target_id === reveal.id && node.primary_placement);
    const parentId = !fresh && reveal.creation?.parentId !== undefined
      ? reveal.creation.parentId
      : node?.parent_id;
    const path = resolvedAncestorPath(tree.nodes, parentId);
    if (path === null) {
      if (!fresh) pending.push(reveal);
      continue;
    }
    next = [...new Set([...next, ...path])];
    for (const id of path) stored.add(id);
  }
  const storedChanged = stored.size !== expansion.storedIds.length;
  return {
    ...state,
    expansion: {
      ...expansion,
      ids: sameIds(next, expansion.ids) ? expansion.ids : next,
      storedIds: storedChanged ? [...stored] : expansion.storedIds,
      changes: storedChanged ? expansion.changes + 1 : expansion.changes,
      reveals: pending,
    },
  };
}

function reducer(state: State, action: Action): State {
  if (action.type === "scope") {
    return action.scope.key === state.scope ? state : emptyState(action.scope);
  }
  const records = state.records;
  switch (action.type) {
    case "start": {
      const current = records[action.slot] ?? EMPTY_RECORD;
      const sameKey = current.key === action.key;
      // A read of the same data keeps what is shown; returning to data
      // answered before shows that answer while it is read again.
      const value = sameKey ? current.value : (action.seed?.value ?? null);
      return {
        ...state,
        records: {
          ...records,
          [action.slot]: {
            key: action.key,
            generation: action.generation,
            revision: sameKey ? current.revision : 0,
            value,
            status: action.background ? current.status : "pending",
            error: sameKey ? current.error : null,
          },
        },
        // A new list read retires the append started from the old one.
        append: action.slot === "list" ? { pending: false, error: null } : state.append,
      };
    }
    case "stop":
      return records[action.slot]
        ? { ...state, records: { ...records, [action.slot]: EMPTY_RECORD } }
        : state;
    case "settle": {
      const current = records[action.slot];
      if (!current || current.key !== action.key || current.generation !== action.generation) {
        return state;
      }
      if (action.background && !action.ok) return state;
      const next: State = {
        ...state,
        records: {
          ...records,
          [action.slot]: action.ok
            ? {
                ...current,
                revision: action.generation,
                value: action.value,
                // A background answer can update the reader while its foreground Retry is still available.
                ...(action.background ? {} : { status: "ready", error: null }),
              }
            : { ...current, status: "error", error: action.error },
        },
      };
      if (action.slot !== "tree" || !action.ok) {
        return next;
      }
      const nodes = (action.value as TreeListData).nodes;
      const valid = new Set(nodes.map((node) => node.id));
      const expansion = state.expansion;
      const baseline = expansion.initialized ? expansion.ids : (action.initialExpansion ?? []);
      const pruned = baseline.filter((id) => valid.has(id));
      const storedIds = expansion.initialized
        ? expansion.storedIds.filter((id) => valid.has(id))
        : (action.initialStoredExpansion ?? []);
      const storedChanged = !sameIds(storedIds, expansion.storedIds);
      const initialized: State = {
        ...next,
        expansion: {
          ...expansion,
          initialized: true,
          ids: sameIds(pruned, expansion.ids) ? expansion.ids : pruned,
          storedIds: storedChanged ? storedIds : expansion.storedIds,
          changes:
            expansion.initialized && storedChanged
              ? expansion.changes + 1
              : expansion.changes,
        },
      };
      return applyReveals(initialized, expansion.reveals);
    }
    case "appendStart":
      return { ...state, append: { pending: true, error: null } };
    case "appendSettle": {
      const current = records.list;
      const value = current?.value as PageWindow<unknown> | null | undefined;
      if (
        !current ||
        current.key !== action.key ||
        current.generation !== action.generation ||
        value?.nextCursor !== action.cursor
      ) {
        return state;
      }
      if (!action.value) {
        return { ...state, append: { pending: false, error: action.error } };
      }
      return {
        ...state,
        records: { ...records, list: { ...current, value: action.value } },
        append: { pending: false, error: null },
      };
    }
    case "patch": {
      let nextRecords = records;
      for (const { slot, key, value, ready } of action.slots) {
        const record = nextRecords[slot];
        if (record?.key === key) {
          nextRecords = {
            ...nextRecords,
            [slot]: ready ? { ...record, value, status: "ready", error: null } : { ...record, value },
          };
        }
      }
      return nextRecords === records ? state : { ...state, records: nextRecords };
    }
    case "reveal":
      return applyReveals(state, [...state.expansion.reveals, action.reveal]);
    case "route": {
      let ids = state.expansion.ids;
      const record = records.tree;
      // An explicit URL expansion applies to the answered tree even while it
      // is read again; before the first answer, initialization reads it.
      if (
        action.param !== undefined &&
        action.param !== null &&
        state.expansion.initialized &&
        record?.value
      ) {
        ids = resolveExpandedNodeIds((record.value as TreeListData).nodes, action.param, null, {
          defaultMode: "none",
        });
      }
      // Entering a route replaces only the previous entry reveal.
      const reveals = action.visit
        ? state.expansion.reveals.filter((reveal) => reveal.minGeneration !== 0)
        : state.expansion.reveals;
      if (action.visit && action.revealId) reveals.push({ id: action.revealId, minGeneration: 0 });
      const changed = !sameIds(ids, state.expansion.ids);
      const withIds: State = changed
        ? {
            ...state,
            expansion: {
              ...state.expansion,
              ids,
              storedIds: ids,
              changes: state.expansion.initialized ? state.expansion.changes + 1 : state.expansion.changes,
            },
          }
        : state;
      return applyReveals(withIds, reveals);
    }
    case "expanded":
      return sameIds(action.ids, state.expansion.ids)
        ? state
        : {
            ...state,
            expansion: {
              ...state.expansion,
              ids: action.ids,
              storedIds: action.ids,
              changes: state.expansion.initialized ? state.expansion.changes + 1 : state.expansion.changes,
            },
          };
    case "run":
      return { ...state, refreshRun: action.run };
  }
}

type Ticket = {
  slot: string;
  key: string;
  generation: number;
  state: "pending" | "ok" | "error";
  append: boolean;
  background: boolean;
  /** Settles with this read; other reads of the owner wait on it. */
  promise: Promise<unknown>;
  resolve(value: unknown): void;
  reject(error: unknown): void;
  /** Reads this one waited on; reading them again restarts this one. */
  dependencies: Set<Ticket>;
  hidden: Set<string>;
};

function releaseBackgroundRead(ticket: Ticket | undefined) {
  if (ticket?.background && ticket.state === "pending") {
    ticket.reject(new Error(`The ${ticket.slot} background read was superseded`));
  }
}

type Committed = {
  key: string;
  generation: number;
  value: unknown;
  /** Cursors this list window has already consumed by Load more. */
  cursors?: readonly string[];
};
type RunMembership = { id: number; pending: Set<string>; treeAccepted: boolean };

export type TreeScreenInput<Row, Extra extends object> = {
  scope: Readonly<{
    workspaceId: string;
    section: TreeExpansionStorageKey;
    authorityKey: string;
  }>;
  /** Changes when the screen enters another target (or returns to one). */
  visitKey: string;
  /** Keeps the entry reveal tied to the target when actions track finer visits. */
  entryRevealKey?: string;
  /** The URL's explicit expansion, read when the tree first lands and on change. */
  expandedParam: string | null;
  /** The node (or target id) whose folders open once on entering the visit. */
  entryRevealId: string | null;
  /** Read whose accepted canonical target supplies a deferred entry reveal. */
  entryRevealFrom?: Slot<ScreenValues<Row, Extra>>;
  defaultExpandMode?: "none" | "active-path" | "roots" | "all";
  /** Skip the section's stored expansion when the caller owns its own. */
  persistExpansion?: boolean;
  reads: ReadConfigs<ScreenValues<Row, Extra>>;
  tree: { enabled?: boolean; load(): Promise<TreeListData> };
  list: {
    key: string | null;
    pageSize: number;
    rowId(row: Row): string;
    load(cursor: string | null, limit: number): Promise<PageWindow<Row>>;
  };
};

export type TreeScreenResources<Row, Extra extends object> = {
  records: { [K in keyof ScreenValues<Row, Extra>]: ReadState<ScreenValues<Row, Extra>[K]> };
  expandedIds: readonly string[];
  setExpanded(ids: readonly string[]): void;
  append: Readonly<{ pending: boolean; error: unknown }>;
  loadMore(): void;
  /** Reads resources again with their current keys, keeping what is shown. */
  read(slots: readonly Slot<ScreenValues<Row, Extra>>[], options?: { append?: Slot<ScreenValues<Row, Extra>> }): Promise<void>;
  /** Joins the current read without superseding it. */
  readCurrent<K extends Slot<ScreenValues<Row, Extra>>>(slot: K): Promise<ScreenValues<Row, Extra>[K] | null>;
  /** Revalidates a displayed target quietly, with foreground reads taking precedence. */
  readInBackground<K extends Slot<ScreenValues<Row, Extra>>>(
    origin: Origin, slot: K, targetId: string, versionId: string | undefined,
  ): Promise<ScreenValues<Row, Extra>[K] | undefined>;
  refresh(slots: readonly Slot<ScreenValues<Row, Extra>>[]): void;
  refreshRun: RefreshRun | null;
  captureOrigin(): Origin;
  /** Acquires the target lock before sending. Skips a write if the target is locked. */
  runTargetWrite: RunTargetWrite;
  /** True while a write is pending or awaits a successful read after its result. */
  settling(targetId: string, versionId?: string): boolean;
  confirmedChange(origin: Origin, change: ScreenChange<ScreenValues<Row, Extra>>): void;
  revealCreatedTarget(origin: Origin, id: string, parentId?: string): void;
};

class ListCursorError extends Error {}

function declaredKey<Row, Extra extends object>(
  input: TreeScreenInput<Row, Extra>,
  scope: string,
  slot: string,
): string | null {
  if (slot === "tree" && input.tree.enabled === false) return null;
  const key = slot === "tree" ? "tree" : slot === "list" ? input.list.key
    : (input.reads as Record<string, { key: string | null }>)[slot]?.key ?? null;
  return key === null ? null : JSON.stringify([scope, slot, key]);
}

function invalidContinuation(hasMore: boolean, cursor: string | null, seen: Set<string>) {
  return hasMore && (!cursor || seen.has(cursor));
}

/**
 * Reads the list again as deep as it was loaded: up to 100 rows at once, then
 * further steps of up to 100 rows from the returned cursor. The caller
 * commits the window only if every step succeeds.
 */
export async function readListWindow<Row>(
  load: (cursor: string | null, limit: number) => Promise<PageWindow<Row>>,
  { pageSize = 1, depth, rowId, isCurrent, cursor: startCursor, needsMore }: {
    pageSize?: number;
    depth: number;
    rowId(row: Row): string;
    isCurrent(): boolean;
    cursor?: string;
    needsMore?(rows: readonly Row[]): boolean;
  },
): Promise<PageWindow<Row>> {
  const rows: Row[] = [];
  const seenRows = new Set<string>();
  const cursors = new Set<string>();
  const take = (page: PageWindow<Row>) => {
    for (const row of page.rows) {
      const id = rowId(row);
      if (!seenRows.has(id)) {
        seenRows.add(id);
        rows.push(row);
      }
    }
  };
  if (startCursor) cursors.add(startCursor);
  let page = await load(startCursor ?? null, Math.min(LIST_REQUEST_LIMIT, Math.max(pageSize, depth)));
  take(page);
  let total = page.total;
  while (true) {
    if (invalidContinuation(page.hasMore, page.nextCursor, cursors)) {
      throw new ListCursorError("The list did not advance");
    }
    if (!page.hasMore || !isCurrent() || (rows.length >= depth && !needsMore?.(rows))) {
      break;
    }
    const cursor = page.nextCursor as string;
    cursors.add(cursor);
    page = await load(cursor, Math.min(LIST_REQUEST_LIMIT, Math.max(1, depth - rows.length)));
    take(page);
    total = page.total ?? total;
  }
  return { rows, nextCursor: page.nextCursor, hasMore: page.hasMore, total };
}

function withoutHidden<Row>(
  slot: string,
  value: unknown,
  hidden: Set<string>,
  rowId: (row: Row) => string,
): unknown {
  if (hidden.size === 0) {
    return value;
  }
  if (slot === "tree") {
    const tree = value as TreeListData;
    return { ...tree, nodes: tree.nodes.filter((node) => !node.target_id || !hidden.has(node.target_id)) };
  }
  if (slot === "list") {
    const list = value as PageWindow<Row>;
    const rows = list.rows.filter((row) => !hidden.has(rowId(row)));
    return {
      ...list,
      rows,
      total: list.total === null ? null : Math.max(0, list.total - (list.rows.length - rows.length)),
    };
  }
  return value;
}

export function useTreeScreenResources<Row, Extra extends object>(
  input: TreeScreenInput<Row, Extra>,
): TreeScreenResources<Row, Extra> {
  type V = ScreenValues<Row, Extra>;
  const { workspaceId, section, authorityKey } = input.scope;
  const scopeKey = JSON.stringify([authorityKey, workspaceId, section]);
  const [state, dispatch] = useReducer(
    reducer,
    { key: scopeKey, workspaceId, section },
    emptyState,
  );

  // Synchronous bookkeeping, read and written only in callbacks and effects.
  const inputRef = useRef(input);
  const scopeRef = useRef(scopeKey);
  // Scope and visit tokens change on navigation. The mounted flag also fences
  // callbacks after unmount, while StrictMode effect replay keeps the same owner.
  const mountedRef = useRef(false);
  const lifetimeRef = useRef<object>({});
  const visitRef = useRef<object>({});
  const ticketsRef = useRef(new Map<string, Ticket>());
  const committedRef = useRef(new Map<string, Committed>());
  // Values confirmed writes returned for a key the screen is not showing, by
  // that key; the next read of the key starts from it.
  const knownRef = useRef(new Map<string, unknown>());
  const listDepthRef = useRef<{ key: string; depth: number } | null>(null);
  const generationRef = useRef(0);
  // A null entry value means the request is still in flight. This ledger
  // acquires synchronously, including between events before React re-renders.
  const settlementsRef = useRef(new Map<SettlementTarget, PendingSettlement | null>());
  const [settlements, setSettlements] = useState<readonly SettlementTarget[]>([]);
  const appendRef = useRef<{ hidden: Set<string> } | null>(null);
  const runRef = useRef<RunMembership | null>(null);
  const revealedTargetRef = useRef(false);

  const effectiveKey = useCallback((slot: string): string | null => {
    const current = inputRef.current;
    const config = (current.reads as Record<string, ReadConfig<V, unknown>>)[slot];
    if (config?.enabled && !config.enabled((dependency) => {
      const entry = committedRef.current.get(dependency);
      return entry && entry.key === declaredKey(current, scopeRef.current, dependency)
        ? entry.value as never : null;
    })) {
      return null;
    }
    return declaredKey(current, scopeRef.current, slot);
  }, []);

  const settleRunMember = useCallback((slot: string, treeAccepted: boolean) => {
    const run = runRef.current;
    if (!run || !run.pending.has(slot)) {
      return;
    }
    run.pending.delete(slot);
    if (slot === "tree" && treeAccepted) {
      run.treeAccepted = true;
    }
    if (run.pending.size === 0) {
      runRef.current = null;
      dispatch({ type: "run", run: { id: run.id, status: "settled", announce: run.treeAccepted } });
    }
  }, []);

  const retire = useCallback(
    (slot: string) => {
      releaseBackgroundRead(ticketsRef.current.get(slot));
      ticketsRef.current.delete(slot);
      if (slot === "list") {
        appendRef.current = null;
      }
      settleRunMember(slot, false);
    },
    [settleRunMember],
  );

  // `startBatch` and `need` call each other; the ref breaks the cycle.
  const startBatchRef = useRef<(slots: readonly string[], run?: RunMembership) => Map<string, Ticket>>(
    () => new Map(),
  );

  /** The ticket is its resource's latest, for the key the screen shows now. */
  const isLive = useCallback(
    (ticket: Ticket) => ticketsRef.current.get(ticket.slot) === ticket && ticket.key === effectiveKey(ticket.slot),
    [effectiveKey],
  );

  const need = useCallback(
    (reader: Ticket, slot: string): Promise<unknown> => {
      // A superseded or unmounted read starts nothing.
      if (!isLive(reader)) {
        return Promise.reject(new Error(`The ${reader.slot} read was superseded`));
      }
      const key = effectiveKey(slot);
      if (key === null) {
        return Promise.reject(new Error(`No ${slot} to read`));
      }
      let ticket = ticketsRef.current.get(slot);
      if (!ticket || ticket.key !== key || ticket.state === "error") {
        const target = (inputRef.current.reads as Record<string, ReadConfig<V, unknown>>)[slot]?.target;
        if (target && reader.hidden.has(target)) {
          return Promise.reject(new Error(`The ${slot} target was removed`));
        }
        ticket = startBatchRef.current([slot]).get(slot);
      }
      if (!ticket) {
        return Promise.reject(new Error(`No ${slot} to read`));
      }
      reader.dependencies.add(ticket);
      return ticket.promise.then((value) => {
        if (!isLive(reader)) {
          throw new Error(`The ${reader.slot} read was superseded`);
        }
        return value;
      });
    },
    [effectiveKey, isLive],
  );

  const accept = useCallback(
    (ticket: Ticket, answer: unknown) => {
      const current = inputRef.current;
      // An answer that resolves to a removed target shows the removal instead.
      const config = (current.reads as Record<string, ReadConfig<V, unknown>>)[ticket.slot];
      const resolved = config?.resolvedTarget?.(answer);
      const value = resolved && ticket.hidden.has(resolved) && config?.removed ? config.removed(resolved) : answer;
      const shown = withoutHidden(ticket.slot, value, ticket.hidden, current.list.rowId);
      committedRef.current.set(ticket.slot, { key: ticket.key, generation: ticket.generation, value: shown });
      knownRef.current.delete(ticket.key);
      if (config?.settlesWrites && !ticket.append) {
        const targetId = config.resolvedTarget ? config.resolvedTarget(shown) : config.target;
        const versionId = config.resolvedVersion?.(shown);
        const settlements = settlementsRef.current;
        let released = false;
        for (const [entry, settlement] of settlements) {
          if (entry.targetId === targetId && settlement && ticket.generation > settlement.afterGeneration &&
            (settlement.requiredVersionId === undefined || settlement.requiredVersionId === versionId) &&
            settlement.pendingSlots.delete(ticket.slot) && settlement.pendingSlots.size === 0) {
            settlements.delete(entry);
            released = true;
          }
        }
        if (released) setSettlements([...settlements.keys()]);
      }
      let initialExpansion: string[] | undefined;
      let initialStoredExpansion: string[] | undefined;
      if (ticket.slot === "tree" && current.persistExpansion !== false) {
        const nodes = (shown as TreeListData).nodes;
        initialStoredExpansion = resolveExpandedNodeIds(nodes, null, null, {
          defaultMode: current.defaultExpandMode ?? "none",
          storageKey: current.scope.section,
          workspaceId: current.scope.workspaceId,
        });
        initialExpansion = current.expandedParam === null
          ? initialStoredExpansion
          : resolveExpandedNodeIds(nodes, current.expandedParam, null, { defaultMode: "none" });
      }
      if (ticket.slot === "list") {
        listDepthRef.current = { key: ticket.key, depth: (value as PageWindow<Row>).rows.length };
      }
      dispatch({
        type: "settle",
        slot: ticket.slot,
        key: ticket.key,
        generation: ticket.generation,
        ok: true,
        value: shown,
        background: ticket.background,
        initialExpansion,
        initialStoredExpansion,
      });
      if (ticket.slot === current.entryRevealFrom && !revealedTargetRef.current) {
        const config = (current.reads as Record<string, ReadConfig<V, unknown>>)[ticket.slot];
        const id = config?.resolvedTarget?.(shown);
        if (id) {
          revealedTargetRef.current = true;
          dispatch({ type: "reveal", reveal: { id, minGeneration: 0 } });
        }
      }
      return shown;
    },
    [],
  );

  const startBatch = useCallback(
    (slots: readonly string[], run?: RunMembership, appendSlot?: string, background = false): Map<string, Ticket> => {
      const current = inputRef.current;
      const configs = current.reads as Record<string, ReadConfig<V, unknown>>;
      const registered = new Map<string, Ticket>();
      const queue = [...new Set(slots)];
      while (queue.length > 0) {
        const slot = queue.shift() as string;
        if (registered.has(slot)) {
          continue;
        }
        const key = effectiveKey(slot);
        if (key === null) {
          continue;
        }
        const previous = ticketsRef.current.get(slot);
        // A newer read supersedes this resource's pending one.
        // Keep a Refresh member busy when a newer read replaces its ticket.
        releaseBackgroundRead(previous);
        if (slot === "list") appendRef.current = null;
        generationRef.current += 1;
        let resolve!: (value: unknown) => void;
        let reject!: (error: unknown) => void;
        const promise = new Promise<unknown>((onResolve, onReject) => {
          resolve = onResolve;
          reject = onReject;
        });
        // A read nobody waits on must not surface as an unhandled rejection.
        promise.catch(() => undefined);
        const ticket: Ticket = {
          slot,
          key,
          generation: generationRef.current,
          state: "pending",
          append: slot === appendSlot,
          background,
          promise,
          resolve,
          reject,
          dependencies: new Set(),
          hidden: new Set(),
        };
        ticketsRef.current.set(slot, ticket);
        registered.set(slot, ticket);
        const committed = committedRef.current.get(slot);
        dispatch({
          type: "start",
          slot,
          key,
          generation: ticket.generation,
          background,
          seed:
            committed?.key === key
              ? { value: committed.value }
              : knownRef.current.has(key)
                ? { value: knownRef.current.get(key) }
                : null,
        });
        run?.pending.add(slot);
        // Reads that waited on the superseded read start again with this one.
        if (previous) {
          for (const other of ticketsRef.current.values()) {
            if (other !== ticket && other.state === "pending" && other.dependencies.has(previous)) {
              queue.push(other.slot);
            }
          }
        }
      }
      // Every ticket is registered before any request starts, so a read can
      // wait on another read of the same batch.
      for (const ticket of registered.values()) {
        const isCurrent = () => isLive(ticket);
        const context: ReadContext<V> = {
          isCurrent,
          append: ticket.append,
          need: (slot) => need(ticket, slot) as Promise<never>,
        };
        let load: () => Promise<unknown>;
        if (ticket.slot === "tree") {
          load = () => current.tree.load();
        } else if (ticket.slot === "list") {
          const remembered = listDepthRef.current;
          const depth = remembered?.key === ticket.key ? remembered.depth : 0;
          listDepthRef.current = { key: ticket.key, depth };
          load = () => readListWindow(current.list.load, {
            pageSize: current.list.pageSize, depth, rowId: current.list.rowId, isCurrent,
          });
        } else {
          const previous = committedRef.current.get(ticket.slot);
          load = () => configs[ticket.slot].load(context, previous?.key === ticket.key ? previous.value : null);
        }
        let promise: Promise<unknown>;
        try {
          promise = load();
        } catch (error) {
          promise = Promise.reject(error);
        }
        promise.then(
          (value) => {
            ticket.state = "ok";
            if (!isCurrent()) {
              ticket.resolve(value);
              return;
            }
            ticket.resolve(accept(ticket, value));
            settleRunMember(ticket.slot, ticket.slot === "tree");
          },
          (error: unknown) => {
            ticket.state = "error";
            ticket.reject(error);
            if (!isCurrent()) {
              return;
            }
            dispatch({
              type: "settle", slot: ticket.slot, key: ticket.key, generation: ticket.generation,
              ok: false, error, background: ticket.background,
            });
            settleRunMember(ticket.slot, false);
          },
        );
      }
      return registered;
    },
    [accept, effectiveKey, isLive, need, settleRunMember],
  );

  /**
   * Stops resources without replacing them. All of them stop before any read
   * that waited on them starts again, so a restarted read cannot register a
   * stopped resource anew, and none finishes with a stopped answer.
   */
  const stop = useCallback(
    (slots: readonly string[]) => {
      const stopped = new Set(slots);
      const previous: Ticket[] = [];
      for (const slot of stopped) {
        const ticket = ticketsRef.current.get(slot);
        if (ticket) {
          previous.push(ticket);
        }
        retire(slot);
        committedRef.current.delete(slot);
        dispatch({ type: "stop", slot });
      }
      const dependents = [...ticketsRef.current.values()]
        .filter(
          (other) =>
            !stopped.has(other.slot) &&
            other.state === "pending" &&
            previous.some((ticket) => other.dependencies.has(ticket)),
        )
        .map((other) => other.slot);
      if (dependents.length > 0) {
        startBatch(dependents);
      }
    },
    [retire, startBatch],
  );

  // Publish the committed inputs before effects use them.
  useLayoutEffect(() => {
    inputRef.current = input;
    startBatchRef.current = startBatch;
  });

  useLayoutEffect(() => {
    if (scopeRef.current === scopeKey) {
      return;
    }
    // Another authority, workspace or section: nothing of the old scope lands.
    scopeRef.current = scopeKey;
    lifetimeRef.current = {};
    visitRef.current = {};
    for (const ticket of ticketsRef.current.values()) releaseBackgroundRead(ticket);
    ticketsRef.current.clear();
    committedRef.current.clear();
    knownRef.current.clear();
    settlementsRef.current.clear();
    setSettlements([]);
    listDepthRef.current = null;
    appendRef.current = null;
    runRef.current = null;
    dispatch({ type: "scope", scope: { key: scopeKey, workspaceId, section } });
  }, [scopeKey, section, workspaceId]);

  // One transition for entering a visit and an explicit URL expansion, so the
  // entry reveal applies on top of the URL's baseline.
  const visitKey = JSON.stringify([scopeKey, input.visitKey]);
  const entryRevealKey = JSON.stringify([scopeKey, input.entryRevealKey ?? input.visitKey]);
  const routeRef = useRef<{ visitKey: string | null; entryRevealKey: string | null; param: string | null }>({
    visitKey: null,
    entryRevealKey: null,
    param: input.expandedParam,
  });
  useLayoutEffect(() => {
    const previous = routeRef.current;
    const visit = previous.visitKey !== visitKey;
    const reveal = previous.entryRevealKey !== entryRevealKey;
    const paramChanged = previous.param !== input.expandedParam;
    routeRef.current = { visitKey, entryRevealKey, param: input.expandedParam };
    if (visit) {
      visitRef.current = {};
      // Keep a confirmed response for the immediate destination of a write.
      // An unrelated visit cannot carry it forward to a later return.
      const landingKeys = Object.keys(inputRef.current.reads).map(effectiveKey);
      for (const key of knownRef.current.keys()) {
        if (!landingKeys.includes(key)) knownRef.current.delete(key);
      }
    }
    if (reveal || paramChanged) {
      if (reveal) revealedTargetRef.current = false;
      dispatch({
        type: "route",
        visit: reveal,
        revealId: input.entryRevealId,
        param: paramChanged ? input.expandedParam : undefined,
      });
    }
  }, [effectiveKey, entryRevealKey, input.entryRevealId, input.expandedParam, visitKey]);

  // Read every declared resource whose key changed; stop those without a key.
  const slotKeys: Array<[string, string | null]> = ["tree", "list", ...Object.keys(input.reads)].map((slot) => {
    const config = (input.reads as Record<string, ReadConfig<V, unknown>>)[slot];
    if (config?.enabled && !config.enabled((dependency) => {
      const entry = state.records[dependency];
      return entry && entry.key === declaredKey(input, scopeKey, dependency) ? entry.value as never : null;
    })) {
      return [slot, null];
    }
    return [slot, declaredKey(input, scopeKey, slot)];
  });
  const readSignature = JSON.stringify(slotKeys);
  // A layout effect: the ledger follows a key change before any callback of
  // the new render (Load more, a write) can act on the old key.
  useLayoutEffect(() => {
    const changed: string[] = [];
    const stopped: string[] = [];
    for (const [slot, key] of JSON.parse(readSignature) as Array<[string, string | null]>) {
      const ticket = ticketsRef.current.get(slot);
      if (key === null) {
        if (ticket || committedRef.current.has(slot)) {
          stopped.push(slot);
        }
        continue;
      }
      if (ticket?.key !== key) {
        changed.push(slot);
      }
    }
    if (stopped.length > 0) {
      stop(stopped);
    }
    if (changed.length > 0) {
      startBatch(changed);
    }
  }, [readSignature, startBatch, stop]);

  // StrictMode replays the read effect with fresh tickets for the same owner.
  useLayoutEffect(() => {
    const tickets = ticketsRef.current;
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      for (const ticket of tickets.values()) releaseBackgroundRead(ticket);
      tickets.clear();
      appendRef.current = null;
      runRef.current = null;
    };
  }, []);

  // Store the expansion under the scope it belongs to, only after a change.
  const { expansion } = state;
  const persistExpansion = input.persistExpansion !== false;
  const writtenExpansion = useRef<{ scope: string; changes: number } | null>(null);
  useLayoutEffect(() => {
    if (!persistExpansion || !expansion.initialized || expansion.changes === 0) {
      writtenExpansion.current = null;
      return;
    }
    if (writtenExpansion.current?.scope === state.scope && writtenExpansion.current.changes === expansion.changes) {
      return;
    }
    writeExpandedNodeIdsToStorage(expansion.section, expansion.storedIds, expansion.workspaceId);
    writtenExpansion.current = { scope: state.scope, changes: expansion.changes };
  }, [expansion.changes, expansion.storedIds, expansion.initialized, expansion.section, expansion.workspaceId, persistExpansion, state.scope]);

  const loadMore = useCallback(() => {
    const current = inputRef.current;
    const ticket = ticketsRef.current.get("list");
    const committed = committedRef.current.get("list");
    // Only from the list that is shown, with no replacement under way. After
    // a failed replacement the shown list still pages on.
    if (
      !ticket ||
      ticket.key !== effectiveKey("list") ||
      ticket.state === "pending" ||
      !committed ||
      committed.key !== ticket.key ||
      appendRef.current
    ) {
      return;
    }
    const loaded = committed.value as PageWindow<Row>;
    const cursor = loaded.nextCursor;
    if (!loaded.hasMore || !cursor) {
      return;
    }
    const append = { hidden: new Set<string>() };
    appendRef.current = append;
    dispatch({ type: "appendStart" });
    const stillCurrent = () => appendRef.current === append && ticketsRef.current.get("list") === ticket;
    let request: Promise<PageWindow<Row>>;
    try {
      request = current.list.load(cursor, current.list.pageSize);
    } catch (error) {
      request = Promise.reject(error);
    }
    request.then(
      (page) => {
        if (!stillCurrent()) {
          return;
        }
        const consumed = new Set([...(committedRef.current.get("list")?.cursors ?? []), cursor]);
        if (invalidContinuation(page.hasMore, page.nextCursor, consumed)) {
          dispatch({
            type: "appendSettle",
            key: ticket.key,
            generation: ticket.generation,
            cursor,
            error: new ListCursorError("The list did not advance"),
          });
          appendRef.current = null;
          return;
        }
        // Append to the list as it is now: a removal while the page was
        // loading stays removed.
        const base = committedRef.current.get("list");
        const baseWindow = base?.value as PageWindow<Row> | undefined;
        if (!base || base.key !== ticket.key || baseWindow?.nextCursor !== cursor) {
          appendRef.current = null;
          return;
        }
        const filtered = withoutHidden("list", page, append.hidden, current.list.rowId) as PageWindow<Row>;
        const seen = new Set<string>();
        const rows: Row[] = [];
        for (const row of [...baseWindow.rows, ...filtered.rows]) {
          const id = current.list.rowId(row);
          if (!seen.has(id)) {
            seen.add(id);
            rows.push(row);
          }
        }
        const value: PageWindow<Row> = {
          rows,
          nextCursor: page.nextCursor,
          hasMore: page.hasMore,
          total: filtered.total ?? baseWindow.total,
        };
        committedRef.current.set("list", { ...base, value, cursors: [...(base.cursors ?? []), cursor] });
        const previousDepth = listDepthRef.current?.depth ?? baseWindow.rows.length;
        listDepthRef.current = { key: ticket.key, depth: previousDepth + rows.length - baseWindow.rows.length };
        dispatch({ type: "appendSettle", key: ticket.key, generation: ticket.generation, cursor, value });
        // Released only once the new cursor is committed above.
        appendRef.current = null;
      },
      (error: unknown) => {
        if (!stillCurrent()) {
          return;
        }
        dispatch({ type: "appendSettle", key: ticket.key, generation: ticket.generation, cursor, error });
        appendRef.current = null;
      },
    );
  }, [effectiveKey]);

  const read = useCallback(async (slots: readonly string[], options?: { append?: string }) => {
    const tickets = startBatch(slots, undefined, options?.append);
    await Promise.allSettled([...tickets.values()].map((ticket) => ticket.promise));
  }, [startBatch]);

  const readCurrent = useCallback(async <K extends Slot<V>>(slot: K): Promise<V[K] | null> => {
    const key = effectiveKey(slot);
    if (key === null) return null;
    const visit = visitRef.current;
    const existing = ticketsRef.current.get(slot);
    let ticket = existing?.key === key ? existing : startBatch([slot]).get(slot);
    while (ticket && ticket.key === key && visitRef.current === visit) {
      try {
        const value = await ticket.promise;
        if (isLive(ticket) && visitRef.current === visit) return value as V[K];
      } catch (error) {
        if (isLive(ticket) && visitRef.current === visit) throw error;
      }
      const next = ticketsRef.current.get(slot);
      if (next === ticket) return null;
      ticket = next;
    }
    return null;
  }, [effectiveKey, isLive, startBatch]);

  const readInBackground = useCallback(async <K extends Slot<V>>(
    origin: Origin, slot: K, targetId: string, versionId: string | undefined,
  ): Promise<V[K] | undefined> => {
    if (!origin.sameVisit()) return;
    const previous = ticketsRef.current.get(slot);
    // A scheduled read can resume after a failed foreground read has settled.
    if (previous?.state === "pending") return;
    const committed = committedRef.current.get(slot);
    const config = (inputRef.current.reads as Record<string, ReadConfig<V, unknown>>)[slot];
    if (!committed || committed.key !== effectiveKey(slot) ||
      config?.resolvedTarget?.(committed.value) !== targetId ||
      config.resolvedVersion?.(committed.value) !== versionId) return;
    const ticket = startBatch([slot], undefined, undefined, true).get(slot);
    if (!ticket) return;
    const value = await ticket.promise.catch(() => undefined);
    if (origin.sameVisit() && isLive(ticket)) return value as V[K] | undefined;
  }, [effectiveKey, isLive, startBatch]);

  const refresh = useCallback(
    (slots: readonly string[]) => {
      generationRef.current += 1;
      const run: RunMembership = { id: generationRef.current, pending: new Set(), treeAccepted: false };
      // A new run replaces the previous one; the previous one never announces.
      runRef.current = run;
      dispatch({ type: "run", run: { id: run.id, status: "running" } });
      startBatch(slots, run);
      if (run.pending.size === 0 && runRef.current === run) {
        runRef.current = null;
        dispatch({ type: "run", run: { id: run.id, status: "settled", announce: false } });
      }
    },
    [startBatch],
  );

  const captureOrigin = useCallback((): Origin => {
    const lifetime = lifetimeRef.current;
    const visit = visitRef.current;
    const sameScope = () => mountedRef.current && lifetimeRef.current === lifetime;
    return { sameScope, sameVisit: () => sameScope() && visitRef.current === visit };
  }, []);

  const runTargetWrite: RunTargetWrite = useCallback(async (origin, targetId, versionId, request, onConfirmed, onRejected) => {
    const settlements = settlementsRef.current;
    if (!origin.sameScope() || [...settlements.keys()].some((entry) => matchesSettlement(entry, targetId, versionId))) {
      return;
    }
    const entry = { targetId, versionId };
    settlements.set(entry, null);
    setSettlements([...settlements.keys()]);
    const settleAfter = (registerReads: () => SettlementReads, requiredVersionId?: string) => {
      // Only reads registered after the write result can release the lock.
      const afterGeneration = generationRef.current;
      let reads: SettlementReads = undefined;
      try {
        reads = registerReads();
      } finally {
        if (origin.sameScope()) {
          if (reads?.length) {
            settlements.set(entry, { afterGeneration, pendingSlots: new Set(reads), requiredVersionId });
          } else if (settlements.delete(entry)) {
            setSettlements([...settlements.keys()]);
          }
        }
      }
    };
    let result;
    try {
      result = await request();
    } catch (error) {
      settleAfter(() => {
        if (!onRejected) throw error;
        return onRejected(error);
      }, versionId);
      return;
    }
    if (origin.sameScope()) {
      settleAfter(() => onConfirmed(result));
    }
  }, []);

  const confirmedChange = useCallback(
    (origin: Origin, change: ScreenChange<V>) => {
      if (!origin.sameScope()) {
        return;
      }
      const current = inputRef.current;
      const configs = current.reads as Record<string, ReadConfig<V, unknown>>;
      const rowId = current.list.rowId;
      const matchesTarget = (slot: string, id: string) => {
        const config = configs[slot];
        if (config?.target === id) return true;
        const entry = committedRef.current.get(slot);
        return entry && entry.key === effectiveKey(slot) && config?.resolvedTarget?.(entry.value) === id;
      };
      // Every target removed by this write: the named one and those under
      // removed nodes. Each is hidden and its reads stop, so an answer read
      // before the write cannot show it again.
      const removedNodes = new Set(change.removedNodeIds ?? []);
      const treeEntry = committedRef.current.get("tree");
      const tree = treeEntry?.key === effectiveKey("tree") ? treeEntry : undefined;
      const removedTargets = new Set(
        (tree ? (tree.value as TreeListData).nodes : [])
          .filter((node) => removedNodes.has(node.id) && node.target_id)
          .map((node) => node.target_id as string),
      );
      for (const id of change.removedTargets ?? []) {
        removedTargets.add(id);
      }
      if (removedTargets.size > 0 || removedNodes.size > 0) {
        // A removal fences only requests already in flight. A new detail,
        // tree or list answer can show the target if the server includes it.
        // Each old request keeps its own fence even if a newer sibling wins.
        for (const ticket of ticketsRef.current.values()) {
          if (ticket.state === "pending") {
            for (const id of removedTargets) ticket.hidden.add(id);
          }
        }
        if (appendRef.current) {
          for (const id of removedTargets) appendRef.current.hidden.add(id);
        }
        // Kept write responses only save a read; none may outlive a removal.
        knownRef.current.clear();
        // A read that can show its removal ends with it; the others stop.
        const matched = Object.keys(configs)
          // Removed nodes match reads of those nodes, such as a folder route.
          .map((slot) => [slot, [...removedTargets, ...removedNodes].find((id) => matchesTarget(slot, id))] as const)
          .filter((entry): entry is readonly [string, string] => entry[1] !== undefined);
        const ended: Array<{ slot: string; key: string; value: unknown; ready: true }> = [];
        for (const [slot, id] of matched) {
          const key = effectiveKey(slot);
          const config = configs[slot];
          if (key === null || !config.removed) continue;
          const value = config.removed(id);
          retire(slot);
          committedRef.current.set(slot, { key, generation: generationRef.current, value });
          ended.push({ slot, key, value, ready: true });
        }
        stop(matched.map(([slot]) => slot).filter((slot) => !ended.some((entry) => entry.slot === slot)));
        if (ended.length > 0) {
          dispatch({ type: "patch", slots: ended });
        }
      }
      let patchedTree: TreeListData | undefined;
      if (tree && (change.insertedNode || change.updatedNode || removedNodes.size > 0 || removedTargets.size > 0)) {
        const value = withoutHidden("tree", tree.value, removedTargets, rowId) as TreeListData;
        let nodes = value.nodes.filter((node) => !removedNodes.has(node.id));
        const { insertedNode } = change;
        if (insertedNode && !nodes.some((node) => node.id === insertedNode.id)) {
          nodes.push(insertedNode);
        }
        if (change.updatedNode) nodes = replaceTreeNode(nodes, change.updatedNode);
        patchedTree = { ...value, nodes };
        tree.value = patchedTree;
      }
      const listEntry = committedRef.current.get("list");
      const list = listEntry?.key === effectiveKey("list") ? listEntry : undefined;
      let patchedList: PageWindow<Row> | undefined;
      if (list && (removedNodes.size > 0 || removedTargets.size > 0)) {
        patchedList = withoutHidden("list", list.value, removedTargets, rowId) as PageWindow<Row>;
        list.value = patchedList;
      }
      const patches: Array<{ slot: string; key: string; value: unknown }> = [];
      if (tree && patchedTree) {
        patches.push({ slot: "tree", key: tree.key, value: patchedTree });
      }
      if (list && patchedList) {
        patches.push({ slot: "list", key: list.key, value: patchedList });
      }
      const slots: string[] = [...(change.invalidate ?? [])];
      if (removedTargets.size > 0 && (appendRef.current || ticketsRef.current.get("list")?.state === "pending")) {
        slots.push("list");
      }
      if (change.target) {
        for (const slot of change.target.invalidate) {
          if (slot !== change.target.defer && matchesTarget(slot, change.target.id)) slots.push(slot);
        }
      }
      if (change.known) {
        const { slot, key: resourceKey, value } = change.known;
        const key = JSON.stringify([scopeRef.current, slot, resourceKey]);
        const matchesCurrent = key === effectiveKey(slot);
        const committed = committedRef.current.get(slot);
        const expected = change.known.expectedVersion;
        const config = configs[slot];
        const matchesVersion = expected === undefined ||
          (committed?.key === key && Boolean(config?.resolvedTarget?.(committed.value)) &&
            (config.resolvedVersion?.(committed.value) ?? null) === expected);
        if (matchesVersion && (change.known.currentOnly ? matchesCurrent : origin.sameVisit())) {
          if (committed?.key === key) {
            committed.value = value;
          } else {
            knownRef.current.set(key, value);
          }
          patches.push({ slot, key, value });
          // A pre-write answer must not replace this returned record.
          if (matchesCurrent) slots.push(slot);
        }
      }
      if (patches.length > 0) dispatch({ type: "patch", slots: patches });
      const tickets = startBatch(slots);
      if (change.revealNodeId) {
        const minGeneration =
          tickets.get("tree")?.generation ?? (ticketsRef.current.get("tree")?.generation ?? 0) + 1;
        const creation = change.insertedNode?.id === change.revealNodeId
          ? { parentId: change.insertedNode.parent_id }
          : undefined;
        dispatch({ type: "reveal", reveal: { id: change.revealNodeId, minGeneration, creation } });
      }
      return change.target?.invalidate.filter((slot) => configs[slot]?.settlesWrites);
    },
    [effectiveKey, retire, startBatch, stop],
  );

  const revealCreatedTarget = useCallback((origin: Origin, id: string, parentId?: string) => {
    if (!origin.sameScope()) return;
    dispatch({
      type: "reveal",
      reveal: { id, minGeneration: generationRef.current + 1, creation: { parentId } },
    });
  }, []);

  const setExpanded = useCallback((ids: readonly string[]) => {
    dispatch({ type: "expanded", ids: [...ids] });
  }, []);

  // Only records whose key is the current one are shown.
  const scoped = state.scope === scopeKey;
  const records = {} as Record<string, ReadState<unknown>>;
  for (const [slot, key] of slotKeys) {
    const record = scoped ? state.records[slot] : undefined;
    records[slot] =
      record && key !== null && record.key === key
        ? { value: record.value, status: record.status, error: record.error, revision: record.revision }
        : { value: null, status: key === null ? "idle" : "pending", error: null, revision: 0 };
  }
  const listKey = slotKeys[1][1];
  const listShown = scoped && listKey !== null && state.records.list?.key === listKey;

  return {
    records: records as TreeScreenResources<Row, Extra>["records"],
    expandedIds: scoped ? state.expansion.ids : [],
    setExpanded,
    revealCreatedTarget,
    append: listShown ? state.append : { pending: false, error: null },
    loadMore,
    read,
    readCurrent,
    readInBackground,
    refresh,
    refreshRun: scoped ? state.refreshRun : null,
    captureOrigin,
    confirmedChange,
    runTargetWrite,
    settling: (targetId, versionId) => scoped && settlements.some((entry) => matchesSettlement(entry, targetId, versionId)),
  };
}
