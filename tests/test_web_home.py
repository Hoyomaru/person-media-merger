from fastapi.testclient import TestClient

from pmm.config import Settings, WebSettings
from pmm.db import open_db
from pmm.web.app import create_app

TOKEN = "tok-home-0123456789abcdefghijklmnopqrstuvwxyz"
H = {"Host": "127.0.0.1:8765"}


def make_client(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    settings = Settings(roots=(), data_dir=tmp_path, web=WebSettings(port=8765))
    db = tmp_path / "pmm.sqlite"
    open_db(db).close()
    app = create_app(settings, lambda: open_db(db, any_thread=True), TOKEN)
    c = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)
    assert c.get("/open", params={"t": TOKEN}, headers=H).status_code == 303
    return c, db


def _group(conn, kind, roles, status="open"):
    gid = conn.execute("INSERT INTO dup_groups(kind, status) VALUES (?, ?)", (kind, status)).lastrowid
    for role in roles:
        fid = conn.execute(
            "INSERT INTO files(root, rel_path, kind, size, analysis_state, present) VALUES ('r', ?, 'image', 100, 'done', 1)",
            (f"{gid}-{role}-{conn.total_changes}.jpg",)).lastrowid
        conn.execute("INSERT INTO dup_members(group_id, file_id, role, detail) VALUES (?,?,?,'{}')", (gid, fid, role))
    return gid


def _seed(db):
    conn = open_db(db)
    for _ in range(2):
        _group(conn, "exact", ["keep", "retreat"])
    for _ in range(3):
        _group(conn, "visual", ["keep", "retreat"])
    _group(conn, "partial", ["undecided", "undecided"])
    _group(conn, "visual", ["keep", "retreat"], status="decided")
    conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('dup_retreat', '2026-11-01T10:00:00', 'done')")
    conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('dup_retreat', '2026-11-02T10:00:00', 'undone')")
    conn.commit()
    conn.close()


def test_home_ledger_lists_batches_with_undo_for_done(tmp_path):
    c, db = make_client(tmp_path)
    _seed(db)
    body = c.get("/", headers=H).text
    assert "11月1日" in body and "11月2日" in body
    assert body.count('data-ledger="done"') == 1 and body.count('data-ledger="undone"') == 1
    assert "元に戻す" in body and "元に戻した" in body  # one vocabulary with history (batch_state)


def test_home_empty_and_escaping(tmp_path):
    c, db = make_client(tmp_path / "a")
    conn = open_db(db)
    conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('dup_retreat', '<script>x</script>', 'done')")
    conn.commit()
    conn.close()
    assert "<script>x</script>" not in c.get("/", headers=H).text
    c2, _ = make_client(tmp_path / "b")
    body = c2.get("/", headers=H).text
    assert "まだファイルを読み込んでいません" in body and "メニュー" in body and 'id="next"' not in body


def test_sidebar_counts_only_decided_groups_not_moved_yet(tmp_path):
    import re
    c, db = make_client(tmp_path)
    conn = open_db(db)
    g_moved = _group(conn, "exact", ["keep", "retreat"], status="decided")
    _group(conn, "exact", ["keep", "retreat"], status="decided")
    b = conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('dup_retreat', 'x', 'done')").lastrowid
    fid = conn.execute("SELECT file_id FROM dup_members WHERE group_id=? AND role='retreat'", (g_moved,)).fetchone()[0]
    conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state, updated_at) VALUES (?,1,?,'s','d','done','x')",
                 (b, fid))
    conn.commit()
    conn.close()
    html = c.get("/", headers=H).text
    assert re.search(r'移動<span class="count" data-nav="unmoved">1</span>', html)
    assert '未移動 <span data-nav="unmoved-n">1</span> 組' in html
    conn = open_db(db)
    conn.execute("UPDATE dup_groups SET status='dismissed' WHERE id!=?", (g_moved,))
    conn.commit()
    conn.close()
    html = c.get("/", headers=H).text
    assert 'data-nav="unmoved"' not in html and "未移動" not in html.split("<main")[0]


# spec 2026-11-23-next-step 5.3: the next step and the five stages


def _home_with(monkeypatch, tmp_path, counts):
    import pmm.web.home_steps as hs

    monkeypatch.setattr(hs, "full_counts", lambda conn, settings, nav=None: counts)
    c, _ = make_client(tmp_path)
    return c.get("/", headers=H).text


