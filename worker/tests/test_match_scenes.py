"""match-people's scene candidates (models plan 3.21): made-up files with made-up vectors (no pictures, no
models)."""

from dataclasses import replace

import numpy as np
import pytest
from conftest import run_worker
from pmm_worker import db, match_people
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.cancel import CancelWatch
from pmm_worker.dims import FRAME_VEC_DIMS
from pmm_worker.errors import Cancelled
from test_match_people import PERSON_ROOT, PRE, Env, env  # noqa: F401 - env is a fixture


RNG = np.random.default_rng(5)
SCENES: dict[str, np.ndarray] = {}


def scene_of(name: str) -> np.ndarray:
    dim = FRAME_VEC_DIMS["siglip2"]
    if name not in SCENES:
        SCENES[name] = RNG.standard_normal(dim)
        SCENES[name] /= np.linalg.norm(SCENES[name])
    v = SCENES[name] + RNG.standard_normal(dim) * 0.3 / np.sqrt(dim)
    return (v / np.linalg.norm(v)).astype(np.float32)


def add_scenes(e: Env, scenes: dict[str, str], skip: set[str] = frozenset()) -> None:
    """The scene vectors of every analysed file but those in `skip` (rel_path). `scenes`: the place a file was taken in
    (else its folder's)."""
    stores = {k: FeatureStore(e.conn, e.data_dir / "features" / k, k, dim) for k, dim in FRAME_VEC_DIMS.items()}
    for root, rel in e.faces.keys() - e.unanalysed:
        if rel in skip:
            continue
        for (frame,) in e.conn.execute("SELECT id FROM frames WHERE file_id=?", (e.id(root, rel),)).fetchall():
            place = scene_of(scenes.get(rel, rel.split("\\")[0]))
            for kind, store in stores.items():
                ((shard, row),) = store.append(place[None])
                e.conn.execute("INSERT INTO frame_vecs VALUES (?, ?, ?, ?)", (frame, kind, shard, row))
    for s in stores.values():
        s.commit()
        s.close()


def run(e: Env, scene: bool = True, what: frozenset[str] = frozenset({"pre"}), cancel: CancelWatch | None = None):
    run_id = db.start_run(e.conn, "match-people", {})
    return match_people.match_people(
        e.conn, e.settings, e.data_dir, e.out.emit, cancel or CancelWatch(), run_id, set(what), False, scene=scene
    )


def rows(e: Env, where: str = "1") -> list[tuple]:
    return e.conn.execute(
        "SELECT file_id, rank, person_id, score, via, q_face_id, ref_face_id FROM match_candidates"
        f" WHERE {where} ORDER BY file_id, rank"
    ).fetchall()


def build(e: Env) -> dict[str, int]:
    """A, B, C and D, each taken in a place of their own. To sort: no.jpg (no face, at A's place), face.jpg (B's face, at
    A's place), far.jpg (no face, nowhere known), same.jpg (no face, at A's place, the same content as a file of B's),
    late.jpg (no scene vector yet) and raw.jpg (not analysed)."""
    for n in "ABCD":
        for i in range(3):
            e.file(PERSON_ROOT, f"{n}\\{i}.jpg", n)
    for name in ("no", "far", "same", "late"):
        e.file(PRE, f"{name}.jpg")
    e.file(PRE, "face.jpg", "B")
    e.file(PRE, "raw.jpg", analysed=False)
    e.analyse()
    e.role("", "category")
    ids = {n: e.person(n, n) for n in "ABCD"}
    add_scenes(e, {"no.jpg": "A", "face.jpg": "A", "same.jpg": "A", "far.jpg": "far"}, {"late.jpg"})
    e.conn.execute(
        "UPDATE files SET fp='same' WHERE id IN (?, ?)", (e.id(PRE, "same.jpg"), e.id(PERSON_ROOT, "B\\0.jpg"))
    )
    lookup(e, SCENE_MIN)
    return ids


# the made-up vectors are made for this bar, not for the default (set by the owner's files)
SCENE_MIN = 0.9


def lookup(e: Env, scene_min: float) -> None:
    e.settings = replace(e.settings, lookup=replace(e.settings.lookup, scene_min=scene_min))


