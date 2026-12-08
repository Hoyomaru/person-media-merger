"use strict";
// One keymap for every review screen; a key means the same on every screen (the Keys table in DESIGN.md).
// Keys: "Enter", "1".."9", "x", "n", "z", "+", "ArrowRight", "Ctrl+Enter",
// "Alt+ArrowLeft", "Shift+1".."Shift+9" (by key position, whatever the layout prints on it),
// plus "radio:prev"/"radio:next" for the arrow keys inside a radio group of photos.
// Enter, Space and ArrowRight belong to the focused control when it is a link, a button (other than a photo or a mark),
// an input or a segmented control.
function pmmKeymap(map) {
  // Looked up on every key press, so a page can add keys to `map` after this call.
  const lookup = (name) => { const want = name.toLowerCase(); for (const k of Object.keys(map)) if (k.toLowerCase() === want) return map[k]; return null; };
  document.addEventListener("keydown", (e) => {
    const t = e.target instanceof Element ? e.target : document.body;
    // text entry keeps its keys; a checkbox or radio (the bulk list) still lets V, Z and Ctrl+Enter through
    if (t.closest('input:not([type="checkbox"]):not([type="radio"]), textarea, select, [contenteditable]')) return;
    const owned = t.closest('a, button:not(.frame):not(.pick), [role="group"]');
    const inRadio = t.closest('[role="radiogroup"]');
    let name = e.key;
    if (inRadio && (name === "ArrowRight" || name === "ArrowLeft")) name = name === "ArrowRight" ? "radio:next" : "radio:prev";
    else if (owned && !e.ctrlKey && (name === "Enter" || name === "ArrowRight" || name === " ")) return;
    if (e.shiftKey && !e.ctrlKey && !e.altKey && /^Digit[1-9]$/.test(e.code)) name = "Shift+" + e.code.slice(5);
    else if (e.ctrlKey) name = "Ctrl+" + name;
    else if (e.altKey) name = "Alt+" + name;
    else if (e.metaKey) return;
    const fn = lookup(name);
    if (!fn) return;
    e.preventDefault();
    // a held key repeats only movement (the arrows); a held Enter, X or Z must not answer group after group
    if (e.repeat && !e.key.startsWith("Arrow")) return;
    fn(e);
  });
}

// One of these in the Tab order, the rest reached with the arrow keys (roving tabindex): a list's rows, the marks of
// one group, the buttons of a segmented control.
function pmmStop(items, one) {
  items.forEach((x) => { x.tabIndex = x === one ? 0 : -1; });
}

// Rows that ↑↓ walk (the bulk tables, the structure list, the list view's groups). rove: one row's stop in the Tab
// order at a time (roving tabindex; also(row, on) for parts that go with it), stop(row): the element that takes the
// focus (default: the row). go(i) focuses row i (kept inside the list) and scrolls it into view; at() is the row
// holding the focus (-1: none); arrows(e) is a keydown handler for the list's own element.
function pmmRows(rows, { stop = (r) => r, rove = true, also = null } = {}) {
  const at = () => rows.findIndex((r) => r.contains(document.activeElement));
  function go(i) {
    if (!rows.length) return -1;
    i = Math.max(0, Math.min(rows.length - 1, i));
    if (rove) { pmmStop(rows.map(stop), stop(rows[i])); if (also) rows.forEach((r, j) => also(r, j === i)); }
    stop(rows[i]).focus({ preventScroll: true });
    rows[i].scrollIntoView({ block: "nearest" });
    return i;
  }
  const step = (d) => { const i = at(); return go(i < 0 ? 0 : i + d); };
  const arrows = (e) => {
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    e.preventDefault();
    step(e.key === "ArrowDown" ? 1 : -1);
  };
  if (rove && rows.length) { pmmStop(rows.map(stop), stop(rows[0])); if (also) rows.forEach((r, j) => also(r, j === 0)); }
  return { go, at, step, arrows };
}
