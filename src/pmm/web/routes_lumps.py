"""Screen A (spec 2026-11-21-lumps 7.1): see the people of the person roots and correct their lumps.

Every correction is saved as the owner's decision (the 1b decision records, or lump_unknown), so rebuilding the
lumps never loses it; right after, only the lumps of the folders it touched are worked out again.

Pre files (stage 3) are corrected with the owner's Pre answers instead: a Pre person, or a lone Pre file, goes to
a person or to the unknown place by its match answer (pre_person_links); taking a file out of a Pre person
replaces its "same" answers with "different" (pre_links); taking out a lone Pre file that went to a person by
the duplicate rule, by its scene or by a main-person answer writes the owner's "different" for those people (pre_person_links,
pre_main_links), so it is undecided again. Their lumps follow at once (refresh_pre)."""
from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from pmm.lumps.assemble import clear_unknown, lump_of, person_roots, pre_roots_of, set_unknown
from pmm.lumps.browse import (PRE_OPEN, key_of, lump_files_page, people_tree, person_files, pre_candidates,
                              pre_folder_files, pre_folders, pre_open_files, pre_tree, pre_waiting, undecided,
                              unknown)
from pmm.lumps.places import in_unknown_place
from pmm.lumps.pre_fresh import head_of, is_busy, try_refresh_pre
from pmm.people.decisions import KIND_VERDICTS, Conflict, file_verdicts, record, replaced_by, restore, undo
from pmm.people.pre_decisions import record_pre, undo_pre
from pmm.people.pre_people import COLS as MATCH_COLS
from pmm.people.pre_people import new_key, record_match, undo_match
from pmm.people.source import FolderKey, folder_of
from pmm.web.deps import Conn
from pmm.web.common import BUSY, err as _err, now as _now
from pmm.web.lumps_fresh import affected, ensure_built, refresh_folders, subject_row
from pmm.web.nav import nav_counts

router = APIRouter()

SAVED = ("kind", "a_root", "a_dir", "b_root", "b_dir", "file_id", "verdict", "decided_at")  # a decision as saved
NOT_PERSON_ROOT = "Pre のフォルダには使えません。ファイルを選んで直してください"
PRE_BRANCH = {"waiting": "人物を待つ塊", "candidates": "まとまりの候補", "pre_faceless": "未定の顔なし",
              "pre_open": "未定（顔あり）", "pre_combo": "未定（2人以上が写る）", "pre_pending": "未定（主な人物が微妙）"}


def _pre_dirs(conn: sqlite3.Connection, settings) -> list[tuple[str, str, int]]:
    """(root, folder, files) of the Pre folders, from the Pre file list the stage 2 pages remember (read again
    only after a scan, an analysis, a move or a duplicate decision): reading the folders of every Pre file each
    time is too slow (spec 7.3)."""
    from pmm.people.pre_faceless import _static

    if not pre_roots_of(settings):
        return []
    return [(root, rel, len(ids)) for (root, rel), ids in _static(conn, settings)["by_folder"].items()]


def _folder_rows(conn: sqlite3.Connection, settings, cur: FolderKey | None) -> list[dict]:
    """The Pre folders the tree shows: the top level, and the levels down to the open folder `cur` (each opened
    one level at a time), in tree order with their depth."""
    from pmm.lumps.browse import SEP

    dirs = _pre_dirs(conn, settings)
    rows = [{**f, "depth": 0} for f in pre_folders(conn, "", dirs=dirs)]
    if cur is None:
        return rows
    parts = [p for p in cur[1].split(SEP) if p]
    for n in range(1, len(parts) + 1):
        rel = SEP.join(parts[:n])
        at = next((i for i, f in enumerate(rows) if f["root"] == cur[0] and f["rel_dir"] == rel), None)
        if at is None:
            break
        rows[at]["open"] = True
        kids = [{**f, "depth": rows[at]["depth"] + 1} for f in pre_folders(conn, rel, cur[0], dirs=dirs)]
        rows[at + 1:at + 1] = kids
    return rows


