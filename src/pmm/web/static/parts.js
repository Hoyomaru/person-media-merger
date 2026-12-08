"use strict";
// Shared parts: icons, tooltips, toasts (and the one way errors are shown), the confirm dialog and segmented
// controls. Plain DOM, no dependencies.
const PMM_ICON = {
  check: '<path d="M20 6 9 17l-5-5"/>',
  x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
  alert: '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
  error: '<circle cx="12" cy="12" r="10"/><line x1="12" x2="12" y1="8" y2="12"/><line x1="12" x2="12.01" y1="16" y2="16"/>',
  undo: '<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 5.5 5.5a5.5 5.5 0 0 1-5.5 5.5H11"/>',
  zoom: '<circle cx="11" cy="11" r="8"/><line x1="21" x2="16.65" y1="21" y2="16.65"/><line x1="11" x2="11" y1="8" y2="14"/><line x1="8" x2="14" y1="11" y2="11"/>',
};
function pmmIcon(name, size = 16) {
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${PMM_ICON[name]}</svg>`;
}

// Tooltip: opens on hover and on keyboard focus, closes with Esc; text from data-tip.
const pmmTip = document.createElement("div");
pmmTip.className = "tip"; pmmTip.setAttribute("role", "tooltip"); pmmTip.id = "pmm-tip";
function pmmShowTip(t) {
  pmmTip.textContent = t.dataset.tip; document.body.appendChild(pmmTip);
  const r = t.getBoundingClientRect(), w = pmmTip.offsetWidth, h = pmmTip.offsetHeight;
  const left = Math.max(8, Math.min(innerWidth - w - 8, r.left + r.width / 2 - w / 2));
  pmmTip.style.left = left + "px"; pmmTip.style.top = (r.top - h - 10) + "px";
  pmmTip.style.setProperty("--ax", (r.left + r.width / 2 - left) + "px");
  t.setAttribute("aria-describedby", "pmm-tip"); requestAnimationFrame(() => pmmTip.classList.add("open"));
}
function pmmHideTip(t) { pmmTip.classList.remove("open"); t.removeAttribute("aria-describedby"); }
for (const [ev, fn] of [["pointerover", pmmShowTip], ["focusin", pmmShowTip], ["pointerout", pmmHideTip], ["focusout", pmmHideTip]]) {
  document.addEventListener(ev, (e) => { const t = e.target instanceof Element && e.target.closest("[data-tip]"); if (t) fn(t); });
}
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && pmmTip.classList.contains("open")) { pmmTip.classList.remove("open"); e.stopPropagation(); }
}, true);

// Toasts: bottom right, with an undo action where one exists. The live region exists from page load.
function pmmToastRegion() {
  let box = document.querySelector(".toasts");
  if (!box) {
    box = document.createElement("div"); box.className = "toasts";
    box.setAttribute("role", "status"); box.setAttribute("aria-live", "polite"); document.body.appendChild(box);
  }
  return box;
}
function toast(text, opts = {}) {
  const t = document.createElement("div");
  t.className = "toast" + (opts.error ? " error" : "");
  t.innerHTML = pmmIcon(opts.error ? "error" : "check", 18) + "<p></p>";
  t.querySelector("p").textContent = text;  // server messages can contain file names: never as HTML
  if (opts.undo) {
    const b = document.createElement("button");
    b.className = "btn btn-ghost"; b.innerHTML = "取り消す <kbd>Z</kbd>";
    b.addEventListener("click", () => { t.remove(); opts.undo(); });
    t.appendChild(b);
  }
  if (opts.error) {
    // an error stays until it is closed: its reason (file ids, how many could not be undone) takes time to read
    t.setAttribute("role", "alert");
    const x = document.createElement("button");
    x.type = "button"; x.className = "btn btn-ghost"; x.setAttribute("aria-label", "閉じる"); x.innerHTML = pmmIcon("x", 16);
    x.addEventListener("click", () => t.remove());
    t.appendChild(x);
  }
  const region = pmmToastRegion();
  const errors = region.querySelectorAll(".toast.error");
  if (opts.error && errors.length >= 3) errors[0].remove();  // the same failure again and again stacks no higher
  region.appendChild(t);
  if (!opts.error || opts.ms) setTimeout(() => t.remove(), opts.ms || 5000);
  return t;
}
// Every failure is shown one way: an error toast in words, which stays until it is closed. e is an Error from
// pmmFetch (its message is already worded for the owner) or a sentence; what, when given, says what could not be done.
function pmmError(e, what) {
  const text = typeof e === "string" ? e : e.message;
  return toast(what ? `${what}: ${text}` : text, { error: true });
}

// A picture that does not load (no thumbnail yet, the file gone, the server stopped) shows as a plain square in the
// raised grey on every screen, not the browser's broken-image mark. Swapped after the error's own listeners ran (they
// may read the src, e.g. review.js asks whether the server is there); the src it had stays in data-missing-src.
const PMM_MISSING = "data:image/svg+xml," + encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="120"><rect width="120" height="120" fill="#353535"/></svg>');
function pmmMissing(img) {
  if (img.classList.contains("img-missing")) return;
  img.dataset.missingSrc = img.getAttribute("src") || "";
  img.classList.add("img-missing");
  if (!img.title) img.title = "サムネイルを表示できません";
  img.removeAttribute("srcset");
  img.src = PMM_MISSING;
}
document.addEventListener("error", (ev) => {
  if (ev.target instanceof HTMLImageElement) setTimeout(() => pmmMissing(ev.target), 0);
}, true);
// pictures that failed before this script ran (the scripts come last in the page)
document.querySelectorAll("img").forEach((img) => {
  if (img.complete && img.naturalWidth === 0 && img.getAttribute("src")) pmmMissing(img);
});

// Ask before a step that is hard to take back (moves, deleting folders): a modal dialog, OK or cancel.
// Resolves true for OK. Made on first use, the same on every screen.
function pmmAsk(text) {
  let dialog = document.getElementById("pmm-ask");
  if (!dialog) {
    dialog = document.createElement("dialog");
    dialog.className = "confirm"; dialog.id = "pmm-ask"; dialog.setAttribute("aria-labelledby", "pmm-ask-title");
    dialog.innerHTML = '<form method="dialog"><h2 id="pmm-ask-title">確認</h2><p data-text></p><div class="row">'
      + '<button class="btn btn-secondary" value="cancel">やめる</button><button class="btn btn-primary" value="ok">続ける</button></div></form>';
    document.body.appendChild(dialog);
  }
  dialog.querySelector("[data-text]").textContent = text;
  dialog.returnValue = "";
  dialog.showModal();
  dialog.querySelector('button[value="ok"]').focus();
  return new Promise((resolve) => dialog.addEventListener("close", () => resolve(dialog.returnValue === "ok"), { once: true }));
}

// A toast for the next page (after a decision the page moves on to the next group).
function toastNext(text, opts = {}) {
  try { sessionStorage.setItem("pmm-toast", JSON.stringify({ text, error: !!opts.error, undo: !!opts.undo })); } catch (_) { /* storage off */ }
}

// Segmented control: click or arrow keys; one pressed at a time.
function segmented(el, onChange) {
  const bs = Array.from(el.querySelectorAll("button"));
  const set = (b) => {
    bs.forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    pmmStop(bs, b);
    if (onChange) onChange(b.dataset.v);
  };
  pmmStop(bs, bs.find((b) => b.getAttribute("aria-pressed") === "true"));
  bs.forEach((b) => b.addEventListener("click", () => set(b)));
  el.addEventListener("keydown", (e) => {
    const i = bs.indexOf(document.activeElement);
    if (i < 0 || (e.key !== "ArrowRight" && e.key !== "ArrowLeft")) return;
    e.preventDefault();
    const n = bs[(i + (e.key === "ArrowRight" ? 1 : bs.length - 1)) % bs.length];
    n.focus(); set(n);
  });
  return { set: (v) => set(bs.find((b) => b.dataset.v === v)), value: () => bs.find((b) => b.getAttribute("aria-pressed") === "true").dataset.v };
}

pmmToastRegion();
document.addEventListener("DOMContentLoaded", () => {
  let pending = null;
  try { pending = JSON.parse(sessionStorage.getItem("pmm-toast") || "null"); sessionStorage.removeItem("pmm-toast"); } catch (_) { /* storage off */ }
  if (pending && pending.text) {
    toast(pending.text, { error: pending.error, undo: pending.undo ? () => document.dispatchEvent(new CustomEvent("pmm-undo")) : null });
  }
});
