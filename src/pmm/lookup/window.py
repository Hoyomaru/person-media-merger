"""The Pre lookup window (spec 2026-11-23-pre-lookup 5.2, 5.3): a small always-on-top window that follows the front
Explorer window. Watcher holds the logic (testable without a screen); run_watch draws it with tkinter and never takes
the focus. The database is read only (LookupIndex.load), except while 「〇〇へ移す」 or 「取り消す」 runs (spec
2026-11-23-lookup-move 5.2): then a write connection is opened for that one move and closed after. Faces are cut from
the local thumbnails at once, then from the original files on a thread of their own (sharper; the owner's decision of
2026-11-23): those reads are the only ones the window makes on the NAS, and it never writes there itself."""
from __future__ import annotations

import json
import ntpath
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable

from pmm.lookup.explorer import Explorer
from pmm.lookup.index import LookupIndex
from pmm.lookup.view import Cand, View, files_in_view, next_candidate_folder, view_for

POLL_MS = 300
DUE_WORDS = {"none": "人物さがしをまだ作っていません。メニューの 7 で作ってください",
             "stale": "解析のあとに作り直していません。メニューの 7 で作り直してください",
             "faces": "顔を並べるには作り直しが要ります。メニューの 7 で作り直してください"}


@dataclass(frozen=True)
class MoveOutcome:
    message: str
    view: View | None  # what to draw now (None: keep what is shown)
    undo_ok: bool  # the 「取り消す」 button is offered


def snapshot_words(settings) -> str:
    minutes = settings.snapshot.max_age_minutes if settings is not None else 60
    span = f"{minutes // 60} 時間" if minutes % 60 == 0 else f"{minutes} 分"
    return f"スナップショットを取ってください（{span}以内のものが要ります）"


BUSY_WORDS = "ほかの移動が動いています。終わってからもう一度"
STOPPED_WORDS = "途中で止まりました。確認画面の移動の履歴で続きを見られます"
LEFT_WORDS = "フォルダにまだ何か残っています。エクスプローラーで確かめてください"
NO_UNDO = "取り消せる移動がありません（前のものは確認画面の移動の履歴から）"
PLACE_WORDS = "置き場所は人物別の中から選んでください"
BAD_CHARS = set(r'\/:*?"<>|')


