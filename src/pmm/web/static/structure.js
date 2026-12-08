"use strict";
// Stage 1c: assign people to categories. ↑↓ move, Space select, Shift+click range, Ctrl+A all, Enter put the
// selected people in the destination category (the round button left of a category), drag onto a category,
// Z undo the last assignment (or the last tag taken off). Also: make / rename / delete a category, recount the people's files, the memo
// on a person's page, and the main-people lane.
const STRUCT_TARGET = "pmm-structure-target";
const sget = (k, d) => { try { return JSON.parse(sessionStorage.getItem(k) || "null") ?? d; } catch (_) { return d; } };
const sset = (k, v) => { try { sessionStorage.setItem(k, JSON.stringify(v)); } catch (_) { /* storage off */ } };

// The undo list holds assignments (an array of people to put back) and hidden tags ({hide: {...}}).
const STRUCT_UNDO = pmmUndoList("pmm-structure-undo", {
  session: true, empty: "取り消せる割り当てはありません",
  send: (last) => (Array.isArray(last) ? pmmPost("/structure/unassign", { items: last }) : pmmPost("/structure/tags/unhide", last.hide)),
  done(last) {
    toastNext(Array.isArray(last) ? "直前の割り当てを戻しました" : "消したタグを戻しました（次の pmm tags で付きます）");
    location.reload();
  },
});

// The x on a tag: take it off this person (or candidate folder). Z brings it back.
async function hideTag(unit, tagId) {
  const body = { person_id: unit.person_id, key: unit.key, tag_id: tagId };
  try { await pmmPost("/structure/tags/hide", body); }
  catch (e) { pmmError(e); return; }
  STRUCT_UNDO.push({ hide: body });
  toastNext("タグを消しました", { undo: true });
  location.reload();
}

async function assignTo(cat, rows) {
  if (!rows.length) { toast("人物を選んでください"); return; }
  if (!cat) { toast("入れ先の分類を選んでください（分類の左の丸）"); return; }
  const keys = rows.filter((r) => r.dataset.key).map((r) => r.dataset.key.split("|"));
  const person_ids = rows.filter((r) => r.dataset.person).map((r) => Number(r.dataset.person));
  try {
    const r = await pmmPost("/structure/assign", { keys, person_ids, category_id: Number(cat) });
    STRUCT_UNDO.push(r.undo);
    toastNext(`${r.assigned.length} 人を入れました`, { undo: true });
    location.reload();
  } catch (e) { pmmError(e); }
}
hideTag = pmmOnce(hideTag);  // one request at a time (a held Enter, a double click)
assignTo = pmmOnce(assignTo);

