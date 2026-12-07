"""Spec 2026-11-27-pre-by-person 4.4: the lookup index is remembered until what it is read from changes."""
from __future__ import annotations

import pytest

from pmm.web import lookup_cache
from tests.test_move import Env


@pytest.fixture
def env(tmp_path):
    lookup_cache.forget()
    e = Env(tmp_path)
    yield e
    e.conn.close()
    lookup_cache.forget()


class Loader:
    def __init__(self):
        self.calls = 0

    def __call__(self, settings):
        self.calls += 1
        return object()


def test_same_signature_reuses_the_index(env):
    load = Loader()
    a = lookup_cache.get_index(env.conn, env.settings, load)
    assert lookup_cache.get_index(env.conn, env.settings, load) is a and load.calls == 1


def test_lookup_run_rebuilds(env):
    load = Loader()
    lookup_cache.get_index(env.conn, env.settings, load)
    env.conn.execute("INSERT INTO lookup_runs(created_at, settings_json, stats_json) VALUES ('x','{}','{}')")
    env.conn.commit()
    lookup_cache.get_index(env.conn, env.settings, load)
    assert load.calls == 2


def test_files_moved_or_added_rebuild(env):
    load = Loader()
    fid = env.add("unsorted", "a\\1.jpg", b"one")
    lookup_cache.get_index(env.conn, env.settings, load)
    env.conn.execute("UPDATE files SET root='person', rel_path='P\\1.jpg' WHERE id=?", (fid,))  # pmm scan relocates
    env.conn.commit()
    lookup_cache.get_index(env.conn, env.settings, load)
    env.add("unsorted", "a\\2.jpg", b"two")
    lookup_cache.get_index(env.conn, env.settings, load)
    assert load.calls == 3


def test_move_and_undo_rebuild(env):
    load = Loader()
    lookup_cache.get_index(env.conn, env.settings, load)
    env.conn.execute("INSERT INTO batches(kind, state, created_at) VALUES ('person_move', 'done', 'x')")
    env.conn.commit()
    lookup_cache.get_index(env.conn, env.settings, load)
    env.conn.execute("UPDATE batches SET state='undone'")
    env.conn.commit()
    lookup_cache.get_index(env.conn, env.settings, load)
    assert load.calls == 3
