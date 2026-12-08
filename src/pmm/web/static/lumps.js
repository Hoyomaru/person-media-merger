"use strict";
// Screen A: the people of the person roots and their files. Up/Down: tree, Left/Right: one file, Space: select,
// V: look large. M/U/X/S/K correct (each saved as the owner's decision), B: compare in the review screen, Z: undo.
// The Pre branch: Pre people waiting for a person, the stage 2 candidates, the lone Pre files without a
// destination, and the Pre folders as they are (read only when chosen, then one level at a time). M/U/X on a Pre file
// answer for its Pre person (or the file alone); B goes to the B screen that asks about it.
(function () {
  const root = document.querySelector("[data-explorer]");
  if (!root) return;
  const grid = root.querySelector("[data-grid]"), crumb = root.querySelector("[data-crumb]");
  const tree = root.querySelector("[data-tree]");
  let items = [...root.querySelectorAll("[data-item]")];
  const collect = () => { items = [...root.querySelectorAll("[data-item]")]; };
  const selCount = document.querySelector("[data-selcount]");
  let cur = Math.max(0, items.findIndex((li) => li.classList.contains("cur")));
  let files = [], total = 0, at = 0, loading = false, seq = 0;
  let listState = { state: "ok", message: "" };  // the list's state while a lump opens: loading / failed / ok
  const selected = new Set();

  // Z: the corrections, newest first. A conflict (a numbered person cannot be split here) or a gone record would
  // fail again: it leaves the list, and the page is read again (it may show the other change)
  const UNDO = pmmUndoList("pmm_lumps_undo", {
    max: 50, empty: "取り消せる直しはありません",
    send: (last) => pmmPost("/lumps/undo", last),
    done(last, r) {
      toastNext((r.skipped && r.skipped.length ? "取り消しました（ほかで変わった分はそのままにしました）" : "直前の直しを取り消しました") + (r.stale ? PMM_STALE_NOTE : ""));
      location.href = here("&at=" + at);
    },
    failed: (e, gone) => { if (gone) setTimeout(() => location.reload(), 2500); },
  });
  const source = () => items[cur] || null;
  const enc = encodeURIComponent;
  const url = (offset) => {
    const it = source();
    if (!it) return null;
    const d = it.dataset;
    if (d.key) return "/lumps/person?key=" + enc(d.key) + "&offset=" + offset;
    if (d.pre === "waiting") return "/lumps/pre/waiting?offset=" + offset;
    if (d.pre === "candidates") return "/lumps/pre/candidates?offset=" + offset;
    if (d.pre) return "/lumps/pre/open?why=" + enc(d.pre) + "&offset=" + offset;
    if (d.dir !== undefined) return "/lumps/pre/folder?dir=" + enc(d.dir) + "&offset=" + offset;
    if (d.preFolders !== undefined) return null;  // only opens the folders under it
    return "/lumps/lump/" + d.lump + "?offset=" + offset;
  };
  const here = (extra) => {
    const it = source();
    const d = it ? it.dataset : {};
    const q = !it ? "" : d.key ? "person=" + enc(d.key) : d.pre ? "pre=" + enc(d.pre) : d.preFolders !== undefined ? "pre=folders"
      : d.dir !== undefined ? "dir=" + enc(d.dir) : "left=" + enc(d.place);
    return "/lumps?" + q + (extra || "");
  };
  // a list of Pre people or candidates (one tile each), not files by their folder
  const flat = () => { const it = source(); return !!it && (it.dataset.pre === "waiting" || it.dataset.pre === "candidates"); };

  async function fetchPage(offset) {
    const u = url(offset);
    if (!u) return { total: 0, items: [] };
    return pmmGet(u);
  }

  function figure(f, i) {
    const fig = document.createElement("figure");
    fig.className = "tile"; fig.dataset.i = i;
    const img = document.createElement("img");
    img.loading = "lazy"; img.alt = ""; img.src = "/thumbs/" + f.file_id;
    const cap = document.createElement("figcaption");
    cap.textContent = f.name + (f.kind === "video" ? "（動画）" : "") + (f.files ? "（" + f.files.toLocaleString() + " 件）" : "");
    if (f.dest_name) {  // a Pre folder seen as it is: where the file's lump goes
      const to = document.createElement("small");
      to.className = "muted";
      to.textContent = " → " + f.dest_name + (f.why === "scene" ? "（シーンが同じ）" : "");
      cap.append(to);
    }
    fig.append(img, cap);
    fig.addEventListener("click", () => { at = i; draw(); });
    return fig;
  }

  // the tiles drawn so far: render(from) appends files[from..] (a page more), render() starts again; draw() only
  // touches the tiles whose cursor or selection changed, so a person of thousands of files stays quick
  let tileEls = [], tilesOf = new Map(), lastDir = null, lastRow = null, shownAt = -1, shownSel = new Set();
  function render(from = 0) {
    if (from === 0) {
      grid.textContent = "";
      tileEls = []; tilesOf = new Map(); lastDir = null; lastRow = null; shownAt = -1; shownSel = new Set();
    }
    for (let i = from; i < files.length; i++) {
      const f = files[i];
      const place = flat() ? "" : f.root + "\\" + f.rel_dir;
      if (place !== lastDir) {
        lastDir = place;
        const h = document.createElement("h3");
        h.className = "path";
        h.textContent = flat() ? (source().dataset.pre === "waiting" ? "人物を待つ Pre の人物（頭のファイルと件数）" : "まとまりの候補（基準のファイルと残りの件数）")
          : f.root + " / " + f.rel_dir.replaceAll("\\", " / ")
          + (f.why === "approved" ? "（別のフォルダから移すと決めたもの）" : "")
          + (f.maybe_mixed ? "（混ざっているかも）" : "");
        lastRow = document.createElement("div");
        lastRow.className = "tiles";
        grid.append(h, lastRow);
      }
      const fig = figure(f, i);
      if (shownSel.has(f.file_id)) fig.classList.add("sel");
      tileEls.push(fig);
      if (!tilesOf.has(f.file_id)) tilesOf.set(f.file_id, []);
      tilesOf.get(f.file_id).push(fig);
      lastRow.append(fig);
    }
    if (!files.length) {
      const p = document.createElement("p");
      p.className = listState.state === "failed" ? "err" : "muted";
      p.textContent = listState.state === "loading" ? "読み込んでいます…"
        : listState.state === "failed" ? `読み込めませんでした（${listState.message}）。もう一度選ぶか、ページを読み直してください`
          : "ファイルはありません";  // never says "no files" for a list that did not load
      grid.append(p);
    }
    draw();
  }

  function draw() {
    items.forEach((li, i) => {  // the item and the tile in use are marked for screen readers too
      li.classList.toggle("cur", i === cur);
      if (i === cur) li.setAttribute("aria-current", "true"); else li.removeAttribute("aria-current");
    });
    if (shownAt !== at) {
      if (tileEls[shownAt]) { tileEls[shownAt].classList.remove("cur"); tileEls[shownAt].removeAttribute("aria-current"); }
      shownAt = at;
    }
    const t = tileEls[at];
    if (t) { t.classList.add("cur"); t.setAttribute("aria-current", "true"); t.scrollIntoView({ block: "nearest" }); }
    const mark = (x, on) => x.classList.toggle("sel", on);
    for (const id of shownSel) if (!selected.has(id)) (tilesOf.get(id) || []).forEach((x) => mark(x, false));
    for (const id of selected) if (!shownSel.has(id)) (tilesOf.get(id) || []).forEach((x) => mark(x, true));
    shownSel = new Set(selected);
    const it = source(), f = files[at];
    crumb.textContent = (it ? (it.dataset.key ? "人物別 › " + it.dataset.label : it.dataset.label) : "")
      + (f ? " › " + f.root + " / " + f.rel_dir.replaceAll("\\", " / ") + " / " + f.name : "")
      + (total ? "（" + (at + 1).toLocaleString() + " / " + total.toLocaleString() + "）" : "");
    selCount.textContent = "選んでいるファイル " + selected.size.toLocaleString() + " 件";
  }

  // Pre folders: choosing one opens it one level (its subfolders come under it); the others close
  const parentOf = (rel) => (rel.includes("\\") ? rel.slice(0, rel.lastIndexOf("\\")) : "");
  const within = (a, rel) => rel === a || rel.startsWith(a + "\\");
  function folderItem(f, depth) {
    const li = document.createElement("li");
    li.dataset.item = ""; li.dataset.dir = f.root + "|" + f.rel_dir; li.dataset.root = f.root; li.dataset.rel = f.rel_dir;
    li.dataset.depth = depth; li.style.setProperty("--depth", depth + 1);
    if (f.children) li.dataset.children = "";
    li.dataset.label = "Pre › " + f.root + " / " + (f.rel_dir ? f.rel_dir.replaceAll("\\", " / ") : "（最上位）");
    const who = document.createElement("span");
    who.className = "who path"; who.textContent = (f.name || "（最上位）") + (f.children ? " ›" : "");
    const count = document.createElement("span");
    count.className = "count num"; count.textContent = f.files.toLocaleString();
    li.append(who, count);
    li.addEventListener("click", () => open(items.indexOf(li), 0));
    return li;
  }
  async function unfold(li) {
    const r = li.dataset.root, rel = li.dataset.rel;
    tree.querySelectorAll("li[data-dir]").forEach((x) => {
      if (!(x.dataset.root === r && within(x.dataset.rel, rel))) x.removeAttribute("data-open");
      if (Number(x.dataset.depth) > 0 && !(x.dataset.root === r && within(parentOf(x.dataset.rel), rel))) x.remove();
    });
    if (li.dataset.children === undefined || li.dataset.open !== undefined) { collect(); return; }
    li.dataset.open = "";
    try {
      const kids = await pmmGet("/lumps/pre/folders?prefix=" + enc(rel) + (r ? "&root=" + enc(r) : ""));
      li.after(...kids.map((f) => folderItem(f, Number(li.dataset.depth) + 1)));
    } catch (e) { li.removeAttribute("data-open"); pmmError(e); }
    collect();
  }

  async function open(i, start) {
    const mine = ++seq;  // a later choice wins over a slower earlier one
    cur = Math.max(0, Math.min(items.length - 1, i));
    const li = items[cur];
    if (li) li.scrollIntoView({ block: "nearest" });  // the Pre branch sits below every person
    selected.clear(); at = start || 0; files = []; total = 0;
    if (li && (li.dataset.dir !== undefined || li.dataset.preFolders !== undefined)) {
      await unfold(li);
      if (mine !== seq) return;
      cur = Math.max(0, items.indexOf(li));
    }
    listState = { state: "loading", message: "" };
    render();  // the old tiles go at once: the next ones are on their way
    try {
      const page = await fetchPage(0);
      if (mine !== seq) return;
      listState = { state: "ok", message: "" };
      files = page.items; total = page.total;
      while (at >= files.length && files.length < total) {  // a remembered place further down
        const more = await fetchPage(files.length);
        if (mine !== seq) return;
        if (!more.items.length) break;
        files = files.concat(more.items);
      }
      at = Math.min(at, Math.max(0, files.length - 1));
    } catch (e) {
      if (mine !== seq) return;
      if (!files.length) listState = { state: "failed", message: e.message };
      pmmError(e);
    }
    render();
  }

  async function step(d) {
    if (!files.length) return;
    if (at + d >= files.length && files.length < total && !loading) {
      loading = true;
      try { const from = files.length, more = await fetchPage(from); files = files.concat(more.items); render(from); }
      catch (e) { pmmError(e); }
      finally { loading = false; }
    }
    at = Math.max(0, Math.min(files.length - 1, at + d));
    draw();
  }

  const targets = () => (selected.size ? [...selected] : files[at] ? [files[at].file_id] : []);
  const folderOf = () => (files[at] ? files[at].root + "|" + files[at].rel_dir : null);

  // a candidate tile stands for a stage 2 candidate, not for a file to correct: B opens it
  const onCandidate = () => { const it = source(); return !!it && it.dataset.pre === "candidates"; };
  // one correction at a time (a held M, U or X)
  const edit = pmmOnce(async (path, body, said) => {
    if (onCandidate()) { toast("B でまとまりの画面へ"); return; }
    try {
      const r = await pmmPost(path, { ...body, place: source() ? source().dataset.pre || null : null });
      UNDO.push(r.undo);
      const skipped = r.skipped && r.skipped.length ? `（${r.skipped.length} 件はもう別の判断があるか、外すものがないため飛ばしました）` : "";
      toastNext(said + skipped + (r.stale ? PMM_STALE_NOTE : ""), { undo: true });
      location.href = here("&at=" + at);
    } catch (e) {
      // a busy database after some Pre answers were saved: those can still be taken back with Z
      if (e.body && e.body.undo) UNDO.push(e.body.undo);
      pmmError(e);
    }
  });

  // the person picker (M, S): type to narrow, Up/Down and Enter to choose, Esc to close
  const picker = document.querySelector("[data-picker]");
  const input = picker.querySelector("[data-picker-input]"), list = picker.querySelector("[data-picker-list]");
  let people = null, shown = [], pick = 0, onPick = null;
  function drawPicker() {
    const q = input.value.trim().toLowerCase();
    shown = people.filter((p) => !q || ((p.number ? "p" + String(p.number).padStart(5, "0") + " " : "") + p.name + " " + p.key).toLowerCase().includes(q)).slice(0, 50);
    pick = Math.min(pick, Math.max(0, shown.length - 1));
    list.textContent = "";
    shown.forEach((p, i) => {
      const li = document.createElement("li");
      li.textContent = (p.number ? "P" + String(p.number).padStart(5, "0") + " " : "") + p.name + "（" + p.files.toLocaleString() + "）";
      const where = document.createElement("small");
      where.className = "path";
      where.textContent = p.key.replace("|", " / ").replaceAll("\\", " / ");
      li.append(where);
      li.className = i === pick ? "cur" : "";
      li.addEventListener("click", () => { pick = i; choose(); });
      list.append(li);
    });
  }
  function choose() { const p = shown[pick]; picker.close(); if (p && onPick) onPick(p); }
  async function openPicker(title, then) {
    if (!files[at]) return;
    if (onCandidate()) { toast("B でまとまりの画面へ"); return; }
    if (!people) {
      try { people = await pmmGet("/lumps/people"); }  // an error page never becomes the list
      catch (e) { pmmError(e); return; }
    }
    picker.querySelector("[data-picker-title]").textContent = title;
    onPick = then; input.value = ""; pick = 0; drawPicker();
    picker.showModal(); input.focus();
  }
  input.addEventListener("input", () => { pick = 0; drawPicker(); });
  // a closed dialog leaves its focus behind: give the keys back to the page
  document.querySelectorAll("dialog").forEach((d) => d.addEventListener("close", () => {
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
  }));
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { pick = Math.min(shown.length - 1, pick + 1); drawPicker(); e.preventDefault(); }
    else if (e.key === "ArrowUp") { pick = Math.max(0, pick - 1); drawPicker(); e.preventDefault(); }
    else if (e.key === "Enter") { choose(); e.preventDefault(); }
  });

  const kinds = document.querySelector("[data-kinds]");
  function setKind(kind) { kinds.close(); edit("/lumps/kind", { folder: folderOf(), kind }, "種類を直しました"); }
  kinds.querySelectorAll("[data-kind]").forEach((b) => b.addEventListener("click", () => setKind(b.dataset.kind)));
  kinds.addEventListener("keydown", (e) => {
    const k = { 1: "single", 2: "multi", 3: "mixed" }[e.key];
    if (k) { e.preventDefault(); setKind(k); }
  });

  const viewer = document.querySelector("[data-viewer]");
  // V (as on the page) or Enter closes it, as does Esc
  viewer.addEventListener("keydown", (e) => { if (!e.repeat && (e.key === "Enter" || e.key === "v" || e.key === "V")) { e.preventDefault(); viewer.close(); } });
  function look() {
    if (!files[at]) return;
    const img = document.createElement("img");
    img.alt = files[at].name; img.src = "/thumbs/" + files[at].file_id;
    viewer.querySelector("[data-viewer-box]").replaceChildren(img);
    viewer.showModal();
  }

  const acts = {
    move: () => openPicker("移す先の人物", (p) => edit("/lumps/move", { file_ids: targets(), to: p.key }, p.name + " へ移すことにしました")),
    unknown: (e) => {
      if (!files[at]) return;
      if (e && e.shiftKey) { acts.unknownFolder(); return; }  // the keymap looks keys up without case: Shift+U arrives here
      edit("/lumps/unknown", { file_ids: targets() }, "人物不明へ送りました");
    },
    unknownFolder: () => { if (files[at]) edit("/lumps/unknown", { folder: folderOf() }, "フォルダ全体を人物不明へ送りました"); },
    remove: () => { if (files[at]) edit("/lumps/remove", { file_ids: targets() }, "この塊から外しました"); },
    same: () => openPicker("このフォルダと同じ人物", (p) => edit("/lumps/same", { folder: folderOf(), to: p.key }, p.name + " と同じ人にしました")),
    kind: () => {
      if (onCandidate()) { toast("B でまとまりの画面へ"); return; }
      if (files[at]) { kinds.showModal(); kinds.querySelector("button").focus(); }
    },
    b: async () => {
      const f = files[at];
      if (!f) return;
      if (f.candidate) { location.href = "/pre?item=" + f.candidate; return; }
      if (f.lump_kind === "pre" && f.dest === "undecided") { location.href = "/pre/match?item=" + f.head; return; }
      if (f.why && (f.why.startsWith("pre") || f.why === "dup" || f.why === "scene")) { toast("B で開けるのは、人物を待つ Pre の人物とまとまりの候補です"); return; }
      try {
        const j = await pmmGet("/lumps/proposal?file_id=" + files[at].file_id);
        if (j.proposal_id) location.href = "/people?lane=mix&item=" + j.proposal_id;
        else toast("このファイルの提案はありません");
      } catch (e) { pmmError(e); }
    },
    undo: UNDO.undo,
  };
  document.querySelectorAll("[data-act]").forEach((b) => b.addEventListener("click", () => acts[b.dataset.act]()));
  items.forEach((li) => li.addEventListener("click", () => open(items.indexOf(li), 0)));

  // no page keys while a dialog is open (its own keys, Esc and Enter, stay with it)
  document.addEventListener("keydown", (e) => { if (document.querySelector("dialog[open]") && !e.target.closest("dialog")) e.stopImmediatePropagation(); }, true);
  viewer.addEventListener("keydown", (e) => e.stopPropagation());
  kinds.addEventListener("keydown", (e) => { if (e.key !== "Escape") e.stopPropagation(); });
  pmmKeymap({
    ArrowUp: () => open(cur - 1, 0), ArrowDown: () => open(cur + 1, 0),
    ArrowLeft: () => step(-1), ArrowRight: () => step(1),
    " ": () => { const f = files[at]; if (!f) return; if (selected.has(f.file_id)) selected.delete(f.file_id); else selected.add(f.file_id); draw(); },
    v: look, m: acts.move, u: acts.unknown,
    x: acts.remove, s: acts.same, k: acts.kind, b: acts.b, z: UNDO.undo,
  });
  open(cur, Number(root.dataset.at) || 0);
})();
