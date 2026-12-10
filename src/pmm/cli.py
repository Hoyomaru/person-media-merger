"""Command line entry point: `pmm <command> --config config.toml` (build_parser lists them; main runs one)."""
from __future__ import annotations

import argparse
import os
import sys

from pmm.db import SchemaMismatch


def _count(text: str) -> int:
    """A --limit: a whole number of 1 or more (-1 reached SQLite as LIMIT -1, no limit at all; 0 did nothing)."""
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"整数にしてください: {text!r}") from None
    if n < 1:
        raise argparse.ArgumentTypeError(f"1 以上にしてください: {n}")
    return n


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pmm", description="人物ごとの写真・動画フォルダを整理するツール（メニューは pmm menu）")
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    scan = sub.add_parser("scan", help="新しいファイルを探す（メディアは読むだけ）")
    scan.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    measure = sub.add_parser("measure", help="事前計測：動画を調べて報告を書く")
    measure.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    measure.add_argument("--bench", action="store_true", help="--limit 件を実際のモデルで解析し、速さも報告に足す")
    measure.add_argument("--limit", type=_count, default=100, metavar="N", help="--bench で解析する件数（既定 100）")
    analyze = sub.add_parser("analyze", help="解析する（途中から再開できます。Ctrl+C で止めても安全）")
    analyze.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    analyze.add_argument("--limit", type=_count, default=None, metavar="N", help="解析する最大件数")
    check = sub.add_parser("check-env", help="環境を確かめる（GPU と FP16・速さを記録）")
    check.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    dups = sub.add_parser("dups", help="重複を探す（完全一致・見た目の似た画像・動画。メディアは読むだけ）")
    dups.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    fgrab = sub.add_parser("framegrab", help="切り抜きを探す（動画から切り出した画像を確かめる。メディアは読むだけ）")
    fgrab.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    resolve = sub.add_parser(
        "resolve-op", help="結果が不明な移動を、ディスクを自分で確かめたうえで「済み」「予定」「どちらにもない」のどれかに記録する"
    )
    resolve.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    resolve.add_argument("--op", required=True, type=int, metavar="N", help="不明と表示された移動の番号（move_ops の id）")
    resolve.add_argument("--as", dest="as_state", required=True, choices=("done", "planned", "missing"),
                         help="ディスクで確かめた状態（done=済み、planned=予定、missing=どちらにもない）")
    people = sub.add_parser("people", help="人物の候補を作り直す（保存済みの顔から。メディアは読みません）")
    people.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    people.add_argument("--cpu", action="store_true", help="CPU だけで探す")
    people.add_argument("--stats", action="store_true", help="顔の統計だけを表示する")
    people.add_argument("--calibrate", action="store_true", help="判断の集計（点数ごとの分かれ方）だけを表示する")
    pre = sub.add_parser("pre", help="Pre の問いを作り直す（フォルダをまたぐ Pre の顔のまとまり）")
    pre.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    lookup = sub.add_parser("lookup", help="人物さがしを作り直す（Pre の各ファイルが誰でありうるか）")
    lookup.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    lookup.add_argument("--cpu", action="store_true", help="CPU だけで探す")
    lookup.add_argument("--no-accuracy", action="store_true", help="当たり方を測らない（急ぐとき）")
    watch = sub.add_parser("watch", help="人物さがしの窓を開く（エクスプローラーに合わせて動く）")
    watch.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    update = sub.add_parser("update", help="追加分をまとめて取り込む（探す→解析→人物→人物さがし）")
    update.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    update.add_argument("--with-dups", action="store_true", help="重複と切り抜きも探す")
    update.add_argument("--cpu", action="store_true", help="人物とタグを CPU だけで行う")
    update.add_argument("--no-tags", action="store_true",
                        help="特徴タグを付ける段階を飛ばす（タグは [people] target_dir があるときだけ付けます）")
    tags = sub.add_parser("tags", help="特徴タグを付ける（髪・年齢・場面。SigLIP 2 を使います）")
    tags.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    tags.add_argument("--stats", action="store_true", help="タグの当たり具合だけを表示する（何も書き込みません）")
    tags.add_argument("--cpu", action="store_true", help="CPU だけで行う")
    serve = sub.add_parser("serve", help="確認画面を開く（この PC からだけ開けるサーバーを起動します）")
    serve.add_argument("--config", required=True, metavar="PATH", help="config.toml の場所")
    serve.add_argument("--no-browser", action="store_true",
                       help="ブラウザを自動で開かない（開くアドレスは画面に表示します）")
    sub.add_parser("menu", help="番号でコマンドを選ぶ（プロジェクトのフォルダで実行。menu.cmd がそうします）")
    return parser


