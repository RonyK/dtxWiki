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
 * Mirrors the previous in-line Dialog logic: invisible nodes
 * (`offsetParent === null`) are filtered out unless they are the
 * currently focused element (which legitimately may not have a parent
 * offset in jsdom but should still participate in the cycle).
 */
export function focusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(
    container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
  ).filter(
    (element) =>
      element.offsetParent !== null || element === document.activeElement,
  );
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
 */
export function trapTabFocus(
  event: KeyboardEvent,
  container: HTMLElement | null,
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
    focusable[0].focus();
    return;
  }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const active = document.activeElement;
  if (
    event.shiftKey &&
    (active === container || (active === first && !first.matches(INNER_FOCUS_SELECTOR)))
  ) {
    event.preventDefault();
    last.focus();
    return;
  }
  if (!event.shiftKey && active === last && !last.matches(INNER_FOCUS_SELECTOR)) {
    event.preventDefault();
    first.focus();
  }
}
