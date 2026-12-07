from __future__ import annotations

from tests.test_web_dups import env, mk_group, web  # noqa: F401  (fixtures)


def _pair(env, kind="visual", n=2, video=False):
    files = [env.add("person", f"p{i}/f{i}.{'mp4' if video else 'jpg'}", bytes([i + 1]) * 64,
                     kind="video" if video else "image") for i in range(n)]
    roles = {files[0]: "keep", **{f: "retreat" for f in files[1:]}}
    return files, roles


def test_normal_lane_shows_oldest_open_group_with_numbered_frames(env, web):
    files, roles = _pair(env)
    g1 = mk_group(env, "visual", files, roles)
    mk_group(env, "visual", files, roles)
    r = web.get("/dups?lane=normal")
    assert r.status_code == 200 and f'data-group-id="{g1}"' in r.text
    assert r.text.count('class="frame ') == 2 and r.text.count('aria-checked="true"') == 1
    assert 'data-lane="normal"' in r.text and "pmm_lane=normal" in r.headers["set-cookie"]
    assert "1 件目 / 2" in r.text and "残り 1" in r.text


def test_after_moves_to_the_next_group_and_wraps(env, web):
    files, roles = _pair(env)
    g1 = mk_group(env, "visual", files, roles)
    g2 = mk_group(env, "visual", files, roles)
    assert f'data-group-id="{g2}"' in web.get(f"/dups?lane=normal&after={g1}").text
    assert f'data-group-id="{g1}"' in web.get(f"/dups?lane=normal&after={g2}").text


def test_specific_group_and_unknown_lane(env, web):
    files, roles = _pair(env)
    mk_group(env, "visual", files, roles)
    g2 = mk_group(env, "visual", files, roles)
    assert f'data-group-id="{g2}"' in web.get(f"/dups?lane=normal&group={g2}").text
    assert web.get("/dups?lane=nope").status_code == 400
    assert web.get("/dups?lane=normal&group=9999").status_code == 404


def test_lane_finished_state(env, web):
    files, roles = _pair(env)
    mk_group(env, "visual", files, roles, status="decided")
    body = web.get("/dups?lane=normal").text
    assert "確認するグループはありません" in body and 'href="/dups?lane=attention"' in body
    assert "data-group-id" not in body


def test_spec_sheet_rows_and_same_line_for_videos(env, web):
    files, roles = _pair(env, kind="video", video=True)
    mk_group(env, "video", files, roles, detail_extra={files[1]: {"width": 1280, "height": 720}})
    body = web.get("/dups?lane=normal").text
    assert "同じ動画が2本。画質のよい1本を残す" in body
    assert "解像度" in body and "1280 × 720" in body and "1920 × 1080" in body
    assert "2本とも同じ" in body and "1本目を残して、2本目を退避" in body


def test_image_title_and_decision_text(env, web):
    files, roles = _pair(env, n=3)
    mk_group(env, "visual", files, roles)
    body = web.get("/dups?lane=normal").text
    assert "3枚のうち、1枚を残す" in body and "1枚目を残して、2枚を退避" in body


def test_retreat_copies_are_not_dimmed_and_marked_with_tabs(env, web):
    files, roles = _pair(env)
    mk_group(env, "visual", files, roles)
    body = web.get("/dups?lane=normal").text
    assert "opacity" not in body and "退避</span>" in body and "残す</span>" in body
    assert 'class="keep-mark"' in body


def test_attention_can_be_confirmed_without_zooming_and_explains_the_enlarged_copy(env, web):
    files, roles = _pair(env)
    mk_group(env, "visual", files, roles, detail_extra={files[1]: {"effective_pixels": 1920000}})
    body = web.get("/dups?lane=attention").text
    assert "data-gate" not in body and 'id="gate"' not in body and "100% で見ていません" not in body
    assert 'id="confirm" disabled' not in body and "引き伸ばし" in body
    assert 'id="zoom"' in body


def test_framegrab_shows_matched_frame_and_time(env, web):
    from tests.test_web_framegrab import mk_match
    gid, img, vid, mid = mk_match(env, False)
    body = web.get("/dups?lane=attention").text
    assert f'data-group-id="{gid}"' in body and f"/thumbs/framegrab/{mid}" in body
    assert "01:05.4" in body and "0.95" in body and "動画から切り抜いた画像のようです" in body


