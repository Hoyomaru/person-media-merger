"""What the lookup window shows (spec 2026-11-23-pre-lookup 5.3, 5.4). Pure: paths in, a View out.

A folder's people: each face file counts for its most alike person when that one is at least `mid` alike (as measured
in spec 3). The top person makes a candidate when it holds 1 file of a folder with one face file, else at least
2 files and `folder_share` of the face files. A person is 「高」 when the median of its counted files is at least
`high`, else 「中」."""
from __future__ import annotations

from dataclasses import dataclass
from statistics import median

from pmm.lookup.index import LookupIndex


@dataclass(frozen=True)
class Cand:
    name: str
    kind_word: str
    level: str  # "高" | "中"
    n_files: int
    folders: tuple[str, ...]
    pre_face: int | None = None  # the face pair of the counted file most alike the person (faces.id)
    ref_face: int | None = None
    person: tuple[str, str] = ("", "")  # the person's key (Persons.person_of)
    dest: str = ""  # where 「〇〇へ移す」 puts the files ("" when the person is not known: no button)
    n_same: int = 0  # files with a file of the same content in this person's folders (spec 2026-11-27-lookup-same-files)


@dataclass(frozen=True)
class View:
    state: str  # "ok" | "outside" | "not_imported" | "not_analysed" (no face file yet, some not analysed)
    title: str
    cands: tuple[Cand, ...] = ()
    has_candidate: bool = False
    n_face_files: int = 0
    n_faceless: int = 0
    n_unanalyzed: int = 0
    due: str | None = None
    scope_folders: tuple[str, ...] = ()  # the folders a move from this view may remove once emptied


def _norm(path: str) -> str:
    return path.replace("/", "\\").rstrip("\\")


def to_pre_rel(index: LookupIndex, path: str) -> tuple[str, str] | None:
    """(Pre root, rel path lower-cased, '\\' separators, no trailing one) of a path, or None outside the Pre roots.
    Root paths are compared case-insensitively."""
    low = _norm(path).lower()
    for name, root in index.roots.items():
        r = _norm(root).lower()
        if low == r:
            return name, ""
        if low.startswith(r + "\\"):
            return name, low[len(r) + 1:]
    return None


def _under(index: LookupIndex, key: tuple[str, str]) -> list[int]:
    """The files at `key` (a file) or under it (a folder, its subfolders included)."""
    if key in index.files:
        return [index.files[key][0]]
    return index.under.get(key, [])


def judge(index: LookupIndex, fids: list[int]) -> tuple[tuple[Cand, ...], bool]:
    """The candidates of a set of files, and whether the top one makes a candidate. A person counts the files whose
    top face is theirs (at least `mid`) and the files with a file of the same content in their folders; a same file
    is certain, so it makes its person a candidate when that person leads (spec 2026-11-27-lookup-same-files)."""
    lk = index.lookup
    face = [f for f in fids if f in index.rows]
    support: dict[tuple[str, str], set[int]] = {}
    scores: dict[tuple[str, str], list[float]] = {}
    pair: dict[tuple[str, str], tuple[float, int | None, int | None]] = {}
    for f in face:
        person, s, qf, rf = index.rows[f][0]
        if s >= lk.mid:
            support.setdefault(person, set()).add(f)
            scores.setdefault(person, []).append(s)
            if s > pair.get(person, (-2.0, None, None))[0]:
                pair[person] = (s, qf, rf)
    same_n: dict[tuple[str, str], int] = {}
    with_same = [f for f in fids if f in index.same]
    for f in with_same:
        for person in index.same[f]:
            support.setdefault(person, set()).add(f)
            same_n[person] = same_n.get(person, 0) + 1

    def med(p) -> float:
        return median(scores[p]) if p in scores else -1.0

    order = sorted(support, key=lambda p: (-len(support[p]), -same_n.get(p, 0), -med(p), p))[:3]
    cands = tuple(_cand(index, p, len(support[p]), med(p) if p in scores else None,
                        *(pair[p][1:] if p in pair else (None, None)), n_same=same_n.get(p, 0)) for p in order)
    base = len(set(face) | set(with_same))
    need = 1 if base == 1 else max(2, lk.folder_share * base)
    return cands, bool(cands) and (cands[0].n_files >= need or cands[0].n_same > 0)


