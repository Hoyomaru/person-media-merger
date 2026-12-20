"""The switch of the face model (models plan 3.22): folder-stats and match-people read the vectors of meta.face_model and no
others, and leave the owner's decisions as they are. Made-up files with made-up vectors of both models."""

import pytest
from pmm_worker import db, folder_stats
from pmm_worker.cancel import CancelWatch
from pmm_worker.errors import WorkerError
from pmm_worker.people.faces import face_kind, load_faces, open_store
from test_compare_models import add_new
from test_match_people import PERSON_ROOT, PRE, Env, env  # noqa: F401 - env is a fixture

ALL = frozenset({"pre", "pairs", "outliers"})


def build(e: Env) -> dict[str, int]:
    """A and B. The old model sees B in p.jpg and in A's odd.jpg, the new one A in both. late.jpg and B's late.jpg have
    the old model's vectors only."""
    for i in range(4):
        e.file(PERSON_ROOT, f"A\\{i}.jpg", "A")
        e.file(PERSON_ROOT, f"B\\{i}.jpg", "B")
    e.file(PERSON_ROOT, "A\\odd.jpg", "B")
    e.file(PERSON_ROOT, "B\\late.jpg", "B")
    e.file(PRE, "p.jpg", "B")
    e.file(PRE, "late.jpg", "B")
    e.analyse()
    e.role("", "category")
    ids = {n: e.person(n, n) for n in "AB"}
    add_new(e, {"p.jpg": ["A"], "A\\odd.jpg": ["A"]}, {}, {"late.jpg", "B\\late.jpg"})
    return ids


def faces_used(e: Env) -> set[int]:
    """Every face the candidates, the representatives, the pairs and the folders' covers point at."""
    sql = (
        "SELECT q_face_id FROM match_candidates UNION SELECT ref_face_id FROM match_candidates"
        " UNION SELECT face_id FROM person_reps UNION SELECT a_face_id FROM person_pairs"
        " UNION SELECT b_face_id FROM person_pairs"
        " UNION SELECT j.value FROM folders, json_each(folders.top_face_ids) j"
    )
    return {r[0] for r in e.conn.execute(sql) if r[0] is not None}


def remake(e: Env) -> None:
    folder_stats.folder_stats(e.conn, e.settings, e.data_dir, e.out.emit, CancelWatch())
    e.run(ALL)


def test_after_the_switch_only_the_new_vectors_make_the_candidates(env):  # noqa: F811
    ids = build(env)
    late = {r[0] for r in env.conn.execute("SELECT id FROM faces WHERE id NOT IN (SELECT face_id FROM face_vecs)")}
    assert len(late) == 2
    remake(env)
    assert env.persons_of(PRE, "p.jpg")[0] == env.persons_of(PRE, "late.jpg")[0] == ids["B"]
    odd = env.id(PERSON_ROOT, "A\\odd.jpg")
    assert (odd, "other_person") in env.conn.execute("SELECT file_id, reason FROM member_outliers").fetchall()

    db.set_made_face_model(env.conn, "face_kprpe")
    # without the old model's shards: nothing reads them any more
    for p in (env.data_dir / "features" / "face").glob("*.f16"):
        p.unlink()
    remake(env)
    assert env.persons_of(PRE, "p.jpg")[0] == ids["A"] and env.cands(PRE, "p.jpg")[0][2] > 0.6
    assert env.persons_of(PRE, "late.jpg") == []  # nothing to compare it by, rather than a wrong answer
    assert env.conn.execute("SELECT COUNT(*) FROM member_outliers").fetchone() == (0,)
    used = faces_used(env)
    assert used and not used & late


def test_what_the_owner_decided_stays(env):  # noqa: F811
    ids = build(env)
    env.conn.execute("UPDATE folders SET role_source='owner' WHERE rel_dir='A'")
    (face,) = env.conn.execute("SELECT id FROM faces WHERE file_id=?", (env.id(PERSON_ROOT, "A\\2.jpg"),)).fetchone()
    env.conn.execute("UPDATE persons SET cover_face_id=? WHERE id=?", (face, ids["A"]))
    env.conn.execute(
        "INSERT INTO verdicts (kind, a_person, file_id, decided_at) VALUES ('not_member', ?, ?, 't')",
        (ids["A"], env.id(PRE, "p.jpg")),
    )

    def owners() -> list:
        return [
            env.conn.execute(sql).fetchall()
            for sql in (
                "SELECT * FROM persons",
                "SELECT * FROM verdicts",
                "SELECT id, role, needs_check, person_id, is_primary FROM folders WHERE role_source='owner'",
            )
        ]

    remake(env)
    before = owners()
    db.set_made_face_model(env.conn, "face_kprpe")
    remake(env)
    assert owners() == before
    assert ids["A"] not in env.persons_of(PRE, "p.jpg")  # the decision holds with the new model too


def test_the_vectors_are_those_of_the_store_and_the_model_is_known(env):  # noqa: F811
    build(env)
    assert face_kind(env.conn) == "face"
    fid = env.id(PRE, "p.jpg")
    got = []
    for kind in ("face", "face_kprpe"):
        with open_store(env.conn, env.data_dir, kind) as store:
            got.append(load_faces(env.conn, store, env.settings.faces, [fid]))
    assert got[0].face_ids.tolist() == got[1].face_ids.tolist() and abs(float(got[0].vecs[0] @ got[1].vecs[0])) < 0.5
    db.set_made_face_model(env.conn, "face_kprpe")
    assert face_kind(env.conn) == "face_kprpe"
    db.set_made_face_model(env.conn, "other")
    with pytest.raises(WorkerError):
        face_kind(env.conn)