class Watcher:
    def __init__(self, index_loader: Callable[[], LookupIndex], explorer: Explorer, settings=None,
                 snapshot_factory: Callable[[], object] | None = None,
                 db_opener: Callable[[], sqlite3.Connection] | None = None, mover=None):
        self._loader = index_loader
        self.explorer = explorer
        self.settings = settings
        self._snapshot = snapshot_factory
        self._open = db_opener
        self._mover = mover
        self.index = index_loader()
        self.folder: str | None = None
        self.selected: list[str] = []
        self._seen: object = object()
        self.last: tuple[str, list[int]] | None = None  # (person name, batch ids) of the last move: 「取り消す」

    def tick(self) -> View | None:
        """The new view when the front Explorer window shows something else; None to keep the last one."""
        cur = self.explorer.current()
        if cur is None:
            return None
        key = (cur[0], tuple(cur[1]))
        if key == self._seen:
            return None
        self._seen = key
        self.folder = cur[0]
        self.selected = list(cur[1])
        return view_for(self.index, cur[0], self.selected)

    def reload(self) -> str | None:
        """Read the database again; on failure keep the last index and say why."""
        try:
            self.index = self._loader()
        except (sqlite3.Error, OSError) as e:
            return f"読み直せませんでした（{e}）。前の結果のまま出しています"
        self._seen = object()
        return None

    def go_next(self) -> View | None:
        """Send Explorer to the next candidate folder and return its view at once: the button click makes this window
        the front one, so the next tick would not see Explorer. None when no folder makes a candidate."""
        path = next_candidate_folder(self.index, self.folder)
        if path is None:
            return None
        self.explorer.navigate(path)
        self.folder = path
        self.selected = []
        return view_for(self.index, path, [])

    def here(self) -> View:
        return view_for(self.index, self.folder, self.selected)

    def prepare_move(self, cand: Cand) -> MoveJob | MoveOutcome:
        """On the window's thread: what 「〇〇へ移す」 takes now (the opened folder, or the selection)."""
        view = self.here()
        fids = files_in_view(self.index, self.folder, self.selected)
        if not cand.dest or not fids or view.state != "ok":
            return MoveOutcome("移すものがありません", None, False)
        return MoveJob(cand, fids, view.scope_folders, self.folder, bool(self.selected))

    def new_person_name(self) -> str:
        """The first name offered for a new person: the opened Pre folder's name (spec 2026-11-27-lookup-new-person)."""
        return ntpath.basename(self.folder.rstrip("\\")) if self.folder else ""

    def new_person_dest(self, parent: str, name: str) -> str | MoveOutcome:
        r"""<parent>\<name> for 「新しい人物として移す」, or why not: parent must be inside a person root (not a
        folder the scan skips), the name a new, usable folder name."""
        from pmm.fs.naming import MAX_NAME_BYTES, name_key, utf8_len
        from pmm.move.relocate import split

        def no(words: str) -> MoveOutcome:
            return MoveOutcome(words, None, False)

        place = split(self.settings, ntpath.join(parent, "x")) if parent else None
        kinds = {r.name: r.kind for r in self.settings.roots}
        if place is None or kinds.get(place[0]) != "person":
            return no(PLACE_WORDS)
        skipped = {name_key(n) for n in self.settings.scan.exclude_dirnames}
        if any(name_key(part) in skipped for part in ntpath.dirname(place[1]).split("\\") if part):
            return no(PLACE_WORDS)
        if not name.strip():
            return no("名前を入れてください")
        if (BAD_CHARS & set(name)) or name in (".", "..") or name[-1] in " ." or any(ord(ch) < 32 for ch in name):
            return no(r'名前に使えない文字があります（\ / : * ? " < > | と、終わりの空白・点）')
        if utf8_len(name) > MAX_NAME_BYTES:
            return no("名前が長すぎます（日本語でおよそ 85 文字まで）")
        dest = ntpath.join(ntpath.normpath(parent), name)
        if os.path.exists(dest):
            return no(f"{name}はもうあります。同じ人なら、エクスプローラーで確かめてから移してください")
        return dest

    def prepare_new_person(self, parent: str, name: str) -> MoveJob | MoveOutcome:
        """On the window's thread: what 「新しい人物として移す」 takes, as a move to a candidate made of the name."""
        dest = self.new_person_dest(parent, name)
        if isinstance(dest, MoveOutcome):
            return dest
        return self.prepare_move(Cand(name, "", "", 0, (), dest=dest))

    def move_new_person(self, parent: str, name: str, mover=None) -> MoveOutcome:
        """「新しい人物として移す」 in one go (the window runs do_move on a thread of its own)."""
        job = self.prepare_new_person(parent, name)
        if isinstance(job, MoveOutcome):
            return job
        return self.finish_move(job, self.do_move(job, mover))

    def do_move(self, job: MoveJob, mover=None):
        """On any thread (it may take a while on the NAS): the move itself. The MoveResult, or a MoveOutcome saying
        why nothing moved. Touches only the database and the files, never Explorer or the window."""
        from pmm.fpsettings import FingerprintSettingsChanged
        from pmm.lookup.move import run_lookup_move
        from pmm.move.claim import BatchBusy
        from pmm.move.person_plan import PlanBlocked
        from pmm.move.snapshot import SnapshotRequired

        kw = {"mover": mover or self._mover} if (mover or self._mover) else {}
        try:
            conn = self._open()
        except (sqlite3.Error, OSError) as e:
            return MoveOutcome(f"データベースを開けませんでした（{e}）", None, False)
        try:
            return run_lookup_move(conn, self.settings, job.fids, job.cand.dest, list(job.scope), self._snapshot(),
                                   **kw)
        except SnapshotRequired:
            return MoveOutcome(snapshot_words(self.settings), None, False)
        except BatchBusy:
            return MoveOutcome(BUSY_WORDS, None, False)
        except (PlanBlocked, FingerprintSettingsChanged) as e:
            return MoveOutcome(str(e), None, False)
        finally:
            conn.close()

    def finish_move(self, job: MoveJob, got) -> MoveOutcome:
        """On the window's thread: read the index again and, when the opened folder was emptied and removed, send
        Explorer to the next candidate folder."""
        if isinstance(got, MoveOutcome):
            return got
        r = got
        self.reload()
        if r.stopped:
            self.last = None
            return MoveOutcome(STOPPED_WORDS, self.here(), False)
        self.last = (job.cand.name, r.batch_ids)
        msg = f"{job.cand.name}へ {r.moved:,} 件移しました"
        if r.dups:
            msg += f"（重複 {r.dups:,} 件はよけました）"
        n_skip = sum(r.skipped.values())
        if n_skip:
            msg += f"（予定済みなどで {n_skip:,} 件は飛ばしました）"
        if r.folders_left:
            return MoveOutcome(msg + "。" + LEFT_WORDS, self.here(), True)
        gone = (not job.selection and job.folder is not None and bool(job.scope)
                and not os.path.isdir(job.folder) and self.folder == job.folder)
        nxt = self.go_next() if gone else None
        return MoveOutcome(msg, nxt or self.here(), True)

    def move_to(self, cand: Cand, mover=None) -> MoveOutcome:
        """「〇〇へ移す」 in one go (the window runs do_move on a thread of its own)."""
        job = self.prepare_move(cand)
        if isinstance(job, MoveOutcome):
            return job
        return self.finish_move(job, self.do_move(job, mover))

    def do_undo(self, batch_ids: list[int]):
        """On any thread: undo those batches. How many files could not come back, or a message why nothing was."""
        from pmm.lookup.move import undo_lookup_move
        from pmm.move.claim import BatchBusy
        from pmm.move.undo import UndoBlocked

        try:
            conn = self._open()
        except (sqlite3.Error, OSError) as e:
            return f"データベースを開けませんでした（{e}）"
        try:
            return undo_lookup_move(conn, self.settings, batch_ids, **({"mover": self._mover} if self._mover else {}))
        except BatchBusy:
            return BUSY_WORDS
        except (UndoBlocked, ValueError) as e:
            return f"取り消せませんでした（{e}）。確認画面の移動の履歴から取り消してください"
        finally:
            conn.close()

    def finish_undo(self, name: str, got) -> str:
        if isinstance(got, str):
            return got
        self.last = None
        self.reload()
        if got:
            return (f"{name}への移動を取り消しました。ただし {got:,} 件は戻せませんでした。"
                    "確認画面の移動の履歴で確かめてください")
        return f"{name}への移動を取り消しました"

    def undo_last(self) -> str:
        """「取り消す」: the last move of this window, all of it. Older ones: the review app's move history."""
        if self.last is None:
            return NO_UNDO
        name, batch_ids = self.last
        return self.finish_undo(name, self.do_undo(batch_ids))