@router.get("/lumps")
def lumps_page(request: Request, conn: Conn, person: str | None = None, left: str | None = None, at: int = 0,
               pre: str | None = None, dir: str | None = None):
    """`person`: a person's key (one joined into another since is found under the person that holds it now);
    `left`: "dest|root|rel_dir" of an undecided or unknown lump (its id changes whenever it is worked out again);
    `pre`: a place of the Pre branch (waiting, candidates, a PRE_OPEN why, unknown, folders: the top of the Pre
    folders); `dir`: "root|rel_dir" of a Pre folder seen as it is."""
    from pmm.lumps.browse import key_text
    from pmm.people.decisions import Persons

    settings = request.app.state.settings
    ensure_built(conn, settings)
    try_refresh_pre(conn, settings, set())  # Pre lumps an answer could not bring up to date (database in use)
    tree = people_tree(conn)
    keys = {t["key"] for t in tree}
    if person and person not in keys:
        person = key_text(Persons.load(conn).person_of(key_of(person)))
    lists = undecided(conn), unknown(conn)
    places = {u["place"] for side in lists for u in side}
    left = left if left in places else None
    pre = pre if pre in (*PRE_BRANCH, "unknown", "folders") and not left else None
    cur_dir = key_of(dir) if dir and not left and not pre else None
    # the Pre folders are read only when one is open (choosing 元のフォルダで見る opens the top level)
    folders = _folder_rows(conn, settings, cur_dir) if cur_dir is not None else []
    if cur_dir is not None and not any((f["root"], f["rel_dir"]) == cur_dir for f in folders):
        cur_dir = None
    ctx = {"token": request.app.state.token, "section": "lumps", "tree": tree, "undecided": lists[0],
           "unknown": lists[1], "left": left, "at": max(0, at),
           "person": person if person in keys else (tree[0]["key"] if tree else None),
           "pre": pre, "pre_counts": pre_tree(conn), "pre_branch": PRE_BRANCH, "pre_folders": folders,
           "dir": f"{cur_dir[0]}|{cur_dir[1]}" if cur_dir else None, "nav": nav_counts(conn)}
    return request.app.state.templates.TemplateResponse(request, "lumps.html", ctx)


@router.get("/lumps/people")
def lumps_people(request: Request, conn: Conn):
    ensure_built(conn, request.app.state.settings)
    return people_tree(conn)


@router.get("/lumps/person")
def lumps_person(request: Request, conn: Conn, key: str, offset: int = 0):
    return person_files(conn, key_of(key), offset)


@router.get("/lumps/lump/{lump_id}")
def lumps_lump(request: Request, conn: Conn, lump_id: int, offset: int = 0):
    return lump_files_page(conn, lump_id, offset)


@router.get("/lumps/pre/waiting")
def lumps_pre_waiting(request: Request, conn: Conn, offset: int = 0):
    return pre_waiting(conn, offset)


@router.get("/lumps/pre/candidates")
def lumps_pre_candidates(request: Request, conn: Conn, offset: int = 0):
    return pre_candidates(conn, offset)


@router.get("/lumps/pre/open")
def lumps_pre_open(request: Request, conn: Conn, why: str, offset: int = 0):
    if why not in (*PRE_OPEN, "unknown"):
        return _err(400, "Pre の未定の種類ではありません")
    return pre_open_files(conn, why, offset)


@router.get("/lumps/pre/folders")
def lumps_pre_folders(request: Request, conn: Conn, prefix: str = "", root: str | None = None):
    return pre_folders(conn, prefix, root, dirs=_pre_dirs(conn, request.app.state.settings))


@router.get("/lumps/pre/folder")
def lumps_pre_folder(request: Request, conn: Conn, dir: str, offset: int = 0):
    root, rel = key_of(dir)
    return pre_folder_files(conn, root, rel, offset)


