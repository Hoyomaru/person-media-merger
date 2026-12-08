"""Serve the review app on generated demo media only (no real data), for design work and scripts/ui_check.py.

    .venv\\Scripts\\python.exe scripts\\ui_demo.py [--dir <empty work folder>] [--port 8791] [--real-search MODELS]

The search screen uses a fake face model (demo faces have no pictures behind them): any picture shows the faces
of two demo people; a nearly black picture has no face; a nearly white one shows a face nobody in the demo has.
<dir>\\検索の見本\\同じファイル.jpg is the same file as one demo photo. --real-search <models folder> loads the
real InsightFace model instead (it finds real faces, which match nobody in the demo).

The folder is wiped and filled with fake roots, a database and coloured thumbnails on every start.
Open http://127.0.0.1:<port>/open?t=demo-token in a browser.

--no-tags leaves out the made-up feature-tag run (to see the "tags not computed yet" notices).
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))  # this checkout's code first

import cv2
import numpy as np
import uvicorn

from pmm.analysis.thumbs import thumb_path
from pmm.fs.fingerprint import full_hash
from pmm.config import PeopleSettings, Root, WebSettings, default_settings
from pmm.db import open_db
from pmm.web.app import create_app

TOKEN = "demo-token"


def build(base: Path, port: int, tags: bool = True):
    if base.exists():
        if any(base.iterdir()) and not (base / ".pmm-ui-demo").exists():
            raise SystemExit(f"{base} is not empty and not a demo folder; refusing to wipe it")
        shutil.rmtree(base)
    base.mkdir(parents=True)
    (base / ".pmm-ui-demo").write_text("demo folder for scripts/ui_demo.py\n", encoding="utf-8")
    roots = []
    for name, kind in (("人物", "person"), ("ジャンル別", "genre"), ("未整理", "unsorted")):
        (base / name).mkdir()
        roots.append(Root(name, str(base / name), kind))
    (base / "新しい構成").mkdir()
    settings = replace(default_settings(roots), data_dir=base / "data", web=WebSettings(port=port),
                       people=replace(PeopleSettings(), target_dir=str(base / "新しい構成")))
    conn = open_db(settings.data_dir / "pmm.sqlite")

    shapes = {}  # file id -> (width, height) of its thumbnail, from the file's own size

    def thumb(fid, hue):
        w, h0 = shapes.get(fid, (480, 300))
        h = np.zeros((h0, w, 3), np.uint8)
        h[..., 0] = hue
        h[..., 1] = np.linspace(60, 220, w, dtype=np.uint8)[None, :]
        h[..., 2] = np.linspace(230, 90, h0, dtype=np.uint8)[:, None]
        bgr = cv2.cvtColor(h, cv2.COLOR_HSV2BGR)
        cv2.circle(bgr, (w // 2, h0 // 2), min(w, h0) // 4, (240, 240, 240), -1)
        p = thumb_path(settings.data_dir, fid)
        p.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(p), bgr)

    def add(root, rel, size, w=1920, h=1080, mtime=1, kind="image", dur=None):
        if h > w:  # portrait: a portrait thumbnail (long side 300), so tall photos are tried on every screen
            shapes[conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM files").fetchone()[0]] = (round(300 * w / h), 300)
        return conn.execute(
            "INSERT INTO files(root, rel_path, kind, size, width, height, mtime_ns, duration) VALUES (?,?,?,?,?,?,?,?)",
            (root, rel, kind, size, w, h, mtime, dur),
        ).lastrowid

    def group(kind, members, hue, details=None, status="open"):
        gid = conn.execute("INSERT INTO dup_groups(kind, status) VALUES (?, ?)", (kind, status)).lastrowid
        for i, (fid, role) in enumerate(members):
            thumb(fid, (hue + i * 7) % 180)
            conn.execute("INSERT INTO dup_members(group_id, file_id, role, detail) VALUES (?,?,?,?)",
                         (gid, fid, role, json.dumps((details or {}).get(i, {}))))

    group("exact", [(add("人物", "山田/IMG_0001.jpg", 2_400_000), "keep"),
                    (add("未整理", "2019/IMG_0001.jpg", 2_400_000), "retreat")], 20)
    group("exact", [(add("人物", "山田/a/IMG_0002.jpg", 1_900_000, mtime=5), "retreat"),
                    (add("人物", "山田/b/IMG_0002.jpg", 1_900_000, mtime=2), "keep")], 100)
    group("exact", [(add("ジャンル別", "海/x.jpg", 900_000), "keep"),
                    (add("ジャンル別", "海/y.jpg", 900_000), "retreat"),
                    (add("ジャンル別", "海/z.jpg", 900_000), "retreat")], 150)
    group("visual", [(add("人物", "佐藤/big.jpg", 3_000_000, 4000, 3000), "keep"),
                     (add("未整理", "small.jpg", 400_000, 1200, 900), "retreat")], 60)
    group("visual", [(add("人物", "田中/2020/DSC_1043.JPG", 4_100_000, 3840, 2160), "retreat"),
                     (add("ジャンル別", "旅行/DSC_1043.jpg", 2_000_000, 1920, 1080), "keep")], 120,
          {0: {"effective_pixels": 1920 * 1080}})
    group("visual", [(add("未整理", f"dump/IMG_{i:04d}.jpg", 800_000 + i * 1000), "keep" if i == 0 else "retreat")
                     for i in range(6)], 30, status="decided")
    group("video", [(add("人物", "鈴木/clip_2018_0712.mp4", 180_000_000, kind="video", dur=184.2), "keep"),
                    (add("未整理", "old/clip.mp4", 960_000_000, kind="video", dur=184.0), "retreat")], 90,
          {1: {"bitrate_ratio": 6.2}})
    group("partial", [(add("人物", "鈴木/full.mp4", 400_000_000, kind="video", dur=620.0), "undecided"),
                      (add("ジャンル別", "ダンス/cut.mp4", 90_000_000, kind="video", dur=142.0), "undecided")], 140)
    for i in range(5):
        group("exact", [(add("人物", f"x/{i}.jpg", 100_000), "keep"), (add("未整理", f"x/{i}.jpg", 100_000), "retreat")],
              i * 30, status="decided")

    # more of each lane, so every screen has something to show
    for i in range(3):
        group("visual", [(add("人物", f"高橋/2021/IMG_{3000 + i}.jpg", 3_600_000, 4032, 3024), "keep"),
                         (add("未整理", f"スマホ書き出し/IMG_{3000 + i}.jpg", 900_000, 1600, 1200), "retreat"),
                         (add("ジャンル別", f"風景/line_{i}.jpg", 400_000, 1280, 960), "retreat")], 10 + i * 40)
    group("video", [(add("人物", "伊藤/2020 運動会/VID_1015.mp4", 772_000_000, 1920, 1080, kind="video", dur=754.0), "keep"),
                    (add("ジャンル別", "行事/運動会_圧縮.mp4", 104_000_000, 1280, 720, kind="video", dur=754.0), "retreat")], 70)
    group("visual", [(add("未整理", f"連写/IMG_{5000 + i}.jpg", 1_200_000 + i * 3000, 3000, 2000), "undecided")
                     for i in range(22)], 45)  # over the oversize limit: no suggestion, one by one
    # portrait photos, alone and next to a landscape crop of the same picture
    group("visual", [(add("人物", "加藤/2019/IMG_2201.jpg", 30_200, 280, 408), "keep"),
                     (add("未整理", "スマホ/IMG_2201.jpg", 23_900, 280, 408), "retreat")], 5)
    group("visual", [(add("人物", "加藤/2019/IMG_2202.jpg", 2_900_000, 3024, 4032), "keep"),
                     (add("ジャンル別", "顔/IMG_2202.jpg", 900_000, 1600, 1200), "retreat"),
                     (add("未整理", "スマホ/IMG_2202.jpg", 1_100_000, 1512, 2016), "retreat")], 170)
    # a long run of ordinary pairs, so the list view has more than one page (30 groups a page)
    for i in range(35):
        group("visual", [(add("人物", f"小林/2023/IMG_{8000 + i}.jpg", 2_800_000 + i * 1000, 4000, 3000), "keep"),
                         (add("未整理", f"共有/IMG_{8000 + i}.jpg", 700_000 + i * 1000, 2000, 1500), "retreat")], (i * 23) % 180)
    img = add("人物", "渡辺/切り抜き/frame_0042.jpg", 380_000, 1280, 720)
    vid = add("人物", "渡辺/旅行.mp4", 640_000_000, 1920, 1080, kind="video", dur=1312.0)
    gid = conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('framegrab', 'open')").lastrowid
    for fid, role, hue in ((img, "retreat", 5), (vid, "keep", 12)):
        thumb(fid, hue)
        conn.execute("INSERT INTO dup_members(group_id, file_id, role, detail) VALUES (?,?,?,?)", (gid, fid, role, json.dumps(
            {"image_width": 1280, "image_height": 720, "video_width": 1920, "video_height": 1080} if fid == img else {})))
    mid = conn.execute(
        "INSERT INTO framegrab_matches(image_id,video_id,pts,ncc,inliers,scale,not_grab,frame_thumb,group_id) "
        "VALUES (?,?,?,?,?,?,?,?,?)", (img, vid, 512.4, 0.962, 120, 0.67, 0, "demo", gid)).lastrowid
    fg = settings.data_dir / "thumbs" / "framegrab" / f"{mid}.jpg"
    fg.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(thumb_path(settings.data_dir, img), fg)

    # real demo files (generated bytes) for one decided group, so the move preview has rows to plan
    def real(root, rel, data):
        p = base / root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return conn.execute("INSERT INTO files(root, rel_path, kind, size, width, height, mtime_ns, fp) VALUES "
                            "(?,?,'image',?,1920,1080,?,?)", (root, rel, len(data), p.stat().st_mtime_ns, full_hash(str(p)))).lastrowid
    for i in range(3):
        data = bytes([i + 1]) * (200_000 + i * 50_000)
        group("exact", [(real("人物", f"中村/2022/IMG_{7000 + i}.jpg", data), "keep"),
                        (real("未整理", f"カメラ取り込み/IMG_{7000 + i}.jpg", data), "retreat")], 160 - i * 20, status="decided")

    # move records: a finished batch, an undone test run and one that stopped part way
    for created, state, n_done, n_planned in (("2026-11-10T21:04:00", "done", 4, 0), ("2026-11-08T10:30:00", "undone", 0, 0),
                                              ("2026-11-11T22:15:00", "running", 2, 3)):
        bid = conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('dup_retreat', ?, ?)", (created, state)).lastrowid
        ops = ["done"] * n_done + ["planned"] * n_planned + (["undone"] * 2 if state == "undone" else [])
        for seq, st in enumerate(ops):
            fid = add("未整理", f"記録/{bid}/{seq}.jpg", 500_000)
            conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state) VALUES (?,?,?,?,?,?)",
                         (bid, seq, fid, str(base / "未整理" / "記録" / str(bid) / f"{seq}.jpg"),
                          str(base / "未整理" / settings.move.retreat_dup_dirname / "記録" / str(bid) / f"{seq}.jpg"), st))
    conn.commit()
    people_demo(conn, settings, tags)
    conn.close()
    return settings


def people_demo(conn, settings, tags: bool = True) -> None:
    """Stage 1b: made-up people (face features near one centre per person) in folders across the three roots,
    with thumbnails that show a light face shape where the face box is, then `pmm people` on them."""
    from pmm.analysis.store import FeatureStore
    from pmm.people.build import build as build_people

    rng = np.random.default_rng(42)
    centres = {}

    def vec(person):
        if person not in centres:
            c = np.random.default_rng(1000 + person).standard_normal(512)
            centres[person] = c / np.linalg.norm(c)
        step = rng.standard_normal(512)
        v = centres[person] + 0.6 * step / np.linalg.norm(step)
        return (v / np.linalg.norm(v)).astype(np.float32)

    store = FeatureStore(conn, settings.data_dir / "features" / "face", "face", 512)
    hues = {1: 10, 2: 40, 3: 70, 4: 100, 5: 130, 6: 160}
    n = [0]

    def media(root, folder, person):
        n[0] += 1
        fid = conn.execute(
            "INSERT INTO files(root, rel_path, kind, size, width, height, mtime_ns, fp, analysis_state)"
            " VALUES (?,?,'image',?,1000,800,1,?, 'done')",
            (root, f"{folder}/IMG_{5000 + n[0]}.jpg", 1_500_000 + n[0] * 1000, f"people-demo-{n[0]}"),
        ).lastrowid
        hsv = np.zeros((205, 256, 3), np.uint8)
        hsv[..., 0] = hues.get(person, 0) if person else 0
        hsv[..., 1] = 40 if person is None else 90
        hsv[..., 2] = np.linspace(150, 70, 205, dtype=np.uint8)[:, None]
        bgr = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
        if person:
            cv2.ellipse(bgr, (90, 84), (34, 44), 0, 0, 360, (200, 210, 225), -1)  # the face box below, scaled
            cv2.circle(bgr, (78, 76), 4, (60, 60, 60), -1)
            cv2.circle(bgr, (102, 76), 4, (60, 60, 60), -1)
            fr = conn.execute("INSERT INTO frames(file_id, idx, pts) VALUES (?, 0, 0)", (fid,)).lastrowid
            (shard, row), = store.append(vec(person)[None, :])
            store.commit()
            conn.execute(
                "INSERT INTO faces(file_id, frame_id, x1, y1, x2, y2, det_score, face_px, blur, yaw, pitch, roll,"
                " emb_shard, emb_row) VALUES (?,?,220,160,480,500,0.9,260,120,0,0,0,?,?)", (fid, fr, shard, row))
        p = thumb_path(settings.data_dir, fid)
        p.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(p), bgr)

    plan = [
        ("人物", "佐藤", [1] * 6 + [None] * 2), ("人物", "取り込み_0412", [1] * 4 + [None]), ("人物", "佐藤_2", [1] * 3),
        ("人物", "田中", [2] * 6 + [3]), ("人物", "鈴木", [3] * 5), ("ジャンル別", "まとめ", [1, 2, 3, 4]),
        ("ジャンル別", "ダンス", [5, 3]), ("人物", "高橋", [4] * 7 + [5, 6, 2]), ("人物", "少ない", [6, 6, None]),
        ("人物", "伊藤", [6] * 5), ("人物", "渡辺", [5] * 4), ("ジャンル別", "顔なし", [None] * 3),
    ]
    for root, folder, people in plan:
        for person in people:
            media(root, folder, person)
    conn.commit()
    build_people(conn, settings, store, use_gpu=False, note=lambda s: None)
    waiting = structure_demo(conn, settings, store)
    updates_demo(conn, settings, store, media)
    pre_demo(conn, settings, store, media)
    main_pending_demo(conn, waiting)  # after the last refresh, which works main_pending out again
    if tags:
        tags_demo(conn, settings)
    store.close()
    people_demo.vec = vec  # the fake search model uses the demo people's faces


def structure_demo(conn, settings, store) -> list[int]:
    """Stage 1c: three categories, some people put in them; returns the two people of the file that waits for its
    main people (main_pending_demo)."""
    from pmm.structure.members import refresh
    from pmm.structure.persons import assign_keys, set_memo
    from pmm.structure.tree import create

    top = create(conn, "グループA", None)
    sub = create(conn, "ソロ", top)
    create(conn, "グループB", None)
    ids = assign_keys(conn, [("人物", "鈴木"), ("人物", "伊藤")], sub, "2026-11-15T10:00:00")
    set_memo(conn, ids[0], "黒髪_ロング")
    refresh(conn, store, settings)
    conn.commit()
    return ids


def main_pending_demo(conn, ids: list[int]) -> None:
    """One file waiting for its main people (the two people of structure_demo, the first one larger)."""
    files = [r[0] for r in conn.execute("SELECT id FROM files WHERE rel_path LIKE 'まとめ/%' ORDER BY id LIMIT 1")]
    if files and len(ids) == 2:
        conn.execute("INSERT OR REPLACE INTO main_pending(file_id, persons, ratios, suggested) VALUES (?,?,?,?)",
                     (files[0], f"{ids[0]},{ids[1]}", f'{{"{ids[0]}": 1.0, "{ids[1]}": 0.56}}', f"{ids[0]},{ids[1]}"))
    conn.commit()


# made-up tags: (look tag id, probability) and (scene tag id, share of the files); profiles are dealt out in turn
TAG_PROFILES = [
    ([("hair_blonde", .82), ("hair_long", .74), ("face_glasses", .66), ("age_young", .58), ("style_ponytail", .52),
      ("style_bangs", .5), ("face_hat", .4)],
     [("place_outdoor", .7), ("wear_casual", .6), ("place_beach", .4), ("shot_selfie", .35), ("place_city", .3)]),
    ([("hair_black", .9), ("hair_short", .7), ("face_glasses", .6)], [("place_indoor", .8), ("wear_suit", .4)]),
    ([("hair_brown", .7), ("hair_medium", .62), ("face_hat", .55), ("age_middle", .5)],
     [("place_outdoor", .5), ("place_pool", .3)]),
    ([("hair_black", .8), ("hair_long", .6), ("age_young", .7)], [("place_indoor", .6), ("place_outdoor", .3)]),
]


def tags_demo(conn, settings) -> None:
    """Stage 1c-2: one made-up `pmm tags` run and made-up tags for every numbered person and every person without a
    number (the profiles above, in turn). 鈴木 (P00001, already moved) has name tags decided long ago that differ from
    the live ones; 伊藤 has a tag the owner took away."""
    import json

    from pmm.structure.persons import candidates
    from pmm.tags.vocab import load_vocab

    vocab = {t.id: t for t in load_vocab(settings.tags.vocab_file).tags}
    conn.execute("INSERT INTO tag_runs(created_at, model, vocab_fp, stats_json) VALUES (?,?,?,?)",
                 ("2026-11-16T22:00:00", "demo", "demo", "{}"))

    def put(person, key, look, scene):
        for tid, v in look + scene:
            t = vocab[tid]
            conn.execute("INSERT INTO unit_tags(person_id, root, rel_dir, tag_id, kind, value, in_name, name)"
                         " VALUES (?,?,?,?,?,?,?,?)", (person, key[0], key[1], tid, t.kind, v, int(t.in_name), t.name))

    people = [r[0] for r in conn.execute("SELECT id FROM persons WHERE merged_into IS NULL AND single=0 ORDER BY number")]
    cands = [c["key"] for c in candidates(conn)]
    for i, pid in enumerate(people):
        look, scene = TAG_PROFILES[i % len(TAG_PROFILES)]
        if i == 1:  # the owner took glasses off this person: remembered by folder, so it is not in unit_tags
            look = [x for x in look if x[0] != "face_glasses"]
            for root, rel in conn.execute("SELECT root, rel_dir FROM person_folders WHERE person_id=?", (pid,)).fetchall():
                conn.execute("INSERT OR REPLACE INTO tag_hidden(root, rel_dir, tag_id, hidden_at) VALUES (?,?,?,?)",
                             (root, rel, "face_glasses", "2026-11-16T22:30:00"))
        put(pid, ("", ""), look, scene)
    for i, key in enumerate(cands):
        if i % 3 == 2:
            continue  # a few without any tag: no second line
        look, scene = TAG_PROFILES[(i + 1) % len(TAG_PROFILES)]
        put(None, key, look, scene)
    if people:
        conn.execute("UPDATE persons SET name_tags=? WHERE id=?",
                     (json.dumps([{"id": "hair_brown", "name": "茶髪"}], ensure_ascii=False), people[0]))
    conn.commit()


EARLY, MOVED, LATER = "2026-11-12T09:00:00.000000", "2026-11-14T20:00:00.000000", "2026-11-15T09:00:00.000000"


def updates_demo(conn, settings, store, media) -> None:
    """Stage 1c-3: 鈴木 (P00001) is in the new structure since a finished person move; then new files came in:
    one folder already joined to it (its additions wait to be moved), one not decided yet (a "new" pair), and a
    one-file person moved to the genre "undecided" folder that has a second file waiting in the pairs."""
    from pmm.move.person_plan import plan_person_move
    from pmm.people.build import build as build_people
    from pmm.people.decisions import record
    from pmm.structure.members import refresh

    conn.execute("UPDATE files SET analyzed_at=?", (EARLY,))
    p1 = conn.execute("SELECT id, number, memo FROM persons ORDER BY number LIMIT 1").fetchone()
    target = next(r for r in settings.roots if r.kind == "person" and r.path == settings.people.target_dir)
    rel_dir = "グループA\\ソロ\\P00001_黒髪_ロング"
    bid = conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('person_move', ?, 'done')", (MOVED,)).lastrowid
    for seq, (fid, rel) in enumerate(conn.execute(
            "SELECT id, rel_path FROM files WHERE root='人物' AND rel_path LIKE '鈴木/%' ORDER BY id").fetchall(), start=1):
        new_rel = rel_dir + "\\" + rel.split("/")[-1]
        conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state, reason, updated_at)"
                     " VALUES (?,?,?,?,?, 'done', NULL, ?)", (bid, seq, fid, rel, new_rel, MOVED))
        conn.execute("UPDATE files SET root=?, rel_path=? WHERE id=?", (target.name, new_rel, fid))
    conn.execute("INSERT INTO placed(person_id, path, batch_id) VALUES (?,?,?)",
                 (p1["id"], str(Path(target.path) / rel_dir), bid))
    conn.execute("INSERT OR IGNORE INTO person_folders(person_id, root, rel_dir) VALUES (?,?,?)",
                 (p1["id"], target.name, rel_dir))
    (Path(target.path) / rel_dir).mkdir(parents=True, exist_ok=True)
    # a one-file person, moved to the genre "undecided" folder
    media("人物", "ひとり", 7)
    conn.commit()
    build_people(conn, settings, store, use_gpu=False, note=lambda s: None)
    sbid = plan_person_move(conn, settings, None, single=True)
    genre = next(r for r in settings.roots if r.kind == "genre")
    for (fid, rel) in conn.execute("SELECT o.file_id, f.rel_path FROM move_ops o JOIN files f ON f.id=o.file_id"
                                   " WHERE o.batch_id=?", (sbid,)).fetchall():
        conn.execute("UPDATE files SET root=?, rel_path=? WHERE id=?",
                     (genre.name, settings.people.genre_unsorted + "\\" + rel.split("/")[-1], fid))
    conn.execute("UPDATE move_ops SET state='done', updated_at=? WHERE batch_id=?", (EARLY, sbid))
    conn.execute("UPDATE batches SET state='done', created_at=? WHERE id=?", (EARLY, sbid))
    conn.commit()
    # new files, analysed after the person move
    first_new = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM files").fetchone()[0]
    for folder, person in (("鈴木_追加", 3), ("鈴木_追加", 3), ("鈴木_追加", 3), ("新しい取り込み", 3),
                           ("新しい取り込み", 3), ("ひとり_2", 7)):
        media("人物", folder, person)
    conn.execute("UPDATE files SET analyzed_at=? WHERE id >= ?", (LATER, first_new))
    conn.commit()
    build_people(conn, settings, store, use_gpu=False, note=lambda s: None)
    record(conn, kind="pair", a=(target.name, rel_dir), b=("人物", "鈴木_追加"), verdict="same", score=0.7,
           now="2026-11-15T09:30:00")
    build_people(conn, settings, store, use_gpu=False, note=lambda s: None)
    refresh(conn, store, settings)
    # the same bytes as one demo photo, outside the roots, to try "the same file" on the search screen
    sample = Path(settings.data_dir).parent / "検索の見本" / "同じファイル.jpg"
    sample.parent.mkdir(parents=True, exist_ok=True)
    rgb = np.zeros((480, 640, 3), np.uint8)
    rgb[..., 1] = 120
    cv2.circle(rgb, (320, 220), 120, (210, 200, 190), -1)
    sample.write_bytes(cv2.imencode(".jpg", rgb)[1].tobytes())  # imwrite cannot write to a Japanese path
    fid = conn.execute("SELECT MIN(id) FROM files WHERE root='人物' AND rel_path LIKE '取り込み_0412/%'").fetchone()[0]
    conn.execute("UPDATE files SET full_hash=? WHERE id=?", (full_hash(str(sample)), fid))
    conn.commit()


def pre_demo(conn, settings, store, media) -> None:
    """Stage 2: Pre groups across folders (pmm pre), and one Pre folder whose faced files the owner approved, with
    faceless files of alike and unlike scenes (made-up scene features) for the per-folder faceless check."""
    from pmm.analysis.store import FeatureStore
    from pmm.lumps.assemble import assemble
    from pmm.people.pre import build_pre
    from pmm.people.pre_decisions import record_pre

    for folder, people in (("取り込み_0503", [2, 2, 2]), ("海_0611", [2, 2]), ("旅行_0820", [5, 5, 5, None, None, None, None])):
        for person in people:
            media("未整理", folder, person)
    conn.commit()
    build_pre(conn, settings, store, now=lambda: "2026-11-21T10:00:00")
    trip = [r[0] for r in conn.execute("SELECT id FROM files WHERE root='未整理' AND rel_path LIKE '旅行_0820/%' ORDER BY id")]
    faced = trip[:3]
    record_pre(conn, faced, [], faced[0], "2026-11-21T10:05:00")
    dino = FeatureStore(conn, settings.data_dir / "features" / "dino", "dino", 384)
    base = np.zeros(384, np.float32)
    base[0] = 1.0
    rng = np.random.default_rng(7)

    def scene(sim):
        w = rng.standard_normal(384)
        w -= (w @ base) * base
        w /= np.linalg.norm(w)
        return (sim * base + np.sqrt(1 - sim * sim) * w).astype(np.float32)

    for fid, sim in zip(trip, (1.0, 0.95, 0.9, 0.93, 0.78, 0.55, 0.3), strict=False):
        conn.execute("INSERT OR IGNORE INTO frames(file_id, idx, pts) VALUES (?, 0, 0)", (fid,))
        (shard, row), = dino.append(scene(sim)[None, :])
        dino.commit()
        conn.execute("UPDATE frames SET dino_shard=?, dino_row=? WHERE file_id=? AND idx=0", (shard, row, fid))
    conn.commit()
    dino.close()
    build_pre(conn, settings, store, now=lambda: "2026-11-21T10:10:00")
    stage3_demo(conn, settings, store, media)
    tiles_demo(conn, settings, store)
    stage4_demo(conn, settings)
    scene_demo(conn, settings)
    cleanup_demo(conn, settings)
    leftovers_demo(conn, settings, media)
    lookup_demo(conn, settings, store)
    assemble(conn, settings, store)


def lookup_demo(conn, settings, store) -> None:
    """pmm lookup on the demo faces: the lookup window's and the by-person page's candidates
    (spec 2026-11-27-pre-by-person)."""
    from pmm.lookup.build import build_lookup

    build_lookup(conn, settings, store, now=lambda: "2026-11-27T10:00:00", use_gpu=False)


def stage3_demo(conn, settings, store, media) -> None:
    """Stage 3: the travel Pre person matched with 渡辺 (A shows its Pre lump with a destination); the 田中-like Pre
    group approved, with a decided duplicate whose keep side is in it and whose retreated copy was in 人物/田中 (the
    match asks 田中 first); near copies of 高橋's photos in Pre (near-certain: the bulk list); Pre files with two
    people in them (the main people)."""
    from pmm.people.build import build as build_people
    from pmm.people.pre import build_pre
    from pmm.people.pre_decisions import record_pre
    from pmm.people.pre_people import record_match

    def ids(root, like):
        return [r[0] for r in conn.execute("SELECT id FROM files WHERE root=? AND rel_path LIKE ? ORDER BY id",
                                           (root, like))]

    rng = np.random.default_rng(11)

    def near(vecs, n, noise=0.002):  # faces very close to these (one list of one face each)
        out = []
        for v in vecs[:n]:
            w = v + noise * rng.standard_normal(v.shape[0]).astype(np.float32)
            out.append([(w / np.linalg.norm(w)).astype(np.float32)])
        return out

    def pre_file(folder, faces, hue):
        """A Pre image with these faces (one vector each), side by side; its thumbnail shows one face shape each."""
        k = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM files").fetchone()[0]
        fid = conn.execute(
            "INSERT INTO files(root, rel_path, kind, size, width, height, mtime_ns, fp, analysis_state)"
            " VALUES ('未整理',?,'image',?,1000,800,1,?, 'done')",
            (f"{folder}/IMG_{9000 + k}.jpg", 1_400_000 + k * 1000, f"stage3-demo-{k}")).lastrowid
        hsv = np.zeros((205, 256, 3), np.uint8)
        hsv[..., 0], hsv[..., 1] = hue, 90
        hsv[..., 2] = np.linspace(150, 70, 205, dtype=np.uint8)[:, None]
        bgr = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
        fr = conn.execute("INSERT INTO frames(file_id, idx, pts) VALUES (?, 0, 0)", (fid,)).lastrowid
        step = 1000 // len(faces)
        for i, v in enumerate(faces):
            x1 = i * step + step // 6
            x2 = x1 + min(260, step * 2 // 3)
            cx = (x1 + x2) // 2 * 256 // 1000
            cv2.ellipse(bgr, (cx, 84), (max(14, (x2 - x1) * 256 // 1000 // 2), 44), 0, 0, 360, (200, 210, 225), -1)
            (shard, row), = store.append(np.asarray(v, np.float32)[None, :])
            store.commit()
            conn.execute(
                "INSERT INTO faces(file_id, frame_id, x1, y1, x2, y2, det_score, face_px, blur, yaw, pitch, roll,"
                " emb_shard, emb_row) VALUES (?,?,?,160,?,500,0.9,260,120,0,0,0,?,?)", (fid, fr, x1, x2, shard, row))
        p = thumb_path(settings.data_dir, fid)
        p.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(p), bgr)
        return fid

    def face_vecs(root, like):
        got = conn.execute("SELECT x.emb_shard, x.emb_row FROM faces x JOIN files f ON f.id=x.file_id"
                           " WHERE f.root=? AND f.rel_path LIKE ? ORDER BY x.id", (root, like)).fetchall()
        return [store.get(s, r) for s, r in got]

    # near copies of 高橋's photos: a near-certain Pre group, then a near-certain match
    for fs in near(face_vecs("人物", "高橋/%"), 6):
        pre_file("写し_0901", fs, 100)
    # Pre files with 佐藤 and 伊藤 side by side (their main people), and one more with 佐藤 and 田中
    sato, ito, tanaka = face_vecs("人物", "佐藤/%"), face_vecs("人物", "伊藤/%"), face_vecs("人物", "田中/%")
    pairs = [[a[0], b[0]] for a, b in zip(near(sato[2:], 3, 0.02), near(ito[1:], 3, 0.02), strict=False)]
    for fs in pairs:
        pre_file("集合_1003", fs, 30)
    pre_file("集合_1003", [near(sato[5:], 1, 0.02)[0][0], near(tanaka[3:], 1, 0.02)[0][0]], 45)
    # the retreated copy of a 田中-like Pre photo, from 人物/田中, in a decided duplicate group
    media("人物", "田中", 2)
    conn.commit()
    build_people(conn, settings, store, use_gpu=False, note=lambda s: None)
    build_pre(conn, settings, store, now=lambda: "2026-11-21T10:20:00")
    for (anchor,) in conn.execute(
            "SELECT c.anchor_file_id FROM pre_candidates c JOIN files f ON f.id=c.anchor_file_id WHERE c.approved=0"
            " AND (f.rel_path LIKE '取り込み_0503/%' OR f.rel_path LIKE '海_0611/%' OR f.rel_path LIKE '写し_0901/%')"
            ).fetchall():
        files = [r[0] for r in conn.execute(
            "SELECT f.file_id FROM pre_candidate_files f JOIN pre_candidates c ON c.id=f.candidate_id"
            " WHERE c.anchor_file_id=?", (anchor,))]
        record_pre(conn, files, [], anchor, "2026-11-21T10:25:00")
    early = ids("未整理", "取り込み_0503/%")
    retreat = max(ids("人物", "田中/%"))
    gid = conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('visual', 'decided')").lastrowid
    for fid, role in ((early[0], "keep"), (retreat, "retreat")):
        conn.execute("INSERT INTO dup_members(group_id, file_id, role, detail) VALUES (?,?,?,'{}')", (gid, fid, role))
    trip = ids("未整理", "旅行_0820/%")
    record_match(conn, trip[0], "same", ("人物", "渡辺"), "2026-11-21T10:30:00")
    conn.commit()
    build_pre(conn, settings, store, now=lambda: "2026-11-21T10:40:00")


def tiles_demo(conn, settings, store) -> None:
    """Questions of tiles (spec 2026-11-23-pre-tiles): one made-up person split by the grouping into 14 groups in
    their own folders, all joined to one hub group (a question with many tiles); another person's hub with a
    one-file group and a two-file group (a question with a one-file tile). The faces are made so that the grouping
    keeps the groups apart (below [pre] group_sim to each other's mean) yet each group's most alike is its hub; this
    last pmm pre run uses a lower ask_join than the default to join them (the made-up faces are less alike than
    real ones would be)."""
    from dataclasses import replace

    from pmm.people.pre import build_pre

    rng = np.random.default_rng(23)
    hue = [150]

    def unit(v):
        return (v / np.linalg.norm(v)).astype(np.float32)

    def axis():
        return unit(rng.standard_normal(512))

    def pre_file(folder, vec):
        k = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM files").fetchone()[0]
        fid = conn.execute(
            "INSERT INTO files(root, rel_path, kind, size, width, height, mtime_ns, fp, analysis_state)"
            " VALUES ('未整理',?,'image',?,1000,800,1,?, 'done')",
            (f"{folder}/IMG_{7000 + k}.jpg", 1_300_000 + k * 1000, f"tiles-demo-{k}")).lastrowid
        hsv = np.zeros((205, 256, 3), np.uint8)
        hsv[..., 0], hsv[..., 1] = hue[0], 90
        hsv[..., 2] = np.linspace(150, 70, 205, dtype=np.uint8)[:, None]
        bgr = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
        cv2.ellipse(bgr, (90, 84), (34, 44), 0, 0, 360, (200, 210, 225), -1)
        fr = conn.execute("INSERT INTO frames(file_id, idx, pts) VALUES (?, 0, 0)", (fid,)).lastrowid
        (shard, row), = store.append(unit(vec + 0.02 * axis())[None, :])
        store.commit()
        conn.execute("INSERT INTO faces(file_id, frame_id, x1, y1, x2, y2, det_score, face_px, blur, yaw, pitch, roll,"
                     " emb_shard, emb_row) VALUES (?,?,220,160,480,500,0.9,260,120,0,0,0,?,?)", (fid, fr, shard, row))
        p = thumb_path(settings.data_dir, fid)
        p.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(p), bgr)

    def star(name, leaves):
        """A hub (3 files) and leaves of these sizes: each leaf 0.42 alike the hub, about 0.26 alike each other."""
        c, w = axis(), axis()
        w = unit(w - (w @ c) * c)
        for _ in range(3):
            pre_file(f"{name}_まとめ", c)
        for i, n in enumerate(leaves):
            u = axis()
            u = unit(u - (u @ c) * c - (u @ w) * w)
            g = unit(0.42 * c + np.sqrt(1 - 0.42 ** 2) * (np.sqrt(0.1) * w + np.sqrt(0.9) * u))
            hue[0] = (hue[0] + 7) % 180
            for _ in range(n):
                pre_file(f"{name}_{i + 1:02d}", g)

    star("分かれた人", [2] * 14)
    star("1件の人", [1, 2])
    conn.commit()
    s = replace(settings, pre=replace(settings.pre, ask_join=0.30))
    build_pre(conn, s, store, now=lambda: "2026-11-21T10:45:00")


def stage4_demo(conn, settings) -> None:
    """Stage 4: two Pre files (real bytes) the owner said are of nobody known, so the unknown-person move can be
    planned, run and undone on the demo folders; a faceless Pre folder nobody asks about ("send the rest"); and
    the approved 海 Pre person made a new person (a candidate on /structure)."""
    from pmm.people.pre_people import record_match

    base = Path(next(r.path for r in settings.roots if r.kind == "unsorted"))
    for i in range(2):
        rel = f"不明_1201/2019/IMG_{9500 + i}.jpg"
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(bytes([40 + i]) * (150_000 + i * 1000))
        fid = conn.execute("INSERT INTO files(root, rel_path, kind, size, width, height, mtime_ns, fp) VALUES"
                           " ('未整理',?,'image',?,1000,800,?,?)",
                           (rel, p.stat().st_size, p.stat().st_mtime_ns, full_hash(str(p)))).lastrowid
        record_match(conn, fid, "unknown", None, "2026-11-23T09:00:00")
    for i in range(3):
        conn.execute("INSERT INTO files(root, rel_path, kind, size, width, height, mtime_ns) VALUES"
                     " ('未整理',?,'image',?,1000,800,1)", (f"風景_0305/IMG_{9600 + i}.jpg", 900_000 + i))
    club = [conn.execute("INSERT INTO files(root, rel_path, kind, size, width, height, mtime_ns) VALUES"
                         " ('未整理',?,'image',?,1000,800,1)", (f"部活_0715/IMG_{9700 + i}.jpg", 800_000 + i)).lastrowid
            for i in range(3)]
    conn.executemany("INSERT INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,'same',?)",
                     [(f, club[0], "2026-11-23T09:04:00") for f in club])
    conn.commit()
    record_match(conn, club[0], "new", None, "2026-11-23T09:05:00")  # nobody in 人物別: a new person
    conn.commit()


def scene_demo(conn, settings) -> None:
    """The scene links: three faceless Pre photos of a shoot (made-up scene features) beside one photo of 佐藤's
    and one of 鈴木's (whose scenes are 0.8 alike): one 0.97 like 佐藤's only (it goes there on its own), one 0.92
    like 佐藤's (asked on /pre/scene), one 0.92 like 佐藤's and 0.91 like 鈴木's (asked under both)."""
    from pmm.analysis.store import FeatureStore
    from pmm.lumps.scene import build_scene_pairs

    def axis(i):
        v = np.zeros(384, np.float32)
        v[i] = 1.0
        return v

    def put(fid, vec):
        conn.execute("INSERT OR IGNORE INTO frames(file_id, idx, pts) VALUES (?, 0, 0)", (fid,))
        (shard, row), = dino.append((vec / np.linalg.norm(vec)).astype(np.float32)[None, :])
        dino.commit()
        conn.execute("UPDATE frames SET dino_shard=?, dino_row=? WHERE file_id=? AND idx=0", (shard, row, fid))

    def first(folder):
        return conn.execute("SELECT id FROM files WHERE root='人物' AND rel_path LIKE ? ORDER BY id",
                            (f"{folder}/IMG_%",)).fetchone()[0]

    dino = FeatureStore(conn, settings.data_dir / "features" / "dino", "dino", 384)
    sato, tanaka = axis(10), 0.8 * axis(10) + 0.6 * axis(11)
    put(first("佐藤"), sato)
    put(first("田中"), tanaka)
    y = (0.91 - 0.8 * 0.92) / 0.6  # the split one: 0.92 like 佐藤's, 0.91 like 田中's
    shots = [0.97 * axis(10) + np.sqrt(1 - 0.97 ** 2) * axis(12), 0.92 * axis(10) + np.sqrt(1 - 0.92 ** 2) * axis(13),
             0.92 * axis(10) + y * axis(11) + np.sqrt(1 - 0.92 ** 2 - y * y) * axis(14)]
    for i, vec in enumerate(shots):
        fid = conn.execute("INSERT INTO files(root, rel_path, kind, size, width, height, mtime_ns, fp, analysis_state)"
                           " VALUES ('未整理',?,'image',?,1000,800,1,?,'done')",
                           (f"撮影_0918/IMG_{9800 + i}.jpg", 1_300_000 + i * 1000, f"scene-demo-{i}")).lastrowid
        hsv = np.zeros((205, 256, 3), np.uint8)
        hsv[..., 0], hsv[..., 1] = 15 + 10 * i, 70
        hsv[..., 2] = np.linspace(200, 110, 205, dtype=np.uint8)[:, None]
        p = thumb_path(settings.data_dir, fid)
        p.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(p), cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR))
        put(fid, vec)
    conn.commit()
    run = conn.execute("SELECT MAX(id) FROM pre_runs").fetchone()[0]
    build_scene_pairs(conn, settings, dino, run)  # as pmm pre keeps them
    conn.commit()
    dino.close()