@dataclass(frozen=True)
class MoveJob:
    cand: Cand
    fids: list[int]
    scope: tuple[str, ...]
    folder: str | None
    selection: bool


def _place_file(settings) -> Path:
    return Path(settings.data_dir) / "watch_window.json"


FACE_SIZE = 112  # as on the review app's people screens: the original files show at this size
MIN_SIZE = (520, 520)  # the window, so two faces and the buttons fit
_GEO = re.compile(r"^(\d+)x(\d+)([+-]-?\d+[+-]-?\d+)$")


def fit_geometry(geo: str) -> str:
    """A saved window geometry made at least MIN_SIZE, at the same place (a window saved before the faces grew)."""
    m = _GEO.match(geo)
    if not m:
        return geo
    w, h = max(int(m[1]), MIN_SIZE[0]), max(int(m[2]), MIN_SIZE[1])
    return f"{w}x{h}{m[3]}"


class FaceLoader:
    """Cuts faces from their original files on one thread of its own, each face once, in the order asked; the window
    takes the finished ones with ready() on its own thread. A face that cannot be cut (None) is simply not handed
    back: its thumbnail crop stays."""

    def __init__(self, crop: Callable, size: int = FACE_SIZE):
        import queue
        import threading

        self._crop, self._size = crop, size
        self._asked: set[int] = set()
        self._todo: queue.Queue = queue.Queue()
        self._done: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def request(self, fid: int, src) -> None:
        if fid in self._asked:
            return
        self._asked.add(fid)
        self._todo.put((fid, src))

    def _run(self) -> None:
        while True:
            job = self._todo.get()
            if job is None:
                return
            fid, src = job
            try:
                data = self._crop(src, self._size)
            except Exception:  # noqa: BLE001 - a face that cannot be cut keeps its thumbnail crop
                data = None
            if data:
                self._done.put((fid, data))

    def ready(self) -> list[tuple[int, bytes]]:
        import queue

        out = []
        while True:
            try:
                out.append(self._done.get_nowait())
            except queue.Empty:
                return out

    def close(self) -> None:
        self._todo.put(None)


def _ro(settings) -> sqlite3.Connection:
    from pmm.db import db_path

    conn = sqlite3.connect(f"{Path(db_path(settings)).resolve().as_uri()}?mode=ro", uri=True,
                           check_same_thread=False)
    conn.execute("PRAGMA busy_timeout=2000")
    return conn