def _cand(index: LookupIndex, person: tuple[str, str], n: int, score: float | None, pre_face: int | None = None,
          ref_face: int | None = None, n_same: int = 0) -> Cand:
    """score None: no face of these files is this person's (only same files): no face level."""
    p = index.people.get(person)
    name = p.name if p else person[1].rsplit("\\", 1)[-1]
    level = "" if score is None else "高" if score >= index.lookup.high else "中"
    return Cand(name, p.kind_word if p else "", level, n, p.folders if p else (), pre_face, ref_face, person,
                p.dest if p else "", n_same)


def _scope(index: LookupIndex, folder: str | None,
           selected: list[str]) -> tuple[list[int], str, tuple[str, ...]] | None:
    """(the files, the title, the folders a move may clean) of the opened folder or the selection; None outside Pre.
    The folders: the opened one, or the selected folders holding files (a selected file is never removed)."""
    if selected:
        hits = [(s, k) for s, k in ((s, to_pre_rel(index, s)) for s in selected) if k is not None]
        if not hits:
            return None
        fids = sorted({f for _, k in hits for f in _under(index, k)})
        return fids, f"{len(selected):,} 件を選択", tuple(_norm(s) for s, k in hits if k in index.under and k[1])
    key = to_pre_rel(index, folder) if folder else None
    if key is None:
        return None
    return (_under(index, key), _norm(folder)[len(_norm(index.roots[key[0]])) + 1:] or key[0],
            (_norm(folder),) if key[1] else ())


def files_in_view(index: LookupIndex, folder: str | None, selected: list[str]) -> list[int]:
    """The files a move from this view takes: the same files view_for counts."""
    got = _scope(index, folder, selected)
    return list(got[0]) if got else []


def view_for(index: LookupIndex, folder: str | None, selected: list[str]) -> View:
    """The view of the opened folder (its files and subfolders) or, when something is selected, of the selection."""
    got = _scope(index, folder, selected)
    if got is None:
        return View("outside", "Pre の外です", due=index.due)
    fids, title, scope = got
    if not fids:
        return View("not_imported", title, due=index.due)
    n_face = sum(1 for f in fids if f in index.rows)
    n_un = sum(1 for f in fids if not index.analysed.get(f, False))
    n_faceless = len(fids) - n_face - n_un
    if not n_face and n_un:  # not 「候補なし」: the faces of these files are not known yet
        return View("not_analysed", title, n_faceless=n_faceless, n_unanalyzed=n_un, due=index.due,
                    scope_folders=scope)
    if len(fids) == 1 and selected and (fids[0] in index.rows or fids[0] in index.same):
        same = index.same.get(fids[0], ())
        faces = {p: (s, qf, rf) for p, s, qf, rf in index.rows.get(fids[0], []) if s >= index.lookup.mid}
        cands = tuple([_cand(index, p, 1, faces[p][0] if p in faces else None,
                             *(faces[p][1:] if p in faces else (None, None)), n_same=1) for p in same]
                      + [_cand(index, p, 1, s, qf, rf) for p, (s, qf, rf) in faces.items() if p not in same])
        has = bool(cands)
    else:
        cands, has = judge(index, fids)
    return View("ok", title, cands, has, n_face, n_faceless, n_un, index.due, scope)


def next_candidate_folder(index: LookupIndex, current: str | None) -> str | None:
    """The absolute path of the next Pre folder (in path order) whose own files make a candidate, wrapping round."""
    if not index.candidate_folders:
        return None
    here = to_pre_rel(index, current) if current else None
    cands = [k for k in index.folders if k in index.candidate_folders]
    nxt = next((k for k in cands if here is None or k > here), cands[0])
    return _path(index, nxt)


def _path(index: LookupIndex, key: tuple[str, str]) -> str:
    """The folder's absolute path; the part under the root is lower-cased (Windows paths ignore case)."""
    root, rel = key
    base = _norm(index.roots[root])
    return base + ("\\" + rel if rel else "")