# Set by coding agents (Claude Code, Codex, and the generic AI_AGENT convention) in the shells they run.
# PMM_NO_BROWSER lets the owner turn auto-open off by hand as well.
_NO_BROWSER_ENV = ("PMM_NO_BROWSER", "AI_AGENT", "CLAUDECODE", "CODEX_SANDBOX", "CODEX_THREAD_ID")


def _browser_suppressed_by_env() -> bool:
    """True when serve runs under a coding agent: it must not pop a tab in the owner's browser."""
    return any(os.environ.get(name) for name in _NO_BROWSER_ENV)


def _cmd_serve(config_path: str, open_browser: bool = True) -> int:
    import secrets
    import threading
    import webbrowser

    import uvicorn

    from pmm.db import db_path, open_db
    from pmm.web.app import create_app

    settings = _load_settings(config_path)
    token = secrets.token_urlsafe(32)
    path = db_path(settings)
    open_db(path).close()  # make sure the schema exists before serving
    app = create_app(settings, lambda: open_db(path, any_thread=True), token)
    url = f"http://127.0.0.1:{settings.web.port}/open?t={token}"
    # Printed once to the user's own console: the fallback if the browser does not open, and the only way in
    # with --no-browser.
    if open_browser:
        print(f"ブラウザが開かないときは、このアドレスを開いてください: {url}", flush=True)
        timer = threading.Timer(0.5, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()
    else:
        print(f"確認画面のアドレス（ブラウザで開いてください）: {url}", flush=True)
    from datetime import date

    from pmm.runlog import KEEP_DAYS, log_dir, prune, serve_log_config

    prune(log_dir(settings.data_dir), date.today(), KEEP_DAYS)
    uvicorn.run(app, host="127.0.0.1", port=settings.web.port, access_log=False,
                log_config=serve_log_config(settings.data_dir))  # access log would record the token  # host is a literal, never from settings
    return 0


def _cmd_resolve_op(config_path: str, op_id: int, as_state: str) -> int:

    from pmm.move.claim import BatchBusy
    from pmm.move.resolve import resolve_op

    settings, conn = _open(config_path)
    try:
        try:
            result = resolve_op(conn, settings, op_id, as_state)
        except BatchBusy:
            print("このバッチは実行中です。終わってからやり直してください")
            return 1
    finally:
        conn.close()
    for line in result.lines:
        print(line)
    return 0 if result.ok else 1


def _cmd_dups(config_path: str) -> int:
    from datetime import datetime
    from pathlib import Path

    from pmm import progress as pg
    from pmm.analysis.store import FeatureStore
    from pmm.dims import DINO_DIM
    from pmm.dup.exact import find_exact
    from pmm.dup.video import find_video_dups
    from pmm.dup.visual import find_visual_images

    settings, conn = _open(config_path)
    bar = pg.get()
    try:
        bar.phase("完全一致")
        find_exact(conn, settings)
        bar.phase("見た目の画像")
        find_visual_images(conn, settings)
        bar.phase("動画（候補探し）")
        vstats: dict[str, int] = {}
        seen = [0]

        def progress(st: dict) -> None:
            if bar.name != "動画（確かめ）":
                bar.phase("動画（確かめ）", st["to_check"])
            bar.advance(st["checked"] - seen[0])
            seen[0] = st["checked"]

        feats = Path(settings.data_dir) / "features" / "dino"
        if feats.exists():
            with FeatureStore(conn, feats, "dino", DINO_DIM, read_only=True) as store:
                find_video_dups(conn, settings, vstats, store=store, progress=progress, note=bar.note)
        else:
            find_video_dups(conn, settings, vstats, progress=progress, note=bar.note)
        bar.end_phase()
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('dups_done_at', ?)",
                     (datetime.now().isoformat(timespec="seconds"),))
        conn.commit()
        counts = {
            r["kind"]: r["n"]
            for r in conn.execute("SELECT kind, COUNT(*) AS n FROM dup_groups WHERE status='open' GROUP BY kind")
        }
    finally:
        bar.end_phase()
        conn.close()
    print(f"重複探しが終わりました: 未確認のグループ {sum(counts.values()):,}組")
    print(" ".join(f"{k}={counts.get(k, 0)}" for k in ("exact", "visual", "video", "partial")))
    print(f"飛ばしたフレーム: degenerate={vstats['skipped_degenerate']} high_fanout={vstats['skipped_fanout']}")
    print(f"動画の組: candidates={vstats['candidates']} checked_now={vstats['checked']}"
          f" matched={vstats['matched']} errors={vstats['errors']}")
    print(f"ビットレートの外れ値（全体）: {vstats.get('bitrate_outliers', 0)}")
    return 0


