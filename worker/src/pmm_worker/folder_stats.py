"""`folder-stats` (design doc 4.3): the statistics of every folder in the person roots, and the estimated roles.

Each folder's statistics cover everything below it: the faces under it are grouped (`group_faces`) and the share of
faced files in its largest groups says whether it is one person's, a few people's, or a mixed bag. The roles are then
estimated from the root down (design doc 2.4, 4.3):

- a row the owner decided (`role_source='owner'`) is never changed; below a person, a group, a sort folder or a
  content folder (estimated or the owner's), every folder is content and nothing is estimated;
- an estimated folder that has a person (`person_id`: the app made one of it after an earlier estimate) stays a
  person. The owner's decisions about files, different people and merges hang on that person, and a subfolder of
  scenery or of a friend is enough to make a folder look like a category. When it looks like one, it is only marked
  to be checked. A folder with such a person below it is a category, however few they are: as a person it would make
  their folders its content;
- any other estimated folder is a category when two or more distinct people are found below it (through categories), and
  otherwise a person, not checked: as in the old pmm, a folder in a person root stands for the person named by it,
  however its faces split. In the rehearsal, edited photos split one person's faces into several groups, so
  estimating sort folders from the shares (the largest group under `cluster_majority`, or two groups of
  `multi_share`) took one-person folders for them by the hundred, and the owner has no groups of two or three in
  the person roots. A group to keep is the owner's to set (`G`, #26); another person's photos in a person's
  folder are the outlier candidates' to find (M3);
- a category with files directly in it, or with one person holding most of its faces, is checked.

Distinct people: each person below has the unit mean of its largest group of faces; two whose means are
`cluster_sim` alike or more are the same person (a person's folder split into subfolders by event stays a person).

The statistics and roles are worked out in memory and written in one transaction at the end: a cancelled run
writes nothing. Only the estimated rows' roles are written. The owner may decide one while this runs: the roles are
read again when writing, and the estimate is made again from what the owner decided.
"""

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from pmm_worker.cancel import CancelWatch
from pmm_worker.config import People, Settings
from pmm_worker.people.cluster import condense_videos, group_faces, pick_reps
from pmm_worker.people.faces import FaceSet, face_kind, load_faces, open_store
from pmm_worker.protocol import Emitter

ROLES = ("category", "person", "content", "group", "sort", "unset")
# below these, every folder is the folder's content (design doc 2.4)
HOLDS_CONTENT = frozenset({"person", "content", "group", "sort"})
# the faces of one folder that take part in grouping, best quality first (the old [people] max_faces_per_folder)
MAX_FACES_PER_FOLDER = 3000
# in each video, at most this many faces of each person seen in it (the old [faces] reps_per_person_per_video)
VIDEO_FACES_PER_PERSON = 5
TOP_GROUPS = 3  # cover faces kept in top_face_ids


@dataclass
class Stats:
    n_direct: int = 0
    n_tree: int = 0
    n_faced: int = 0
    top_share: float | None = None
    second_share: float | None = None
    n_clusters: int = 0
    top_face_ids: list[int] = field(default_factory=list)
    centroid: np.ndarray | None = None  # unit mean of the largest group's faces: who the folder's person is


@dataclass
class Node:
    id: int
    rel_dir: str
    role: str
    owner: bool
    linked: bool = False  # estimated, and a person's folder with its person already
    children: list[Node] = field(default_factory=list)
    stats: Stats = field(default_factory=Stats)
    guess: tuple[str, int] = ("unset", 0)  # (role, needs_check) as if nothing above it were known
    final: tuple[str, int] | None = None  # what is written (None: an owner's row, left as it is)


@dataclass
class FolderStatsReport:
    folders: int = 0
    by_role: dict[str, int] = field(default_factory=dict)
    needs_check: int = 0

    def summary(self) -> dict[str, Any]:
        return {"folders": self.folders, "by_role": self.by_role, "needs_check": self.needs_check}


def _parent_dir(rel: str) -> str | None:
    if rel == "":
        return None
    i = rel.rfind("\\")
    return rel[:i] if i >= 0 else ""


def _nearest(rel: str | None, nodes: dict[str, Node]) -> Node | None:
    """The folder row of `rel`, or of the nearest folder above it that has one."""
    while rel is not None:
        if rel in nodes:
            return nodes[rel]
        rel = _parent_dir(rel)
    return None


def _depth(rel: str) -> int:
    return 0 if rel == "" else rel.count("\\") + 1


