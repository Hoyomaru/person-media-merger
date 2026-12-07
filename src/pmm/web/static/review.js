"use strict";
// One group at a time: choose the copy to keep (number keys, click, arrows), confirm with Enter, skip with →,
// "not duplicates" with X, undo the last action with Z. Every action moves on to the next group.
// A group that mixes different photos keeps one copy of each: Shift+number, Shift+click or Space adds a
// copy to the keeps (or takes it back out).
// Z: one undo list for decisions, "not duplicates" and skips (list.js and bulk.js add to it too). Returns to the
// previous group and says what it restored.
const DUPS_UNDO = pmmUndoList("pmm-undo", { session: true, empty: "取り消せる操作はありません", async run(last, list) {
  const write = DUPS_UNDO.write;
  if (last.action === "bulk" || last.action === "page") {
    // a bulk or page confirm is one action: reopen every group it decided; the record shrinks as groups are reopened
    const back = last.action === "page" ? "/dups?lane=" + encodeURIComponent(last.lane) + "&view=list&from=" + last.from : "/dups?lane=sure";
    const what = last.action === "page" ? "このページで確定した" : "まとめて確定した";
    let done = 0;
    while (last.groups.length) {  // 200 groups per request, not one request per group
      const chunk = last.groups.slice(0, 200);
      try { await pmmPost("/dups/reopen-many", { groups: chunk }); }
      catch (e) {
        const n = (e.body && e.body.reopened) || 0;
        if ((e.status === 0 || e.status >= 500) && !n) { write([...list, last]); pmmError(e); return; }  // nothing changed: Z again
        // the rest cannot be reopened now (most likely in a move plan): drop them from the record and say so
        done += n; last.groups.splice(0, n);
        write(list);
        toastNext(`${done} グループを戻しました。${last.groups.length} グループは戻せませんでした（${e.message}）`, { error: true });
        location.href = back;
        return;
      }
      last.groups.splice(0, chunk.length); done += chunk.length;
      write([...list, last]);
    }
    write(list);
    toastNext(`${what} ${done} グループを取り消しました`);
    location.href = back;
    return;
  }
  if (last.action !== "later") {
    try { await pmmPost("/dups/" + last.group + "/reopen", { keep: last.keep, retreat: last.retreat }); }
    catch (e) { pmmError(e); return; }  // the record stays: nothing changed
  }
  write(list);
  if (last.view === "list") {  // decided from the list view: back to that page
    toastNext("「重複ではない」を取り消しました");
    location.href = "/dups?lane=" + encodeURIComponent(last.lane) + "&view=list&from=" + last.from;
    return;
  }
  toastNext(last.action === "later" ? "前のグループにもどりました（「あとで」を取り消し）" : "直前の決定を取り消し、前のグループにもどりました");
  location.href = "/dups?lane=" + encodeURIComponent(last.lane) + "&group=" + last.group;
} });

// L: the next form of this lane (one at a time / list / bulk), as the switch at the top lists them.
function pmmNextView() {
  const links = Array.from(document.querySelectorAll(".view-switch a"));
  if (links.length < 2) return;
  const i = links.findIndex((a) => a.getAttribute("aria-current") === "page");
  location.href = links[(i + 1) % links.length].href;
}