def _cmd_people(config_path: str, cpu: bool = False) -> int:

    from pmm.people.build import build

    from pmm import progress as pg

    settings, conn = _open(config_path)
    from pmm.lumps.assemble import assemble, unplaced
    from pmm.structure.members import refresh

    fixed = None
    bar = pg.get()
    try:
        with _face_store(conn, settings) as store:
            st = build(conn, settings, store, use_gpu=not cpu, note=bar.note, prog=bar)
            if store is None:
                lumps = assemble(conn, settings, None)
            elif conn.execute("SELECT 1 FROM persons LIMIT 1").fetchone():  # stage 1c: people already numbered
                bar.phase("固定した人物の更新")
                fixed = refresh(conn, store, settings)
                lumps = fixed["lumps"]
            else:
                bar.phase("塊の組み立て")
                lumps = assemble(conn, settings, store)
        left = len(unplaced(conn, settings))
    finally:
        bar.end_phase()
        conn.close()
    print(f"人物の候補を作り直しました: フォルダ {st['folders']:,}件、使える顔 {st['faces']:,}件")
    print(f"files={st['targets']} usable faces={st['faces']} folders={st['folders']} "
          + " ".join(f"{k}={st['folders_' + k]}" for k in ("single", "few", "multi", "mixed", "none")))
    for lane in ("pairs", "files", "mix", "kinds"):
        print(f"{lane}: normal={st[f'proposals_{lane}_normal']} attention={st[f'proposals_{lane}_attention']}")
    print(f"フォルダの人物を引き継いだ顔のないファイル: {st['faceless_inherited']}")
    print(f"人物別の塊: フォルダ {lumps['folder_lumps']:,}（混ざっているかも {lumps['maybe_mixed']:,}）、"
          f"ファイル {lumps['files']:,} 件。別の人物へ {lumps['approved']:,}、外した {lumps['removed']:,}、"
          f"主な人物 {lumps['main']:,}、主な人物の確認待ち {lumps['main_pending']:,}")
    if left:
        print(f"塊に入っていない人物別のファイル: {left:,} 件")
    if fixed is not None:
        print(f"決まった人物のファイル: {fixed['files']} 件、組み合わせ {fixed['combos']}、主な人物の確認待ち {fixed['pending_main']}")
    if st["faces"] == 0:
        print("使える顔が 0 件です。先に pmm analyze を実行するか、[people] の min_det_score・min_face_px を確かめてください")
    return 0


