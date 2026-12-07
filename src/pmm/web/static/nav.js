// The sidebar's counts for a page sent without them (data-nav-pending): fetched once from /nav/counts.
// On any failure the blanks stay blank: a missing count is never shown as 0.
(() => {
  const nav = document.querySelector("nav.sidebar[data-nav-pending]");
  if (!nav) return;
  const fmt = (n) => Number(n).toLocaleString("en-US");
  const one = (sel) => nav.querySelector(sel);
  const fill = (el, text) => { if (el) { el.textContent = text; el.hidden = false; } };
  const hide = (el) => { if (el) el.hidden = true; };
  pmmGet("/nav/counts")
    .then((c) => {
      const lanes = c.lanes || {};
      let total = 0;
      for (const [key, n] of Object.entries(lanes)) {
        total += n;
        fill(one(`[data-lane-count="${key}"]`), String(n));
      }
      fill(one('[data-nav="lanes-total"]'), fmt(total));
      if (c.unmoved) {
        fill(one('[data-nav="unmoved"]'), fmt(c.unmoved));
        fill(one('[data-nav="unmoved-n"]'), fmt(c.unmoved));
        const foot = one('[data-nav="unmoved-foot"]');
        if (foot) foot.hidden = false;
      } else {
        hide(one('[data-nav="unmoved"]'));
        hide(one('[data-nav="unmoved-foot"]'));
      }
      const people = c.people;
      const ptotal = one('[data-nav="people-total"]');
      if (people && ptotal && ptotal.hidden) {  // a people page already has its own counts
        fill(ptotal, fmt(Object.values(people).reduce((a, b) => a + b, 0)));
        for (const [key, n] of Object.entries(people)) fill(one(`[data-people-count="${key}"]`), fmt(n));
      }
      if (c.scene !== null && c.scene !== undefined) fill(one('[data-nav="scene"]'), fmt(c.scene));
      nav.removeAttribute("data-nav-pending");
    })
    .catch(() => { /* counts stay blank */ });
})();
