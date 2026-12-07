"use strict";
// The list view (on seen.js): one line per copy, a header line per group, the tool's keep pre-marked. Fix the wrong
// ones, then Ctrl+Enter confirms the groups the owner has seen. Keys: ↑↓ groups, 1-9 or a click on a line choose,
// ←→ on the marks, H later, X not duplicates, V one at a time, Z undo, L switch form. A group that mixes different
// photos keeps one copy of each: Shift+1-9, Shift+click or Space on a mark adds a line to the keeps (or takes it back out).
(function () {
  const list = document.querySelector(".list");
  if (!list) return;
  const lane = list.dataset.lane, lap = list.dataset.lap;
  const SIZE_KEY = "pmm-thumb-size";

  const rows = Array.from(list.querySelectorAll("tbody.grp")).map((el) => {
    const picks = Array.from(el.querySelectorAll(".pick"));
    const before = picks.map((p) => ({ id: Number(p.dataset.fileId), role: p.dataset.role }));
    // only the tool's whole suggestion is pre-chosen; a lone keep role (no suggestion) leaves the group unchosen
    const keepPick = el.dataset.state === "suggested" ? picks.find((p) => p.getAttribute("aria-checked") === "true") : null;
    return {
      el, picks, before, id: Number(el.dataset.groupId), unit: el.dataset.unit, state: el.dataset.state,
      keeps: keepPick ? [Number(keepPick.dataset.fileId)] : [],  // file ids to keep; the other copies retreat
      suggested: keepPick ? Number(keepPick.dataset.fileId) : null, focusId: null,
      later: false, dismissed: false, failed: null, seen: false, shown: 0,
      blocked() { return this.state === "missing" || this.failed !== null; },
      allKept() { return this.keeps.length === this.picks.length; },
      asSuggested() { return this.keeps.length === 1 && this.keeps[0] === this.suggested; },
      confirmable() { return !this.dismissed && !this.blocked() && !this.later && this.keeps.length > 0 && !this.allKept(); },
    };
  });
  let current = 0;

  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  function stateHtml(r) {
    if (r.failed !== null) return `<span class="row-state err">${pmmIcon("error", 14)}${esc(r.failed)}。確定しません</span>`;
    if (r.later) return '<span class="row-state">「あとで」にしました（H で戻す）</span>';
    if (!r.keeps.length) return `<span class="row-state ask">残す1${r.unit}を選んでください</span>`;
    if (r.allKept()) return '<span class="row-state ask">全部「残す」です。全部残すなら X（重複ではない）。確定しません</span>';
    if (r.keeps.length > 1) return `<span class="row-state">${r.keeps.length}${r.unit}を残します</span>`;
    if (!r.asSuggested()) return '<span class="row-state">選び直しました</span>';
    return "";
  }
  function paint(r) {
    if (r.state === "missing" || r.dismissed) return;  // drawn by the server / folded
    const off = r.blocked() || r.later;
    r.el.classList.toggle("later", r.later);
    r.el.classList.toggle("blocked", r.blocked());
    r.picks.forEach((p) => {
      const line = p.closest("tr.f"), keep = r.keeps.includes(Number(p.dataset.fileId));
      const mark = !r.keeps.length ? "none" : (keep ? "keep" : "retreat");
      line.classList.remove("keep", "retreat", "none"); line.classList.add(mark);
      p.querySelector(".mark").textContent = mark === "keep" ? "残す" : (mark === "retreat" ? "退避" : "—");
      p.setAttribute("aria-checked", String(keep && !off));
      if (r.blocked()) p.setAttribute("aria-disabled", "true"); else p.removeAttribute("aria-disabled");
    });
    const slot = r.el.querySelector(".state-slot");
    if (slot) slot.innerHTML = stateHtml(r);
    const why = r.el.querySelector(".why");
    if (why) why.hidden = off || !r.asSuggested();
    const stop = r.picks.find((p) => Number(p.dataset.fileId) === r.focusId && !p.closest("tr").hidden)
      || r.picks.find((p) => r.keeps.includes(Number(p.dataset.fileId)) && !p.closest("tr").hidden) || r.picks[0];
    pmmStop(r.picks, stop);
  }
  function fold(r) {  // not duplicates: one header line, still a place the keys can stop
    const no = r.el.querySelector(".no").textContent;
    r.el.className = "grp dismissed" + (rows.indexOf(r) === current ? " current" : "");
    r.el.removeAttribute("role");
    r.el.innerHTML = `<tr class="g"><th colspan="6" scope="rowgroup" tabindex="-1"><div class="g-line"><span class="no num">${esc(no)}</span><span class="sum">重複ではないとしました（Z で取り消せます）</span></div></th></tr>`;
    r.picks = [];
  }

  function setCurrent(i) {
    rows.forEach((r, j) => r.el.classList.toggle("current", j === i));
    current = i;
  }
  // each group keeps its own Tab stop (its marks are a radio group): the rows are walked, not roved
  const stopOf = (el) => { const r = rows.find((x) => x.el === el); return r.picks.find((p) => p.tabIndex === 0) || el.querySelector("tr.g th"); };
  const nav = pmmRows(rows.map((r) => r.el), { rove: false, stop: stopOf });
  function focusRow(i) { setCurrent(nav.go(i)); }
  function choose(i, fileId) {
    const r = rows[i];
    if (r.blocked() || r.dismissed) return;
    r.keeps = [fileId]; r.focusId = fileId; r.later = false; paint(r); focusRow(i); page.tally();
  }
  // Shift+number, Shift+click, Space: one more line to keep (a different photo in the same group), or one less
  function toggleKeep(i, fileId) {
    const r = rows[i];
    if (!r || r.blocked() || r.dismissed) return;
    if (r.keeps.includes(fileId)) {
      if (r.keeps.length === 1) { toast("残すものが1つは必要です。別の行を残すなら、その数字キーで選び直してください"); return; }
      r.keeps = r.keeps.filter((f) => f !== fileId);
    } else r.keeps = [...r.keeps, fileId];
    r.focusId = fileId; r.later = false; paint(r); focusRow(i); page.tally();
  }
  const visiblePicks = (r) => r.picks.filter((p) => !p.closest("tr").hidden);
  const chooseNum = (n) => { const p = visiblePicks(rows[current])[n]; if (p) choose(current, Number(p.dataset.fileId)); };
  const toggleNum = (n) => { const p = visiblePicks(rows[current])[n]; if (p) toggleKeep(current, Number(p.dataset.fileId)); };
  function step(d) {
    const ps = visiblePicks(rows[current]);
    if (!ps.length) return;
    const k = ps.findIndex((p) => rows[current].keeps.includes(Number(p.dataset.fileId)));
    chooseNum(k < 0 ? (d > 0 ? 0 : ps.length - 1) : (k + d + ps.length) % ps.length);
  }
  function later() {
    const r = rows[current];
    if (r.dismissed || r.blocked()) return;
    r.later = !r.later; paint(r); focusRow(current); page.tally();
  }

  const go = (q) => { location.href = "/dups?lane=" + encodeURIComponent(lane) + "&view=list&" + q + "&lap=" + lap; };
  // 同じフォルダ (2026-12-01): the copies sit side by side, so the page may be confirmed without seeing every group
  const sameBtn = document.getElementById("confirm-same");
  const allOk = () => rows.filter((r) => r.confirmable());
  const count = (f) => rows.filter(f).length;
  const page = pmmSeenPage({
    rows, failedKey: "pmm-list-failed", failedId: (f) => f.id, first: list.dataset.from, last: list.dataset.last,
    buttons: sameBtn ? [sameBtn] : [],
    sendable: (r) => r.confirmable(),
    lines: (ok, unseen) => [
      ["退避するファイル", rows.filter((r) => r.seen && r.confirmable()).reduce((n, r) => n + r.picks.length - r.keeps.length, 0)],
      ["まだ見ていない", unseen, "unseen"], ["あとで", count((r) => r.later)],
      ["残す1つを選んでいない", count((r) => !r.later && !r.dismissed && !r.blocked() && !r.keeps.length)],
      ["重複ではない", count((r) => r.dismissed)], ["確定できない", count((r) => r.blocked())]],
    words: { what: (n) => `見た ${n} グループを確定`, unit: "グループ", nothing: "確定できるグループ",
      left: "あとで・選んでいない・確定できないグループは、そのまま残ります。",
      next: `次の ${list.dataset.page} グループへ進みます。` },
    focus: (r) => focusRow(rows.indexOf(r)), go,
    send: (ok) => pmmPost("/dups/decide-page", { groups: ok.map((r) => ({
      id: r.id, keep: r.keeps.length === 1 ? r.keeps[0] : r.keeps,
      retreat: r.picks.map((p) => Number(p.dataset.fileId)).filter((f) => !r.keeps.includes(f)),
    })) }),
    done: (res) => res.decided,
    saved: (res) => DUPS_UNDO.push({ action: "page", lane, from: Number(list.dataset.from), groups: res.decided }),
    said: (n) => `${n} グループを確定しました。`,
    // the shown share of each group, and the keys act on what is on screen: when the owner scrolls the current group
    // away, the most visible one takes over
    seenEntry(r, e) {
      const vh = e.rootBounds ? e.rootBounds.height : innerHeight;
      r.shown = e.isIntersecting ? e.intersectionRect.height / Math.max(1, Math.min(e.boundingClientRect.height, vh)) : 0;
    },
    seenRound() {
      if (rows[current].shown >= 0.3 || (document.activeElement && document.activeElement.closest(".rail, .list-tools"))) return;
      const best = rows.reduce((b, r, i) => (r.shown > rows[b].shown ? i : b), current);
      if (best !== current && rows[best].shown > 0) { setCurrent(best); stopOf(rows[best].el).focus({ preventScroll: true }); }
    },
    tallied() {
      if (!sameBtn) return;
      const all = allOk();
      sameBtn.textContent = `このページの ${all.length} グループをまとめて確定`;
      sameBtn.disabled = page.sending() || !all.length;
    },
  });
  rows.forEach((r) => { if (page.failedBefore[r.id]) r.failed = page.failedBefore[r.id]; });

  const notDuplicate = pmmOnce(async () => {
    const r = rows[current];
    if (page.sending() || r.dismissed || !r.picks.length) return;
    try { await pmmPost("/dups/" + r.id + "/decide", { dismiss: true }); }
    catch (e) { pmmError(e); return; }
    DUPS_UNDO.push({ action: "dismiss", group: r.id, lane, view: "list", from: Number(list.dataset.from),
      keep: r.before.filter((m) => m.role === "keep").map((m) => m.id), retreat: r.before.filter((m) => m.role === "retreat").map((m) => m.id) });
    r.dismissed = true; fold(r); focusRow(current); page.tally();
    toast("重複ではないとしました", { undo: DUPS_UNDO.undo });
  });

  rows.forEach((r, i) => {
    paint(r);
    r.el.querySelectorAll("tr.f").forEach((line) => line.addEventListener("click", (e) => {
      const p = line.querySelector(".pick");
      if (p) (e.shiftKey ? toggleKeep : choose)(i, Number(p.dataset.fileId));
    }));
    const more = r.el.querySelector("[data-open-more]");
    if (more) more.addEventListener("click", () => {
      r.el.querySelectorAll("tr[data-more]").forEach((tr) => { tr.hidden = false; });
      more.closest("tr").remove(); focusRow(i);
    });
    r.el.addEventListener("focusin", () => { if (current !== i) setCurrent(i); });
  });
  setCurrent(0);
  page.tally();
  if (sameBtn) sameBtn.addEventListener("click", () => page.confirm(allOk(), true));

  // thumbnail size: a per-viewer convenience, kept in this browser only
  const sizeEl = document.getElementById("thumb-size");
  if (sizeEl) {
    const apply = (v) => { list.classList.remove("size-s", "size-l"); if (v !== "m") list.classList.add("size-" + v); try { localStorage.setItem(SIZE_KEY, v); } catch (_) { /* storage off */ } };
    const s = segmented(sizeEl, apply);
    let saved = "m";
    try { saved = localStorage.getItem(SIZE_KEY) || "m"; } catch (_) { /* storage off */ }
    if (saved !== "m") s.set(saved);
  }

  const map = {
    "Ctrl+Enter": () => page.confirm(), x: notDuplicate, z: () => { if (!page.sending()) DUPS_UNDO.undo(); },
    h: later, ArrowRight: later, l: pmmNextView,
    ArrowDown: () => focusRow(current + 1),
    ArrowUp: () => focusRow(current - 1),
    "radio:next": () => step(1), "radio:prev": () => step(-1),
    v: () => { location.href = "/dups?lane=" + encodeURIComponent(lane) + "&group=" + rows[current].id; },
  };
  for (let n = 1; n <= 9; n += 1) { map[String(n)] = () => chooseNum(n - 1); map["Shift+" + n] = () => toggleNum(n - 1); }
  // Space on a focused mark adds its line to the keeps or takes it out
  map[" "] = (e) => {
    const p = e.target.closest && e.target.closest(".pick");
    if (p) toggleKeep(rows.findIndex((r) => r.picks.includes(p)), Number(p.dataset.fileId));
  };
  pmmKeymap(map);
})();
