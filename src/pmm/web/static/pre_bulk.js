"use strict";
// Bulk approval of near-certain stage 3 matches (bulkpage.js): the ticked rows the owner has seen are answered
// "the same person". Z undo: pre_match.js binds it; the whole batch is one entry of its undo list.
(function () {
  const table = document.querySelector(".pb-table");
  if (!table) return;
  const kind = table.dataset.kind, base = table.dataset.base, run = Number(table.dataset.run);
  pmmBulkPage({
    table, unit: "件",
    idOf: (el) => Number(el.dataset.id),
    failedKey: "pmm-pre-bulk-failed-" + kind, offKey: "pmm-pre-bulk-off-" + kind,
    go: (q) => { location.href = base + "/bulk?" + q; },
    itemUrl: (id) => base + "?item=" + id,
    send: (ids) => pmmPost(base + "/decide-bulk", { run_id: run, rows: ids }),
    done: (res) => res.done || [],
    failedId: (f) => f.id,
    saved: (res) => {  // the whole batch is one undo entry: Z takes it all back
      const undo = { rows: res.undo.flatMap((u) => u.rows), replaced: res.undo.flatMap((u) => u.replaced) };
      MATCH_UNDO.push({ undo, back: base + "/bulk?from=" + res.done[0] });
    },
    note: (res) => (res.stale ? PMM_STALE_NOTE : ""),
  });
})();