(function () {
  const root = document.querySelector(".review");
  if (!root) { if (!document.querySelector(".list")) pmmKeymap({ z: DUPS_UNDO.undo, l: pmmNextView }); return; }
  const gid = Number(root.dataset.groupId), lane = root.dataset.lane, unit = root.dataset.unit;
  const frames = Array.from(document.querySelectorAll("#frames .frame"));
  const confirmBtn = document.getElementById("confirm");
  const decision = document.getElementById("decision");
  const before = frames.map((f) => ({ id: Number(f.dataset.fileId), role: f.dataset.role }));

  const keepIndex = () => frames.findIndex((f) => f.dataset.role === "keep");
  const keepIndexes = () => frames.map((f, j) => (f.dataset.role === "keep" ? j : -1)).filter((j) => j >= 0);
  // paint every photo from the set of keeps; the rest retreat
  function paint(keeps, focusAt) {
    const n = frames.length;
    frames.forEach((f, j) => {
      const keep = keeps.includes(j);
      f.dataset.role = keep ? "keep" : "retreat";
      f.classList.toggle("keep", keep); f.classList.toggle("retreat", !keep);
      f.setAttribute("aria-checked", String(keep));
    });
    pmmStop(frames, frames[focusAt]);
    const kept = new Set(keeps.map((j) => Number(frames[j].dataset.fileId)));
    document.querySelectorAll("#spec [data-col]").forEach((el) => el.classList.toggle("other", !kept.has(Number(el.dataset.col))));
    const r = n - keeps.length, nums = keeps.map((j) => j + 1).join("・");
    if (keeps.length === n) decision.textContent = `${n}${unit}とも残す（退避するものがありません。全部残すなら「重複ではない」）`;
    else if (keeps.length === 1 && n === 2) decision.textContent = `${nums}${unit}目を残して、${3 - keeps[0] - 1}${unit}目を退避`;
    else decision.textContent = `${nums}${unit}目を残して、${r}${unit}を退避`;
    if (confirmBtn && !root.dataset.missing) confirmBtn.disabled = keeps.length === 0 || keeps.length === n;
  }
  function choose(i, focus) {
    paint([i], i);
    if (focus) frames[i].focus();
  }
  // Shift+number, Shift+click, Space: one more copy to keep (a different photo in the same group), or one less
  function toggleKeep(i, focus) {
    const keeps = keepIndexes();
    if (keeps.includes(i)) {
      if (keeps.length === 1) { toast("残すものが1つは必要です。別の写真を残すなら、その数字キーで選び直してください"); return; }
      paint(keeps.filter((j) => j !== i), i);
    } else paint([...keeps, i].sort((a, b) => a - b), i);
    if (focus) frames[i].focus();
  }

  function pushUndo(action) {
    const keep = before.filter((m) => m.role === "keep").map((m) => m.id);
    DUPS_UNDO.push({ action, group: gid, lane, keep, retreat: before.filter((m) => m.role === "retreat").map((m) => m.id) });
  }
  // the lap starts where the owner began this pass; after a full round of skips the lane shows as finished
  const lap = root.dataset.lap || String(gid);
  const go = (q) => { location.href = "/dups?lane=" + encodeURIComponent(lane) + q + "&lap=" + lap; };
  // one answer at a time: a double Enter must not decide twice, nor Enter and X together
  const answer = pmmOnce(async (fn) => fn());

  async function confirm() {
    if (!confirmBtn || confirmBtn.disabled) return;
    const ks = keepIndexes();
    if (!ks.length || ks.length === frames.length) return;
    const keep = ks.map((j) => Number(frames[j].dataset.fileId));
    const retreat = frames.filter((_, j) => !ks.includes(j)).map((f) => Number(f.dataset.fileId));
    try {
      await pmmPost("/dups/" + gid + "/decide", { keep: keep.length === 1 ? keep[0] : keep, retreat });
    } catch (e) { pmmError(e); return; }
    pushUndo("decide");
    toastNext(`${ks.map((j) => j + 1).join("・")}${unit}目を残すと決めました`, { undo: true });
    go("&after=" + gid);
  }
  async function notDuplicate() {
    try { await pmmPost("/dups/" + gid + "/decide", { dismiss: true }); } catch (e) { pmmError(e); return; }
    pushUndo("dismiss");
    toastNext("重複ではないとしました", { undo: true });
    go("&after=" + gid);
  }
  function later() {
    pushUndo("later");
    toastNext("あとで決めることにしました", { undo: true });
    go("&after=" + gid);
  }
  frames.forEach((f, i) => f.addEventListener("click", (e) => (e.shiftKey ? toggleKeep(i, true) : choose(i, true))));
  const confirmOnce = () => answer(confirm), notDupOnce = () => answer(notDuplicate), laterOnce = () => answer(later);
  if (confirmBtn) confirmBtn.addEventListener("click", confirmOnce);
  const acts = { notdup: notDupOnce, later: laterOnce, undo: DUPS_UNDO.undo };
  document.querySelectorAll("[data-act]").forEach((b) => b.addEventListener("click", () => acts[b.dataset.act] && acts[b.dataset.act]()));
  const map = {
    Enter: confirmOnce, x: notDupOnce, z: DUPS_UNDO.undo, ArrowRight: laterOnce, l: pmmNextView,
    "radio:next": () => choose(((keepIndex() < 0 ? -1 : keepIndex()) + 1) % frames.length, true),
    "radio:prev": () => choose(((keepIndex() < 0 ? 0 : keepIndex()) - 1 + frames.length) % frames.length, true),
  };
  frames.forEach((_, i) => {
    if (i >= 9) return;
    map[String(i + 1)] = () => choose(i, root.contains(document.activeElement));
    map["Shift+" + (i + 1)] = () => toggleKeep(i, root.contains(document.activeElement));
  });
  // Space on a focused photo adds it to the keeps or takes it out
  map[" "] = (e) => { const i = frames.indexOf(e.target.closest && e.target.closest(".frame")); if (i >= 0) toggleKeep(i, true); };

  // Attention, two copies: zoom both views together.
  const zoomEl = document.getElementById("zoom");
  if (zoomEl) {
    const z = segmented(zoomEl, (v) => {
      root.classList.toggle("z100", v === "100"); root.classList.toggle("z200", v === "200");
    });
    const cycle = () => { const o = ["fit", "100", "200"]; z.set(o[(o.indexOf(z.value()) + 1) % 3]); };
    map.f = cycle; acts.zoom = cycle;
    // Dragging over either view moves the zoomed spot in both.
    document.querySelectorAll(".pair-view .viewport").forEach((vp) => vp.addEventListener("pointermove", (e) => {
      const r = vp.getBoundingClientRect();
      root.style.setProperty("--zx", Math.round(((e.clientX - r.left) / r.width) * 100) + "%");
      root.style.setProperty("--zy", Math.round(((e.clientY - r.top) / r.height) * 100) + "%");
    }));
  }
  window.pmmReview = { choose, map };  // the attention screen adds its own keys to this map
  pmmKeymap(map);
})();

