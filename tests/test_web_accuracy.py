"""Spec 2026-12-03-lookup-accuracy 4.4: the lookup accuracy on the home page and its own page."""
from __future__ import annotations

import ntpath

import pytest

from pmm.config import Root, Settings, WebSettings
from pmm.db import open_db


@pytest.fixture
def setup(tmp_path, make_web_client):
    person = tmp_path / "人物別"
    pre = tmp_path / "Pre"
    person.mkdir()
    pre.mkdir()
    settings = Settings(roots=(Root("person", str(person), "person"), Root("Pre", str(pre), "unsorted")),
                        data_dir=tmp_path, web=WebSettings(port=8765))
    db = tmp_path / "pmm.sqlite"
    open_db(db).close()
    web = make_web_client(settings, db)
    opened: list[str] = []
    web.client.app.state.open_folder = opened.append
    return web, db, person, opened


def run_row(conn, when, people, files, right, wrong=0):
    conn.execute("INSERT INTO lookup_accuracy_runs(created_at, n_people, n_folders, n_files, n_right, n_wrong, n_none,"
                 " mid, seconds) VALUES (?,?,?,?,?,?,?,0.6,12.0)",
                 (when, people, people, files, right, wrong, files - right - wrong))
    conn.commit()


def test_home_without_runs_shows_nothing(setup):
    web, _, _, _ = setup
    assert "当たり方" not in web.get("/").text


def test_home_shows_the_rate_and_change(setup):
    web, db, _, _ = setup
    conn = open_db(db)
    run_row(conn, "2026-12-01T03:00:00", 1100, 1000, 924)
    run_row(conn, "2026-12-02T03:00:00", 1130, 1000, 918)
    conn.close()
    html = web.get("/").text
    assert "人物さがしの当たり方" in html and "91.8%" in html and "前回から −0.6" in html and "1,130" in html
    assert "acc-warn" not in html


def test_home_first_run_has_no_change(setup):
    web, db, _, _ = setup
    conn = open_db(db)
    run_row(conn, "2026-12-01T03:00:00", 1100, 1000, 924)
    conn.close()
    html = web.get("/").text
    assert "92.4%" in html and "前回から" not in html


def test_home_warns_on_a_drop_of_two(setup):
    web, db, _, _ = setup
    conn = open_db(db)
    run_row(conn, "2026-12-01T03:00:00", 1100, 1000, 924)
    run_row(conn, "2026-12-02T03:00:00", 1130, 1000, 904)
    conn.close()
    html = web.get("/").text
    assert "前回から −2.0" in html and "acc-warn" in html and 'href="/lookup/accuracy"' in html


def test_page_lists_pairs_with_reverse_count_and_kind(setup):
    web, db, _, _ = setup
    conn = open_db(db)
    run_row(conn, "2026-12-02T03:00:00", 3, 30, 27, 2)
    conn.execute("INSERT INTO people_folders(root, rel_dir, n_files, n_faced, n_faceless, est_kind)"
                 " VALUES ('person', 'Bさん', 10, 10, 0, 'multi')")
    conn.executemany("INSERT INTO lookup_accuracy_pairs(a_root, a_dir, b_root, b_dir, n, a_files, best_score)"
                     " VALUES (?,?,?,?,?,?,?)",
                     [("person", "Aさん", "person", "Bさん", 5, 20, 0.81),
                      ("person", "Bさん", "person", "Aさん", 2, 10, 0.70),
                      ("person", "Cさん", "person", "Dさん", 1, 8, 0.65)])
    conn.commit()
    conn.close()
    html = web.get("/lookup/accuracy").text
    assert html.index("Aさん") < html.index("Cさん")  # most first
    assert "逆向きも 2 件" in html and "2人組" in html and "25%" in html
    assert "12月2日" in html and "90.0%" in html  # the history


def test_open_outside_roots_is_refused(setup):
    web, _, _, opened = setup
    assert web.post("/lookup/accuracy/open", json={"root": "person", "dir": "..\\..\\Windows"}).status_code == 400
    assert web.post("/lookup/accuracy/open", json={"root": "nowhere", "dir": "Aさん"}).status_code == 400
    assert opened == []


def test_open_inside_opens(setup):
    web, _, person, opened = setup
    (person / "Aさん").mkdir()  # only folders are opened
    assert web.post("/lookup/accuracy/open", json={"root": "person", "dir": "Aさん"}).status_code == 200
    assert [ntpath.normcase(p) for p in opened] == [ntpath.normcase(str(person / "Aさん"))]


def test_parent_and_subfolder_pairs_are_folded_away(setup):
    web, db, _, _ = setup
    conn = open_db(db)
    run_row(conn, "2026-12-02T03:00:00", 3, 30, 27, 2)
    conn.executemany("INSERT INTO lookup_accuracy_pairs(a_root, a_dir, b_root, b_dir, n, a_files, best_score)"
                     " VALUES (?,?,?,?,?,?,?)",
                     [("person", r"Aさん\写真", "person", "Aさん", 50, 60, 0.9),
                      ("person", "Cさん", "person", "Dさん", 3, 8, 0.65)])
    conn.commit()
    conn.close()
    html = web.get("/lookup/accuracy").text
    main, _, folded = html.partition("<details")
    assert "Cさん" in main and "Aさん" not in main
    assert "親子のフォルダの組 1 組" in folded and r"Aさん\写真" in folded


def test_home_change_matches_the_shown_rates(setup):
    web, db, _, _ = setup
    conn = open_db(db)
    run_row(conn, "2026-12-01T03:00:00", 1100, 1000, 924)  # 92.4
    run_row(conn, "2026-12-02T03:00:00", 1100, 10000, 9175)  # 91.75, shown 91.8: the change shown is -0.6, not -0.7
    conn.close()
    html = web.get("/").text
    assert "91.8%" in html and "前回から −0.6" in html


def test_nested_section_says_how_many_are_not_shown(setup, monkeypatch):
    import pmm.web.routes_accuracy as ra

    monkeypatch.setattr(ra, "PAIRS_SHOWN", 1)
    web, db, _, _ = setup
    conn = open_db(db)
    run_row(conn, "2026-12-02T03:00:00", 3, 30, 27, 2)
    conn.executemany("INSERT INTO lookup_accuracy_pairs(a_root, a_dir, b_root, b_dir, n, a_files, best_score)"
                     " VALUES (?,?,?,?,?,?,?)",
                     [("person", r"Aさん\写真", "person", "Aさん", 5, 9, 0.9),
                      ("person", r"Bさん\写真", "person", "Bさん", 4, 9, 0.9)])
    conn.commit()
    conn.close()
    folded = web.get("/lookup/accuracy").text.partition("<details")[2]
    assert "親子のフォルダの組 2 組" in folded and "ほか 1 組" in folded


def test_open_only_opens_folders(setup):
    """A file inside the roots would be launched by explorer.exe: only folders are opened."""
    web, _, person, opened = setup
    (person / "run.bat").write_text("echo hi")
    assert web.post("/lookup/accuracy/open", json={"root": "person", "dir": "run.bat"}).status_code == 400
    assert opened == []