class DemoSnapshot:
    """The demo has no TrueNAS: a fresh snapshot is always there, so moves run on the demo folders."""

    def check(self, now=None):
        from pmm.move.snapshot import SnapshotStatus

        return SnapshotStatus(True, "demo-snapshot", None, "デモ（スナップショットの代わり）")


class DemoFaceModel:
    """Fake face model for the demo search: faces of demo people 1 and 3, none on a dark picture, a stranger on a
    white one."""

    def detect(self, rgb):
        from pmm.analysis.models import RawFace

        mean = float(rgb.mean())
        h, w = rgb.shape[:2]
        if mean < 20:
            return []
        if mean > 235:
            v = np.random.default_rng(7).standard_normal(512)
            return [RawFace((w * 0.3, h * 0.2, w * 0.7, h * 0.8), 0.95, (v / np.linalg.norm(v)).astype(np.float32),
                            (0.0, 0.0, 0.0))]
        return [RawFace((w * 0.1, h * 0.1, w * 0.5, h * 0.7), 0.95, people_demo.vec(1), (0.0, 0.0, 0.0)),
                RawFace((w * 0.6, h * 0.3, w * 0.85, h * 0.6), 0.9, people_demo.vec(3), (0.0, 0.0, 0.0))]


def cleanup_demo(conn, settings) -> None:
    """The folders moves emptied (spec 2026-11-23-empty-folders-design): a done person move took one file out of
    each of three Pre folders inside the demo work folder. 片付け_空 is left empty, 片付け_小 keeps only a
    Thumbs.db, 片付け_残 keeps another file (not offered)."""
    base = Path(next(r.path for r in settings.roots if r.kind == "unsorted"))
    batch = conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('person_move', '2026-11-22T18:00:00',"
                         " 'done')").lastrowid
    for seq, folder in enumerate(("片付け_空\\2018", "片付け_小", "片付け_残"), 1):
        (base / folder).mkdir(parents=True, exist_ok=True)
        rel = f"{folder}\\IMG_{7000 + seq}.jpg"
        fid = conn.execute("INSERT INTO files(root, rel_path, kind, present) VALUES ('未整理', ?, 'image', 0)",
                           (rel,)).lastrowid
        conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state) VALUES (?,?,?,?,?, 'done')",
                     (batch, seq, fid, str(base / rel), str(base.parent / "done" / f"IMG_{7000 + seq}.jpg")))
    (base / "片付け_小" / "Thumbs.db").write_bytes(b"t")
    (base / "片付け_残" / "メモ.txt").write_text("残す", encoding="utf-8")
    conn.commit()


