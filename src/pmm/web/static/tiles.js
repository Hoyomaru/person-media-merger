"use strict";
// The tile pages of Pre (/pre, /pre/faceless, /pre/main, /pre/scene): one question of tiles at a time.
// Left/Right: one tile, Space: check or uncheck, Enter: decide the checked tiles (the unchecked ones are not),
// X: none of them, N: later, Z: undo the last answer (kept in localStorage, one list per page).

// The page's undo list, its Z and the 取り消す button of a toast carried to the next page.
const pmmTileUndo = (key, url) => pmmAnswerUndo(key, url, (n) => `直前の判断を取り消しました（${n} 件はその後に決め直されていたので、そのままにしました）`);

// The tiles and keys of one question. o: undo (pmmTileUndo), here (this question's URL, the undo goes back to it),
// answer(all, ids) -> { path, body, said } (all === false: X, none of them; ids(checked) the tiles' values),
// next() -> the URL after an answer, later() -> the URL of N.
function pmmTiles(root, o) {
  const tiles = Array.from(root.querySelectorAll(".pre-tile"));
  let at = 0;

  function draw() {
    tiles.forEach((t, i) => {
      t.classList.toggle("cur", i === at);
      if (i === at) t.setAttribute("aria-current", "true"); else t.removeAttribute("aria-current");  // for screen readers too
      t.classList.toggle("off", !t.querySelector("[data-check]").checked);
    });
    if (tiles[at]) tiles[at].scrollIntoView({ block: "nearest" });
  }
  function toggle(i) {
    const box = tiles[i] && tiles[i].querySelector("[data-check]");
    if (!box) return;
    box.checked = !box.checked;
    draw();
  }
  tiles.forEach((t, i) => t.addEventListener("click", (e) => { e.preventDefault(); at = i; toggle(i); }));

  const ids = (checked) => tiles.map((t) => t.querySelector("[data-check]"))
    .filter((b) => b.checked === checked).map((b) => Number(b.value));

  // one answer at a time: a second Enter (or Enter and X) while the first is out sends nothing
  const decide = pmmOnce(async (all) => {
    const { path, body, said } = o.answer(all, ids);
    try {
      const r = await pmmPost(path, body);
      o.undo.push({ undo: r.undo, back: o.here });
      toastNext(said + (r.stale ? PMM_STALE_NOTE : ""), { undo: true });
      location.href = o.next();
    } catch (e) { pmmError(e); }
  });
  const later = () => { location.href = o.later(); };

  document.querySelectorAll('[data-act="decide"]').forEach((b) => b.addEventListener("click", () => decide(true)));
  document.querySelectorAll('[data-act="none"]').forEach((b) => b.addEventListener("click", () => decide(false)));
  document.querySelectorAll('[data-act="later"]').forEach((b) => b.addEventListener("click", later));
  document.querySelectorAll('[data-act="undo"]').forEach((b) => b.addEventListener("click", o.undo.undo));
  pmmKeymap({
    ArrowRight: () => { at = Math.min(tiles.length - 1, at + 1); draw(); },
    ArrowLeft: () => { at = Math.max(0, at - 1); draw(); },
    " ": () => toggle(at),
    Enter: () => decide(true),
    x: () => decide(false),
    n: later,
    z: o.undo.undo,
  });
  draw();
}