@router.get("/lumps/proposal")
def lumps_proposal(request: Request, conn: Conn, file_id: int):
    """The open mix-in proposal of this file, if any (B: compare it in the review screen)."""
    from pmm.web.people_lanes import latest_run, open_proposals

    run = latest_run(conn)
    ids = [r[0] for r in conn.execute("SELECT id FROM people_proposals WHERE run_id=? AND lane='mix' AND file_id=?",
                                      (run, file_id))] if run else []
    opened = set(open_proposals(conn, "mix")) if ids else set()
    return {"proposal_id": next((i for i in ids if i in opened), None)}


class FilesBody(BaseModel):
    file_ids: list[int] = []
    to: str | None = None
    folder: str | None = None
    kind: str | None = None
    place: str | None = None  # the tree place the tiles come from ("candidates": a stage 2 candidate per tile)


CANDIDATE_TILE = "まとまりの候補はここでは直せません。B でまとまりの画面へ"
NEW_PERSON_TARGET = "Pre から作った新しい人物へは、人物別のファイルやフォルダを移せません"


def _candidate_tiles(body: FilesBody) -> JSONResponse | None:
    """A candidate tile shows a stage 2 candidate (its anchor and the count of its open files): M/U/X/S/K would
    answer for the anchor's own Pre person instead, so they are refused (B opens the candidate)."""
    return _err(400, CANDIDATE_TILE) if body.place == "candidates" else None


