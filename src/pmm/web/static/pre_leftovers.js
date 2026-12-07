"use strict";
// What a move left in Pre (spec 2026-12-06-pre-leftovers 5.3): tick the folders and files, pick where they go,
// move them in the background and follow the run; skip a folder, or bring a skipped one back.

(function () {
  const root = document.querySelector(".lo");
  if (!root) return;
  const said = document.getElementById("bp-result");  // what the last step did (an error is a toast)
  const n = (x) => Number(x || 0).toLocaleString();

  try {  // what the last move said, kept across the reload (undo is in the move history)
    const last = JSON.parse(sessionStorage.getItem("pmm_lo_said") || "null");
    sessionStorage.removeItem("pmm_lo_said");
    if (last) said.textContent = last.text;
  } catch (_) { /* no storage: the result is not shown again */ }
  const say = (text) => {
    try { sessionStorage.setItem("pmm_lo_said", JSON.stringify({ text })); } catch (_) { /* no storage */ }
    location.reload();
  };

  root.querySelectorAll("[data-open]").forEach((b) => b.addEventListener("click", async () => {
    try { await pmmPost("/pre/by-person/open", { path: b.dataset.open }); }
    catch (e) { pmmError(e, "開けませんでした"); }
  }));

  root.querySelectorAll("[data-unskip]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    try {
      await pmmPost("/pre/leftovers/unskip", { folders: [{ root: b.dataset.root, rel: b.dataset.rel }] });
      location.reload();
    } catch (e) { pmmError(e); b.disabled = false; }
  }));

  // follow a run until it ends, then say what it did
  const progress = document.getElementById("lo-progress");
  const summary = (r) => {
    const parts = [`${n(r.moved)} 件移しました` + (r.dups ? `（重複 ${n(r.dups)} 件はよけました）` : "")];
    if (r.changed) parts.push(`画面を開いたあとで変わっていたので移さなかったフォルダ ${n(r.changed)}`);
    const skipped = Object.values(r.skipped || {}).reduce((s, x) => s + x, 0);
    if (skipped) parts.push(`動かさなかったファイル ${n(skipped)}`);
    if (r.left) parts.push(`まだ何か残っているフォルダ ${n(r.left)}`);
    if (r.stopped && r.stopped.length) parts.push(`途中で止まった移す先: ${r.stopped.join("、")}（移動の履歴で続きを動かせます）`);
    parts.push("取り消しは移動の履歴から");
    return parts.join("。");
  };
  const watch = async () => {
    let missed = false;  // a failed look is said once, not every 3 seconds
    for (;;) {
      let s;
      try { s = await pmmGet("/pre/leftovers/progress"); }
      catch (e) {
        if (e.status === 403) { progress.textContent = ""; pmmError(e); return; }  // a stale page would not mend
        if (!missed) pmmError(e, "移動の進み具合を確かめられませんでした");
        missed = true;
        progress.textContent = "進み具合を確かめられませんでした（3 秒後にもう一度確かめます）";
        await new Promise((ok) => setTimeout(ok, 3000));
        continue;
      }
      const r = s.run;
      if (s.running) {
        progress.textContent = r ? `移しています: ${r.current || "…"}（${r.dests_done} / ${r.dests_total} か所）・移した ${n(r.moved)} 件` : "移しています…";
        await new Promise((ok) => setTimeout(ok, 1000));
        continue;
      }
      say([s.error, r ? summary(r) : ""].filter(Boolean).join("。"));
      return;
    }
  };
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
  form.addEventListener("error", (ev) => {  // no thumbnail yet (not analysed): an empty square, not a broken image
    if (ev.target.tagName === "IMG") ev.target.classList.add("bp-missing");
  }, true);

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
