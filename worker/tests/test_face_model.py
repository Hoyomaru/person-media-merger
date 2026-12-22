"""Whose face vectors are compared: KPRPE's (face_vecs) only. A face without one is no use, and a database left at an
older face model is refused."""

import pytest
from pmm_worker import folder_stats
from pmm_worker.cancel import CancelWatch
from pmm_worker.errors import WorkerError
from pmm_worker.people.faces import face_kind
from test_match_people import PERSON_ROOT, PRE, Env, env  # noqa: F401 - env is a fixture

ALL = frozenset({"pre", "pairs", "outliers"})


def build(e: Env) -> dict[str, int]:
    for i in range(4):
        e.file(PERSON_ROOT, f"A\\{i}.jpg", "A")
        e.file(PERSON_ROOT, f"B\\{i}.jpg", "B")
    e.file(PRE, "p.jpg", "B")
    e.file(PRE, "late.jpg", "B")
    e.analyse()
    e.role("", "category")
    return {n: e.person(n, n) for n in "AB"}


def test_a_face_without_a_vector_is_no_use(env):  # noqa: F811
    ids = build(env)
    late = env.id(PRE, "late.jpg")
    env.conn.execute("DELETE FROM face_vecs WHERE face_id IN (SELECT id FROM faces WHERE file_id=?)", (late,))
    env.run(ALL)
    assert env.persons_of(PRE, "p.jpg")[0] == ids["B"]
    assert env.persons_of(PRE, "late.jpg") == []  # nothing to compare it by, rather than a wrong answer


def test_a_database_of_the_older_face_model_is_refused(env):  # noqa: F811
    build(env)
    assert face_kind(env.conn) == "face_kprpe"
    for model in ("buffalo_l", "other"):
        env.conn.execute("UPDATE meta SET value=? WHERE key='face_model'", (model,))
        with pytest.raises(WorkerError):
            env.run(ALL)
        with pytest.raises(WorkerError):
            folder_stats.folder_stats(env.conn, env.settings, env.data_dir, env.out.emit, CancelWatch())
    assert env.conn.execute("SELECT COUNT(*) FROM match_candidates").fetchone() == (0,)