class _Edit:
    """One correction: what it decided (for undo), the files it skipped, and the folders whose lumps change."""

    def __init__(self, conn: sqlite3.Connection, settings):
        self.conn, self.settings = conn, settings
        self.decisions: list[dict] = []
        self.unknown: list[list] = []
        self.skipped: list[int] = []
        self.touched: set[FolderKey] = set()
        self.roots = person_roots(settings)
        self.pre_roots = pre_roots_of(settings)
        self.pre: list[dict] = []  # the Pre answers it saved, for undo: {"links"|"match"|"deleted": ...}
        self.pre_touched: set[int] = set()  # files whose Pre lumps change
        self._persons = None

    def place(self, file_id: int) -> tuple[FolderKey, str | None] | None:
        """The file's folder and fingerprint, when it is still a present file of a person root."""
        row = self.conn.execute("SELECT root, rel_path, fp FROM files WHERE id=? AND present=1", (file_id,)).fetchone()
        if row is None or row[0] not in self.roots or in_unknown_place(self.settings, row[0], row[1]):
            return None
        return (row[0], folder_of(row[1])), row[2]

    def is_pre(self, file_id: int) -> bool:
        """A present file of a Pre root, or of the unknown-person place (answered like Pre, spec 5.5)."""
        row = self.conn.execute("SELECT root, rel_path FROM files WHERE id=? AND present=1", (file_id,)).fetchone()
        return row is not None and (row[0] in self.pre_roots or in_unknown_place(self.settings, row[0], row[1]))

    def persons(self):
        from pmm.people.decisions import Persons

        if self._persons is None:
            self._persons = Persons.load(self.conn)
        return self._persons

    def match(self, file_id: int, verdict: str, person: FolderKey | None) -> None:
        """One match answer about the Pre person (or lone Pre file) of `file_id`."""
        done = record_match(self.conn, file_id, verdict, person, _now(), self.persons())
        self.pre.append({"match": done})
        self.pre_touched.add(int(file_id))

    def unlink(self, file_id: int) -> bool:
        """Take a Pre file out of its Pre person (its "same" answers become "different" to the same anchors) and
        out of the place its lump goes now. Only the one match answer that decides that place is changed: the
        file's latest, and only when it is also the latest of its Pre person (or the file is alone). Its older
        answers stay the owner's as they are (once alone, they decide where it goes). When the deciding answer is
        the file's, the rest of the Pre person keeps going there (the answer is given again for the rest's
        head). False when there is nothing to take it out of."""
        conn = self.conn
        anchors = [r[0] for r in conn.execute("SELECT anchor_file_id FROM pre_links WHERE file_id=? AND verdict='same'"
                                              " ORDER BY anchor_file_id", (file_id,))]
        own = [dict(zip(MATCH_COLS, r, strict=True)) for r in conn.execute(
            f"SELECT {', '.join(MATCH_COLS)} FROM pre_person_links WHERE file_id=? AND verdict != 'different'"
            " ORDER BY decided_at, rowid", (file_id,))]
        if not anchors and not own:
            return self._unlink_lone(file_id)
        lump = lump_of(conn, file_id)
        mates = [r[0] for r in conn.execute("SELECT file_id FROM lump_files WHERE lump_id=? AND file_id != ?"
                                            " ORDER BY file_id", (lump["id"], file_id))] \
            if anchors and lump is not None and lump["kind"] == "pre" else []
        mine = bool(own)  # the file's latest answer decides where its lump goes
        if mates and own:
            ids = [file_id, *mates]
            mine = conn.execute(
                "SELECT file_id FROM pre_person_links WHERE verdict != 'different' AND file_id IN"
                f" ({','.join('?' * len(ids))}) ORDER BY decided_at DESC, rowid DESC LIMIT 1",
                ids).fetchone()[0] == file_id
        now = _now()
        for anchor in anchors:
            self.pre.append({"links": record_pre(conn, [], [file_id], anchor, now)})
            self.pre_touched |= {int(file_id), int(anchor)}
        if not mine:
            return True
        if mates:
            head = next((h for h in (head_of(conn, self.settings, m) for m in mates) if h is not None), None)
            if head is not None:
                last = own[-1]
                if last["verdict"] == "unknown":
                    self.match(head, "unknown", None)
                elif last["verdict"] == "new":  # the new person made from this file stays the rest's
                    self.match(head, "same", new_key(file_id))
                else:
                    self.match(head, "same", (last["person_root"], last["person_dir"]))
        row = own[-1]  # the deciding answer only
        if row["verdict"] == "same":  # not this person: kept as the owner's "different"
            self.match(file_id, "different", (row["person_root"], row["person_dir"]))
            return True
        conn.execute("DELETE FROM pre_person_links WHERE file_id=? AND person_root=? AND person_dir=?",
                     (file_id, row["person_root"], row["person_dir"]))
        conn.commit()
        self.pre.append({"deleted": row})
        self.pre_touched.add(int(file_id))
        return True

    def _unlink_lone(self, file_id: int) -> bool:
        """A lone Pre file with no match answer that goes to a person all the same: by the duplicate rule or its
        scene (its people get the owner's "different": dup_people and scene_sources leave them out) or by a main-person answer (that answer
        becomes "different"; a duplicate's person among those people is ruled out too, or the file would go back
        there). False for any other lump: there is nothing to take it out of."""
        from pmm.lumps.dups import dup_people
        from pmm.people.pre_main import answer_keys, deny_latest

        lump = lump_of(self.conn, file_id)
        why = lump["why"] if lump is not None else None
        if why == "pre_main":
            done = deny_latest(self.conn, file_id, _now())
            if done is None:
                return False
            self.pre.append({"main": done})
            self.pre_touched.add(int(file_id))
            people = set(answer_keys(self.conn, self.persons())(done["replaced"][0]["people"]))
            also = dup_people(self.conn, self.settings, self.persons(), {int(file_id)}).get(int(file_id), [])
            for key in sorted(people & set(also)):
                self.match(file_id, "different", key)
            return True
        if why in ("dup", "scene") and lump["dest"] in ("person", "combo"):
            keys = ([(lump["person_root"], lump["person_dir"])] if lump["dest"] == "person"
                    else [(str(k[0]), str(k[1])) for k in json.loads(lump["combo"])])
            for key in sorted(set(keys)):
                self.match(file_id, "different", key)
            return True
        return False

    def decide(self, **subject) -> None:
        verdict = subject.pop("verdict")
        lookup = {k: v for k, v in subject.items() if k != "file_fp"}
        self.touched |= affected(self.conn, subject_row(subject))
        replaced = replaced_by(self.conn, verdict=verdict, **lookup)
        did = record(self.conn, verdict=verdict, score=None, now=_now(), **subject)
        row = self.conn.execute(f"SELECT {', '.join(SAVED)} FROM people_decisions WHERE id=?", (did,)).fetchone()
        # what this correction saved: an undo from an old page leaves a newer decision alone, even one that
        # SQLite gave the same id after this one was replaced
        self.decisions.append({"id": did, "replaced": replaced, "saved": list(row)})
        self.touched |= affected(self.conn, subject_row(subject))

    def undo(self) -> dict:
        return {"decisions": self.decisions, "unknown": self.unknown, "pre": self.pre}

    def answer(self) -> dict:
        refresh_folders(self.conn, self.settings, self.touched)
        # the page draws itself again after a correction (counts of every list change), so no tree is sent
        body = {"undo": self.undo(), "skipped": self.skipped}
        if self.pre_touched and not try_refresh_pre(self.conn, self.settings, self.pre_touched):
            body["stale"] = True  # the answers stand; their lumps follow on the next refresh
        return body


