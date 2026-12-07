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
