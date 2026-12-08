"use strict";
// Stage 1b, one proposal at a time: Enter accepts (same person / belongs here), X says no, 1-3 choose a folder
// kind, → skips, Z undoes the last decision. Decisions are kept in sessionStorage so Z can undo them in turn.
function peopleUrl(lane, sub, extra) {
  let u = "/people?lane=" + encodeURIComponent(lane);
  if (sub) u += "&sub=" + encodeURIComponent(sub);
  if (new URLSearchParams(location.search).get("new") === "1") u += "&new=1"; // stay on "new files only"
  return u + (extra || "");
}

// Z: the people screens' undo list. A record is one decision (with the ones it replaced, and those made with it) or
// one bulk accept.
const PEOPLE_UNDO = pmmUndoList("pmm-people-undo", { session: true, run: (last, list) => (last.bulk ? peopleUndoBulk(list, last) : peopleUndoOne(list, last)) });

async function peopleUndoOne(list, last) {
  // Each step leaves the record as it succeeds, so a failure keeps only what is still to do for another Z: a decision
  // already taken back is not sent again, and the decisions it had replaced are not lost.
  const rec = { ...last, also: (last.also || []).slice() };
  const changed = () => rec.undone || rec.also.length < (last.also || []).length || rec.also.some((d) => d.undone);
  try {
    while (rec.also.length) {  // made with it: "neither" also rules out the person named (newest first)
      const i = rec.also.length - 1, d = rec.also[i];
      if (!d.undone) {
        try { await pmmPost("/people/decisions/" + d.id + "/undo"); } catch (e) { if (e.status !== 404) throw e; rec.also.pop(); continue; }
        rec.also[i] = { ...d, undone: true };
      }
      if (d.replaced && d.replaced.length) await pmmPost("/people/decisions/restore", { rows: d.replaced });
      rec.also.pop();
    }
    if (!rec.undone) { await pmmPost("/people/decisions/" + last.id + "/undo"); rec.undone = true; }
    if (last.replaced && last.replaced.length) await pmmPost("/people/decisions/restore", { rows: last.replaced });
  } catch (e) {
    // 400 / 404 would fail again: the record leaves the stack. Otherwise (the database busy, the server not
    // reached, a conflict) the rest of it stays on top.
    const keep = e.status !== 400 && e.status !== 404;
    PEOPLE_UNDO.write(keep ? [...list, rec] : list);
    pmmError(e.message + (keep ? "（Z でもう一度、残りから取り消せます）" : ""));
    if (changed()) setTimeout(() => location.reload(), 2500);
    return;
  }
  PEOPLE_UNDO.write(list);
  toastNext(last.replaced && last.replaced.length ? "直前の判断を取り消し、前の判断にもどしました" : "直前の判断を取り消しました");
  location.href = peopleUrl(last.lane, last.sub, "&item=" + last.item);
}
// A bulk accept is one record: its decisions are undone newest first. On the first one that cannot be undone it
// stops, and the ones not undone (that one included) stay on the stack for another Z.
async function peopleUndoBulk(list, last) {
  const left = last.bulk.slice();
  let done = 0;
  while (left.length) {
    const d = left[left.length - 1];
    try {
      let gone = false;  // already undone elsewhere (the list of decisions): nothing to take back
      try { await pmmPost("/people/decisions/" + d.id + "/undo"); } catch (e) { if (e.status !== 404) throw e; gone = true; }
      if (!gone && d.replaced && d.replaced.length) await pmmPost("/people/decisions/restore", { rows: d.replaced });
    } catch (e) {
      PEOPLE_UNDO.write([...list, { ...last, bulk: left }]);
      pmmError(`${done} 件を取り消しました。${left.length} 件は取り消せませんでした（${e.message}）`);
      if (done) setTimeout(() => location.reload(), 2500);
      return;
    }
    left.pop(); done += 1;
  }
  PEOPLE_UNDO.write(list);
  toastNext(`まとめた ${done} 件の判断を取り消しました`);
  location.href = peopleUrl(last.lane, null, "&view=bulk");
}

(function () {
  const root = document.querySelector(".people");
  if (!root) { pmmKeymap({ z: PEOPLE_UNDO.undo }); return; }
  const lane = root.dataset.peopleLane, sub = root.dataset.sub || "";
  const id = Number(root.dataset.proposal), run = Number(root.dataset.run), lap = root.dataset.lap;
  const onward = () => peopleUrl(lane, sub, "&after=" + id + "&lap=" + lap);
  const said = { move: "右の人物へ移すことにしました", same: "同じ人にしました", different: "別の人にしました", member: "このフォルダの人にしました",
    outsider: "フォルダから外しました。次の pmm people でほかの人物と比べます",
    single: "種類を直しました。次の pmm people で反映します", multi: "種類を直しました。次の pmm people で反映します",
    mixed: "種類を直しました。次の pmm people で反映します" };

  // one answer at a time: a second Enter (or a click and Enter) while the first is out sends nothing
  const decide = pmmOnce(async (verdict) => {
    if (!document.querySelector(`[data-verdict="${verdict}"]`)) return;
    try {
      const r = await pmmPost("/people/decide", { proposal_id: id, run_id: run, verdict });
      // a decision on the same subject keeps its id: one record per id, holding what it replaced
      const stack = PEOPLE_UNDO.read().filter((x) => x.id !== r.decision_id);
      PEOPLE_UNDO.write([...stack, { id: r.decision_id, lane, sub, item: id, replaced: r.replaced || [], also: r.also || [] }]);
      toastNext(said[verdict], { undo: true });
      location.href = onward();
    } catch (e) { pmmError(e); }
  });
  const later = () => { location.href = onward(); };

  document.querySelectorAll("[data-verdict]").forEach((b) => b.addEventListener("click", () => decide(b.dataset.verdict)));
  document.querySelectorAll('[data-act="later"]').forEach((b) => b.addEventListener("click", later));
  document.querySelectorAll('[data-act="undo"]').forEach((b) => b.addEventListener("click", PEOPLE_UNDO.undo));
  const keys = { ArrowRight: later, z: PEOPLE_UNDO.undo };
  if (lane === "kinds") Object.assign(keys, { 1: () => decide("single"), 2: () => decide("multi"), 3: () => decide("mixed") });
  else if (lane === "mix" && document.querySelector('[data-verdict="move"]'))  // a person named
    Object.assign(keys, { Enter: () => decide("move"), f: () => decide("member"), x: () => decide("outsider") });
  else if (lane === "mix") Object.assign(keys, { Enter: () => decide("member"), x: () => decide("outsider") });
  else Object.assign(keys, { Enter: () => decide("same"), x: () => decide("different") });
  pmmKeymap(keys);
})();

// The list of decisions: undo one decision; undoing a "same" that splits a person asks first.
document.querySelectorAll("[data-undo]").forEach((b) => b.addEventListener("click", pmmOnce(async () => {
  const id = b.dataset.undo;
  b.disabled = true;  // shown as sending; enabled again when it fails (a success reloads the page)
  try {
    if (b.closest("tr").dataset.samePair) {
      const r = await pmmGet("/people/decisions/" + id + "/split");  // a failed check stops here: never undo unwarned
      if (r.split && !(await pmmAsk(`取り消すと、この人物はフォルダ ${r.split[0]} と ${r.split[1]} の2つに分かれます。取り消しますか？`))) return;
    }
    await pmmPost("/people/decisions/" + id + "/undo");
    toastNext("判断を1つ取り消しました");
    location.reload();
  } catch (e) { pmmError(e); }
  finally { if (!pmmLeaving) b.disabled = false; }  // also when the split warning was answered no
})));