def _cmd_pre(config_path: str) -> int:
    """Stage 2: Pre candidates from saved faces (reads no media), then the lumps again (Pre lumps included)."""
    import contextlib
    from pathlib import Path

    from pmm.analysis.store import FeatureStore
    from pmm.dims import DINO_DIM
    from pmm.lumps.assemble import assemble
    from pmm.people.pre import build_pre

    from pmm import progress as pg

    settings, conn = _open(config_path)
    dino_dir = Path(settings.data_dir) / "features" / "dino"
    bar = pg.get()
    try:
        bar.phase("Pre の顔のまとめ")
        with contextlib.ExitStack() as stack:
            scene = stack.enter_context(FeatureStore(conn, dino_dir, "dino", DINO_DIM, read_only=True)) \
                if dino_dir.exists() else None
            store = stack.enter_context(_face_store(conn, settings))
            st = build_pre(conn, settings, store, scene_store=scene, bar=bar)
            bar.phase("塊の組み立て")
            assemble(conn, settings, store)
    finally:
        bar.end_phase()
        conn.close()
    if dino_dir.exists():
        print(f"シーンの組 {st['scene_pairs']:,} 組（{st['scene_seconds']:,} 秒）")
    else:
        print("シーンの特徴がないので、シーンの組は作りませんでした")
    print(f"Pre の候補を作り直しました: まとまり {st['groups']:,}、確認する問い {st['questions']:,}"
          f"（タイル {st['tiles']:,}、うち承認済みへの追加 {st['candidates_more']:,}）、ファイル {st['open_files']:,} 件。"
          f"2人以上 {st['combo']:,}、主な人物の確認待ち {st['pending']:,}")
    print(f"照合: 人物を待つ Pre の人物 {st['match_heads']:,}（うち重複でつながる {st['match_dup']:,}）")
    return 0


def _open(config_path: str):
    """(settings, connection) for a command that works on the database."""
    from pmm.db import db_path, open_db

    settings = _load_settings(config_path)
    return settings, open_db(db_path(settings))


def _face_store(conn, settings):
    """The saved face features, read-only, as a context manager; it gives None when none are saved yet."""
    import contextlib
    from pathlib import Path

    from pmm.analysis.store import FeatureStore
    from pmm.dims import FACE_DIM

    feats = Path(settings.data_dir) / "features" / "face"
    if not feats.exists():
        return contextlib.nullcontext(None)
    return FeatureStore(conn, feats, "face", FACE_DIM, read_only=True)


def _cmd_people_stats(config_path: str) -> int:
    from pmm.people.source import face_stats

    _, conn = _open(config_path)
    try:
        st = face_stats(conn)
    finally:
        conn.close()
    print(f"faces={st['faces']} files_with_faces={st['files_with_faces']}")
    for col in ("det_score", "face_px", "blur", "abs_yaw"):
        print(f"{col}: " + " ".join(f"p{p}={st[f'{col}_p{p}']:.3g}" for p in (5, 25, 50, 75, 95)))
    return 0


def _cmd_people_calibrate(config_path: str) -> int:
    from pmm.people.calibrate import MIN_DECISIONS, calibrate

    settings, conn = _open(config_path)
    try:
        r = calibrate(conn, settings.people)
    finally:
        conn.close()
    print(f"decisions={r['n_decisions']} (propose_threshold={settings.people.propose_threshold}"
          f" review_threshold={settings.people.review_threshold})")
    for part in ("folder", "person"):
        p = r[part]
        print(f"[{part}] score band: same / different")
        for band, c in p["bands"].items():
            print(f"  {band:.2f}  {c['same']} / {c['different']}")
        fs, rs = p["false_same_rate"], p["review_band_same_rate"]
        print(f"  different above propose_threshold: {'-' if fs is None else f'{fs:.1%}'}"
              f"  same in the review band: {'-' if rs is None else f'{rs:.1%}'}")
    if r["n_decisions"] < MIN_DECISIONS:
        print(f"判断が {r['n_decisions']} 件。{MIN_DECISIONS} 件で見直しの案を出します")
    elif r["suggest_propose"] is not None:
        print(f"suggested propose_threshold: {r['suggest_propose']:.2f}")
    return 0


