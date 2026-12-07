"use strict";
// Search screen (stage 1c-3): send one image or video as the raw body of POST /search, then show the faces found,
// the files that are the same, and the people alike, best first. Nothing is kept by the server.
(function () {
  const drop = document.getElementById("drop"), pick = document.getElementById("pick");
  const busy = document.getElementById("busy");
  const results = document.getElementById("results"), state = document.getElementById("model-state");
  const MODEL = { none: "モデル: 最初の検索で読み込みます", loading: "モデル: 準備中", gpu: "モデル: GPU で準備済み",
    cpu: "モデル: CPU で動いています（遅め）" };
  let data = null, sending = false;

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function showModel(s) {
    if (!s || !MODEL[s.model]) return;
    state.dataset.model = s.model;
    state.textContent = MODEL[s.model];
    if (s.error && s.model === "none") state.textContent = "モデル: 読み込めませんでした（" + s.error + "）";
  }
  async function poll() {
    try { showModel(await pmmGet("/search/status")); }
    catch (_) { /* the server may be busy: the line keeps what it said */ }
  }

  function showGroup(i) {
    const list = document.getElementById("cands"), none = document.getElementById("none-msg");
    list.replaceChildren();
    document.querySelectorAll("#face-pick button").forEach((b, j) => b.setAttribute("aria-pressed", String(j === i)));
    const cands = data.groups[i].candidates;
    none.hidden = cands.length > 0;
    none.textContent = "似ている人は見つかりません。";
    for (const c of cands) {
      const li = el("li", "cand");
      const a = el("a", "cand-link");
      a.href = c.url;
      const faces = el("span", "faces");
      for (const f of c.faces) { const img = el("img", "face"); img.src = "/people/face/" + f; img.alt = ""; img.loading = "lazy"; faces.append(img); }
      const who = el("span", "who");
      who.append(el("b", "", c.label));
      who.append(el("small", "muted", c.numbered ? (c.kind === "single" ? "1件だけの人物" : "番号のある人物") : "まだ番号のない人物（割り当てへ）"));
      if (c.tags && c.tags.length) who.append(el("small", "muted cand-tags", c.tags.join("　")));
      a.append(faces, who, el("span", "num score", c.score.toFixed(2)), el("span", "num muted", "写真 " + c.photos.toLocaleString() + "・動画 " + c.videos.toLocaleString()));
      li.append(a);
      list.append(li);
    }
  }

  function render(body) {
    data = body;
    results.hidden = false;
    const same = document.getElementById("same");
    same.replaceChildren();
    same.hidden = body.same.length === 0;
    if (body.same.length) {
      same.append(el("b", "", "同じファイルがあります"));
      const ul = el("ul", "folders");
      for (const s of body.same) ul.append(el("li", "path", (s.how === "same" ? "同じファイル: " : "見た目が同じ: ") + s.place));
      same.append(ul);
    }
    const wrap = document.getElementById("faces-wrap"), facePick = document.getElementById("face-pick");
    facePick.replaceChildren();
    const title = document.getElementById("cands-title"), list = document.getElementById("cands");
    if (!body.groups.length) {
      wrap.hidden = true; title.hidden = true; list.replaceChildren();
      const none = document.getElementById("none-msg");
      none.hidden = false;
      none.textContent = "顔が見つかりません。顔がはっきり写った画像か動画で試してください。";
      return;
    }
    title.hidden = false;
    wrap.hidden = body.groups.length < 2;
    body.groups.forEach((g, i) => {
      const b = el("button");
      b.type = "button";
      const img = el("img", "face");
      img.src = "data:image/jpeg;base64," + g.face.crop_jpeg_b64;
      img.alt = "顔 " + (i + 1);
      b.append(img);
      b.addEventListener("click", () => showGroup(i));
      facePick.append(b);
    });
    showGroup(0);
  }

  async function send(file) {
    if (!file || sending) return;
    const limit = Number(drop.dataset.limit || 0);
    if (limit && file.size > limit) {  // the server would cut a huge upload off before the reason arrives
      results.hidden = true;
      pmmError("ファイルが大きすぎます（上限 " + drop.dataset.limitText + "）");
      return;
    }
    sending = true;
    results.hidden = true;
    busy.hidden = false;
    busy.textContent = "調べています…（初めての検索はモデルの準備に少しかかります）";
    const timer = setInterval(poll, 1000);
    try {
      const body = await pmmPost("/search?name=" + encodeURIComponent(file.name), file);  // the file as it is
      render(body);
      showModel({ model: body.device });
    } catch (e) {
      pmmError(e, "調べられませんでした");
    } finally {
      clearInterval(timer);
      busy.hidden = true;
      sending = false;
      pick.value = "";
      poll();
    }
  }

  pick.addEventListener("change", () => send(pick.files[0]));
  drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (e) => {
    e.preventDefault();
    drop.classList.remove("over");
    const files = e.dataTransfer && e.dataTransfer.files;
    if (files && files.length) send(files[0]);
  });
})();
