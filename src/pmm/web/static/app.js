"use strict";
// The requests, the undo lists and the one-at-a-time guard every screen uses. The only file that calls fetch().

function pmmToken() {
  const m = document.querySelector('meta[name="pmm-token"]');
  return m ? m.content : "";
}

// What a failed request says to the owner: the server's own message when it gives one (every route words its
// errors), otherwise what happened and what to do, never a bare "HTTP 500" or "Failed to fetch".
function pmmErrorText(status) {
  if (status === 403) return "この画面は古くなっています。pmm serve を起動し直したときは、開き直した画面から操作してください（メニューの 9）";
  if (status === 422 || status === 400) return "送った内容が正しくありません。ページを読み直してから、もう一度試してください";
  if (status === 404) return "見つかりません。ほかの画面で変わった可能性があります。ページを読み直してください";
  if (status >= 500) return "サーバーでエラーが起きました（詳しくは pmm serve の窓に出ています）。もう一度試してください";
  return `サーバーがエラーを返しました（HTTP ${status}）`;
}

const PMM_UNREACHABLE = "確認画面のサーバーに接続できません。pmm serve の窓が閉じていないか確かめてください（閉じていればメニューの 9 で開き直します）";

// fetch, with the cases the owner meets turned into worded errors: err.status is 0 when the server was not
// reached, else the HTTP status; err.body is the JSON the server sent with it (if any).
async function pmmFetch(url, init) {
  let res;
  try { res = await fetch(url, { credentials: "same-origin", ...init }); }
  catch (_) {
    const err = new Error(PMM_UNREACHABLE);
    err.status = 0; err.body = null;
    throw err;
  }
  if (!res.ok) {
    let j = null;
    try { j = await res.json(); } catch (_) { /* not JSON */ }
    const err = new Error(j && j.message ? j.message : pmmErrorText(res.status));
    err.status = res.status; err.body = j;  // e.g. a 503 from decide-bulk carries what was saved before it
    throw err;
  }
  return res.json();
}

async function pmmGet(url) {
  return pmmFetch(url, { headers: { Accept: "application/json" } });
}

// A JSON body, or a file (a Blob) sent as it is (the search screen's upload).
async function pmmPost(url, body) {
  const file = body instanceof Blob;
  return pmmFetch(url, {
    method: "POST",
    headers: { "Content-Type": file ? "application/octet-stream" : "application/json", "X-PMM-Token": pmmToken() },
    body: file ? body : JSON.stringify(body === undefined ? {} : body),
  });
}

// Whether the server answers at all (any status): rejects only when it is not reached. A thumbnail that did not
// load is missing (an answer) or the server is gone (no answer).
async function pmmReach(url) {
  await fetch(url, { cache: "no-store", credentials: "same-origin" });
}

// One run of an action at a time: a held key, a double press or a second click while the first request is still
// out is dropped (an undo popped from the stack would otherwise be sent twice). An action that ends by leaving the
// page (a reload, a new address) stays locked until the next page is there: beforeunload comes synchronously with
// the navigation, before a key repeat could reach the old page.
let pmmLeaving = false;
const PMM_ONCE_RESETS = new Set();
addEventListener("beforeunload", () => { pmmLeaving = true; });
addEventListener("pageshow", (e) => {  // back from the browser's page cache: the page is usable again
  if (e.persisted) { pmmLeaving = false; PMM_ONCE_RESETS.forEach((reset) => reset()); }
});

function pmmOnce(fn) {
  let running = false;
  PMM_ONCE_RESETS.add(() => { running = false; });
  return async function (...args) {
    if (running) return undefined;
    running = true;
    try { return await fn.apply(this, args); }
    finally { if (!pmmLeaving) running = false; }
  };
}

// a Pre answer is saved but its lumps wait: the database was in use (the next answer or page load brings them up to date)
const PMM_STALE_NOTE = "（塊の更新は、データベースが空いてから次の操作で行います）";

// An undo (Z) that failed. 400 / 404 / 409 would fail the same way again: the record leaves the stack (writeRest
// saves the stack without it), so the next Z reaches the decision before it instead of sticking here. Anything
// else (the database busy, the server not reached) keeps it for another Z. Returns whether it left the stack.
function pmmUndoFailed(e, writeRest) {
  const gone = e.status === 400 || e.status === 404 || e.status === 409;
  if (gone) writeRest();
  pmmError(e.message + (gone ? "（この判断はもう取り消せないので外しました。次の Z ではその前の判断を取り消します）"
                             : "（Z でもう一度取り消せます）"));
  return gone;
}