def _cmd_framegrab(config_path: str) -> int:
    from pathlib import Path

    from pmm.analysis.store import FeatureStore
    from pmm.dims import DINO_DIM
    from pmm.framegrab import fine

    from pmm import progress as pg

    settings, conn = _open(config_path)
    s: dict = {}
    bar = pg.get()
    seen = [0]

    def progress(st: dict, elapsed: float) -> None:
        if bar.name != "切り抜きの照合":
            bar.phase("切り抜きの照合", st["candidates"])
        bar.advance(st["processed"] - seen[0])
        seen[0] = st["processed"]

    try:
        with FeatureStore(conn, Path(settings.data_dir) / "features" / "dino", "dino", DINO_DIM, read_only=True) as store:
            fine.run_framegrab(conn, settings, store, s, progress)
    except fine.FramegrabDatabaseError as e:
        print(f"止まりました: {e}")
        print("終わった画像は保存されています。もう一度 pmm framegrab を実行すると続きから進みます。")
        return 1
    except KeyboardInterrupt:
        print("中断しました。終わった画像は保存されています。もう一度実行すると続きから進みます。")
        return 130
    finally:
        bar.end_phase()
        conn.close()
    print(f"切り抜きの照合が終わりました: {s.get('processed', 0):,}件（見つかったもの {s['matched']:,}件）")
    print(f"candidates={s['candidates']} matched={s['matched']} not_grab={s['not_grab']} errors={s['errors']}")
    return 0


def _cmd_check_env(config_path: str) -> int:
    from datetime import datetime

    from pmm.envcheck import run_env_check

    settings = _load_settings(config_path)
    report_path = settings.data_dir / "reports" / f"envcheck-{datetime.now():%Y%m%d-%H%M}.md"
    results = run_env_check(settings, report_path)
    for r in results:
        print(f"[{'OK' if r.ok else 'NG'}] {r.name}: {r.detail}")
    print(f"記録: {report_path}")
    return 0 if all(r.ok for r in results) else 1


def _load_models(settings):
    from pmm.analysis.models import load_dino, load_face_model
    from pmm.analysis.pipeline import Models

    return Models(
        face=load_face_model(settings.models_dir),
        dino=load_dino(settings.models_dir, settings.analysis.use_fp16),
    )


def _print_analyze_report(report) -> None:
    print(f"done={report.done} errors={report.errors} retried={report.retried}")
    for line in report.error_messages[:20]:
        print(f"  {line}")
    if len(report.error_messages) > 20:
        print(f"  …ほかに {len(report.error_messages) - 20} 件")


def _cmd_analyze(config_path: str, limit: int | None) -> int:

    from pmm.analysis.pipeline import AnalysisAborted, analyze

    from pmm import progress as pg

    settings, conn = _open(config_path)
    bar = pg.get()
    try:
        models = _load_models(settings)
        try:
            report = analyze(conn, settings, models, limit=limit, progress=lambda r, kind: bar.advance(1, kind),
                             started=lambda kinds: bar.phase("解析", kinds=kinds))
        except KeyboardInterrupt:
            bar.end_phase()
            print("中断しました。途中のファイルは捨てました。もう一度実行すると続きから進みます。")
            return 130
        except AnalysisAborted as e:
            bar.end_phase()
            print(f"止めました: {e}")
            if e.report is not None:
                _print_analyze_report(e.report)
            return 1
    finally:
        bar.end_phase()
        conn.close()
    n = report.done + report.errors + report.retried
    print(f"解析が終わりました: {n:,}件" + (f"（エラー {report.errors:,}件）" if report.errors else ""))
    _print_analyze_report(report)
    return 0


