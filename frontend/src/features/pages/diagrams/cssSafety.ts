/** A `url()` that refers to an element by id: the quote and the id. */
export const LOCAL_URL_PATTERN = /url\(\s*(["']?)#([\w-]+)\1\s*\)/gi;

// Only a reference to an element of the same SVG (a marker, gradient or clip
// path) may cross: any other url() would load once the diagram is shown.
// Escapes are refused outright because CSS decodes them, so `u\72l(` is a
// url() the patterns here would not see.
export function hasUnsafeCss(value: string, owner: Document) {
  if (/\\|@import|expression\s*\(/i.test(value)) {
    return true;
  }
  const urls = value.match(/url\s*\(/gi)?.length ?? 0;
  const fragments = Array.from(
    value.matchAll(LOCAL_URL_PATTERN),
    (match) => match[2],
  );
  return urls !== fragments.length || fragments.some((id) => !owner.getElementById(id));
}
