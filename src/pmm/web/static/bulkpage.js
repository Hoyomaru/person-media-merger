"use strict";
// The bulk "same person" page shared by people_bulk.js and pre_bulk.js (on seen.js): every row starts ticked; untick
// the wrong ones and Ctrl+Enter answers "the same person" for the ticked rows the owner has seen.
// Keys: ↑↓ rows, Space ticks, V one at a time (Z: the page's own undo list binds it).
// o: table, unit ("件" / "組"), idOf(row element), failedKey, offKey, go(query without "?" or "&"),
//    itemUrl(id), send(ids) -> pmmPost promise, done(res) -> the ids saved, failedId(failure), saved(res) (write
//    the undo entry), note(res) -> extra text for the toast.
function pmmBulkPage(o) {
  const table = o.table, unit = o.unit || "件";
  const rows = Array.from(table.querySelectorAll("tbody.pb-row")).map((el) => ({
    el, id: o.idOf(el), box: el.querySelector(".check"), state: el.querySelector(".row-state"), seen: false,
  }));
  // rows the owner unticked stay unticked when they come round again (this browser session)
  let offIds = new Set();
  try { offIds = new Set(JSON.parse(sessionStorage.getItem(o.offKey) || "[]")); } catch (_) { /* storage off */ }
  rows.forEach((r) => { if (offIds.has(r.id)) r.box.checked = false; });
  function rememberOff() {
    rows.forEach((r) => { if (r.box.checked) offIds.delete(r.id); else offIds.add(r.id); });
    try { sessionStorage.setItem(o.offKey, JSON.stringify([...offIds].slice(-2000))); } catch (_) { /* storage off */ }
  }

  const nav = pmmRows(rows.map((r) => r.el), { stop: (el) => el.querySelector(".check") });
  const focusRow = (r) => nav.go(rows.indexOf(r));
  const page = pmmSeenPage({
    rows, failedKey: o.failedKey, failedId: o.failedId, first: table.dataset.first, last: table.dataset.last,
    sendable: (r) => r.box.checked,
    lines: (ok, unseen) => [["まだ見ていない", unseen, "unseen"], ["外した", rows.filter((r) => !r.box.checked).length]],
    words: { what: (n) => `見た ${n} ${unit}を同じ人にする`, unit, nothing: "同じ人にする行",
      left: "外した行は、1件ずつの画面にそのまま残ります。" },
    focus: focusRow, go: o.go,
    send: (picked) => o.send(picked.map((r) => r.id)), done: o.done, saved: o.saved, note: o.note,
    said: (n) => `${n} ${unit}を同じ人にしました。`,
    tallied: () => rows.forEach((r) => r.el.classList.toggle("off", !r.box.checked)),
  });

  // a failure from the last confirm is shown on its row once, then forgotten
  rows.forEach((r) => {
    if (!page.failedBefore[r.id]) return;
    r.state.textContent = "確定できませんでした: " + page.failedBefore[r.id];
    r.state.hidden = false; r.box.checked = false;
  });

  table.addEventListener("change", () => { rememberOff(); page.tally(); });
  table.addEventListener("click", (e) => {
    const r = rows.find((x) => x.el.contains(e.target));
    if (r && e.target !== r.box) { r.box.checked = !r.box.checked; rememberOff(); page.tally(); }
    if (r) focusRow(r);
  });
  table.addEventListener("keydown", nav.arrows);
  pmmKeymap({
    "Ctrl+Enter": () => page.confirm(),
    v: () => { const i = nav.at(); if (i >= 0) location.href = o.itemUrl(rows[i].id); },
  });
  page.tally();
}
