// Focus-trap helper extracted from Dialog so it can be reused by any
// modal-like surface (Dialog, MobileDrawer, BottomSheet, etc.) that
// needs to keep keyboard focus inside a container while open.

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "button:not([disabled])",
  "input:not([disabled])",
  "textarea:not([disabled])",
  "select:not([disabled])",
  'details > summary:first-of-type:not([tabindex="-1"])',
  'audio[controls]:not([tabindex="-1"])',
  'video[controls]:not([tabindex="-1"])',
  'iframe:not([tabindex="-1"])',
  '[contenteditable]:not([contenteditable="false"]):not([tabindex="-1"])',
  '[tabindex]:not([tabindex="-1"])',
].join(", ");

// Media controls and frames move focus among their own controls while the
// element itself stays the active element, so Tab is left to the browser
// there instead of wrapping at the element.
const INNER_FOCUS_SELECTOR = "audio, video, iframe";

/**
 * Collect the visible, tab-reachable elements inside `container`.
 *
 * Elements that are inert or not shown cannot take focus: those without a
 * box, in the closed part of a disclosure (which keeps its boxes in
 * Chromium), or `visibility: hidden`. Where `checkVisibility` is missing
 * (jsdom), having no offset parent stands for not shown, and the focused
 * element counts as shown.
 */
export function focusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(
    container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
  ).filter((element) =>
    !element.closest("[inert]") && (
      typeof element.checkVisibility === "function"
        ? element.checkVisibility({ visibilityProperty: true })
        : element.offsetParent !== null || element === document.activeElement
    ),
  );
}

/** Focus `target`, or `container` when `target` does not take the focus. */
export function focusWithin(container: HTMLElement, target: HTMLElement | undefined): void {
  target?.focus();
  if (!container.contains(document.activeElement)) {
    container.focus();
  }
}

/**
 * Handle a Tab/Shift+Tab keydown so that focus stays within `container`.
 *
 * Behaviour:
 * - If the container has no focusable descendants, focus is forced back
 *   onto the container itself.
 * - If the current focus is outside the container, focus jumps to the
 *   first focusable element inside.
 * - Tab from the last focusable wraps to the first; Shift+Tab from the
 *   first, or from the container itself (where a dialog starts), wraps to
 *   the last. At media or a frame the browser moves on through its own
 *   controls; the surface catches focus that leaves past either end (Dialog
 *   does so with focus guards).
 * - `wrapAround`, when given, makes the wrap instead: it is told which end
 *   to reach, and the key's default action is left to the browser. A key
 *   whose default action a handler inside has canceled wraps as without it.
 */
export function trapTabFocus(
  event: KeyboardEvent,
  container: HTMLElement | null,
  wrapAround?: (edge: "first" | "last") => void,
): void {
  if (!container) {
    return;
  }
  const focusable = focusableElements(container);
  if (focusable.length === 0) {
    event.preventDefault();
    container.focus();
    return;
  }
  if (
    document.activeElement instanceof Node &&
    !container.contains(document.activeElement)
  ) {
    event.preventDefault();
    focusWithin(container, focusable[0]);
    return;
  }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const active = document.activeElement;
  const wrap = (edge: "first" | "last") => {
    if (wrapAround && !event.defaultPrevented) {
      wrapAround(edge);
      return;
    }
    event.preventDefault();
    focusWithin(container, edge === "first" ? first : last);
  };
  if (
    event.shiftKey &&
    (active === container || (active === first && !first.matches(INNER_FOCUS_SELECTOR)))
  ) {
    wrap("last");
    return;
  }
  if (!event.shiftKey && active === last && !last.matches(INNER_FOCUS_SELECTOR)) {
    wrap("first");
  }
}
