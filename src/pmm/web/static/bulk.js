"use strict";
// The certain lane: untick rows or whole sections, see the totals change, confirm with Ctrl+Enter.
(function () {
  const table = document.querySelector(".bulk-table");
  if (!table) return;
  const go = document.getElementById("go"), zero = document.getElementById("zero");
  let sending = false;  // the confirm is out: the totals keep the button off
  const sizeText = (n) => (n >= 1e9 ? (n / 1e9).toFixed(1) + " GB" : n >= 1e6 ? (n / 1e6).toFixed(1) + " MB" : Math.round(n / 1e3) + " KB");

  function exclusions() {
    const roots = [], ids = [];
    table.querySelectorAll("tbody[data-root]").forEach((tb) => {
      const sec = tb.querySelector(".sec");
      if (!sec.checked && !sec.indeterminate) { roots.push(tb.dataset.root); return; }  // whole section, shown or not
      tb.querySelectorAll("tr.row").forEach((tr) => { if (!tr.querySelector(".check").checked) ids.push(Number(tr.dataset.groupId)); });
    });
    return { roots, ids };
  }
  let seq = 0, timer = null;
  // the rows change at once; the totals are counted again on the server, once, 200 ms after the last tick
  function recount(wait = 200) {
    drawRows();
    clearTimeout(timer);
    timer = setTimeout(refreshTotals, wait);
  }
  function drawRows() {
    table.querySelectorAll("tbody[data-root]").forEach((tb) => {
      const boxes = Array.from(tb.querySelectorAll("tr.row .check")), on = boxes.filter((b) => b.checked).length;
      const sec = tb.querySelector(".sec");
      sec.indeterminate = on > 0 && on < boxes.length;
      if (!sec.indeterminate) sec.checked = on === boxes.length;
      tb.querySelectorAll("tr.row").forEach((tr) => {
        const off = !tr.querySelector(".check").checked;
        tr.classList.toggle("off", off); tr.querySelector(".to-normal").hidden = !off;
      });
    });
  }
  async function refreshTotals() {
    const { roots, ids } = exclusions(), mine = ++seq;
    const q = new URLSearchParams({ exclude: ids.join(","), exclude_roots: roots.join(",") });
    let s;
    try { s = await pmmGet("/dups/bulk-summary?" + q); }
    catch (e) { pmmError(e, "件数を数え直せませんでした"); return; }
    if (mine !== seq) return;  // a newer recount is on its way
    document.getElementById("sel").textContent = s.groups.toLocaleString("ja-JP");
    document.getElementById("files").textContent = s.files.toLocaleString("ja-JP");
    document.getElementById("size").textContent = sizeText(s.bytes);
    go.disabled = sending || s.groups === 0; zero.hidden = s.groups !== 0;
  }
  table.addEventListener("change", (e) => {
    if (e.target.classList.contains("sec")) {
      e.target.closest("tbody").querySelectorAll("tr.row .check").forEach((b) => { b.checked = e.target.checked; });
    }
    recount();
  });
  table.querySelectorAll(".section-head").forEach((h) => h.addEventListener("click", () => {
    const open = h.getAttribute("aria-expanded") !== "true";
    h.setAttribute("aria-expanded", String(open));
    h.closest("tbody").querySelectorAll("tr.row, tr.more").forEach((tr) => { tr.hidden = !open; });
    h.querySelector(".chev").style.transform = open ? "" : "rotate(-90deg)";
  }));

  // one request at a time: a second Ctrl+Enter would hide the first one's result and undo
  const confirmAll = pmmOnce(async () => {
    if (go.disabled) return;
    sending = true; go.disabled = true; go.setAttribute("aria-busy", "true");
    const { roots, ids } = exclusions();
    let r;
    try { r = await pmmPost("/dups/bulk-accept", { kind: "exact", limit: 100000, exclude: ids, exclude_roots: roots }); }
    catch (e) { sending = false; go.disabled = false; go.removeAttribute("aria-busy"); pmmError(e); return; }
    if (r.groups.length) DUPS_UNDO.push({ action: "bulk", lane: "sure", groups: r.groups });
    const left = ids.length;
    toastNext(`${r.decided} グループをまとめて確定しました。` + (left ? `外した ${left} グループは、行を開いて1件ずつ確認できます` : ""), { undo: r.groups.length > 0 });
    location.href = "/dups?lane=sure";
  });
  go.addEventListener("click", confirmAll);

  // One tab stop for the list: arrows move between rows, Space ticks, V opens the row on its own.
  const nav = pmmRows(Array.from(table.querySelectorAll("tr.row")), { stop: (tr) => tr.querySelector(".check") });
  table.addEventListener("keydown", nav.arrows);
  pmmKeymap({
    "Ctrl+Enter": confirmAll,
    v: () => { const tr = document.activeElement && document.activeElement.closest("tr.row"); if (tr) location.href = "/dups?lane=sure&group=" + tr.dataset.groupId; },
  });
  recount(0);
})();