def run_watch(settings) -> int:
    import threading
    import tkinter as tk
    from io import BytesIO

    from PIL import Image, ImageTk

    from pmm.db import db_path, open_db
    from pmm.lookup.explorer import ShellExplorer
    from pmm.move.snapshot import SnapshotChecker
    from pmm.people.face_crop import crop_original, face_jpeg, face_source

    try:
        watcher = Watcher(lambda: LookupIndex.load(settings), ShellExplorer(), settings,
                          snapshot_factory=lambda: SnapshotChecker(settings),
                          db_opener=lambda: open_db(db_path(settings)))
        ro = _ro(settings)  # faces and the progress count; the window's thread only
    except (sqlite3.Error, OSError) as e:
        print(f"人物さがしの結果を読めませんでした: {e}")
        return 1
    root = tk.Tk()
    root.title("人物さがし")
    root.attributes("-topmost", True)
    geo = f"{MIN_SIZE[0]}x{MIN_SIZE[1]}-20-60"
    person_root = next((r.path for r in settings.roots if r.kind == "person"), "")
    remembered = {"new_parent": person_root}  # where 「新しい人物として移す」 made its last folder
    try:
        saved = json.loads(_place_file(settings).read_text(encoding="utf-8"))
        geo = saved.get("geometry", geo)
        remembered["new_parent"] = saved.get("new_parent") or person_root
    except (OSError, ValueError, AttributeError):
        pass
    root.geometry(fit_geometry(geo))
    font = ("Yu Gothic UI", 10)
    big = ("Yu Gothic UI", 13, "bold")
    banner = tk.Label(root, font=font, fg="#a15c00", wraplength=490, justify="left", anchor="w")
    title = tk.Label(root, font=("Yu Gothic UI", 10, "bold"), anchor="w")
    body = tk.Frame(root)
    counts = tk.Label(root, font=font, fg="#555", anchor="w")
    result = tk.Frame(root)
    said = tk.Label(result, font=font, fg="#145c2a", wraplength=400, justify="left", anchor="w")
    undo_btn = tk.Button(result, text="取り消す", font=font)
    said.pack(side="left", fill="x", expand=True)
    bar = tk.Frame(root)
    note = tk.Label(root, font=font, fg="#a00", wraplength=490, justify="left", anchor="w")
    for w in (banner, title, body, counts, result, bar, note):
        w.pack(fill="x", padx=10, pady=2)
    faces: dict[int | None, ImageTk.PhotoImage] = {}  # face id -> picture, cut once (None: the grey square)
    face_labels: dict[int, list[tk.Label]] = {}  # face id -> the labels drawing it now (swapped when sharper)
    loader = FaceLoader(crop_original, FACE_SIZE)
    busy = {"on": False}
    actions: list[tk.Button] = []  # every button a running move turns off

    def face(fid: int | None) -> ImageTk.PhotoImage:
        if fid not in faces:
            data = None
            if fid is not None:
                try:
                    data = face_jpeg(ro, settings.data_dir, fid, size=FACE_SIZE)
                except sqlite3.Error:
                    data = None
            img = Image.open(BytesIO(data)) if data else Image.new("RGB", (FACE_SIZE, FACE_SIZE), (70, 70, 70))
            faces[fid] = ImageTk.PhotoImage(img)
            if fid is not None:
                try:
                    src = face_source(ro, settings, fid)
                except sqlite3.Error:
                    src = None
                if src is not None:
                    loader.request(fid, src)
        return faces[fid]

    def face_label(parent, fid: int | None) -> tk.Label:
        lab = tk.Label(parent, image=face(fid))
        if fid is not None:
            face_labels.setdefault(fid, []).append(lab)
        return lab

    def sharpen() -> None:
        for fid, data in loader.ready():
            faces[fid] = ImageTk.PhotoImage(Image.open(BytesIO(data)))
            for lab in face_labels.get(fid, []):
                if lab.winfo_exists():
                    lab.config(image=faces[fid])

    def button(parent, text, command, side="right") -> tk.Button:
        b = tk.Button(parent, text=text, font=font, command=command,
                      state="disabled" if busy["on"] else "normal")
        b.pack(side=side, padx=2)
        actions.append(b)
        return b

    def show(v: View) -> None:
        banner.config(text=DUE_WORDS.get(v.due or "", ""))
        title.config(text=v.title)
        for child in body.winfo_children():
            child.destroy()
        face_labels.clear()
        actions[:] = [b for b in actions if b.winfo_exists()]
        if v.state == "outside":
            tk.Label(body, text="Pre の外です", font=font, fg="#555", anchor="w").pack(fill="x")
        elif v.state == "not_analysed":
            tk.Label(body, text="まだ解析していません（pmm update のあとで出ます）", font=font,
                     wraplength=490, justify="left", anchor="w").pack(fill="x")
        elif v.state == "not_imported":
            tk.Label(body, text="このフォルダはまだ取り込んでいません（pmm update のあとで出ます）", font=font,
                     wraplength=490, justify="left", anchor="w").pack(fill="x")
        else:
            if not v.has_candidate:
                tk.Label(body, text="人物別に候補なし", font=big, anchor="w").pack(fill="x")
            n_move = len(files_in_view(watcher.index, watcher.folder, watcher.selected))
            for i, c in enumerate(v.cands):  # without a candidate, the people found are listed small
                lead = i == 0 and v.has_candidate
                word = f"（{c.kind_word}）" if c.kind_word else ""
                parts = ([f"同じファイル {c.n_same:,} 件"] if c.n_same else []) + (
                    [f"一致 {c.level}"] if c.level else []) + [f"{c.n_files:,} 件"]
                head = f"{'●' if lead else '○'} {c.name}{word}  " + " ・ ".join(parts)
                row = tk.Frame(body)
                row.pack(fill="x", pady=2)
                face_label(row, c.pre_face).pack(side="left")
                face_label(row, c.ref_face).pack(side="left", padx=(2, 6))
                text = tk.Frame(row)
                text.pack(side="left", fill="x", expand=True)
                tk.Label(text, text=head, font=big if lead else font, anchor="w").pack(fill="x")
                btns = tk.Frame(text)
                btns.pack(fill="x")
                if v.has_candidate and c.dest:  # 「人物別に候補なし」: the new-person button below (B3)
                    button(btns, f"{c.name}{word}へ移す（{n_move:,} 件）", lambda c=c: move(c))
                for path in c.folders:
                    button(btns, "開く", lambda p=path: os.startfile(p))
            if n_move:  # spec 2026-11-27-lookup-new-person: also when a candidate is shown (it may be wrong)
                row = tk.Frame(body)
                row.pack(fill="x", pady=(6, 2))
                button(row, f"新しい人物として移す…（{n_move:,} 件）", new_person, side="left")
        counts.config(text="" if v.state not in ("ok", "not_analysed") else
                      f"顔のある {v.n_face_files:,} 件 ・ 顔なし {v.n_faceless:,} 件 ・ 未解析 {v.n_unanalyzed:,} 件"
                      + ("（pmm update のあとで出ます）" if v.n_unanalyzed else ""))

    def set_busy(on: bool) -> None:
        busy["on"] = on
        for b in [*actions, undo_btn]:
            if b.winfo_exists():
                b.config(state="disabled" if on else "normal")

    def tell(text: str, undo: bool) -> None:
        said.config(text=text)
        if undo:
            undo_btn.pack(side="right")
        else:
            undo_btn.pack_forget()

    def in_thread(work, done, total: int, words: str) -> None:
        """Run `work` off the window's thread; `done(result)` on it afterwards. Meanwhile 「n / N」 from the batches."""
        set_busy(True)
        try:  # only for the 「n / N」 count: a failed read must not leave every button disabled
            start = ro.execute("SELECT COALESCE(MAX(id), 0) FROM batches").fetchone()[0]
        except sqlite3.Error:
            start = None
        box: dict = {}

        def run() -> None:
            try:
                box["got"] = work()
            except Exception as e:  # noqa: BLE001 - shown in the window, never lost
                box["error"] = e

        t = threading.Thread(target=run, daemon=True)
        t.start()

        def wait() -> None:
            if t.is_alive():
                try:
                    n = None if start is None else ro.execute(
                        "SELECT COUNT(*) FROM move_ops o JOIN files f ON f.id=o.file_id WHERE o.batch_id > ?"
                        " AND o.state IN ('done','undone') AND f.kind <> 'sidecar'", (start,)).fetchone()[0]
                except sqlite3.Error:
                    n = 0
                tell(f"{words}… {n:,} / {total:,}" if total and n is not None else f"{words}…", False)
                root.after(500, wait)
                return
            set_busy(False)
            if "error" in box:
                tell(f"うまくいきませんでした（{box['error']}）。確認画面の移動の履歴で確かめてください", False)
                return
            done(box["got"])

        root.after(200, wait)

    def move(c) -> None:
        if busy["on"]:
            return
        job = watcher.prepare_move(c)
        if isinstance(job, MoveOutcome):
            tell(job.message, False)
            return
        run_job(job)

    def new_person() -> None:
        """「新しい人物として移す…」: where (chosen each time, the last place first) and the name (the opened folder's)."""
        if busy["on"]:
            return
        from tkinter import filedialog

        dlg = tk.Toplevel(root)
        dlg.title("新しい人物として移す")
        dlg.transient(root)
        dlg.attributes("-topmost", True)
        dlg.resizable(False, False)
        place = tk.StringVar(value=remembered["new_parent"])
        name = tk.StringVar(value=watcher.new_person_name())
        tk.Label(dlg, text="置き場所", font=font, anchor="w").grid(row=0, column=0, sticky="w", padx=8, pady=4)
        tk.Label(dlg, textvariable=place, font=font, anchor="w", width=44, relief="sunken").grid(
            row=0, column=1, sticky="we", padx=4, pady=4)

        def choose() -> None:
            got = filedialog.askdirectory(parent=dlg, initialdir=place.get() or None, mustexist=True,
                                          title="新しい人物のフォルダを作る場所")
            if got:
                place.set(os.path.normpath(got))

        tk.Button(dlg, text="選ぶ…", font=font, command=choose).grid(row=0, column=2, padx=8, pady=4)
        tk.Label(dlg, text="名前", font=font, anchor="w").grid(row=1, column=0, sticky="w", padx=8, pady=4)
        entry = tk.Entry(dlg, textvariable=name, font=font, width=44)
        entry.grid(row=1, column=1, columnspan=2, sticky="we", padx=4, pady=4)
        why = tk.Label(dlg, font=font, fg="#a00", wraplength=440, justify="left", anchor="w")
        why.grid(row=2, column=0, columnspan=3, sticky="we", padx=8)
        btns = tk.Frame(dlg)
        btns.grid(row=3, column=0, columnspan=3, sticky="e", padx=8, pady=6)

        def go(_event=None) -> None:
            job = watcher.prepare_new_person(place.get(), name.get())
            if isinstance(job, MoveOutcome):
                why.config(text=job.message)
                return
            remembered["new_parent"] = place.get()
            dlg.destroy()
            run_job(job)

        tk.Button(btns, text="移す", font=font, command=go).pack(side="right", padx=2)
        tk.Button(btns, text="やめる", font=font, command=dlg.destroy).pack(side="right", padx=2)
        dlg.bind("<Return>", go)
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        entry.focus_set()
        entry.select_range(0, "end")

    def run_job(job) -> None:
        def done(got) -> None:
            out = watcher.finish_move(job, got)
            note.config(text="")
            if out.view is not None:
                show(out.view)
            tell(out.message, out.undo_ok)

        in_thread(lambda: watcher.do_move(job), done, len(job.fids), "移しています")

    def undo() -> None:
        if busy["on"] or watcher.last is None:
            tell(NO_UNDO, False)
            return
        name, batch_ids = watcher.last

        def done(got) -> None:
            msg = watcher.finish_undo(name, got)
            show(watcher.here())
            tell(msg, watcher.last is not None)

        in_thread(lambda: watcher.do_undo(batch_ids), done, 0, "取り消しています")

    undo_btn.config(command=undo)

    def go_next() -> None:
        if busy["on"]:
            return
        v = watcher.go_next()
        if v is None:
            note.config(text="候補ありのフォルダはありません")
        else:
            note.config(text="")
            show(v)

    def reload() -> None:
        if busy["on"]:
            return
        note.config(text=watcher.reload() or "")

    button(bar, "次の候補ありへ →", go_next)
    button(bar, "読み直す", reload)
    show(View("outside", "エクスプローラーで Pre のフォルダを開いてください", due=watcher.index.due))

    def poll() -> None:
        sharpen()
        if not busy["on"]:  # while a move runs, what is shown stays the folder being moved
            v = watcher.tick()
            if v is not None:
                note.config(text="")
                show(v)
        root.after(POLL_MS, poll)

    def close() -> None:
        if busy["on"]:
            note.config(text="移動が終わるまで閉じられません")
            return
        try:
            _place_file(settings).write_text(json.dumps({"geometry": root.geometry(),
                                                         "new_parent": remembered["new_parent"]}), encoding="utf-8")
        except OSError:
            pass
        loader.close()
        ro.close()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    root.after(POLL_MS, poll)
    root.mainloop()
    return 0
