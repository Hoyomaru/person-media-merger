"use strict";
// Bulk accept of near-1.00 people proposals (bulkpage.js): the ticked rows the owner has seen become "the same
// person". Z undo: people.js binds it on every people page; the whole confirm is one entry of its undo list.
(function () {
  const table = document.querySelector(".pb-table");
  if (!table) return;  // Z: people.js binds it on every people page without a single proposal
  const lane = table.dataset.lane, sub = table.dataset.sub, run = Number(table.dataset.run);
  pmmBulkPage({
    table, unit: lane === "pairs" ? "組" : "件",
    idOf: (el) => Number(el.dataset.proposalId),
    failedKey: "pmm-people-bulk-failed", offKey: "pmm-people-bulk-off-" + lane,
    go: (q) => { location.href = peopleUrl(lane, null, "&view=bulk&" + q); },
    itemUrl: (id) => peopleUrl(lane, sub, "&item=" + id),
    send: (ids) => pmmPost("/people/decide-bulk", { run_id: run, proposal_ids: ids }),
    done: (res) => res.decided || [],
    failedId: (f) => f.proposal_id,
    saved: (res) => PEOPLE_UNDO.push({ bulk: res.decided.map((d) => ({ id: d.decision_id, replaced: d.replaced || [] })), lane, sub, view: "bulk" }),
  });
})();