def test_only_files_without_a_face_get_them_and_the_rest_is_as_before(env):  # noqa: F811
    ids = build(env)
    report = run(env, scene=False)
    before = rows(env)
    assert report.summary()["scene"] is None and not rows(env, "via = 'scene'")

    report = run(env)
    assert rows(env, "via != 'scene'") == before
    got = rows(env, "via = 'scene'")
    no, same = env.id(PRE, "no.jpg"), env.id(PRE, "same.jpg")
    assert [(r[0], r[1], r[2]) for r in got] == [(no, 1, ids["A"]), (same, 2, ids["A"])]
    assert env.cands(PRE, "same.jpg")[0] == (ids["B"], "same_content", 1.0)
    assert all(v == "face" for _, v, _ in env.cands(PRE, "face.jpg"))
    assert report.scene == {"files": 4, "files_with_rows": 2}
    # the pictures shown side by side: the file's own and one of the person's
    of = dict(env.conn.execute("SELECT id, file_id FROM frames"))
    theirs = {env.id(PERSON_ROOT, f"A\\{i}.jpg") for i in range(3)}
    assert of[got[0][5]] == no and of[got[0][6]] in theirs and got[0][3] >= env.settings.lookup.scene_min


def test_at_most_three_persons_most_alike_first(env):  # noqa: F811
    ids = build(env)
    lookup(env, 0.0)  # whoever is nearest comes (a likeness under 0 still does not)
    with_all = run(env)
    assert with_all.scene["files_with_rows"] >= 2
    got = rows(env, f"file_id = {env.id(PRE, 'no.jpg')}")
    assert got[0][2] == ids["A"] and len(got) <= 3
    assert [r[3] for r in got] == sorted((r[3] for r in got), reverse=True)
    assert len({r[2] for r in got}) == len(got)
    lookup(env, 1.0)
    assert run(env).scene["files_with_rows"] == 0


def test_not_member_holds_for_the_scene_too(env):  # noqa: F811
    ids = build(env)
    env.conn.execute(
        "INSERT INTO verdicts (kind, a_person, file_id, file_fp, decided_at) VALUES ('not_member', ?, ?, NULL, 't')",
        (ids["A"], env.id(PRE, "no.jpg")),
    )
    run(env)
    assert env.cands(PRE, "no.jpg") == []
    env.conn.execute("UPDATE verdicts SET revoked_at='t'")
    run(env)
    assert env.persons_of(PRE, "no.jpg") == [ids["A"]]


def test_any_frame_of_a_video_will_do(env):  # noqa: F811
    ids = build(env)
    # no.jpg is made a file of two frames, the second at B's place and more alike than the first
    no = env.id(PRE, "no.jpg")
    frame = env.conn.execute("INSERT INTO frames (file_id, idx) VALUES (?, 1)", (no,)).lastrowid
    b = env.conn.execute("SELECT id FROM frames WHERE file_id=?", (env.id(PERSON_ROOT, "B\\1.jpg"),)).fetchone()[0]
    env.conn.execute(
        "INSERT INTO frame_vecs SELECT ?, kind, shard, row FROM frame_vecs WHERE frame_id=? AND kind='siglip2'",
        (frame, b),
    )
    run(env)
    got = rows(env, f"file_id = {no}")
    assert [r[2] for r in got] == [ids["B"], ids["A"]]
    assert got[0][5:] == (frame, b) and np.isclose(got[0][3], 1.0, atol=1e-3)


def test_without_pre_nothing_is_asked_and_cancel_writes_nothing(env):  # noqa: F811
    build(env)
    assert run(env, what=frozenset({"pairs"})).scene is None and rows(env) == []
    run(env)
    before = rows(env)
    cancel = CancelWatch()
    cancel.cancel()
    with pytest.raises(Cancelled):
        run(env, cancel=cancel)
    assert rows(env) == before


def test_no_scene_vectors_at_all(env):  # noqa: F811
    env.file(PERSON_ROOT, "A\\a.jpg", "A")
    env.file(PRE, "p.jpg")
    env.analyse()
    env.role("", "category")
    env.person("A", "A")
    assert run(env).scene == {"files": 1, "files_with_rows": 0}


def test_the_command_makes_them_only_when_asked(protocol, env):  # noqa: F811
    build(env)
    toml = "".join(
        f"[[roots]]\nname = '{n}'\npath = '{p.as_posix()}'\nkind = '{k}'\n"
        for (n, p), k in zip(env.roots.items(), ("person", "unsorted"), strict=True)
    )
    toml += f"[lookup]\nscene_min = {SCENE_MIN}\n"
    (env.data_dir / "pmm.toml").write_text(toml, encoding="utf-8")
    for args, n in (((), 0), (("--scene",), 2)):
        code, lines, err = run_worker(protocol, "match-people", "--data-dir", env.data_dir, "--cpu", *args)
        assert code == 0, err
        assert len(rows(env, "via = 'scene'")) == n
        (result,) = [x for x in lines if x["t"] == "result"]
        assert (result["scene"] is not None) == bool(args)