def test_partial_has_no_suggestion_and_needs_a_choice(env, web):
    files = [env.add("person", f"v{i}.mp4", bytes([i + 5]) * 64, kind="video") for i in range(2)]
    mk_group(env, "partial", files)
    body = web.get("/dups?lane=attention").text
    assert 'aria-checked="true"' not in body and "残す1本を選んでください" in body
    assert "一部が同じ動画が2本" in body
    assert 'id="confirm" disabled' in body


def test_oversize_group_lists_all_frames_without_suggestion(env, web):
    from pmm.dup.groups import OVERSIZE_GROUP
    files = [env.add("person", f"o/{i}.jpg", bytes([i % 250 + 1]) * 32) for i in range(OVERSIZE_GROUP + 1)]
    mk_group(env, "visual", files)
    body = web.get("/dups?lane=attention").text
    assert body.count('class="frame ') == OVERSIZE_GROUP + 1 and 'aria-checked="true"' not in body
    assert 'class="frames grid-many"' in body


def test_missing_file_state_on_review(env, web):
    files, roles = _pair(env)
    mk_group(env, "visual", files, roles)
    env.conn.execute("UPDATE files SET present=0 WHERE id=?", (files[1],))
    env.conn.commit()
    body = web.get("/dups?lane=normal").text
    assert "2枚目のファイルが見つかりません" in body and "p1/f1.jpg" in body
    assert 'id="confirm" disabled' in body


def test_skipping_round_the_whole_lane_ends_the_lap(env, web):
    files, roles = _pair(env)
    g1 = mk_group(env, "visual", files, roles)
    g2 = mk_group(env, "visual", files, roles)
    g3 = mk_group(env, "visual", files, roles)
    assert f'data-group-id="{g2}"' in web.get(f"/dups?lane=normal&after={g1}&lap={g1}").text
    assert f'data-group-id="{g3}"' in web.get(f"/dups?lane=normal&after={g2}&lap={g1}").text
    done = web.get(f"/dups?lane=normal&after={g3}&lap={g1}").text
    assert "data-group-id" not in done and "「あとで」にした 3 グループ" in done and 'href="/dups?lane=normal"' in done


def test_lap_started_mid_lane_wraps_once(env, web):
    files, roles = _pair(env)
    g1 = mk_group(env, "visual", files, roles)
    g2 = mk_group(env, "visual", files, roles)
    assert f'data-group-id="{g1}"' in web.get(f"/dups?lane=normal&after={g2}&lap={g2}").text
    assert "data-group-id" not in web.get(f"/dups?lane=normal&after={g1}&lap={g2}").text


def test_attention_pair_view_follows_the_group_not_the_url(env, web):
    files, roles = _pair(env)
    gid = mk_group(env, "visual", files, roles, detail_extra={files[1]: {"effective_pixels": 1920000}})
    assert 'id="zoom"' in web.get(f"/dups?lane=normal&group={gid}").text


def test_strip_shows_thumbnails_of_the_lane(env, web):
    files, roles = _pair(env)
    mk_group(env, "visual", files, roles)
    mk_group(env, "visual", files, roles)
    body = web.get("/dups?lane=normal").text
    assert body.count('class="strip-thumb"') == 2 and "件目" in body.split('class="strip"')[1]


def test_missing_file_page_marks_the_group(env, web):
    files, roles = _pair(env)
    mk_group(env, "visual", files, roles)
    env.conn.execute("UPDATE files SET present=0 WHERE id=?", (files[1],))
    env.conn.commit()
    assert 'data-missing="1"' in web.get("/dups?lane=normal").text


def test_portrait_photos_fit_the_frame_height(env, web):
    files, roles = _pair(env)
    mk_group(env, "visual", files, roles, detail_extra={f: {"width": 280, "height": 408} for f in files})
    body = web.get("/dups?lane=normal").text
    # the width is capped by the frame's height times the photo's shape, so a tall photo never runs into the table
    assert body.count("calc(var(--frame-h) * 0.82 * 0.6863)") == 2
    assert body.count("aspect-ratio: 280 / 408") == 2