def leftovers_demo(conn, settings, media) -> None:
    """What a move left in Pre (spec 2026-12-06-pre-leftovers): a done person move took the face photos of two Pre
    folders to 佐藤 and 田中; their faceless and unanalysed files are left. The left files are real files, so the
    page's move can be tried."""
    pre = next(r for r in settings.roots if r.kind == "unsorted")
    person = next(r for r in settings.roots if r.kind == "person")
    batch = conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('person_move', '2026-12-05T20:00:00',"
                         " 'done')").lastrowid
    seq = 0
    for folder, who, n_who, faceless, unanalysed in (("残り_0601", "佐藤", 1, 3, 1), ("残り_旅行", "田中", 2, 1, 0)):
        for _ in range(2):  # the face photos that went
            media(person.name, who, n_who)
            fid, rel = conn.execute("SELECT id, rel_path FROM files ORDER BY id DESC LIMIT 1").fetchone()
            name = rel.split("/")[-1]
            seq += 1
            conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state, updated_at)"
                         " VALUES (?,?,?,?,?, 'done', '2026-12-05T20:00:00')",
                         (batch, seq, fid, str(Path(pre.path) / folder / name), str(Path(person.path) / who / name)))
        for _ in range(faceless):  # left: analysed, no face
            media(pre.name, folder, None)
        for i in range(unanalysed):  # left: not analysed yet (no thumbnail)
            conn.execute("INSERT INTO files(root, rel_path, kind, size, width, height, mtime_ns) VALUES"
                         " (?, ?, 'image', 1, 1000, 800, 1)", (pre.name, f"{folder}/IMG_{9100 + i}.jpg"))
    conn.commit()
    for fid, rel in conn.execute("SELECT id, rel_path FROM files WHERE root=? AND rel_path LIKE '残り_%'",
                                 (pre.name,)).fetchall():
        path = Path(pre.path) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"demo leftover {fid}".encode())
        conn.execute("UPDATE files SET fp=?, full_hash=?, size=? WHERE id=?",
                     (full_hash(str(path)), full_hash(str(path)), path.stat().st_size, fid))
    conn.commit()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", type=Path, default=Path(tempfile.gettempdir()) / "pmm-ui-demo")
    ap.add_argument("--port", type=int, default=8791)
    ap.add_argument("--real-search", type=Path, metavar="MODELS", help="use the real face model from this folder")
    ap.add_argument("--no-tags", action="store_true", help="no feature-tag run: see the 'not computed yet' notices")
    args = ap.parse_args()
    settings = build(args.dir, args.port, tags=not args.no_tags)
    from pmm.search.engine import SearchEngine

    conn_factory = lambda: open_db(settings.data_dir / "pmm.sqlite", any_thread=True)
    if args.real_search:
        from pmm.analysis.models import load_face_model

        engine = SearchEngine(settings, conn_factory,
                              model_loader=lambda _d, gpu=True: load_face_model(args.real_search, gpu=gpu))
    else:
        engine = SearchEngine(settings, conn_factory, model_loader=lambda _d, gpu=True: DemoFaceModel())
    app = create_app(settings, conn_factory, TOKEN, search_engine=engine, snapshot_factory=DemoSnapshot)
    print(f"open: http://127.0.0.1:{args.port}/open?t={TOKEN}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