def _group_stats(st: Stats, faces: FaceSet, rows: np.ndarray, people: People) -> None:
    """The face statistics of one folder from the face rows below it (the old classify_folder's grouping)."""
    st.n_faced = len({int(f) for f in faces.file_ids[rows].tolist()})  # counted before the cap
    if st.n_faced == 0:
        return
    if len(rows) > MAX_FACES_PER_FOLDER:
        rows = rows[np.argsort(-faces.quality[rows], kind="stable")[:MAX_FACES_PER_FOLDER]]
    labels = group_faces(faces.vecs[rows], people.cluster_sim)
    files_of: dict[int, set[int]] = {}
    for r, lab in zip(rows.tolist(), labels.tolist(), strict=True):
        files_of.setdefault(lab, set()).add(int(faces.file_ids[r]))
    groups = sorted(files_of.items(), key=lambda kv: (-len(kv[1]), kv[0]))  # largest first
    n_grouped = len({int(f) for f in faces.file_ids[rows].tolist()})  # files whose faces take part
    shares = [len(files) / n_grouped for _, files in groups]
    st.top_share = shares[0]
    st.second_share = shares[1] if len(shares) > 1 else 0.0
    st.n_clusters = sum(1 for s in shares if s >= people.multi_share)
    for lab, _ in groups[:TOP_GROUPS]:
        sel = rows[labels == lab]
        cover = pick_reps(faces.vecs[sel], faces.quality[sel], faces.file_ids[sel], 1)[0]
        st.top_face_ids.append(int(faces.face_ids[sel[cover]]))
        if st.centroid is None:
            mean = faces.vecs[sel].mean(axis=0)
            norm = float(np.linalg.norm(mean))
            st.centroid = mean / norm if norm > 0 else None


def _persons_below(node: Node) -> list[np.ndarray | None]:
    """The people found below `node` by the children's guesses: a person child, or the people of a category child.
    Each is the person's face centroid (None when the folder has no faces)."""
    out: list[np.ndarray | None] = []
    for c in node.children:
        if c.guess[0] == "person":
            out.append(c.stats.centroid)
        elif c.guess[0] == "category":
            out += _persons_below(c)
    return out


def _linked_below(node: Node) -> bool:
    """Whether a child, or a folder in a category child, is a person's that stays one."""
    return any(c.linked or (c.guess[0] == "category" and _linked_below(c)) for c in node.children)


def _distinct(persons: list[np.ndarray | None], sim: float) -> int:
    """How many different people these are: centroids this alike or more are one person; a person without faces is
    one of their own."""
    seen: list[np.ndarray] = []
    count = 0
    for c in persons:
        if c is None:
            count += 1
        elif not any(float(c @ s) >= sim for s in seen):
            seen.append(c)
            count += 1
    return count


def _guess(node: Node, people: People) -> tuple[str, int]:
    """The role of an estimated folder, from its own statistics and its children's guesses (design doc 4.3)."""
    st = node.stats
    several = _distinct(_persons_below(node), people.cluster_sim) >= 2
    if node.linked:
        return "person", int(several)
    if not several and _linked_below(node):
        return "category", int(st.n_direct > 0)
    if several:
        # checked when files are right in it, or when one person holds most of its faces: it may be that person's
        # folder with another person's subfolder in it
        dominated = (st.top_share or 0.0) >= people.cluster_majority and st.n_faced >= people.min_faced_files
        return "category", int(st.n_direct > 0 or dominated)
    return "person", 0  # the folder's name stands for the person, however its faces split


def _decide(node: Node, under_content: bool) -> None:
    if node.owner:
        node.final = None
        holds = node.role in HOLDS_CONTENT
    elif under_content:
        node.final = ("content", 0)
        holds = True
    else:
        node.final = node.guess
        holds = node.guess[0] in HOLDS_CONTENT
    for c in node.children:
        _decide(c, holds)


