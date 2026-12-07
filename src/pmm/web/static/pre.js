"use strict";
// B for Pre: one question of tiles (or one folder's faceless files) at a time; the keys of tiles.js.
const PRE_UNDO = pmmTileUndo("pmm_pre_undo", "/pre/undo");

(function () {
  const root = document.querySelector(".pre");
  if (!root) { pmmKeymap({ z: PRE_UNDO.undo }); return; }
  const mode = root.dataset.mode;
  const base = mode === "faceless" ? "/pre/faceless" : "/pre";
  // an answered item leaves the list: the next one is then at its place (`at`), not back at the top
  const onward = () => base + "?after=" + encodeURIComponent(root.dataset.item) + "&at=" + encodeURIComponent(root.dataset.pos || 0);
  pmmTiles(root, {
    undo: PRE_UNDO,
    here: base + "?item=" + encodeURIComponent(root.dataset.item),
    next: onward, later: onward,
    answer(all, ids) {
      const same = all === false ? [] : ids(true);
      if (mode === "faceless") {
        return {
          path: "/pre/faceless/decide",
          body: { root: root.dataset.root, rel_dir: root.dataset.relDir, anchor: Number(root.dataset.anchor), same },
          said: same.length ? `${same.length} 件をこの人にしました` : "このフォルダの確認を済ませました（何も付けていません）",
        };
      }
      // tiles: each is one group (pre-tiles 5.2); the answer counts its files
      const different = all === false ? ids(true).concat(ids(false)) : ids(false);
      const files = (list) => list.reduce((n, id) => n + Number((root.querySelector(`[data-tile="${id}"]`) || { dataset: { n: 0 } }).dataset.n), 0);
      return {
        path: "/pre/decide",
        body: { question_id: Number(root.dataset.question), run_id: Number(root.dataset.run), same, different },
        said: same.length ? `${files(same)} 件を同じ人にしました` + (different.length ? `（${files(different)} 件は違う）` : "") : "どのまとまりも違う人にしました",
      };
    },
  });
})();
