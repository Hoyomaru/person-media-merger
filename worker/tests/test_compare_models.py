"""compare-models (models plan 3.20): made-up files with made-up vectors of both face models and of SigLIP2, written
straight into the DB and the feature stores (test_match_people's Env; no pictures, no models)."""

import json
import sqlite3

import numpy as np
import pytest
from conftest import run_worker
from pmm_worker import compare_models as cm
from pmm_worker import db
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.cancel import CancelWatch
from pmm_worker.dims import KIND_DIMS
from pmm_worker.errors import Cancelled
from test_match_people import PEOPLE, PERSON_ROOT, PRE, Env, different, env, face_of, verdict  # noqa: F401 - a fixture
from test_match_people import RNG as FACE_RNG

RNG = np.random.default_rng(5)
SCENES: dict[str, np.ndarray] = {}


def scene_of(name: str) -> np.ndarray:
    if name not in SCENES:
        SCENES[name] = RNG.standard_normal(KIND_DIMS["siglip2"])
        SCENES[name] /= np.linalg.norm(SCENES[name])
    v = SCENES[name] + RNG.standard_normal(KIND_DIMS["siglip2"]) * 0.3 / np.sqrt(KIND_DIMS["siglip2"])
    return (v / np.linalg.norm(v)).astype(np.float32)


def add_new(e: Env, seen: dict[str, list[str]], scenes: dict[str, str], skip: set[str] = frozenset()) -> None:
    """The newer models' vectors of every analysed file but those in `skip` (rel_path). `seen`: whom the new face model
    sees in a file (else whom the old one does); `scenes`: the place a file was taken in (else its folder's)."""
    stores = {
        k: FeatureStore(e.conn, e.data_dir / "features" / k, k, KIND_DIMS[k])
        for k in ("face_kprpe", "siglip2", "dinov3")
    }

    def put(kind: str, vec: np.ndarray, sql: str, row_id: int) -> None:
        ((shard, row),) = stores[kind].append(vec[None])
        e.conn.execute(sql, (row_id, kind, shard, row))

    for (root, rel), people in e.faces.items():
        if rel in skip or (root, rel) in e.unanalysed:
            continue
        fid = e.id(root, rel)
        for (face,), name in zip(
            e.conn.execute("SELECT id FROM faces WHERE file_id=? ORDER BY id", (fid,)).fetchall(),
            seen.get(rel, people),
            strict=True,
        ):
            put("face_kprpe", face_of(f"new {name}"), "INSERT INTO face_vecs VALUES (?, ?, ?, ?)", face)
        for (frame,) in e.conn.execute("SELECT id FROM frames WHERE file_id=?", (fid,)).fetchall():
            place = scene_of(scenes.get(rel, rel.split("\\")[0]))
            for kind in ("siglip2", "dinov3"):
                put(kind, place, "INSERT INTO frame_vecs VALUES (?, ?, ?, ?)", frame)
    for s in stores.values():
        s.commit()
        s.close()


def build(e: Env) -> dict[str, int]:
    """A and B, 5 files each and one without a face each; the old model takes a3, a4 for B and p1 for a stranger."""
    # some of A's look like B's (and the other way round): whom the others are then nearest hangs on the noise, so it is
    # always the same noise, whatever tests ran before
    for rng, seed, made in ((RNG, 5, SCENES), (FACE_RNG, 11, PEOPLE)):
        rng.bit_generator.state = np.random.default_rng(seed).bit_generator.state
        made.clear()
    for i in range(5):
        e.file(PERSON_ROOT, f"A\\a{i}.jpg", "B" if i >= 3 else "A")
        e.file(PERSON_ROOT, f"B\\b{i}.jpg", "B")
    e.file(PERSON_ROOT, "A\\none.jpg")
    e.file(PERSON_ROOT, "B\\none.jpg")
    e.file(PERSON_ROOT, "L\\only.jpg", "L")  # nobody to find L by
    e.file(PRE, "p0.jpg", "A")
    e.file(PRE, "p1.jpg", "nobody")
    e.file(PRE, "late.jpg", "A")  # reembed has not come to it
    e.file(PERSON_ROOT, "B\\late.jpg", "B")
    e.analyse()
    e.role("", "category")
    ids = {n: e.person(n, n) for n in ("A", "B", "L")}
    seen = {"A\\a3.jpg": ["A"], "A\\a4.jpg": ["A"], "p1.jpg": ["A"]}
    add_new(e, seen, {"B\\none.jpg": "A"}, {"late.jpg", "B\\late.jpg"})
    return ids


def compare(e: Env, cancel: CancelWatch | None = None) -> dict:
    return cm.compare_models(e.conn, e.settings, e.data_dir, e.out.emit, cancel or CancelWatch(), use_gpu=False)


def test_the_better_model_has_the_better_numbers(env):  # noqa: F811
    build(env)
    before = list(env.conn.iterdump())
    got = compare(env)
    assert list(env.conn.iterdump()) == before  # nothing written
    json.dumps(got, allow_nan=False)
    assert (got["files"], got["not_asked"], got["excluded"]) == (10, 1, 2)
    old, new = got["old"], got["new"]
    assert old["right"] == 8 and new["right"] == 10
    assert new["over_mid"] == {"files": 10, "right": 10} and old["over_mid"] == {"files": 10, "right": 8}
    assert new["to_sort"]["mid"] == 2 and old["to_sort"]["mid"] == 1
    assert got["changed"] == {"files": 2, "old_right": 0, "new_right": 2, "neither": 0}
    assert old["outliers"]["other_person"] == 2 and new["outliers"]["files"] == 0
    # the scene: 5 + 1 of A's and 5 of B's right, B's faceless one was taken where A's were
    scene = got["scene"]
    assert (scene["all"]["files"], scene["all"]["right"]) == (12, 11)
    assert (scene["faceless"]["files"], scene["faceless"]["right"]) == (2, 1)
    assert scene["all"]["min"] is not None and scene["all"]["over"]["files"] == 12


