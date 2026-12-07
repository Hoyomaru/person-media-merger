"""What the menu shows above its list, and the one next step it suggests (spec: menu and progress, 3.4, 3.5).

The database is opened read-only (`mode=ro`): the menu never writes and never migrates. Anything that keeps it
from reading ends up as a sentence in `problem`, never as an exception.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pmm import db
from pmm.db import db_path, version_problem

TAG_MODEL_FILES = ("vision_model.onnx", "text_model.onnx", "tokenizer.json")


@dataclass
class MenuState:
    problem: str | None = None
    db_missing: bool = False
    files: int = 0
    pending: int = 0
    errors: int = 0
    dups_open: int = 0
    dups_unmoved: int = 0
    people_open: int | None = None
    uncategorized: int = 0
    tags: str = "未計算"  # 未計算 | 計算済み | 古い | 語彙が変わった | 語彙ファイルを読めません
    moves_unfinished: int = 0
    moves_planned: int = 0
    last_analyzed: str | None = None
    last_dups: str | None = None
    last_people: str | None = None
    # spec 2026-11-23-next-step 5.2: the lumps work, light reads only
    pre_due: str | None = None  # None, "none", "old", "stale" (pmm.next_step.Counts)
    lookup_due: str | None = None  # None, "none", "stale" (spec 2026-11-23-pre-lookup 7)
    pre_undecided: int = 0
    pre_files: int = 0  # photos and videos still in the Pre roots (spec 2026-11-27-current-flow)
    structure: bool = False  # [people] target_dir is set: the new structure's steps apply
    person_to_move: int = 0
    unknown_to_move: int = 0
    main_pending: int = 0
    people_lane: str | None = None
    dups_lane: str | None = None


def tag_model_present(settings) -> bool:
    folder = Path(settings.models_dir) / "siglip2"
    return all((folder / n).exists() for n in TAG_MODEL_FILES)


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=1000")
    return conn


def _one(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()[0]


def _tags_state(conn, settings, last_people: str | None) -> str:
    row = conn.execute("SELECT created_at, vocab_fp FROM tag_runs ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return "未計算"
    try:
        from pmm.tags.vocab import load_vocab

        if load_vocab(settings.tags.vocab_file).fingerprint() != row["vocab_fp"]:
            return "語彙が変わった"
    except (OSError, ValueError):
        return "語彙ファイルを読めません"
    if _later(last_people, row["created_at"]):
        return "古い"
    return "計算済み"


def _later(a: str | None, b: str | None) -> bool:
    """a is after b (ISO times, with or without fractions)."""
    if a is None or b is None:
        return False
    try:
        return datetime.fromisoformat(a) > datetime.fromisoformat(b)
    except ValueError:
        return a > b


def read_state(settings) -> MenuState:
    path = db_path(settings)
    if not Path(path).exists():
        return MenuState(problem="データベースがまだありません（新しいファイルを探すところから始めます）",
                         db_missing=True)
    try:
        conn = _open_ro(path)
    except sqlite3.Error as e:
        return MenuState(problem=f"データベースを読めません（{e}）")
    try:
        found = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        version = found[0] if found else None
        problem = version_problem(version)
        if problem:
            return MenuState(problem=problem)
        if version != db.SCHEMA_VERSION:  # the menu only reads: the next command upgrades it
            return MenuState(problem=f"データベースの版が {version} です。どれかのコマンドを一度動かすと版 {db.SCHEMA_VERSION} に上がります")
        return read_conn(conn, settings)
    except sqlite3.OperationalError as e:
        if "locked" in str(e) or "busy" in str(e):
            return MenuState(problem="別の pmm が書き込み中のため、状態を読めませんでした")
        return MenuState(problem=f"データベースを読めません（{e}）")
    except sqlite3.Error as e:
        return MenuState(problem=f"データベースを読めません（{e}）")
    finally:
        conn.close()


def _pre_due(conn: sqlite3.Connection, last_analyzed: str | None, last_people: str | None) -> str | None:
    """Whether pmm pre should run (again): never run, a run made before the questions (v15), or older than the
    last analysis or people run."""
    row = conn.execute("SELECT id, created_at FROM pre_runs ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return "none"
    if (conn.execute("SELECT 1 FROM pre_questions WHERE run_id=? LIMIT 1", (row[0],)).fetchone() is None
            and conn.execute("SELECT 1 FROM pre_candidates WHERE run_id=? LIMIT 1", (row[0],)).fetchone() is not None):
        return "old"
    if _later(last_analyzed, row[1]) or _later(last_people, row[1]):
        return "stale"
    return None


def _lookup_due(conn: sqlite3.Connection, last_analyzed: str | None, last_people: str | None) -> str | None:
    """Whether pmm lookup should run (again): never run, or older than the last analysis or people run."""
    row = conn.execute("SELECT created_at FROM lookup_runs ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return "none"
    if _later(last_analyzed, row[0]) or _later(last_people, row[0]):
        return "stale"
    return None


def _to_move(conn: sqlite3.Connection, settings) -> tuple[int, int]:
    """Files of the person and Pre roots (the new structure left out) whose lump goes to a person or combination,
    and whose lump goes to the unknown place: not moved yet."""
    from pmm.move.relocate import _target_root

    target = _target_root(settings)
    roots = sorted(r.name for r in settings.roots if r.kind in ("person", "unsorted") and r.name != target)
    if not roots:
        return 0, 0
    marks = ",".join("?" * len(roots))
    got = dict(conn.execute(
        "SELECT CASE WHEN l.dest='unknown' THEN 'unknown' ELSE 'person' END, COUNT(*) FROM lump_files f"
        " JOIN lumps l ON l.id=f.lump_id JOIN files x ON x.id=f.file_id"
        f" WHERE x.present=1 AND x.kind IN ('image','video') AND x.root IN ({marks})"
        " AND l.dest IN ('person','combo','unknown') GROUP BY 1", roots).fetchall())
    return got.get("person", 0), got.get("unknown", 0)


def read_conn(conn: sqlite3.Connection, settings, people: dict[str, int] | None = None,
              lanes: dict[str, int] | None = None, unmoved: int | None = None) -> MenuState:
    """The state from an open connection (the menu's read-only one, or the app's): light reads only. `people`
    (open proposals per lane), `lanes` (open duplicate groups per lane) and `unmoved` (decided groups not moved
    yet): what the caller has counted already (the app's sidebar), so nothing is counted twice."""
    from pmm.move.planner import unmoved_retreats
    from pmm.structure.persons import candidates
    from pmm.web.people_lanes import counts_of, latest_run, open_all

    st = MenuState()
    media = "present=1 AND kind IN ('image','video')"
    st.files = _one(conn, f"SELECT COUNT(*) FROM files WHERE {media}")
    st.pending = _one(conn, f"SELECT COUNT(*) FROM files WHERE {media} AND analysis_state='pending'")
    st.errors = _one(conn, f"SELECT COUNT(*) FROM files WHERE {media} AND analysis_state='error'")
    st.dups_open = _one(conn, "SELECT COUNT(*) FROM dup_groups WHERE status='open'")
    st.dups_unmoved = unmoved_retreats(conn)["groups"] if unmoved is None else unmoved
    if latest_run(conn):
        if people is None:
            people = {lane: sum(c.values()) for lane, c in counts_of(open_all(conn)).items()}
        st.people_open = sum(people.values())
    st.uncategorized = _one(conn, "SELECT COUNT(*) FROM persons WHERE merged_into IS NULL AND category_id IS NULL")
    if latest_run(conn):
        st.uncategorized += len(candidates(conn))
    st.moves_unfinished = _one(
        conn, "SELECT COUNT(*) FROM batches b WHERE b.state='running'"
              " OR EXISTS (SELECT 1 FROM move_ops o WHERE o.batch_id=b.id AND o.state IN ('running','ambiguous'))"
              " OR EXISTS (SELECT 1 FROM dir_ops d WHERE d.batch_id=b.id AND d.state IN ('running','ambiguous'))")
    st.moves_planned = _one(conn, "SELECT COUNT(*) FROM batches WHERE state='planned'")
    st.last_analyzed = _one(conn, "SELECT MAX(analyzed_at) FROM files")
    row = conn.execute("SELECT value FROM meta WHERE key='dups_done_at'").fetchone()
    st.last_dups = row[0] if row else None
    st.last_people = _one(conn, "SELECT MAX(created_at) FROM people_runs")
    st.tags = _tags_state(conn, settings, st.last_people)
    from pmm.lumps.browse import PRE_WHYS
    from pmm.web.lanes import LANES, lane_counts
    from pmm.web.people_lanes import PEOPLE_LANES

    if any(r.kind == "unsorted" for r in settings.roots):  # without a Pre root there is nothing to ask
        st.pre_due = _pre_due(conn, st.last_analyzed, st.last_people)
    if {r.kind for r in settings.roots} >= {"unsorted", "person"}:  # the lookup needs a Pre and a person root
        st.lookup_due = _lookup_due(conn, st.last_analyzed, st.last_people)
    pre = [r.name for r in settings.roots if r.kind == "unsorted"]
    if pre:
        st.pre_files = _one(conn, f"SELECT COUNT(*) FROM files WHERE {media} AND root IN ({','.join('?' * len(pre))})",
                            pre)
    st.structure = bool(settings.people.target_dir)
    marks = ",".join("?" * len(PRE_WHYS))
    st.pre_undecided = _one(conn, f"SELECT COUNT(*) FROM lumps WHERE dest='undecided' AND why IN ({marks})", PRE_WHYS)
    st.person_to_move, st.unknown_to_move = _to_move(conn, settings)
    st.main_pending = _one(conn, "SELECT COUNT(*) FROM main_pending")
    if people:
        st.people_lane = next((k for k in PEOPLE_LANES if people.get(k)), None)
    if lanes is None:
        lanes = lane_counts(conn)
    st.dups_lane = max(LANES, key=lambda k: lanes[k]) if any(lanes.values()) else None
    return st


def counts_of(st: MenuState, tag_model_present: bool):
    """The counts pmm.next_step decides from; the slow Pre counts are left None (the home page counts them)."""
    from pmm.next_step import Counts

    dups_due = st.last_analyzed is not None and (
        (st.last_dups is None and st.dups_open == 0 and st.dups_unmoved == 0) or _later(st.last_analyzed, st.last_dups))
    people_due = st.last_analyzed is not None and (st.last_people is None or _later(st.last_analyzed, st.last_people))
    tags_due = st.tags if tag_model_present and st.tags in ("未計算", "古い", "語彙が変わった") else None
    return Counts(moves_unfinished=st.moves_unfinished, db_missing=st.db_missing or (st.files == 0 and st.last_analyzed is None),
                  files=st.files, pending=st.pending, dups_search_due=dups_due, people_due=people_due,
                  pre_due=st.pre_due, lookup_due=st.lookup_due, pre_files=st.pre_files, structure=st.structure,
                  people_open=st.people_open or 0, people_lane=st.people_lane,
                  pre_undecided=st.pre_undecided, dups_open=st.dups_open, dups_lane=st.dups_lane, tags_due=tags_due,
                  uncategorized=st.uncategorized, main_pending=st.main_pending, dups_unmoved=st.dups_unmoved, person_to_move=st.person_to_move,
                  unknown_to_move=st.unknown_to_move)


TAG_WORDS = {
    "未計算": "まだ付けていません",
    "計算済み": "付けてあります",
    "古い": "人物を作り直す前のものです（付け直すとよい）",
    "語彙が変わった": "タグの一覧が変わりました（付け直すとよい）",
    "語彙ファイルを読めません": "タグの一覧のファイルを読めません",
}


def tag_words(tags: str) -> str:
    return TAG_WORDS.get(tags, tags)


def state_rows(st: MenuState, tag_model_present: bool) -> list[tuple[str, str]]:
    """(heading, value) for the state table (spec: menu look, 3.8). Only counts and words: never a name."""
    pending = f"{st.pending:,}件" + (f"（エラー {st.errors:,}件）" if st.errors else "")
    dups = f"確認待ち {st.dups_open:,}組 ・ よける移動がまだ {st.dups_unmoved:,}組"
    people = "候補をまだ作っていません" if st.people_open is None else f"提案の確認待ち {st.people_open:,}件"
    if st.structure:
        people += f" ・ 分類のない人物 {st.uncategorized:,}人"
    tags = tag_words(st.tags) + ("" if tag_model_present else "（タグ付けに使うモデルがまだありません）")
    moves = f"途中で止まったもの {st.moves_unfinished:,}件" if st.moves_unfinished else "途中で止まったものはありません"
    if st.moves_planned:
        moves += f" ・ 実行を待つもの {st.moves_planned:,}件"
    pre = (f"写真・動画 {st.pre_files:,}件 ・ " if st.pre_files else "空です ・ ") + LOOKUP_WORDS.get(
        st.lookup_due or "", "人物さがしは作ってあります")
    rows = [("未解析", pending), ("Pre", pre), ("人物", people), ("重複", dups)]
    if st.structure:  # the tags only name the folders of the new structure
        rows.append(("特徴タグ", tags))
    return rows + [("移動", moves)]


LOOKUP_WORDS = {"none": "人物さがしをまだ作っていません",
                "stale": "解析のあとに人物さがしを作り直していません（作り直すとよい）"}


DIFF_FIELDS = [
    ("pending", "未解析"), ("errors", "エラー"), ("dups_open", "重複の確認待ち"), ("dups_unmoved", "よける移動がまだ"),
    ("people_open", "人物の提案の確認待ち"), ("uncategorized", "分類のない人物"),
    ("moves_unfinished", "途中で止まった移動"), ("moves_planned", "実行を待つ移動"),
]


def diff_line(before: MenuState, after: MenuState) -> str | None:
    """What a command changed, in one line (spec: menu look, 3.6); None when either state could not be read."""
    if before.problem or after.problem:
        return None

    def show(v) -> str:
        return "なし" if v is None else f"{v:,}"

    parts = [f"{name} {show(getattr(before, f))} → {show(getattr(after, f))}"
             for f, name in DIFF_FIELDS if getattr(before, f) != getattr(after, f)]
    if before.tags != after.tags:
        parts.append(f"特徴タグ {tag_words(before.tags)} → {tag_words(after.tags)}")
    return "前回のコマンドで: " + (" ・ ".join(parts) if parts else "状態に変わりはありません")


def recommend(st: MenuState, tag_model_present: bool) -> tuple[str, str]:
    """(command, why) of the one next step (pmm.next_step, spec 2026-11-23-next-step 5.2); ("", why) when there is
    nothing to do. The command names a menu item (its first word); the menu looks the number up. A step on a
    screen is 「確認画面を開く」, its why naming the screen."""
    from pmm.next_step import next_step, screen_name

    if st.problem:
        return ("scan", "まだファイルを読み込んでいません") if st.db_missing else ("", "")
    step = next_step(counts_of(st, tag_model_present))
    if step.kind == "menu":
        return step.target, step.why
    if step.kind == "screen":
        name = screen_name(step.target)
        return "serve", step.why if step.target == "/" or not name else f"{step.why}（確認画面の『{name}』）"
    return "", step.why
