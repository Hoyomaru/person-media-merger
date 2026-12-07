"use strict";
// The lookup accuracy page: A / B open that person's folder in Explorer on this PC.
document.addEventListener("click", async (ev) => {
  const b = ev.target.closest("[data-open-root]");
  if (!b) return;
  try { await pmmPost("/lookup/accuracy/open", { root: b.dataset.openRoot, dir: b.dataset.openDir }); }
  catch (e) { pmmError(e, "開けませんでした"); }
});