def _run(request: Request, conn: sqlite3.Connection, work):
    ensure_built(conn, request.app.state.settings)
    edit = _Edit(conn, request.app.state.settings)
    try:
        bad = work(conn, edit)
    except Conflict as e:
        refresh_folders(conn, edit.settings, edit.touched)  # what was saved before the conflict shows
        return _err(409, str(e))
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        if edit.pre:  # what was saved before the database got busy can still be taken back
            try_refresh_pre(conn, edit.settings, edit.pre_touched)
            return JSONResponse({"message": BUSY, "undo": edit.undo()}, status_code=503)
        return _err(503, BUSY)
    if bad is not None:
        return bad
    return edit.answer()


def _decided_elsewhere(conn: sqlite3.Connection) -> set[int]:
    """Files the owner already sent to another person (a file's "same")."""
    return set(file_verdicts(conn))


@router.post("/lumps/move")
def lumps_move(request: Request, conn: Conn, body: FilesBody):
    """These files belong to the person `to` (the file's "same" to that person's key folder)."""
    if not body.file_ids or not body.to:
        return _err(400, "移すファイルと人物を選んでください")
    if (bad := _candidate_tiles(body)) is not None:
        return bad
    to = key_of(body.to)
    if to == ("", ""):
        return _err(400, "移すファイルと人物を選んでください")

    def work(conn, edit: _Edit):
        from pmm.people.pre_people import is_new_key

        # a new person from Pre has no folder: a 1b decision about it would point at a folder that is not there
        if is_new_key(to) and any(not edit.is_pre(f) and edit.place(f) is not None for f in body.file_ids):
            return _err(400, NEW_PERSON_TARGET)
        sent: set[int] = set()
        for fid in body.file_ids:
            if edit.is_pre(fid):  # the whole Pre person goes (its answer is its head's), or the file alone
                target = _pre_target(edit, fid)
                if target not in sent:
                    sent.add(target)
                    edit.match(target, "same", to)
                continue
            place = edit.place(fid)
            if place is None:
                edit.skipped.append(fid)
                continue
            edit.decide(kind="file", a=to, file_id=fid, file_fp=place[1], verdict="same")
        return None  # saved: _run answers
    return _run(request, conn, work)


def _pre_target(edit: _Edit, file_id: int) -> int:
    """The file a match answer about this Pre file is given for: its Pre person's head, or the file itself."""
    return head_of(edit.conn, edit.settings, file_id) or file_id


