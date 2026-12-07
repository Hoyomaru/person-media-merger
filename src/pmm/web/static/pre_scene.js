"use strict";
// B for the scene links: the Pre files whose scene is like one destination's shoots, one destination at a time;
// the keys of tiles.js (Enter: the checked files go there, the unchecked ones are not of it).
const SCENE_UNDO = pmmTileUndo("pmm_pre_scene_undo", "/pre/scene/undo");

(function () {
  const root = document.querySelector(".pre-scene");
  if (!root) { pmmKeymap({ z: SCENE_UNDO.undo }); return; }
  const here = "/pre/scene?item=" + encodeURIComponent(root.dataset.item);
  pmmTiles(root, {
    undo: SCENE_UNDO,
    here,
    next: () => here,  // this destination's question is gone: the one now at its place
    later: () => "/pre/scene?item=" + encodeURIComponent(root.dataset.next),
    answer(all, ids) {
      const same = all === false ? [] : ids(true);
      const different = all === false ? ids(true).concat(ids(false)) : ids(false);
      return {
        path: "/pre/scene/decide",
        body: { dest: JSON.parse(root.dataset.dest), same, different, token: root.dataset.token },
        said: same.length ? `${same.length} 件をこの行き先にしました` + (different.length ? `（${different.length} 件は違う）` : "") : "どれも違うにしました",
      };
    },
  });
})();