// A thumbnail that does not load. Thumbnails are served by pmm serve from data_dir on this PC (never from the NAS),
// so a failed one is either missing (the server answers 404: analysis has not made it yet; only that picture is
// marked) or the server is not reached (pmm serve was closed or stopped: say so and try again every 30 seconds).
(function () {
  const imgs = Array.from(document.querySelectorAll("#frames img.pic, .bulk-table img.thumb, .list img.pic"));
  if (!imgs.length) return;
  let shown = false;
  function show(probe) {
    if (shown) return;
    shown = true;
    const box = document.createElement("div");
    box.className = "problem"; box.setAttribute("role", "alert");
    box.innerHTML = '<span class="err" aria-hidden="true">' + pmmIcon("error", 20) + '</span><div><b>確認画面のサーバーに接続できません</b>' +
      "<p>サムネイルの表示も、判断の保存もできません。これまでに決めた内容はこの PC に保存されているので、なくなっていません。" +
      "pmm serve の窓（確認画面を開いたコンソール）が閉じていないか確かめ、閉じていればメニューの 9 で開き直してください。" +
      '30 秒ごとに自動で試しています（最後に試した時刻 <span class="num" id="nas-last"></span>）。</p>' +
      '<button type="button" class="btn btn-primary" id="nas-retry">もう一度試す <kbd>R</kbd></button></div>';
    const main = document.querySelector(".main");
    main.insertBefore(box, main.firstChild);
    const retry = async () => {
      document.getElementById("nas-last").textContent = new Date().toLocaleTimeString("ja-JP");
      try { await pmmReach(probe); location.reload(); } catch (_) { /* still not reached */ }
    };
    document.getElementById("nas-retry").addEventListener("click", retry);
    pmmKeymap({ r: retry });
    setInterval(retry, 30000);
  }
  imgs.forEach((img) => img.addEventListener("error", async () => {
    const src = img.getAttribute("src");
    try {
      await pmmReach(src);  // an answer (404): the server is there and this thumbnail is missing
      img.title = "サムネイルがまだありません（解析が終わると表示されます）";
    } catch (_) { show(src); }
  }));
})();