@router.post("/lumps/remove")
def lumps_remove(request: Request, conn: Conn, body: FilesBody):
    """These files are not their folder's person (a mix-in taken out): their destination is open again."""
    if not body.file_ids:
        return _err(400, "外すファイルを選んでください")
    if (bad := _candidate_tiles(body)) is not None:
        return bad

    def work(conn, edit: _Edit):
        moved = _decided_elsewhere(conn)
        for fid in body.file_ids:
            if edit.is_pre(fid):
                if not edit.unlink(fid):  # a lone Pre file with nothing to take it out of
                    edit.skipped.append(fid)
                continue
            place = edit.place(fid)
            if place is None or fid in moved:  # an old page: the file already went to another person
                edit.skipped.append(fid)
                continue
            edit.decide(kind="mix", a=place[0], file_id=fid, file_fp=place[1], verdict="outsider")
    return _run(request, conn, work)


@router.post("/lumps/unknown")
def lumps_unknown(request: Request, conn: Conn, body: FilesBody):
    """These files, or the whole folder, go to the unknown-person place."""
    if not body.file_ids and not body.folder:
        return _err(400, "人物不明へ送るファイルかフォルダを選んでください")
    if (bad := _candidate_tiles(body)) is not None:
        return bad

    def work(conn, edit: _Edit):
        now = _now()
        if body.folder:
            key = key_of(body.folder)
            if key[0] not in edit.roots:
                return _err(400, "人物別のフォルダではありません")
            set_unknown(conn, key[0], key[1], 0, None, now)
            edit.unknown.append([key[0], key[1], 0, now])
            edit.touched.add(key)
        moved = _decided_elsewhere(conn)
        sent: set[int] = set()
        for fid in body.file_ids:
            if edit.is_pre(fid):  # spec 5.5: the owner's answer for its Pre person (or the file alone)
                target = _pre_target(edit, fid)
                if target not in sent:
                    sent.add(target)
                    edit.match(target, "unknown", None)
                continue
            place = edit.place(fid)
            if place is None or fid in moved:
                edit.skipped.append(fid)
                continue
            set_unknown(conn, place[0][0], place[0][1], fid, place[1], now)
            edit.unknown.append([place[0][0], place[0][1], fid, now])
            edit.touched.add(place[0])
        return None
    return _run(request, conn, work)


@router.post("/lumps/kind")
def lumps_kind(request: Request, conn: Conn, body: FilesBody):
    """The owner sets a folder's kind: one person, several people, or a mix (then each file by its main person)."""
    if not body.folder or body.kind not in KIND_VERDICTS:
        return _err(400, "フォルダと種類（1人・複数人・寄せ集め）を選んでください")
    if (bad := _candidate_tiles(body)) is not None:
        return bad

    def work(conn, edit: _Edit):
        if key_of(body.folder)[0] not in edit.roots:
            return _err(400, NOT_PERSON_ROOT)
        edit.decide(kind="kind", a=key_of(body.folder), verdict=body.kind)
        return None  # saved: _run answers
    return _run(request, conn, work)


@router.post("/lumps/same")
def lumps_same(request: Request, conn: Conn, body: FilesBody):
    """This folder's person is the person `to` (a folder pair "same"; numbered people join as in 1c)."""
    if not body.folder or not body.to or body.folder == body.to:
        return _err(400, "つなぐフォルダと人物を選んでください")
    if (bad := _candidate_tiles(body)) is not None:
        return bad
    from pmm.people.pre_people import is_new_key

    if is_new_key(key_of(body.to)):
        return _err(400, NEW_PERSON_TARGET)

    def work(conn, edit: _Edit):
        if key_of(body.folder)[0] not in edit.roots:
            return _err(400, NOT_PERSON_ROOT)
        edit.decide(kind="pair", a=key_of(body.folder), b=key_of(body.to), verdict="same")
        return None  # saved: _run answers
    return _run(request, conn, work)


