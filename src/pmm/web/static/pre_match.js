"use strict";
// B for stage 3: which person is this Pre person? Enter: the same person, X: not this person (the next candidate
// shows), N: look at the next candidate without answering, M: a new person, Right: later, Z: undo the last answer
// (kept in localStorage).
// Z, also on /pre/match/bulk (pre_bulk.js adds its batches); one answer per record, so a skipped one was not undone
const MATCH_UNDO = pmmAnswerUndo("pmm_pre_match_undo", "/pre/match/undo", () => "直前の判断を取り消しませんでした（そのあとに決め直されていました）");

(function () {
  const root = document.querySelector(".pre-match");
  if (!root) { pmmKeymap({ z: MATCH_UNDO.undo }); return; }
  const head = root.dataset.head, k = Number(root.dataset.k);
  const here = "/pre/match?item=" + encodeURIComponent(head);
  const onward = "/pre/match?after=" + encodeURIComponent(head) + "&at=" + encodeURIComponent(root.dataset.pos);
  const hasPerson = root.dataset.person !== undefined;

  // one answer at a time: a second Enter while the first is out sends nothing
  const answer = pmmOnce(async (verdict) => {
    if (verdict !== "new" && !hasPerson) return;
    const body = { run_id: Number(root.dataset.run), head: Number(head), verdict,
      person_root: root.dataset.personRoot || "", person_dir: root.dataset.personDir || "" };
    const said = { same: "同じ人にしました", different: "違う人にしました", new: "新しい人物にしました" }[verdict];
    try {
      const r = await pmmPost("/pre/match/decide", body);
      MATCH_UNDO.push({ undo: r.undo, back: here + (verdict === "different" ? "" : "&k=" + k) });
      toastNext(said + (r.stale ? PMM_STALE_NOTE : ""), { undo: true });
      location.href = verdict === "different" ? here + "&k=" + k : onward;  // X: the next candidate of the same one
    } catch (e) { pmmError(e); }
  });
  const go = (url) => () => { location.href = url; };
  const acts = {
    same: () => answer("same"),
    different: () => answer("different"),
    new: () => answer("new"),
    next: go(here + "&k=" + (k + 1)),
    first: go(here + "&k=0"),
    later: go(onward),
    undo: MATCH_UNDO.undo,
  };
  document.querySelectorAll("[data-act]").forEach((b) => b.addEventListener("click", acts[b.dataset.act]));
  pmmKeymap({
    Enter: () => { if (hasPerson) acts.same(); },  // without a candidate only M makes a new person
    x: acts.different,
    n: hasPerson ? acts.next : acts.first,
    m: acts.new,
    ArrowRight: acts.later,
    z: MATCH_UNDO.undo,
  });
})();