(function () {
  const list = document.querySelector(".srows");
  const rows = list ? Array.from(list.querySelectorAll(".srow")) : [];
  let target = sget(STRUCT_TARGET, null);
  const showTarget = () => {
    document.querySelectorAll("[data-target]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.target === String(target))));
    const b = document.querySelector(`[data-target="${target}"]`);
    const note = document.getElementById("target-note");
    if (note) note.textContent = b ? "入れ先: " + b.nextElementSibling.firstChild.textContent : "入れ先: まだ選んでいません（分類の左の丸を押す）";
  };
  document.querySelectorAll("[data-target]").forEach((b) => b.addEventListener("click", () => { target = b.dataset.target; sset(STRUCT_TARGET, target); showTarget(); }));
  showTarget();

  let anchor = 0;
  const pick = (r, on) => r.setAttribute("aria-selected", String(on ?? r.getAttribute("aria-selected") !== "true"));
  const chosen = () => rows.filter((r) => r.getAttribute("aria-selected") === "true");
  // one row in the Tab order at a time, and with it the x of its tags (Tab from the row reaches them; the other
  // rows' tags stay out of the way)
  const nav = pmmRows(rows, { also: (r, on) => r.querySelectorAll(".tag-x").forEach((b) => { b.tabIndex = on ? 0 : -1; }) });
  const focusRow = nav.go;
  rows.forEach((r, i) => {
    r.addEventListener("click", (e) => {
      if (e.target.closest("a, button")) return;
      if (e.shiftKey) { const [a, b] = [Math.min(anchor, i), Math.max(anchor, i)]; rows.forEach((x, j) => pick(x, j >= a && j <= b)); }
      else { pick(r); anchor = i; }
      focusRow(i);
    });
    r.addEventListener("dragstart", (e) => { if (r.getAttribute("aria-selected") !== "true") { rows.forEach((x) => pick(x, false)); pick(r, true); } e.dataTransfer.setData("text/plain", "people"); });
  });
  rows.forEach((r) => r.querySelectorAll("[data-hide]").forEach((b) => b.addEventListener("click", () => {
    hideTag({ person_id: r.dataset.person ? Number(r.dataset.person) : null, key: r.dataset.key || null }, b.dataset.hide);
  })));
  const align = document.getElementById("align-names");
  if (align) align.addEventListener("click", async () => {
    const picked = chosen();
    if (!picked.length) { toast("人物を選んでください"); return; }
    const ids = picked.filter((r) => r.dataset.person).map((r) => Number(r.dataset.person));
    const skipped = picked.length - ids.length;
    if (!ids.length) { pmmError("番号のない人物には名前のタグがありません（先に分類へ入れて番号を付けてください）"); return; }
    try {
      const r = await pmmPost("/structure/name-tags/align", { person_ids: ids });
      toastNext(`${r.aligned} 人の名前のタグを今のタグに合わせました` + (skipped ? `（番号のない ${skipped} 人は対象外）` : ""));
      location.reload();
    } catch (e) { pmmError(e); }
  });
  document.querySelectorAll(".stree [data-cat]").forEach((a) => {
    if (!a.dataset.cat) return;
    a.addEventListener("dragover", (e) => { e.preventDefault(); a.classList.add("drop"); });
    a.addEventListener("dragleave", () => a.classList.remove("drop"));
    a.addEventListener("drop", (e) => { e.preventDefault(); a.classList.remove("drop"); assignTo(a.dataset.cat, chosen()); });
  });
  const at = () => Math.max(0, nav.at());
  pmmKeymap({
    ArrowDown: () => nav.step(1), ArrowUp: () => nav.step(-1),
    " ": () => { const i = at(); if (rows[i]) { pick(rows[i]); anchor = i; } },
    "Ctrl+a": () => rows.forEach((r) => pick(r, true)),
    Enter: () => assignTo(target, chosen()),
    z: STRUCT_UNDO.undo,
  });

  // the category shown (none: the people not in a category yet): new categories go under it
  const grid = document.querySelector(".sgrid[data-current-cat]");
  const currentCat = grid && grid.dataset.currentCat ? Number(grid.dataset.currentCat) : null;
  const form = document.getElementById("new-cat");
  const create = pmmOnce(async () => {
    const name = form.elements.name.value.trim();
    try { await pmmPost("/structure/categories", { name, parent_id: currentCat }); toastNext(`分類「${name}」を作りました`); location.reload(); }
    catch (err) { pmmError(err); }
  });
  if (form) form.addEventListener("submit", (e) => { e.preventDefault(); create(); });
  const ren = document.getElementById("rename-cat");
  if (ren) ren.addEventListener("click", pmmOnce(async () => {
    const name = prompt("新しい名前");
    if (!name) return;
    try { await pmmPost(`/structure/categories/${currentCat}/rename`, { name }); location.reload(); }
    catch (err) { pmmError(err); }
  }));
  const del = document.getElementById("delete-cat");
  if (del) del.addEventListener("click", pmmOnce(async () => {
    try { await pmmPost(`/structure/categories/${currentCat}/delete`); location.href = "/structure"; }
    catch (err) { pmmError(err); }
  }));
  const refresh = document.getElementById("refresh");
  if (refresh) refresh.addEventListener("click", async () => {
    refresh.disabled = true;
    try { const r = await pmmPost("/structure/refresh"); toastNext(`人物のファイル ${r.files} 件。主な人物の確認 ${r.pending_main} 件`); location.reload(); }
    catch (err) { refresh.disabled = false; pmmError(err); }
  });
})();

// A person's page: the memo, and merging with another person by number.
(function () {
  const memo = document.getElementById("memo-form");
  if (!memo) return;
  const pid = memo.dataset.person;
  memo.addEventListener("submit", async (e) => {
    e.preventDefault();
    try { await pmmPost(`/structure/person/${pid}/memo`, { memo: memo.elements.memo.value.trim() }); toastNext("メモを変えました"); location.reload(); }
    catch (err) { pmmError(err); }
  });
  document.querySelectorAll("[data-suffix]").forEach((b) => b.addEventListener("click", () => { memo.elements.memo.value = b.dataset.suffix; memo.elements.memo.focus(); }));
})();

// A person's page: the tags, the name tags and the tags taken off.
(function () {
  const box = document.querySelector(".ptags");
  if (!box) return;
  const pid = Number(box.dataset.person);
  box.querySelectorAll("[data-hide]").forEach((b) => b.addEventListener("click", () => hideTag({ person_id: pid, key: null }, b.dataset.hide)));
  box.querySelectorAll("[data-unhide]").forEach((b) => b.addEventListener("click", async () => {
    try { await pmmPost("/structure/tags/unhide", { person_id: pid, key: null, tag_id: b.dataset.unhide }); toastNext("消したタグを戻しました（次の pmm tags で付きます）"); location.reload(); }
    catch (e) { pmmError(e); }
  }));
  const act = async (body, done) => {
    try { await pmmPost(`/structure/person/${pid}/name-tags`, body); toastNext(done); location.reload(); }
    catch (e) { pmmError(e); }
  };
  box.querySelectorAll("[data-drop]").forEach((b) => b.addEventListener("click", () => act({ action: "drop", tag_id: b.dataset.drop }, "名前のタグから外しました")));
  const align = document.getElementById("align-name");
  if (align) align.addEventListener("click", () => act({ action: "align" }, "名前のタグを今のタグに合わせました"));
})();

// The main-people lane: number keys toggle a person, Enter confirms, T keeps only the largest (X means "no" elsewhere).
(function () {
  const box = document.querySelector(".mainpick");
  if (!box) return;
  const fid = Number(box.dataset.file);
  const btns = Array.from(box.querySelectorAll("[data-person]"));
  const toggle = (b) => b.setAttribute("aria-pressed", String(b.getAttribute("aria-pressed") !== "true"));
  btns.forEach((b) => b.addEventListener("click", () => toggle(b)));
  const send = pmmOnce(async (ids) => {
    try { await pmmPost("/structure/main", { file_id: fid, person_ids: ids }); toastNext("主な人物を決めました"); location.reload(); }
    catch (err) { pmmError(err); }
  });
  const keys = {
    Enter: () => send(btns.filter((b) => b.getAttribute("aria-pressed") === "true").map((b) => Number(b.dataset.person))),
    t: () => { const top = btns.slice().sort((a, b) => Number(b.dataset.ratio) - Number(a.dataset.ratio))[0]; if (top) send([Number(top.dataset.person)]); },
  };
  btns.forEach((b, i) => { keys[String(i + 1)] = () => toggle(b); });
  pmmKeymap(keys);
})();

// From the search screen: /structure?cat=none#<root|folder> brings that person's row into view.
(function () {
  let key = "";
  try { key = decodeURIComponent(location.hash.slice(1)); } catch (_) { return; }
  if (!key) return;
  const row = Array.from(document.querySelectorAll(".srow[data-key]")).find((e) => e.dataset.key === key);
  if (row) { row.scrollIntoView({ block: "center" }); row.focus(); }
})();