def _cmd_measure(config_path: str, bench: bool = False, limit: int = 100) -> int:
    from datetime import datetime

    from pmm.db import db_path, open_db
    from pmm.scan.measure import run_measure

    settings = _load_settings(config_path)
    report_path = settings.data_dir / "reports" / f"measure-{datetime.now():%Y%m%d-%H%M}.md"
    from pmm import progress as pg

    conn = open_db(db_path(settings))
    try:
        s = run_measure(conn, settings, report_path, prog=pg.get())
    finally:
        conn.close()
    print(
        f"images={s.image_count} videos={s.video_count} video_hours={s.total_video_seconds / 3600:.1f} "
        f"av1={s.av1_count} sampled_frames={s.total_sampled_frames} probed={s.probed} errors={s.errors}"
    )
    print(f"記録: {report_path}")
    if bench:
        from pmm.analysis.pipeline import AnalysisAborted, analyze

        conn = open_db(db_path(settings))
        try:
            rep = analyze(conn, settings, _load_models(settings), limit=limit, bench=True)
        except KeyboardInterrupt:
            print("中断しました")
            return 130
        except AnalysisAborted as e:
            print(f"止めました: {e}")
            return 1
        finally:
            conn.close()
        _print_analyze_report(rep)
        t = rep.timings
        print(
            f"read={t['read_mb_per_s']:.1f}MB/s decode={t['decode_frames_per_s']:.1f}f/s "
            f"face={t['face_frames_per_s']:.1f}f/s dino={t['dino_frames_per_s']:.1f}f/s total={t['total_s']:.1f}s"
        )
    return 0


def _update_settings(config_path: str):


    return _load_settings(config_path)


def _cmd_tags(config_path: str, stats: bool = False, cpu: bool = False) -> int:
    """Stage 1c-2: tags of every person. Prints counts and times only (no names)."""

    from pmm.db import db_path, open_db
    from pmm.tags.model import load_tag_model
    from pmm.tags.run import run_tags, tag_stats

    settings = _load_settings(config_path)
    want_gpu = settings.tags.use_gpu and not cpu
    try:
        try:
            model = load_tag_model(settings.models_dir, settings.tags.model, gpu=want_gpu)
        except RuntimeError as e:
            if not (want_gpu and "CUDA" in str(e)):
                raise
            print("GPU が使えないため CPU で動かします")
            model = load_tag_model(settings.models_dir, settings.tags.model, gpu=False)
    except (OSError, RuntimeError, ValueError) as e:
        print(f"タグのモデルを読み込めません: {e}", file=sys.stderr)
        return 1
    from pmm import progress as pg

    conn = open_db(db_path(settings))
    bar = pg.get()
    try:
        if stats:
            print("語	種類	ファイル	人物	p50	p90	p99")
            for r in tag_stats(conn, settings, model):
                print(f"{r['name']}	{r['kind']}	{r['files']}	{r['units']}	{r['p50']:.3f}	{r['p90']:.3f}	{r['p99']:.3f}")
        else:
            run_tags(conn, settings, model, note=bar.note, prog=bar)
    except ValueError as e:  # a bad vocabulary file (settings error, worded for the owner)
        print(f"タグを付けられません: {e}", file=sys.stderr)
        return 1
    except RuntimeError as e:
        if "in use by another writer" not in str(e):
            raise
        print("特徴データを別の pmm が使っています。同時には動かせないので、終わってからやり直してください",
              file=sys.stderr)
        return 1
    finally:
        bar.end_phase()
        conn.close()
    return 0


def _tags_step(config_path: str, settings, cpu: bool) -> int:
    """The tags step of pmm update: without the model files it is skipped (and counts as done); pmm tags itself
    still fails loudly."""
    folder = settings.models_dir / "siglip2"
    if not all((folder / n).exists() for n in ("vision_model.onnx", "text_model.onnx", "tokenizer.json")):
        print("特徴タグのモデルがないため tags を飛ばしました（scripts\\download_models.ps1 を実行してください）")
        return 0
    return _cmd_tags(config_path, False, cpu)


