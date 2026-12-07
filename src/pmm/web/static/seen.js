"use strict";
// A page that confirms only the rows the owner has seen: the duplicates list view (list.js) and the bulk "same
// person" pages (bulkpage.js). A row is seen once it has been wholly on screen; a row taller than the screen, once it
// filled most of it. The root is the browser window, so a row below the window's edge never counts. Ctrl+Enter (or
// the confirm button) sends the seen rows that can be sent; with none, it goes to the first unseen row, then to the
// next page. Rows the server refused show their reason once, after the page comes back.
//
// o.rows: [{ el, id, seen }] (seen is set here; a row with dismissed: true is out of the count)
// o.sendable(row): ticked / chosen, so Ctrl+Enter sends it once seen
// o.lines(sent, unseen): the tally, [[label, n, class]]; o.words: { what(n) (the decision: "見た n グループを確定"),
//   unit ("グループ" / "件"), nothing ("確定できるグループ"), left (why, when every row was seen), next (why, when
//   nothing is left to send) }
// o.failedKey: where the refused rows wait for the next page; failedId(f): the row id of a refused one
// o.focus(row), o.go(query): move to a row / to a page of the list (query: "from=<id>" or "after=<id>")
// o.first, o.last: the ids the page starts and ends at
// o.send(rows) -> the request; o.done(res) -> what was saved; o.saved(res) (write the undo record);
//   o.said(n done) -> the toast's first sentence; o.note(res) -> more for it
// o.seenEntry(row, entry): every observer entry of a row; o.seenRound(): after each round (the list view moves its
//   current group with what is on screen); o.tallied(): after each tally (more buttons to set)
function pmmSeenPage(o) {
  const rows = o.rows, w = o.words;
  let sending = false;

  // the reasons from the last confirm, shown once
  let failedBefore = {};
  try { failedBefore = JSON.parse(sessionStorage.getItem(o.failedKey) || "{}"); sessionStorage.removeItem(o.failedKey); } catch (_) { /* storage off */ }

  const unseen = () => rows.filter((r) => !r.seen && !r.dismissed);
  const toSend = () => rows.filter((r) => r.seen && o.sendable(r));
  const btn = document.getElementById("confirm"), why = document.getElementById("why");

  function tally() {
    const ok = toSend().length, left = unseen().length;
    document.getElementById("tally").innerHTML = o.lines(ok, left).map(([k, v, c]) => {
      const cls = v ? (c || "") : "zero";
      return `<dt class="${cls}">${k}</dt><dd class="${cls} num">${v}</dd>`;
    }).join("");
    document.getElementById("decision").textContent = ok ? w.what(ok) : `${w.nothing}はありません`;
    if (ok) {
      btn.innerHTML = `${w.what(ok)} <kbd>Ctrl+Enter</kbd>`;
      why.textContent = left ? `まだ見ていない ${left} ${w.unit}は確定しません。次は、そこから続きます。` : w.left;
    } else if (left) {
      btn.innerHTML = "見ていない行へ <kbd>Ctrl+Enter</kbd>"; why.textContent = `ここまでに${w.nothing}はありません。`;
    } else {
      btn.innerHTML = "次のページへ <kbd>Ctrl+Enter</kbd>"; why.textContent = `このページで${w.nothing}はありません。` + (w.next || "");
    }
    if (o.tallied) o.tallied();
  }

  const io = new IntersectionObserver((entries) => {
    let changed = false;
    for (const e of entries) {
      const r = rows.find((x) => x.el === e.target);
      if (!r) continue;
      if (o.seenEntry) o.seenEntry(r, e);
      const vh = e.rootBounds ? e.rootBounds.height : innerHeight;
      const tall = e.boundingClientRect.height > vh * 0.9;
      if (!r.seen && (e.intersectionRatio >= 0.9 || (tall && e.intersectionRect.height >= vh * 0.85))) { r.seen = true; changed = true; }
    }
    if (o.seenRound) o.seenRound();
    if (changed) tally();
  }, { root: null, threshold: [0, 0.1, 0.25, 0.3, 0.5, 0.75, 0.9, 1] });
  rows.forEach((r) => io.observe(r.el));

  // Send these rows (all: the rows were sent without asking for each to be seen, so no unseen row comes next)
  const send = pmmOnce(async (picked, all) => {
    const buttons = [btn, ...(o.buttons || [])];
    sending = true;
    buttons.forEach((b) => { b.disabled = true; });
    btn.setAttribute("aria-busy", "true");
    let res, busyText = null;
    try { res = await o.send(picked); }
    catch (e) {
      // 503: the database was busy part way; what was saved so far comes with it
      if (!(e.body && (o.done(e.body) || []).length)) {
        sending = false;
        buttons.forEach((b) => { b.disabled = false; });
        btn.removeAttribute("aria-busy");
        pmmError(e);
        tally();
        return;
      }
      res = e.body; busyText = e.message;
    }
    const done = o.done(res) || [], failed = res.failed || [];
    if (done.length) o.saved(res);
    if (failed.length) { try { sessionStorage.setItem(o.failedKey, JSON.stringify(Object.fromEntries(failed.map((f) => [o.failedId(f), f.message])))); } catch (_) { /* storage off */ } }
    let text = o.said(done.length) + (failed.length ? `${failed.length} ${w.unit}は確定できませんでした` : "");
    if (busyText) text = `${busyText}（${done.length} ${w.unit}は確定済み）`;
    if (o.note) text += o.note(res);
    toastNext(text, { undo: done.length > 0, error: failed.length > 0 || !!busyText });
    const u = all ? null : unseen()[0];
    if (u) o.go("from=" + u.id);
    else if (failed.length || busyText) o.go("from=" + o.first);
    else o.go("after=" + o.last);
  });

  async function confirm(picked, all = false) {
    const ok = picked || toSend();
    if (!ok.length) {
      const u = unseen()[0];
      if (u) o.focus(u); else o.go("after=" + o.last);
      return;
    }
    await send(ok, all);
  }
  btn.addEventListener("click", () => confirm());
  return { tally, confirm, failedBefore, sending: () => sending };
}