class UndoBody(BaseModel):
    decisions: list[dict] = []
    unknown: list[list] = []
    pre: list[dict] = []


def _undo_pre(conn: sqlite3.Connection, edit: _Edit, entries: list[dict]) -> None:
    """Take back the Pre answers of one correction, newest first. An answer given again since (in A or in B) is
    the owner's later one: it is kept, and reported in "skipped"."""
    from pmm.people.pre_main import undo_main
    from pmm.web.pre_queues import answered_again as _answered_again

    for e in reversed(entries):
        if "links" in e:
            d = e["links"]
            edit.skipped += undo_pre(conn, d.get("rows") or [], d.get("replaced") or [], d.get("check"))
            edit.pre_touched |= {int(r[k]) for r in [*(d.get("rows") or []), *(d.get("replaced") or [])]
                                 for k in ("file_id", "anchor_file_id")}
        elif "match" in e:
            d = e["match"]
            rows, replaced = d.get("rows") or [], d.get("replaced") or []
            later = {int(r["file_id"]) for r in rows if _answered_again(conn, r)}
            edit.skipped += sorted(later | set(undo_match(conn, [r for r in rows if int(r["file_id"]) not in later],
                                                          [r for r in replaced if int(r["file_id"]) not in later])))
            edit.pre_touched |= {int(r["file_id"]) for r in [*rows, *replaced]}
        elif "main" in e:
            d = e["main"]
            rows, replaced = d.get("rows") or [], d.get("replaced") or []
            edit.skipped += undo_main(conn, rows, replaced)
            edit.pre_touched |= {int(r["file_id"]) for r in [*rows, *replaced]}
        elif "deleted" in e:
            row = e["deleted"]
            key = (int(row["file_id"]), str(row["person_root"]), str(row["person_dir"]))
            if conn.execute("SELECT 1 FROM pre_person_links WHERE file_id=? AND person_root=? AND person_dir=?",
                            key).fetchone() is not None:
                edit.skipped.append(key[0])  # answered again since
                continue
            undo_match(conn, [], [row])
            edit.pre_touched.add(key[0])


@router.post("/lumps/undo")
def lumps_undo(request: Request, conn: Conn, body: UndoBody):
    """Take back one correction: its decisions (newest first, putting back what they replaced) and its unknowns.
    A decision changed or replaced since (another tab, a later correction) is left alone and reported in
    "skipped", and what it had replaced is not put back."""
    def work(conn, edit: _Edit):
        for d in reversed(body.decisions):
            row = conn.execute("SELECT * FROM people_decisions WHERE id=?", (d.get("id"),)).fetchone()
            if row is None or ("saved" in d and [row[k] for k in SAVED] != list(d["saved"])):
                edit.skipped.append(d.get("id"))
                continue
            edit.touched |= affected(conn, dict(row))
            gone = undo(conn, d["id"])
            if gone is None:
                edit.skipped.append(d.get("id"))
                continue
            edit.touched |= affected(conn, gone)
            for old in d.get("replaced") or []:
                restore(conn, old)
                edit.touched |= affected(conn, old)
        for item in body.unknown:
            try:
                root, rel, fid = item[0], item[1], int(item[2])
            except (IndexError, TypeError, ValueError) as e:
                return _err(400, f"取り消す判断の形が正しくありません（{e}）")
            row = conn.execute("SELECT decided_at FROM lump_unknown WHERE root=? AND rel_dir=? AND file_id=?",
                               (root, rel, fid)).fetchone()
            if row is None or (len(item) > 3 and row[0] != item[3]):
                edit.skipped.append(fid)
                continue
            clear_unknown(conn, root, rel, fid)
            edit.touched.add((root, rel))
        try:
            _undo_pre(conn, edit, body.pre)
        except (KeyError, TypeError, ValueError) as e:
            return _err(400, f"取り消す判断の形が正しくありません（{e}）")
        return None
    return _run(request, conn, work)