def _cmd_lookup(config_path: str, cpu: bool = False, accuracy: bool = True) -> int:
    """The Pre lookup (spec 2026-11-23-pre-lookup 5.1): from saved faces only (reads no media). Counts only."""
    from pmm.lookup.accuracy import record_accuracy
    from pmm.lookup.build import build_lookup, load_reference

    settings, conn = _open(config_path)
    try:
        with _face_store(conn, settings) as store:
            reference = load_reference(conn, settings, store)  # shared with the accuracy below
            st = build_lookup(conn, settings, store, use_gpu=not cpu, reference=reference)
            print(f"人物さがしを作り直しました: Pre のファイル {st['pre_files']:,} 件（顔あり {st['files_with_rows']:,} 件）、"
                  f"人物別の人物 {st['ref_people']:,} 人（顔 {st['ref_faces']:,}）", flush=True)
            # spec 2026-12-03-lookup-accuracy: measured after every lookup (pmm update and the nightly task too)
            # it only watches: a failure here must not fail pmm lookup / pmm update / the nightly task
            acc = None
            if accuracy:
                try:
                    acc = record_accuracy(conn, settings, store, use_gpu=not cpu, reference=reference)
                except Exception as e:  # noqa: BLE001 -- reported, the lookup itself is already saved
                    conn.rollback()
                    print(f"人物さがしの当たり方を測れませんでした（{type(e).__name__}: {e}）。人物さがし自体は作り直してあります")
    finally:
        conn.close()
    if acc is not None and acc["n_files"]:
        print(f"人物さがしの当たり方: {100 * acc['n_right'] / acc['n_files']:.1f}%（正しい {acc['n_right']:,}・"
              f"別の人 {acc['n_wrong']:,}・候補なし {acc['n_none']:,}、人物 {acc['n_people']:,} 人、{acc['seconds']:.0f} 秒）")
    return 0


def _cmd_watch(config_path: str) -> int:
    """The Pre lookup window (spec 2026-11-23-pre-lookup 5.2)."""

    from pmm.lookup.window import run_watch

    return run_watch(_load_settings(config_path))


def _cmd_update(config_path: str, with_dups: bool = False, cpu: bool = False, with_tags: bool = True) -> int:
    """Stage 1c-3: one command after adding files. Each step resumes on its own, so stopping is safe; the first
    step that fails ends the run with its exit code. Prints counts and times only (no names)."""
    import time
    from datetime import datetime

    from pmm.db import db_path, open_db

    settings = _update_settings(config_path)
    started = datetime.now().isoformat(timespec="microseconds")
    steps = [("scan", lambda: _cmd_scan(config_path)), ("analyze", lambda: _cmd_analyze(config_path, None))]
    if with_dups:
        steps += [("dups", lambda: _cmd_dups(config_path)), ("framegrab", lambda: _cmd_framegrab(config_path))]
    steps.append(("people", lambda: _cmd_people(config_path, cpu)))
    # spec 2026-11-27-current-flow: the tags only name the new structure's folders, and the old Pre questions
    # (pmm pre) are no longer asked; both still run on their own (pmm tags, pmm pre)
    if with_tags and settings.people.target_dir:
        steps.append(("tags", lambda: _tags_step(config_path, settings, cpu)))
    steps.append(("lookup", lambda: _cmd_lookup(config_path, cpu)))
    from pmm import progress as pg

    times: list[str] = []
    bar = pg.get()
    for i, (name, run) in enumerate(steps, 1):
        print(f"== 手順 {i}/{len(steps)}: {name}", flush=True)
        t0 = time.monotonic()
        bar.prefix = f"手順 {i}/{len(steps)} "
        try:
            rc = run()
        finally:
            bar.end_phase()
            bar.prefix = ""
        times.append(f"{name}={time.monotonic() - t0:.1f}s")
        if rc != 0:
            print(f"手順 {name} で止まりました（終了コード {rc}）。もう一度 pmm update を実行すると続きから進みます")
            print("時間: " + " ".join(times))
            return rc
    conn = open_db(db_path(settings))
    try:
        new = conn.execute("SELECT COUNT(*) FROM files WHERE analyzed_at > ?", (started,)).fetchone()[0]
    finally:
        conn.close()
    print("時間: " + " ".join(times))
    print(f"増えたファイル {new} 件（解析が終わったもの）")
    return 0


