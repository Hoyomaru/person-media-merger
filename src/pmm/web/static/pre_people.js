"use strict";
// Pre by person (spec 2026-11-27-pre-by-person 4.2): tick the folders and put them in the plan (予定制, 2026-11-29);
// the plan page moves the plan in the background and follows it.

(function () {
  const root = document.querySelector(".bp");
  if (!root) return;
  const said = document.getElementById("bp-result");  // what the last step did (an error is a toast)

  root.querySelectorAll("[data-open]").forEach((b) => b.addEventListener("click", async () => {
    try { await pmmPost("/pre/by-person/open", { path: b.dataset.open }); }
    catch (e) { pmmError(e, "開けませんでした"); }
  }));

  try {  // what the last move said, kept across the reload (undo is in the move history)
    const last = JSON.parse(sessionStorage.getItem("pmm_bp_said") || "null");
    sessionStorage.removeItem("pmm_bp_said");
    if (last) said.textContent = last.text;
  } catch (_) { /* no storage: the result is not shown again */ }

  const say = (text, to) => {
    try { sessionStorage.setItem("pmm_bp_said", JSON.stringify({ text })); } catch (_) { /* no storage */ }
    if (to) location.href = to; else location.reload();
  };

  root.querySelectorAll("[data-unplan]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    try {
      await pmmPost("/pre/by-person/plan/remove", { folders: [{ root: b.dataset.root, rel: b.dataset.rel }] });
      location.reload();
    } catch (e) { pmmError(e); b.disabled = false; }
  }));

  root.querySelectorAll("[data-unskip]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    try {
      await pmmPost("/pre/by-person/unskip", { folders: [{ root: b.dataset.root, rel: b.dataset.rel }] });
      location.reload();
    } catch (e) { pmmError(e); b.disabled = false; }
  }));

  // the plan page: まとめて移す, then follow the run until it ends
  const progress = document.getElementById("bp-progress");
  if (progress) {
    const n = (x) => Number(x || 0).toLocaleString();
    const summary = (r) => {
      const parts = [`${n(r.moved)} 件移しました` + (r.dups ? `（重複 ${n(r.dups)} 件はよけました）` : "")];
      if (r.changed) parts.push(`予定に入れたときから変わっていたので移さなかったフォルダ ${n(r.changed)}`);
      const skipped = Object.values(r.skipped || {}).reduce((s, x) => s + x, 0);
      if (skipped) parts.push(`動かさなかったファイル ${n(skipped)}`);
      if (r.left) parts.push(`Pre に残したファイルがあるフォルダ ${n(r.left)}`);
      if (r.stopped && r.stopped.length) parts.push(`途中で止まった人: ${r.stopped.join("、")}（移動の履歴で続きを動かせます）`);
      parts.push("取り消しは移動の履歴から");
      return parts.join("。");
    };
    const watch = async () => {
      let missed = false;  // a failed look is said once, not every 3 seconds
      for (;;) {
        let s;
        try { s = await pmmGet("/pre/by-person/plan/progress"); }
        catch (e) {
          // the move goes on in the server: one failed look is not the end, ask again (a stale page, 403, would not mend)
          if (e.status === 403) { progress.textContent = ""; pmmError(e); return; }
          if (!missed) pmmError(e, "移動の進み具合を確かめられませんでした");
          missed = true;
          progress.textContent = "進み具合を確かめられませんでした（3 秒後にもう一度確かめます）";
          await new Promise((ok) => setTimeout(ok, 3000));
          continue;
        }
        const r = s.run;
        if (s.running) {
          progress.textContent = r ? `移しています: ${r.current || "…"}（${r.people_done} / ${r.people_total} 人）・移した ${n(r.moved)} 件` : "移しています…";
          await new Promise((ok) => setTimeout(ok, 1000));
          continue;
        }
        say([s.error, r ? summary(r) : ""].filter(Boolean).join("。"));
        return;
      }
    };
    const run = root.querySelector("[data-run]");
    if (run) run.addEventListener("click", async () => {
      run.disabled = true;
      root.querySelectorAll("[data-unplan]").forEach((b) => { b.disabled = true; });
      try { await pmmPost("/pre/by-person/plan/run", {}); watch(); }
      catch (e) { pmmError(e); run.disabled = false; }
    });
    if (progress.dataset.running) watch();
  }

  // 横のエクスプローラーで追う: the row under the mouse (or keyboard focus) for 0.3 s opens in the side window
  const area = root.querySelector("[data-follow-area]");
  const follow = root.querySelector("input[data-follow]");
  if (follow && area) {
    try { follow.checked = localStorage.getItem("pmm_bp_follow") === "1"; } catch (_) { /* no storage */ }
    follow.addEventListener("change", () => {
      try { localStorage.setItem("pmm_bp_follow", follow.checked ? "1" : "0"); } catch (_) { /* no storage */ }
    });
    let timer = null, sent = null, aimed = null;
    const aim = (li) => {
      if (li === aimed) return;  // still the same row: keep its timer
      aimed = li;
      clearTimeout(timer);
      if (!follow.checked || !li) return;
      const path = li.querySelector("[data-open]")?.dataset.open;
      if (!path || path === sent) return;
      timer = setTimeout(async () => {
        sent = path;
        area.querySelectorAll("li.bp-followed").forEach((x) => x.classList.remove("bp-followed"));
        li.classList.add("bp-followed");
        try { await pmmPost("/pre/by-person/follow", { path }); }
        catch (e) { pmmError(e, "横のエクスプローラーで開けませんでした"); sent = null; }
      }, 300);
    };
    const rowOf = (el) => el.closest(".bp-rows > li");
    area.addEventListener("mouseover", (ev) => aim(rowOf(ev.target)));
    area.addEventListener("focusin", (ev) => aim(rowOf(ev.target)));
    area.addEventListener("mouseleave", () => aim(null));
  }

  // 全員の確実 (2026-11-30): the ticked rows of every person, posted person by person to the same plan / skip
  const sure = root.querySelector(".bp-sure");
  if (sure) {
    const picks = () => [...sure.querySelectorAll("input[data-pick]")];
    const whole = (b) => b.closest("li").querySelector("input[data-whole]");
    const isWhole = (b) => !!(whole(b) && whole(b).checked);
    sure.querySelectorAll("input[data-whole]").forEach((w) => w.addEventListener("change", () => {
      if (w.checked) w.closest("li").querySelector("input[data-pick]").checked = true;  // 全部 means move it
    }));
    const go = sure.querySelector("[data-go]");
    const rest = sure.querySelector("[data-skip-rest]");
    const busy = rest.disabled;  // a plan run is moving: skipping waits for it
    const count = () => {
      const on = picks().filter((b) => b.checked);
      const n = on.reduce((s, b) => s + Number((isWhole(b) ? whole(b) : b).dataset.n), 0);
      go.textContent = `チェックしたものを予定に入れる（${on.length.toLocaleString()} フォルダ・${n.toLocaleString()} 件）`;
      go.disabled = on.length === 0;
      const off = picks().length - on.length;
      rest.textContent = `チェックのないものを見送る（${off.toLocaleString()} フォルダ）`;
      rest.disabled = busy || off === 0;
    };
    sure.addEventListener("change", count);
    sure.addEventListener("error", (ev) => {
      if (ev.target.tagName === "IMG") ev.target.classList.add("bp-missing");
    }, true);
    // the person a row belongs to, and each person's rows in one request
    const byPerson = (els) => {
      const m = new Map();
      els.forEach((el) => {
        const s = el.closest("section[data-root]");
        const k = `${s.dataset.root}\n${s.dataset.dir}`;
        if (!m.has(k)) m.set(k, { root: s.dataset.root, dir: s.dataset.dir, els: [] });
        m.get(k).els.push(el);
      });
      return [...m.values()];
    };
    const each = async (els, path, body, button) => {
      button.disabled = true;
      let ok = 0, changed = 0;
      try {
        for (const p of byPerson(els)) {
          const r = await pmmPost(path, { root: p.root, dir: p.dir, ...body(p.els) });
          ok += r.added ?? r.skipped ?? 0;
          changed += r.changed || 0;
        }
        return [ok, changed];
      } catch (e) {
        pmmError(`${e.message}（それまでに ${ok} フォルダは済んでいます）`);
        button.disabled = false;
        return null;
      }
    };
    const keyOf = (el) => ({ root: el.dataset.root, rel: el.dataset.rel, mark: el.dataset.mark });
    const skipNote = "（人物の一覧の「見送ったフォルダ」から戻せます）";
    sure.querySelectorAll("[data-skip]").forEach((b) => b.addEventListener("click", async () => {
      const r = await each([b], "/pre/by-person/skip", (els) => ({ folders: els.map(keyOf) }), b);
      if (r) say(`${r[0]} フォルダを見送りました${skipNote}` + (r[1] ? `。変わっていたので見送らなかったフォルダ ${r[1]}` : ""));
    }));
    rest.addEventListener("click", async () => {
      const off = picks().filter((b) => !b.checked);
      if (!off.length) return;
      const r = await each(off, "/pre/by-person/skip", (els) => ({ folders: els.map(keyOf) }), rest);
      if (r) say(`${r[0].toLocaleString()} フォルダを見送りました${skipNote}` + (r[1] ? `。変わっていたので見送らなかったフォルダ ${r[1]}` : ""));
    });
    sure.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const on = picks().filter((b) => b.checked);
      if (!on.length) return;
      const body = (els) => ({ picks: els.map((b) => ({ ...keyOf(b), tier: b.dataset.tier, whole: isWhole(b) })) });
      const r = await each(on, "/pre/by-person/plan", body, go);
      if (r) say(`${r[0].toLocaleString()} フォルダを予定に入れました（まだ移していません）` +
                 (r[1] ? `。変わっていたので入れなかったフォルダ ${r[1]}` : ""));
    });
    count();
  }

  const form = root.querySelector(".bp-form");
  if (!form) return;
  // the rows a click acts on: the ones the mark filter shows
  const boxes = () => [...form.querySelectorAll("input[data-pick]")].filter((b) => !b.closest("li").hidden);
  const go = form.querySelector("[data-go]");
  const wholeOf = (b) => b.closest("li").querySelector("input[data-whole]");
  form.querySelectorAll("input[data-whole]").forEach((w) => w.addEventListener("change", () => {
    if (w.checked) w.closest("li").querySelector("input[data-pick]").checked = true;  // 全部 means move it
  }));
  form.addEventListener("error", (ev) => {  // no thumbnail yet (not analysed): an empty square, not a broken image
    if (ev.target.tagName === "IMG") ev.target.classList.add("bp-missing");
  }, true);
  const label = () => {
    if (!go) return;
    const on = boxes().filter((b) => b.checked);
    const n = on.reduce((s, b) => s + Number((wholeOf(b) && wholeOf(b).checked ? wholeOf(b) : b).dataset.n), 0);
    go.textContent = `${form.dataset.name} の予定に入れる（${on.length.toLocaleString()} フォルダ・${n.toLocaleString()} 件）`;
    go.disabled = on.length === 0;
  };
  form.addEventListener("change", label);

  // every row of the person planned or skipped (2026-11-30): back to the list, the person is done here
  const allPicks = () => [...form.querySelectorAll("input[data-pick]")];  // the hidden (filtered) rows too
  const after = (text, done, changed) => {
    const left = allPicks().filter((b) => !done.has(`${b.dataset.root}\n${b.dataset.rel}`)).length;
    if (left || changed) { say(text); return; }
    say(`${text}。${form.dataset.name} のフォルダは全部、予定に入れたか見送ったので、人物の一覧に戻りました`, "/pre/by-person");
  };
  const done = (folders) => new Set(folders.map((f) => `${f.root}\n${f.rel}`));

  // 見送る: one row, or every row without a tick; they leave this page until their files change
  const skip = async (folders, button) => {
    if (!folders.length) return;
    button.disabled = true;
    try {
      const r = await pmmPost("/pre/by-person/skip", { root: form.dataset.root, dir: form.dataset.dir, folders });
      after(`${r.skipped.toLocaleString()} フォルダを見送りました（人物の一覧の「見送ったフォルダ」から戻せます）` +
            (r.changed ? `。変わっていたので見送らなかったフォルダ ${r.changed}` : ""), done(folders), r.changed);
    } catch (e) { pmmError(e); button.disabled = false; }
  };
  const keyOf = (el) => ({ root: el.dataset.root, rel: el.dataset.rel, mark: el.dataset.mark });
  form.querySelectorAll("[data-skip]").forEach((b) => b.addEventListener("click", () => skip([keyOf(b)], b)));
  const rest = form.querySelector("[data-skip-rest]");
  const restLabel = () => {
    if (!rest) return;
    const n = boxes().filter((b) => !b.checked).length;
    rest.textContent = `チェックのないものを見送る（${n.toLocaleString()} フォルダ）`;
    rest.disabled = n === 0;
  };
  if (rest) {
    rest.addEventListener("click", () => skip(boxes().filter((b) => !b.checked).map(keyOf), rest));
    form.addEventListener("change", restLabel);
  }
  form.querySelectorAll("[data-all],[data-none]").forEach((b) => b.addEventListener("click", () => {
    const tier = b.dataset.all || b.dataset.none;
    boxes().filter((x) => x.dataset.tier === tier).forEach((x) => { x.checked = !!b.dataset.all; });
    label();
    restLabel();
  }));
  // 印で絞り込む (2026-11-30): show one mark's rows; the choice stays in the address, so a reload keeps it
  const filters = [...root.querySelectorAll("[data-kind-filter]")];
  const note = root.querySelector("[data-filter-note]");
  const show = (kind) => {
    filters.forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.kindFilter === kind)));
    form.querySelectorAll(".bp-rows > li").forEach((li) => { li.hidden = kind !== "all" && li.dataset.kind !== kind; });
    form.querySelectorAll(".bp-tier").forEach((s) => { s.hidden = !s.querySelector(".bp-rows > li:not([hidden])"); });
    if (note) note.hidden = kind === "all";
    const u = new URL(location.href);
    if (kind === "all") u.searchParams.delete("kind"); else u.searchParams.set("kind", kind);
    history.replaceState(null, "", u);
    label();
    restLabel();
  };
  filters.forEach((b) => b.addEventListener("click", () => show(b.dataset.kindFilter)));
  const asked = new URL(location.href).searchParams.get("kind");
  const start = filters.find((b) => b.dataset.kindFilter === asked && !b.disabled);

  label();
  restLabel();
  if (start) show(asked);

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const picks = boxes().filter((b) => b.checked).map((b) => ({
      root: b.dataset.root, rel: b.dataset.rel, tier: b.dataset.tier, mark: b.dataset.mark,
      whole: !!(wholeOf(b) && wholeOf(b).checked),
    }));
    if (!picks.length) return;
    go.disabled = true;
    try {
      const r = await pmmPost("/pre/by-person/plan", { root: form.dataset.root, dir: form.dataset.dir, picks });
      after(`${r.added.toLocaleString()} フォルダを予定に入れました（まだ移していません）` +
            (r.changed ? `。変わっていたので入れなかったフォルダ ${r.changed}` : ""), done(picks), r.changed);
    } catch (e) { pmmError(e); label(); }
  });

})();
