"use strict";
// What a move left in Pre (spec 2026-12-06-pre-leftovers 5.3): tick the folders and files, pick where they go,
// move them in the background and follow the run; skip a folder, or bring a skipped one back.

(function () {
  const root = document.querySelector(".lo");
  if (!root) return;
  const n = (x) => Number(x || 0).toLocaleString();
  // what the last step did, kept across the reload (an error is a toast; undo is in the move history)
  const say = pmmKeptSay("pmm_lo_said", document.getElementById("bp-result"));

  pmmOpenButtons(root);
  pmmPostThenReload(root, "[data-unskip]", "/pre/leftovers/unskip",
    (b) => ({ folders: [{ root: b.dataset.root, rel: b.dataset.rel }] }));

  // follow a run until it ends, then say what it did
  const progress = document.getElementById("lo-progress");
  const words = {
    changed: "画面を開いたあとで変わっていたので移さなかったフォルダ",
    left: "まだ何か残っているフォルダ",
    stopped: "途中で止まった移す先",
  };
  const watch = () => pmmFollowRun("/pre/leftovers/progress", progress,
    (r) => `移しています: ${r.current || "…"}（${r.dests_done} / ${r.dests_total} か所）・移した ${n(r.moved)} 件`,
    (s) => say([s.error, s.run ? pmmMoveSummary(s.run, words) : ""].filter(Boolean).join("。")));
  if (progress && progress.dataset.running) watch();

  const form = root.querySelector(".lo-form");
  if (!form) return;
  const rows = () => [...form.querySelectorAll("fieldset.lo-row")];
  const folderBox = (row) => row.querySelector("input[data-folder]");
  const ticked = (row) => [...row.querySelectorAll("input[data-file]:checked")];
  const go = form.querySelector("[data-go]");
  const picks = () => rows().filter((row) => folderBox(row).checked && ticked(row).length).map((row) => ({
    root: row.dataset.root, rel: row.dataset.rel, mark: row.dataset.mark,
    dest: row.querySelector("input[data-dest]:checked").value,
    fids: ticked(row).map((b) => Number(b.value)),
  }));
  const label = () => {
    const p = picks();
    const files = p.reduce((s, x) => s + x.fids.length, 0);
    go.textContent = `チェックしたものを移す（${n(p.length)} フォルダ・${n(files)} 件）`;
    if (!progress.dataset.running) go.disabled = p.length === 0;
  };
  form.addEventListener("change", (ev) => {
    const row = ev.target.closest("fieldset.lo-row");
    if (row && ev.target.matches("input[data-file]") && ev.target.checked) folderBox(row).checked = true;  // a file ticked means move it
    if (row && ev.target.matches("input[data-file]")) ev.target.closest("li").className = ev.target.checked ? "bp-take" : "bp-stay";
    label();
  });

  form.querySelectorAll("[data-skip]").forEach((b) => b.addEventListener("click", async () => {
    const row = b.closest("fieldset.lo-row");
    b.disabled = true;
    try {
      await pmmPost("/pre/leftovers/skip", { folders: [{ root: row.dataset.root, rel: row.dataset.rel, mark: row.dataset.mark }] });
      say("1 フォルダを見送りました（「見送ったフォルダ」から戻せます）");
    } catch (e) { pmmError(e); b.disabled = false; }
  }));

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const p = picks();
    if (!p.length) return;
    go.disabled = true;
    form.querySelectorAll("input, button").forEach((x) => { x.disabled = true; });
    try {
      await pmmPost("/pre/leftovers/run", { picks: p });
      progress.dataset.running = "1";
      watch();
    } catch (e) {
      pmmError(e);
      form.querySelectorAll("input, button").forEach((x) => { x.disabled = false; });
      label();
    }
  });
  label();
})();