def test_the_same_content_is_hidden_too_and_a_refused_file_not_asked(env):  # noqa: F811
    ids = build(env)
    env.conn.execute(
        "UPDATE files SET fp='same' WHERE id IN (?, ?)",
        (env.id(PERSON_ROOT, "A\\a0.jpg"), env.id(PERSON_ROOT, "A\\a1.jpg")),
    )
    for i in (2, 3, 4):
        verdict(env, "not_member", ids["A"], f"A\\a{i}.jpg")
    got = compare(env)
    assert got["files"] == 5 + 2 and got["not_asked"] == 4
    env.conn.execute("UPDATE files SET present=0 WHERE rel_path IN ('A\\a2.jpg', 'A\\a3.jpg', 'A\\a4.jpg')")
    got = compare(env)
    assert got["files"] == 5 and got["not_asked"] == 3  # a0 and a1 are one content: nothing else to find A by


def test_merge_candidates_are_counted_for_each_model(env):  # noqa: F811
    for i in range(3):
        env.file(PERSON_ROOT, f"S\\s{i}.jpg", "S")
        env.file(PERSON_ROOT, f"T\\t{i}.jpg", "T")
    env.analyse()
    env.role("", "category")
    s, t = env.person("S", "S"), env.person("T", "T")
    add_new(env, {f"T\\t{i}.jpg": ["S"] for i in range(3)}, {})  # one person to the new model only
    got = compare(env)
    assert got["old"]["pairs"] == {"pairs": 0, "propose": 0} and got["new"]["pairs"] == {"pairs": 1, "propose": 1}
    different(env, s, t)
    assert compare(env)["new"]["pairs"]["pairs"] == 0


def test_nothing_made_yet(env):  # noqa: F811
    env.file(PERSON_ROOT, "A\\a0.jpg", "A")
    env.file(PRE, "p.jpg", "A")
    env.analyse()
    env.role("", "category")
    env.person("A", "A")
    got = compare(env)
    assert (got["files"], got["excluded"]) == (0, 2)
    assert got["scene"]["all"] == {"files": 0, "right": 0, "min": None, "over": None}


def test_cancel(env):  # noqa: F811
    build(env)
    cancel = CancelWatch()
    cancel.cancel()
    with pytest.raises(Cancelled):
        compare(env, cancel)


def test_nearest_other_goes_on_until_another_group_comes():
    v = RNG.standard_normal((300, 16)).astype(np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    group = np.repeat([0, 1, 2], [200, 99, 1])
    v[:200] = v[0] + v[:200] * 0.01  # a long video: its own frames come first
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    rows = np.array([0, 150, 250, 299])
    full = v[rows] @ v.T
    full[group[rows][:, None] == group[None]] = -np.inf
    for passes in ((8,), (8, 64), (8, 1024), ()):
        sims, at = cm.nearest_other(v, group, rows, False, passes=passes)
        assert (at == full.argmax(1)).all() and np.allclose(sims, full.max(1), atol=1e-6)
    sims, at = cm.nearest_other(v, np.zeros(300, np.int64), rows, False)
    assert (at == -1).all() and np.isneginf(sims).all()


def test_content_groups_link_by_either_key():
    got = cm.content_groups(
        {1: ("a", None), 2: ("a", "x"), 3: (None, "x"), 4: ("b", None), 5: (None, None), 6: (None, None)}
    )
    assert got[1] == got[2] == got[3]
    assert len({got[1], got[4], got[5], got[6]}) == 4


def test_lowest_right():
    person = dict.fromkeys(range(10), 1)
    rows = [(1, 0.9), (1, 0.8), (2, 0.7), (1, 0.6), (1, 0.5), (2, 0.5), (2, 0.4)]
    answers = dict(enumerate(rows))
    # 4 of 5 at 0.5 would do, but the wrong one just as alike comes with it: 4 of 6
    assert cm.lowest_right(answers, person, 0.8) == 0.8
    assert cm.lowest_right(answers, person, 0.75) == 0.6
    assert cm.lowest_right(answers, person, 0.1) == 0.4
    assert cm.lowest_right({0: (2, 0.9)}, person, 0.8) is None and cm.lowest_right({}, person, 0.8) is None


def test_the_command_keeps_its_numbers_and_no_names(protocol, tmp_path, data_dir):
    people = tmp_path / "people"
    (people / "ひみつ").mkdir(parents=True)
    (data_dir / "pmm.toml").write_text(
        f"[[roots]]\nname = 'P'\npath = '{people.as_posix()}'\nkind = 'person'\n", encoding="utf-8"
    )
    code, lines, err = run_worker(protocol, "compare-models", "--data-dir", data_dir, "--cpu")
    assert code == 0, err
    (result,) = [x for x in lines if x["t"] == "result"]
    assert result["files"] == 0 and result["old"]["right"] == 0
    conn = sqlite3.connect(data_dir / db.DB_NAME)
    try:
        (summary,) = conn.execute("SELECT summary_json FROM worker_runs WHERE command='compare-models'").fetchone()
    finally:
        conn.close()
    assert json.loads(summary)["scene"]["all"]["files"] == 0 and "ひみつ" not in summary
