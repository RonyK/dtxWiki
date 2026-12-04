import { useEffect, useRef, useState, type MutableRefObject } from "react";

import { listTreeData, type TreeListData } from "../api/workspace";
import { nextExpandedNodeIds } from "./treeRouteState";

export type TreeRefreshOptions = {
  /** Folders to open so a node that just moved stays in view. */
  revealNodeIds?: Array<string | null>;
  /** Also re-read the first page of the section's list. */
  refreshOverview?: boolean;
};

type ShownParts = { tree?: boolean; overview?: boolean };

/**
 * How every TreeRail screen refreshes after a tree change: re-read the tree
 * (and the section's list when asked), keep what the screen shows, and apply
 * expansion to the latest state. The screen only maps the answers onto its
 * own state in `apply`.
 *
 * Every read of the tree or the list on the screen takes a number in one
 * order (`begin`), and what is shown only moves forward (`claim`): the
 * refreshes here, the screen's full load (`fullLoad`) and any other read the
 * screen makes after a change, so none shows data older than what another
 * already showed. A change the screen keeps only locally because its own read
 * failed (a folder appended after a failed tree read) is not in this order;
 * the next read that succeeds corrects the screen.
 */
export function useTreeRefresh<Overview>({
  section,
  workspaceId,
  routeIdentity,
  routeIdentityRef,
  overviewKey = "",
  loadOverview,
  updateExpandedNodeIds,
  apply,
  clearError,
  showError,
  failureMessage,
}: {
  section: "context" | "agent" | "library";
  workspaceId: string | null | undefined;
  /** The route the refresh starts on; answers for a route left meanwhile are dropped. */
  routeIdentity: string;
  routeIdentityRef: MutableRefObject<string>;
  /** The list query (filter, page size); a list read for an older query is dropped. */
  overviewKey?: string;
  loadOverview: (workspaceId: string) => Promise<Overview>;
  updateExpandedNodeIds: (update: (current: string[]) => string[]) => void;
  /** `tree` is null when a newer read already showed a newer tree. */
  apply: (tree: TreeListData | null, overview: Overview | null) => void;
  clearError: () => void;
  showError: (error: unknown, fallback: string) => void;
  failureMessage: string;
}) {
  const [refreshing, setRefreshing] = useState(false);
  const requestRef = useRef(0);
  const shownTreeRef = useRef(0);
  const shownOverviewRef = useRef(0);
  const fullLoadRef = useRef({ request: 0, route: "" });
  const overviewKeyRef = useRef(overviewKey);
  useEffect(() => {
    overviewKeyRef.current = overviewKey;
  }, [overviewKey]);

  /** The number of a read about to start. */
  function begin() {
    return ++requestRef.current;
  }

  function newer(request: number, { tree = true, overview = true }: ShownParts = {}) {
    return (
      (!tree || request > shownTreeRef.current) &&
      (!overview || request > shownOverviewRef.current)
    );
  }

  /**
   * Called where a read's answer would be shown: true, and recorded as shown,
   * when no newer read already showed the same parts; false means the answer
   * is older than the screen and must not replace those parts.
   */
  function claim(request: number, parts: ShownParts = {}) {
    if (!newer(request, parts)) return false;
    if (parts.tree ?? true) shownTreeRef.current = request;
    if (parts.overview ?? true) shownOverviewRef.current = request;
    return true;
  }

  /**
   * Never rejects: the change before a refresh has already succeeded, so a
   * failed read is reported in the screen's banner and the change's dialog or
   * rail announcement still reports the change itself. A failure older than
   * what the screen shows is not reported.
   */
  async function refresh({
    revealNodeIds = [],
    refreshOverview = false,
  }: TreeRefreshOptions = {}): Promise<void> {
    if (!workspaceId) {
      return;
    }
    const originRouteIdentity = routeIdentity;
    // The key of the render whose `loadOverview` makes this request.
    const originOverviewKey = overviewKey;
    const request = begin();
    let tree: TreeListData;
    let overview: Overview | null = null;
    let overviewError: unknown = null;
    try {
      [tree, overview] = await Promise.all([
        listTreeData(workspaceId, section),
        refreshOverview
          ? loadOverview(workspaceId).catch((exc: unknown) => {
              overviewError = exc;
              return null;
            })
          : Promise.resolve(null),
      ]);
    } catch (exc) {
      // A failure older than what is shown says nothing about the screen.
      if (
        routeIdentityRef.current !== originRouteIdentity ||
        !newer(request, { overview: refreshOverview })
      ) {
        return;
      }
      showError(exc, failureMessage);
      return;
    }
    if (routeIdentityRef.current !== originRouteIdentity) {
      return;
    }
    // An answer older than one already shown must not put an older tree or
    // list back; its reveal still applies. A list read for a query the actor
    // has since changed (another filter) is dropped too.
    const newestTree = claim(request, { overview: false });
    const sameQuery = refreshOverview && overviewKeyRef.current === originOverviewKey;
    const newestOverview = sameQuery && !overviewError && claim(request, { tree: false });
    // A failed list read keeps the list on screen and says so, unless a newer
    // list is already shown.
    if (sameQuery && overviewError !== null && newer(request, { tree: false })) {
      showError(overviewError, failureMessage);
    }
    updateExpandedNodeIds((current) =>
      nextExpandedNodeIds(current, {
        nodes: newestTree ? tree.nodes : undefined,
        revealIds: revealNodeIds,
      }),
    );
    apply(newestTree ? tree : null, newestOverview ? overview : null);
  }

  /**
   * The screen's full load in the same order: `start` where the loader
   * begins, `current` where useAsyncLoad settles it (false makes it load
   * again: a read showed something newer, or the route the load resolved its
   * selection for has changed), `shown` where its result is accepted.
   */
  const fullLoad = {
    start() {
      fullLoadRef.current = { request: begin(), route: routeIdentityRef.current };
    },
    current() {
      const { request, route } = fullLoadRef.current;
      return newer(request) && routeIdentityRef.current === route;
    },
    shown() {
      claim(fullLoadRef.current.request);
    },
  };

  /**
   * A read that follows a change for the route it started on: null when the
   * read failed (reported in the banner) or the route has changed since.
   */
  async function followUp<T>(read: () => Promise<T>, fallback: string): Promise<T | null> {
    const originRouteIdentity = routeIdentity;
    try {
      const result = await read();
      return routeIdentityRef.current === originRouteIdentity ? result : null;
    } catch (exc) {
      if (routeIdentityRef.current === originRouteIdentity) {
        showError(exc, fallback);
      }
      return null;
    }
  }

  // The rail's Refresh button: the tree and the list, failures in the banner.
  async function refreshFromRail() {
    if (refreshing) {
      return;
    }
    setRefreshing(true);
    clearError();
    try {
      await refresh({ refreshOverview: true });
    } finally {
      setRefreshing(false);
    }
  }

  // After a delete the screen applied itself, answers already on their way
  // (refreshes, the full load, other reads) describe the tree from before it
  // and must not bring deleted rows back. The caller refreshes right after,
  // so what those answers carried besides arrives with a newer read.
  function dropPending() {
    claim(begin());
  }

  return {
    refresh,
    refreshFromRail,
    refreshing,
    dropPending,
    begin,
    claim,
    fullLoad,
    followUp,
  };
}
