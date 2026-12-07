"use strict";
// The person move screen (/moves/preview?kind=person_move): choose categories, put a plan in (the batch page runs
// it), and "send the rest to 人物不明" with its undo.
(function () {
  document.getElementById("cats")?.addEventListener("submit", (e) => {
    e.preventDefault();
    const ids = Array.from(e.target.querySelectorAll('input[name="cat"]:checked')).map((i) => i.value);
    location.href = "/moves/preview?kind=person_move&cats=" + ids.join(",");
  });

  // one plan at a time: a second click could make a second plan of the folder renames alone
  const planPerson = pmmOnce(async (body) => {
    const buttons = document.querySelectorAll("[data-plan-cats], [data-plan-additions], [data-plan-unknown], [data-plan-single]");
    buttons.forEach((b) => { b.disabled = true; });
    try { const r = await pmmPost("/moves/plan", body); location.href = "/moves/" + r.batch_id; }
    catch (e) { buttons.forEach((b) => { b.disabled = false; }); pmmError(e, "予定を作れませんでした"); }
  });
  document.querySelector("[data-plan-cats]")?.addEventListener("click", (e) => planPerson({ kind: "person_move", cats: e.target.dataset.planCats.split(",").map(Number) }));
  document.querySelector("[data-plan-additions]")?.addEventListener("click", () => planPerson({ kind: "person_move", additions: true }));
  document.querySelector("[data-plan-unknown]")?.addEventListener("click", () => planPerson({ kind: "person_move", unknown: true }));
  document.querySelector("[data-plan-single]")?.addEventListener("click", () => planPerson({ kind: "person_move", single: true }));

  // "send the rest" can answer thousands of files: its undo is kept in localStorage (not only in this page), so it
  // can be taken back with Z or the button below after a reload or a visit to another page.
  const REST_UNDO = pmmUndoList("pmm_rest_undo", {
    max: 5, empty: "取り消せる「人物不明にする」はありません",
    send: (last) => pmmPost("/moves/unknown-rest/undo", last.undo),
    done(last, r) {
      const n = (r.skipped || []).length;
      toastNext(`${last.files.toLocaleString()} 件を人物不明にしたのを取り消しました` + (n ? `（${n.toLocaleString()} 件はその後に答え直されていたので、そのままにしました）` : ""));
      location.reload();
    },
  });
  if (document.getElementById("unknown-rest")) pmmKeymap({ z: REST_UNDO.undo });
  const out = document.getElementById("rest-result");
  const last = REST_UNDO.read().slice(-1)[0];
  if (out && last) {
    const undo = document.createElement("button");
    undo.type = "button"; undo.className = "btn btn-ghost"; undo.innerHTML = "取り消す <kbd>Z</kbd>";
    undo.addEventListener("click", REST_UNDO.undo);
    out.append(`前に人物不明にした ${last.files.toLocaleString()} 件（${new Date(last.at).toLocaleString("ja-JP")}）を取り消せます。 `, undo);
  }
  const rest = document.querySelector("[data-rest-token]");
  rest?.addEventListener("click", pmmOnce(async () => {
    if (!(await pmmAsk(rest.dataset.restConfirm))) return;
    rest.disabled = true;
    try {
      const r = await pmmPost("/moves/unknown-rest", { token: rest.dataset.restToken });
      REST_UNDO.push({ undo: r.undo, files: r.files, at: Date.now() });
      toastNext(`${r.files.toLocaleString()} 件を人物不明にしました`, { undo: true });
      location.reload();
    } catch (e) { rest.disabled = false; pmmError(e); }
  }));
})();
