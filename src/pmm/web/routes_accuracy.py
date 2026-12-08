"""The lookup accuracy (spec 2026-12-03-lookup-accuracy 4.4): its history and the folder pairs to look at."""
from __future__ import annotations

import ntpath

from fastapi import APIRouter, Request
from pydantic import BaseModel

from pmm.web.deps import Conn
from pmm.web.common import err as _err
from pmm.web.accuracy import rate as _rate
from pmm.web.folders import folder_to_open

router = APIRouter()

PAIRS_SHOWN = 200
KIND_LABEL = {"multi": "2人組", "mixed": "寄せ集め"}  # the lookup window's words


def _nested(a_root: str, a_dir: str, b_root: str, b_dir: str) -> bool:
    """One folder inside the other (a person's subfolder and the person): mostly the same person, kept apart only
    because 1b made two folders of it. Folded away from the list so it does not hide the mixed folders."""
    if a_root != b_root:
        return False
    a, b = a_dir.replace("/", "\\").lower(), b_dir.replace("/", "\\").lower()
    return a.startswith(b + "\\") or b.startswith(a + "\\")


@router.get("/lookup/accuracy")
def accuracy_page(request: Request, conn: Conn):
    runs = [{**dict(r), "rate": _rate(r)} for r in conn.execute(
        "SELECT created_at, n_people, n_folders, n_files, n_right, n_wrong, n_none, seconds"
        " FROM lookup_accuracy_runs ORDER BY id DESC")]
    kind = {(r[0], r[1]): r[2] for r in conn.execute("SELECT root, rel_dir, est_kind FROM people_folders")}
    rows = conn.execute("SELECT a_root, a_dir, b_root, b_dir, n, a_files, best_score FROM lookup_accuracy_pairs"
                        " ORDER BY n DESC, best_score DESC, a_root, a_dir, b_root, b_dir").fetchall()
    back = {(r["a_root"], r["a_dir"], r["b_root"], r["b_dir"]): r["n"] for r in rows}
    rows = [{**dict(r), "share": r["n"] / r["a_files"] if r["a_files"] else None,
             "reverse": back.get((r["b_root"], r["b_dir"], r["a_root"], r["a_dir"]), 0),
             "a_kind": KIND_LABEL.get(kind.get((r["a_root"], r["a_dir"]), "")),
             "b_kind": KIND_LABEL.get(kind.get((r["b_root"], r["b_dir"]), ""))} for r in rows]
    nested = [r for r in rows if _nested(r["a_root"], r["a_dir"], r["b_root"], r["b_dir"])]
    others = [r for r in rows if not _nested(r["a_root"], r["a_dir"], r["b_root"], r["b_dir"])]
    ctx = {"token": request.app.state.token, "section": "accuracy", "runs": runs, "pairs": others[:PAIRS_SHOWN],
           "more": max(0, len(others) - PAIRS_SHOWN), "nested": nested[:PAIRS_SHOWN],
           "n_nested": len(nested), "more_nested": max(0, len(nested) - PAIRS_SHOWN)}
    return request.app.state.templates.TemplateResponse(request, "accuracy.html", ctx)


class OpenBody(BaseModel):
    root: str
    dir: str


@router.post("/lookup/accuracy/open")
def open_folder(request: Request, body: OpenBody):
    st = request.app.state
    base = next((r.path for r in st.settings.roots if r.name == body.root), None)
    path = folder_to_open(st.settings, ntpath.join(base, body.dir)) if base else None
    if path is None:
        return _err(400, "Pre か人物別の中のフォルダだけを開けます")
    st.open_folder(path)
    return {"ok": True}