def _cmd_scan(config_path: str) -> int:

    from pmm.scan.scanner import scan_roots

    from pmm import progress as pg

    settings, conn = _open(config_path)
    bar = pg.get()
    try:
        report = scan_roots(conn, settings, prog=bar)
    finally:
        bar.end_phase()
        conn.close()
    print(f"読み込みが終わりました: 新しい {report.new:,}件、変わった {report.changed:,}件、なくなった {report.missing:,}件"
          + (f"、表記だけ変わった {report.renamed:,}件" if report.renamed else "")
          + (f"、移った {report.moved:,}件（記録はそのまま）" if report.moved else ""))
    print(
        f"new={report.new} changed={report.changed} unchanged={report.unchanged} "
        f"missing={report.missing} renamed={report.renamed} moved={report.moved} other={len(report.other_files)} errors={len(report.errors)}"
    )
    for line in report.errors:
        print(f"読めなかった場所: {line}")
    if report.errors:
        print(f"読めなかった場所が {len(report.errors):,} 件あります。その中のファイルは、なくなったとは数えていません")
    if report.unreachable:
        # a root not read at all: the later steps would run on nothing new, and `pmm update` would look fine
        print(f"最上位フォルダに届きません: {'、'.join(report.unreachable)}。NAS と共有がつながっているか確かめてから、"
              "もう一度実行してください（ほかの最上位フォルダは読み込みました）")
        return 1
    return 0


class ConfigError(Exception):
    """The settings file cannot be used: its message is one worded line for the owner."""


def _load_settings(config_path: str):
    """Every command reads its settings here, so a mistake in the file is one worded line and exit code 2, not a
    traceback; errors of the command itself (e.g. the NAS not answering during a scan) are never mistaken for it."""
    import tomllib
    from pathlib import Path

    from pmm.config import load_settings

    path = Path(config_path)
    try:
        return load_settings(path)
    except FileNotFoundError:
        raise ConfigError(f"設定ファイルが見つかりません: {path}（config.example.toml をコピーして作ります）") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"設定ファイルの書き方に誤りがあります: {path}: {e}") from None
    except ValueError as e:
        raise ConfigError(f"設定の値に誤りがあります: {path}: {e}") from None
    except OSError as e:
        raise ConfigError(f"設定ファイルを読めません: {path}: {e.strerror or e}") from None


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    from pmm import runlog

    data_dir = None
    if args.command in runlog.LOGGED_COMMANDS:
        try:
            data_dir = _load_settings(args.config).data_dir
        except ConfigError:
            pass  # _dispatch reads the settings again and reports it as one line (no log to put it in)
    label = "pmm " + " ".join(argv if argv is not None else sys.argv[1:])
    return runlog.run_logged(data_dir, label, lambda: _dispatch_reported(args))


def _dispatch_reported(args) -> int:
    from pmm.fpsettings import FingerprintSettingsChanged

    try:
        return _dispatch(args)
    except (SchemaMismatch, FingerprintSettingsChanged) as e:
        print(e, file=sys.stderr)
        return 2
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 2


def _dispatch(args) -> int:
    if args.command == "scan":
        return _cmd_scan(args.config)
    if args.command == "check-env":
        return _cmd_check_env(args.config)
    if args.command == "measure":
        return _cmd_measure(args.config, args.bench, args.limit)
    if args.command == "dups":
        return _cmd_dups(args.config)
    if args.command == "framegrab":
        return _cmd_framegrab(args.config)
    if args.command == "resolve-op":
        return _cmd_resolve_op(args.config, args.op, args.as_state)
    if args.command == "serve":
        return _cmd_serve(args.config, open_browser=not (args.no_browser or _browser_suppressed_by_env()))
    if args.command == "menu":
        from pathlib import Path

        from pmm.menu import app

        return app.run_menu(Path.cwd())
    if args.command == "people":
        if args.stats:
            return _cmd_people_stats(args.config)
        if args.calibrate:
            return _cmd_people_calibrate(args.config)
        return _cmd_people(args.config, args.cpu)
    if args.command == "pre":
        return _cmd_pre(args.config)
    if args.command == "lookup":
        return _cmd_lookup(args.config, args.cpu, not args.no_accuracy)
    if args.command == "watch":
        return _cmd_watch(args.config)
    if args.command == "analyze":
        return _cmd_analyze(args.config, args.limit)
    if args.command == "update":
        return _cmd_update(args.config, args.with_dups, args.cpu, not args.no_tags)
    if args.command == "tags":
        return _cmd_tags(args.config, args.stats, args.cpu)
    return 0
