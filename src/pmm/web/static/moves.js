"use strict";
// Move screens: plan, execute and undo, each behind an explicit button; results are summarised in words.
(function () {
  const out = document.getElementById("result");

  function summary(kind, r) {
    const lines = [];
    if (kind === "exec") lines.push(`移動しました: ${r.done} 件`);
    else lines.push(`元に戻しました: ${r.undone} 件` + (r.removed_dirs && r.removed_dirs.length ? `（空になったフォルダ ${r.removed_dirs.length} 件を片付けました）` : ""));
    // undo: what it could not put back is tried again by the next 元に戻す, once the owner has cleared the cause
    const again = kind === "exec" ? "" : "。原因を片付けてから、もう一度「元に戻す」でやり直せます";
    if (r.skipped && r.skipped.length) {
      lines.push((kind === "exec" ? "対象外" : "戻せなかった") + `: ${r.skipped.length} 件（理由は下の一覧にあります${again}）`);
    }
    if (r.dir_skipped && r.dir_skipped.length) {
      lines.push((kind === "exec" ? "名前を変えなかったフォルダ" : "名前を戻せなかったフォルダ") + `: ${r.dir_skipped.length} か所（理由は下の一覧にあります${again}）`);
    }
    if (r.ambiguous && r.ambiguous.length) lines.push(`要確認: ${r.ambiguous.length} 件（手動で確認が必要です）`);
    if (r.lumps_stale) lines.push("人物ごとのファイルの見直しは、次に移動の画面を開いたときに行います");
    if (r.errors && r.errors.length) {
      // undo: what failed stays as it was (a file held open, the NAS not answering): another 元に戻す tries it again
      lines.push(kind === "exec" ? `失敗: ${r.errors.length} 件`
        : `いま戻せなかった: ${r.errors.length} 件（ファイルを開いているアプリを閉じてから、もう一度「元に戻す」でやり直せます）`);
    }
    return lines;
  }

  const plan = document.getElementById("plan");
  if (plan) {
    plan.addEventListener("click", async () => {
      plan.disabled = true;  // one request at a time
      try {
        const r = await pmmPost("/moves/plan", { kind: plan.dataset.kind });
        location.href = "/moves/" + r.batch_id;
      } catch (e) {
        pmmError(e, "予定を作れませんでした");
        plan.disabled = false;
      }
    });
  }

  // the breakdown: open a source folder to see each file and where it goes
  document.querySelectorAll(".source-toggle").forEach((t) => t.addEventListener("click", () => {
    const open = t.getAttribute("aria-expanded") !== "true";
    t.setAttribute("aria-expanded", String(open));
    t.closest("tbody").querySelectorAll("tr.op").forEach((tr) => { tr.hidden = !open; });
  }));
  pmmKeymap({
    "Alt+ArrowLeft": () => { if (document.getElementById("exec") || document.getElementById("undo")) location.href = "/moves/preview?kind=dup_retreat"; },
    "Ctrl+Enter": () => { const b = document.getElementById("exec"); if (b && !b.disabled) b.click(); },
  });

  // the folders moves emptied: pick, then remove (each checked again on the server right before)
  const clean = document.getElementById("clean");
  // 退避したもの (spec 2026-11-27-retreated): check with the disk, open the retreat folder; nothing is deleted here.
  document.querySelectorAll("button[data-check]").forEach((b) => b.addEventListener("click", async () => {
    const box = b.closest("tbody").querySelector("[data-check-result]");
    b.disabled = true;
    box.textContent = "確かめています…";
    try {
      const r = await pmmPost(b.dataset.check);
      const lines = [`消してよさそう ${r.ok.toLocaleString()} 件`];
      if (r.no_keep) lines.push(`残した側が見つからない ${r.no_keep.toLocaleString()} 件（消す前に見てください）`);
      if (r.gone) lines.push(`もうない ${r.gone.toLocaleString()} 件`);
      if (r.unreachable) lines.push(`確かめられない ${r.unreachable.toLocaleString()} 件（NAS に届きません。つながってから、もう一度確かめてください）`);
      if (r.not_back) lines.push(`取り消しで戻せなかった ${r.not_back.toLocaleString()} 件（元に戻したかったものです。中身が変わっているかもしれません。消す前に見てください）`);
      const items = [...lines.map((t) => Object.assign(document.createElement("p"), { textContent: t, style: "margin:0" }))];
      const paths = (label, list, total) => {
        if (!list.length) return;
        items.push(Object.assign(document.createElement("p"), { textContent: label, className: "muted", style: "margin:0.5em 0 0" }));
        const ul = document.createElement("ul");
        ul.className = "folders";
        for (const p of list) ul.append(Object.assign(document.createElement("li"), { textContent: p, className: "path" }));
        if (total > list.length) ul.append(Object.assign(document.createElement("li"), { textContent: `ほか ${total - list.length} 件`, className: "muted" }));
        items.push(ul);
      };
      paths("残した側が見つからないもの", r.no_keep_paths, r.no_keep);
      paths("取り消しで戻せなかったもの", r.not_back_paths, r.not_back);
      box.replaceChildren(...items);
    } catch (e) {
      box.textContent = "";
      pmmError(e, "確かめられませんでした");
    } finally {
      b.disabled = false;
    }
  }));
  document.querySelectorAll("button[data-open]").forEach((b) => b.addEventListener("click", async () => {
    try { await pmmPost(b.dataset.open); }
    catch (e) { pmmError(e, "開けませんでした"); }
  }));

  if (clean) {
    const picks = () => [...document.querySelectorAll("input[data-pick]")];
    const sync = () => { clean.disabled = !picks().some((c) => c.checked); };
    document.querySelectorAll("input[data-all]").forEach((all) => all.addEventListener("change", () => {
      all.closest("section").querySelectorAll("input[data-pick]").forEach((c) => { c.checked = all.checked; });
      sync();
    }));
    picks().forEach((c) => c.addEventListener("change", sync));
    clean.addEventListener("click", async () => {
      const chosen = picks().filter((c) => c.checked);
      if (!chosen.length || !(await pmmAsk(`選んだ ${chosen.length} か所の${clean.dataset.confirm} よろしいですか？`))) return;
      clean.disabled = true;
      out.textContent = "消しています…";
      try {
        const r = await pmmPost("/moves/empty-folders", { picks: chosen.map((c) => ({ path: c.dataset.path, junk: c.dataset.junk === "1" })), all: !!document.querySelector("[data-all-folders]") });
        const lines = [`${r.removed.length} か所を消しました`];
        if (r.skipped.length) lines.push(`消さなかったもの: ${r.skipped.length} か所`);
        const why = { changed: "中に何か増えていました", not_candidate: "もう空ではないか、一覧にありません", junk_not_allowed: "小さなファイルを消す選び方ではありません" };
        const name = (p) => { const c = chosen.find((x) => x.dataset.path === p); return c ? c.closest("label").textContent.trim() : p; };
        for (const s of r.skipped) {
          const reason = why[s.reason] || (s.reason.startsWith("error:") ? `NAS で消せませんでした（${s.reason.slice(6)}）` : s.reason);
          lines.push(`・${name(s.path)}: ${reason}`);
        }
        out.replaceChildren(...lines.map((t) => Object.assign(document.createElement("p"), { textContent: t, style: "margin:0" })));
        const again = Object.assign(document.createElement("a"), { href: location.pathname + location.search, className: "btn btn-secondary block", textContent: "一覧を見直す" });
        again.style.marginTop = "12px";
        out.append(again);
      } catch (e) {
        out.textContent = "";
        pmmError(e, "消せませんでした");
        sync();
      }
    });
  }

  for (const id of ["exec", "undo"]) {
    const b = document.getElementById(id);
    if (!b) continue;
    b.addEventListener("click", async () => {
      if (!(await pmmAsk(b.dataset.confirm + " よろしいですか？"))) return;
      const buttons = ["exec", "undo"].map((x) => document.getElementById(x)).filter(Boolean);
      buttons.forEach((x) => { x.disabled = true; });
      const doing = id === "exec" ? "移動しています" : "元に戻しています";
      const line = Object.assign(document.createElement("p"), { textContent: doing + "…", style: "margin:0" });
      const keep = Object.assign(document.createElement("p"), { className: "muted", style: "margin:0",
        textContent: "このタブを閉じても、移動はサーバーで最後まで続きます。結果は「履歴」で確かめられます。" });
      out.replaceChildren(line, keep);
      // how far it has got, every 2 seconds, from the ops the run has written so far
      const progressUrl = b.dataset.url.replace(/\/(execute|undo)$/, "/progress");
      const poll = setInterval(async () => {
        try {
          const n = (await pmmGet(progressUrl)).states, c = (k) => n[k] || 0;
          // files moved out of those still to go (ops left out when planning are not counted)
          const [now, all] = id === "exec"
            ? [c("done"), c("done") + c("planned") + c("running")]
            : [c("undone") + c("undo_skipped"), c("undone") + c("undo_skipped") + c("done")];
          line.textContent = `${doing}… ${now.toLocaleString("ja-JP")} / ${all.toLocaleString("ja-JP")} 件`;
        } catch (_) { /* the count is a help only: the run goes on */ }
      }, 2000);
      try {
        const r = await pmmPost(b.dataset.url).finally(() => clearInterval(poll));
        out.replaceChildren(...summary(id, r).map((t) => Object.assign(document.createElement("p"), { textContent: t, style: "margin:0" })));
        const again = Object.assign(document.createElement("a"), { href: location.pathname, className: "btn btn-secondary block", textContent: "結果を見る" });
        again.style.marginTop = "12px";
        out.append(again);
      } catch (e) {
        out.textContent = "";
        pmmError(e, id === "exec" ? "移動できませんでした" : "元に戻せませんでした");
        buttons.forEach((x) => { x.disabled = false; });
      }
    });
  }
})();
