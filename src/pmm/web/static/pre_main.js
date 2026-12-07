"use strict";
// B for stage 3: who is mainly in these Pre files? One set of people (or one borderline file) at a time; the keys
// of tiles.js (Enter: the checked files are these people, the unchecked ones are not).
const MAIN_UNDO = pmmTileUndo("pmm_pre_main_undo", "/pre/main/undo");

(function () {
  const root = document.querySelector(".pre-main");
  if (!root) { pmmKeymap({ z: MAIN_UNDO.undo }); return; }
  const onward = () => "/pre/main?after=" + encodeURIComponent(root.dataset.item);
  pmmTiles(root, {
    undo: MAIN_UNDO,
    here: "/pre/main?item=" + encodeURIComponent(root.dataset.item),
    next: onward, later: onward,
    answer(all, ids) {
      const same = all === false ? [] : ids(true);
      const different = all === false ? ids(true).concat(ids(false)) : ids(false);
      return {
        path: "/pre/main/decide",
        body: { candidate_id: Number(root.dataset.candidate), run_id: Number(root.dataset.run), same, different },
        said: same.length ? `${same.length} 件をこの人物にしました` + (different.length ? `（${different.length} 件は違う）` : "") : "違う人物にしました",
      };
    },
  });
})();