def test_home_shows_the_next_step_and_progress(monkeypatch, tmp_path):
    from pmm.next_step import Counts

    html = _home_with(monkeypatch, tmp_path, Counts(files=9, dups_open=7, dups_unmoved=2))
    assert 'id="next" href="/dups?lane=normal"' in html and "決まっていない重複が 7 組あります" in html
    assert html.count('class="stage') == 4 and html.count("いまここ") == 1 and "重複を退避" in html
    html = _home_with(monkeypatch, tmp_path, Counts(files=9, pre_files=1766, dups_open=7))
    assert "Pre に 1,766 件" in html and "「人物さがしの窓を開く（別の窓）」" in html and ">6</b>" in html
    assert "確認を再開" not in html and 'id="resume"' not in html


def test_home_names_the_menu_number_for_a_command(monkeypatch, tmp_path):
    from pmm.next_step import Counts

    html = _home_with(monkeypatch, tmp_path, Counts(files=9, lookup_due="none"))
    assert "「人物さがしを作り直す」" in html and "メニュー（menu.cmd）で <b" in html and ">7</b>" in html
    assert 'id="next"' not in html  # nothing to open: the step is a command


def test_home_links_the_emptied_folders_page(tmp_path):
    c, _ = make_client(tmp_path)
    assert 'href="/moves/empty-folders"' in c.get("/", headers=H).text


def test_full_counts_follow_an_answer(tmp_path):  # Review Focus 5
    from pmm.people.pre import build_pre
    from pmm.people.pre_decisions import record_pre
    from pmm.web.home_steps import full_counts
    from tests.structure_fixtures import NOW, StructureEnv

    env = StructureEnv(tmp_path)
    try:
        env.folder("unsorted", "X", [1] * 3)
        env.folder("unsorted", "Y", [2] * 2)
        build_pre(env.conn, env.settings, env.face_store, now=lambda: NOW)
        assert full_counts(env.conn, env.settings).pre_groups == 2
        qid, anchor = env.conn.execute("SELECT id, anchor_file_id FROM pre_questions ORDER BY n_files DESC").fetchone()
        files = [r[0] for r in env.conn.execute("SELECT f.file_id FROM pre_candidate_files f JOIN pre_candidates c"
                                                " ON c.id=f.candidate_id WHERE c.question_id=?", (qid,))]
        record_pre(env.conn, files, [], anchor, NOW)
        assert full_counts(env.conn, env.settings).pre_groups == 1
    finally:
        env.face_store.close()


def test_home_shows_no_names(tmp_path, make_web_client):
    from pmm.people.pre import build_pre
    from tests.structure_fixtures import NOW, StructureEnv

    env = StructureEnv(tmp_path)
    try:
        env.folder("unsorted", "secret_folder", [1] * 3)
        build_pre(env.conn, env.settings, env.face_store, now=lambda: NOW)
        web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")
        html = web.get("/").text
        block = html.split('class="home"', 1)[1].split("<h2>移動</h2>", 1)[0]
        assert "secret" not in block and 'class="stage' in block
    finally:
        env.face_store.close()


def test_home_reuses_the_sidebar_counts(monkeypatch, tmp_path):  # spec 5.4: the home page counts each thing once
    import pmm.move.planner as planner
    import pmm.web.lanes as lanes

    c, db = make_client(tmp_path)
    _seed(db)
    calls = []
    real_lanes, real_unmoved = lanes.lane_counts, planner.unmoved_retreats
    monkeypatch.setattr(lanes, "lane_counts", lambda conn: calls.append("lanes") or real_lanes(conn))
    monkeypatch.setattr(planner, "unmoved_retreats", lambda conn: calls.append("unmoved") or real_unmoved(conn))
    assert c.get("/", headers=H).status_code == 200
    assert calls == []


def test_remembered_counts_follow_a_folder_check(monkeypatch, tmp_path):  # final review, Important 1
    import pmm.web.home_steps as hs
    from tests.structure_fixtures import NOW, StructureEnv

    env = StructureEnv(tmp_path)
    try:
        env.folder("unsorted", "X", [1] * 2 + [None])
        calls = []
        real = hs._pre_counts
        monkeypatch.setattr(hs, "_pre_counts", lambda *a: calls.append(1) or real(*a))
        hs.full_counts(env.conn, env.settings)
        hs.full_counts(env.conn, env.settings)
        assert len(calls) == 1  # remembered
        env.conn.execute("INSERT INTO pre_folder_checks(root, rel_dir, anchor_file_id, decided_at) VALUES ('unsorted', 'X', 1, ?)",
                         (NOW,))
        env.conn.commit()
        hs.full_counts(env.conn, env.settings)
        assert len(calls) == 2  # a faceless answer (or its undo) alone counts again
    finally:
        env.face_store.close()