// One screen's undo list (Z), kept as JSON in the browser. session: true keeps it for this tab only (the review,
// people and structure screens: a closed tab ends its undo), otherwise in localStorage (the lumps, Pre and move
// screens: Z still works after a restart, and the server refuses an undo that a later answer made stale). A browser
// without storage just has nothing to undo.
// The undo itself, undo(), takes the newest record: run(last, rest) when the screen undoes in steps of its own
// (it saves what is left itself), otherwise send(last) -> the request, then done(last, response) (say it, move on);
// a failed send goes through pmmUndoFailed, then failed(e, gone). It runs one at a time, and the 取り消す button of a
// toast carried to the next page (the pmm-undo event) runs it too.
function pmmUndoList(key, o = {}) {
  const max = o.max || 200;
  const store = () => (o.session ? sessionStorage : localStorage);
  const read = () => { try { return JSON.parse(store().getItem(key) || "[]"); } catch (_) { return []; } };
  const write = (list) => { try { store().setItem(key, JSON.stringify(list.slice(-max))); } catch (_) { /* storage off */ } };
  const push = (record) => write([...read(), record]);
  const undo = pmmOnce(async () => {
    const rest = read();
    const last = rest.pop();
    if (!last) { toast(o.empty || "取り消せる判断はありません"); return; }
    if (o.run) { await o.run(last, rest); return; }
    let r;
    try { r = await o.send(last); }
    catch (e) { const gone = pmmUndoFailed(e, () => write(rest)); if (o.failed) o.failed(e, gone); return; }
    write(rest);
    o.done(last, r);
  });
  if (o.run || o.send) document.addEventListener("pmm-undo", undo);
  return { read, write, push, undo };
}

// The undo list of a screen of Pre answers (the tiles, the match): each record holds the server's undo body and the
// page to go back to. skipped(n) words an undo of which n answers had been answered again since.
function pmmAnswerUndo(key, url, skipped) {
  return pmmUndoList(key, {
    send: (last) => pmmPost(url, last.undo),
    done(last, r) {
      const n = (r.skipped || []).length;
      toastNext((n ? skipped(n) : "直前の判断を取り消しました") + (r.stale ? PMM_STALE_NOTE : ""));
      location.href = last.back;
    },
  });
}

// The Pre screens that move in the background (the by-person plan, the leftovers) share the pieces below.

// A message that outlives the reload after a step (what a move did): shown once in `el`, then forgotten.
// Returns say(text, to): keep `text` and load `to` (or this page again).
function pmmKeptSay(key, el) {
  try {
    const last = JSON.parse(sessionStorage.getItem(key) || "null");
    sessionStorage.removeItem(key);
    if (last && el) el.textContent = last.text;
  } catch (_) { /* no storage: the result is not shown again */ }
  return (text, to) => {
    try { sessionStorage.setItem(key, JSON.stringify({ text })); } catch (_) { /* no storage */ }
    if (to) location.href = to; else location.reload();
  };
}

// Each button of `sel` in `root` sends one request, body(button), and shows the page again (put a skipped folder
// back, take one out of the plan); it is off while the request is out and on again when it failed.
function pmmPostThenReload(root, sel, url, body) {
  root.querySelectorAll(sel).forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    try { await pmmPost(url, body(b)); location.reload(); }
    catch (e) { pmmError(e); b.disabled = false; }
  }));
}

// The 開く buttons ([data-open]) of a Pre screen: the folder opens in Explorer.
function pmmOpenButtons(root) {
  root.querySelectorAll("[data-open]").forEach((b) => b.addEventListener("click", async () => {
    try { await pmmPost("/pre/by-person/open", { path: b.dataset.open }); }
    catch (e) { pmmError(e, "開けませんでした"); }
  }));
}

// What a finished run moved, in one line. words: changed (the folders found changed), left (the folders with
// something left), stopped (who or where the run stopped at).
function pmmMoveSummary(r, words) {
  const n = (x) => Number(x || 0).toLocaleString();
  const parts = [`${n(r.moved)} 件移しました` + (r.dups ? `（重複 ${n(r.dups)} 件はよけました）` : "")];
  if (r.changed) parts.push(`${words.changed} ${n(r.changed)}`);
  const skipped = Object.values(r.skipped || {}).reduce((s, x) => s + x, 0);
  if (skipped) parts.push(`動かさなかったファイル ${n(skipped)}`);
  if (r.left) parts.push(`${words.left} ${n(r.left)}`);
  if (r.stopped && r.stopped.length) parts.push(`${words.stopped}: ${r.stopped.join("、")}（移動の履歴で続きを動かせます）`);
  parts.push("取り消しは移動の履歴から");
  return parts.join("。");
}

// Follow a run in the server by asking `url` every second: line(run) words it while it goes (into `el`), end(status)
// is called once it has ended. The run goes on whatever the page does: a failed look is said once and asked again
// in 3 s; only a stale page (403), which would not mend, stops following.
async function pmmFollowRun(url, el, line, end) {
  let missed = false;
  for (;;) {
    let s;
    try { s = await pmmGet(url); }
    catch (e) {
      if (e.status === 403) { el.textContent = ""; pmmError(e); return; }
      if (!missed) pmmError(e, "移動の進み具合を確かめられませんでした");
      missed = true;
      el.textContent = "進み具合を確かめられませんでした（3 秒後にもう一度確かめます）";
      await new Promise((ok) => setTimeout(ok, 3000));
      continue;
    }
    if (s.running) {
      el.textContent = s.run ? line(s.run) : "移しています…";
      await new Promise((ok) => setTimeout(ok, 1000));
      continue;
    }
    end(s);
    return;
  }
}