def folder_stats(
    conn: sqlite3.Connection, settings: Settings, data_dir: Path, emit: Emitter, cancel: CancelWatch
) -> FolderStatsReport:
    person_roots = [r.name for r in settings.roots if r.kind == "person"]
    marks = ",".join("?" * len(person_roots))
    emit.phase("faces", "顔を読む", None)
    trees: dict[str, dict[str, Node]] = {name: {} for name in person_roots}
    if person_roots:
        for fid, root, rel, role, source, person in conn.execute(
            f"SELECT id, root, rel_dir, role, role_source, person_id FROM folders WHERE present=1 AND root IN ({marks})",
            person_roots,
        ):
            owner = source == "owner"
            linked = not owner and role == "person" and person is not None
            trees[root][rel] = Node(fid, rel, role, owner, linked)
    files = (
        conn.execute(
            "SELECT id, root, rel_path, kind, analysis_state FROM files"
            f" WHERE present=1 AND kind IN ('image','video') AND root IN ({marks})",
            person_roots,
        ).fetchall()
        if person_roots
        else []
    )
    folder_of: dict[int, Node] = {}
    for fid, root, rel_path, _kind, _state in files:
        node = _nearest(_parent_dir(rel_path.replace("/", "\\")), trees[root])
        if node is not None:
            folder_of[fid] = node
            node.stats.n_direct += 1
    done = {f[0] for f in files if f[4] == "done" and f[0] in folder_of}
    videos = {f[0] for f in files if f[3] == "video"}
    cancel.check()
    with open_store(conn, data_dir, face_kind(conn)) as store:
        faces = load_faces(conn, store, settings.faces, done)
    faces = condense_videos(faces, videos, VIDEO_FACES_PER_PERSON, settings.people.cluster_sim)
    direct_rows: dict[int, list[int]] = {}
    for row, fid in enumerate(faces.file_ids.tolist()):
        direct_rows.setdefault(folder_of[fid].id, []).append(row)

    every = [n for tree in trees.values() for n in tree.values()]
    emit.phase("folder_stats", "フォルダの統計と役割", len(every))
    tops: list[Node] = []
    for tree in trees.values():
        for node in tree.values():
            parent = _nearest(_parent_dir(node.rel_dir), tree)
            (parent.children if parent is not None else tops).append(node)
    # deepest first: a folder's children are worked out before it
    tree_rows: dict[int, np.ndarray] = {}
    for i, node in enumerate(sorted(every, key=lambda n: -_depth(n.rel_dir)), start=1):
        cancel.check()
        parts = [np.asarray(direct_rows.get(node.id, []), np.int64)] + [tree_rows[c.id] for c in node.children]
        rows = np.concatenate(parts)
        tree_rows[node.id] = rows
        node.stats.n_tree = node.stats.n_direct + sum(c.stats.n_tree for c in node.children)
        _group_stats(node.stats, faces, rows, settings.people)
        emit.progress("folder_stats", i, len(every), force=i == len(every))
    # the owner may have decided roles since they were read: the estimate follows them, those below included
    _estimate(every, tops, settings.people)
    while True:
        cancel.check()
        if _write(conn, every):
            break
        _estimate(every, tops, settings.people)
    return _report(conn, person_roots)


def _estimate(nodes: list[Node], tops: list[Node], people: People) -> None:
    """Every folder's role from the statistics and the owner's roles."""
    for node in sorted(nodes, key=lambda n: -_depth(n.rel_dir)):  # children first
        node.guess = (node.role, 0) if node.owner else _guess(node, people)
    for top in tops:
        _decide(top, False)


def _take_owner_roles(conn: sqlite3.Connection, nodes: list[Node]) -> bool:
    """Bring the nodes in line with the roles in the database that are the owner's. True: one changed."""
    owned = dict(conn.execute("SELECT id, role FROM folders WHERE role_source='owner'"))
    changed = False
    for n in nodes:
        role = owned.get(n.id)
        if role is not None and (not n.owner or n.role != role):
            n.owner, n.linked, n.role, changed = True, False, role, True
    return changed


def _write(conn: sqlite3.Connection, nodes: list[Node]) -> bool:
    """Write the statistics and the estimated roles. False: the owner decided a role meanwhile (`nodes` have it now),
    nothing was written, and the estimate is to be made again."""
    now = datetime.now().isoformat(timespec="seconds")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _take_owner_roles(conn, nodes):
            conn.execute("ROLLBACK")
            return False
        for n in nodes:
            st = n.stats
            conn.execute(
                "UPDATE folders SET n_direct=?, n_tree=?, n_faced_tree=?, top_share=?, second_share=?, n_clusters=?,"
                " top_face_ids=?, stats_at=? WHERE id=?",
                (
                    st.n_direct,
                    st.n_tree,
                    st.n_faced,
                    st.top_share,
                    st.second_share,
                    st.n_clusters,
                    json.dumps(st.top_face_ids),
                    now,
                    n.id,
                ),
            )
            if n.final is not None:
                conn.execute(
                    "UPDATE folders SET role=?, needs_check=? WHERE id=? AND role_source='estimated'",
                    (n.final[0], n.final[1], n.id),
                )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return True


def _report(conn: sqlite3.Connection, person_roots: list[str]) -> FolderStatsReport:
    report = FolderStatsReport(by_role=dict.fromkeys(ROLES, 0))
    if not person_roots:
        return report
    marks = ",".join("?" * len(person_roots))
    counts: Counter[str] = Counter()
    for role, check in conn.execute(
        f"SELECT role, needs_check FROM folders WHERE present=1 AND root IN ({marks})", person_roots
    ):
        counts[role] += 1
        report.folders += 1
        report.needs_check += int(bool(check))
    report.by_role.update(counts)
    return report
