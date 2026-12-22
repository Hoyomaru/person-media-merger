"""`pmm-worker <command> --data-dir <path> [--config <path>] [command arguments]` (design doc 4.2).

Every run: take stdout for JSON Lines, parse the arguments, take the command's lock, open the DB and check its
version, record the run in worker_runs (not `serve`, which writes nothing), write `hello`, run the command, then
`result` and `bye`. Any way of ending
writes `bye` last, and the exit code says how it ended (errors.ExitCode).
"""

import argparse
import importlib.metadata
import json
import os
import sys
import time
import tomllib
import traceback
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from pmm_worker import config, db, demo, init, locks, migrate, probe, scan
from pmm_worker.cancel import CancelWatch
from pmm_worker.errors import Cancelled, ExitCode, WorkerError
from pmm_worker.protocol import Emitter, take_stdout


@dataclass
class Context:
    args: argparse.Namespace
    data_dir: Path
    config: dict[str, Any]
    conn: Any  # sqlite3.Connection
    run_id: int
    emit: Emitter
    cancel: CancelWatch


@dataclass(frozen=True)
class Command:
    run: Callable[[Context], dict[str, Any]]
    lock: str | None  # a key of locks.LOCK_FILES, or None
    # False: the command makes its own DB (init, migrate, demo) or needs none (probe). No DB is opened, `hello` has run_id
    # null and a command that makes a DB records its own worker_runs row; Context.conn is None and Context.run_id 0
    opens_db: bool = True
    # True: it reads requests on stdin itself (no cancel watch) and writes nothing, so no worker_runs row; `hello`
    # has run_id null and ready true
    serves: bool = False


class _Parser(argparse.ArgumentParser):
    # argparse's own exit code 2 would read as "GPU failure": report wrong arguments as exit code 4
    def error(self, message: str) -> NoReturn:
        raise WorkerError(ExitCode.BAD_ARGS, "config", "引数が正しくありません", message)


def _ping(ctx: Context) -> dict[str, Any]:
    """Checks the worker end to end without touching any media: used by the tests here and by pmm-worker-client's."""
    a = ctx.args
    if a.noise:
        # must end up in the log, not on the JSON Lines stdout
        print("noise from print()")
        os.write(1, b"noise from fd 1\n")
    ctx.emit.phase("ping", "確かめ", a.steps)
    for done in range(1, a.steps + 1):
        ctx.cancel.check()
        if a.step_ms:
            time.sleep(a.step_ms / 1000)
        ctx.emit.progress("ping", done, a.steps, counts={"ok": done}, force=done == a.steps)
    if a.fail == "gpu":
        raise WorkerError(ExitCode.GPU_ABORTED, "gpu", "GPU が使えなくなったので止めました", "ping --fail gpu")
    if a.fail == "internal":
        raise RuntimeError("ping --fail internal")
    return {"steps": a.steps}


def _scan(ctx: Context) -> dict[str, Any]:
    settings = config.load(ctx.config)
    roots = scan.pick_roots(settings, ctx.args.roots)
    return scan.scan_roots(ctx.conn, settings, ctx.emit, ctx.cancel, roots).summary()


def _migrate(ctx: Context) -> dict[str, Any]:
    a = ctx.args
    return migrate.migrate(
        a.from_db,
        a.from_data,
        ctx.data_dir,
        config.load(ctx.config),
        ctx.emit,
        ctx.cancel,
        _args_json(a),
        dry_run=a.dry_run,
    )


def _demo(ctx: Context) -> dict[str, Any]:
    return demo.make(ctx.data_dir, ctx.emit, ctx.cancel, _args_json(ctx.args))


def _init(ctx: Context) -> dict[str, Any]:
    a = ctx.args
    return init.init(ctx.data_dir, a.person_root, a.unsorted_root, _args_json(a))


def _probe(ctx: Context) -> dict[str, Any]:
    models = config.load_models(ctx.config)
    return probe.probe(models.path(ctx.data_dir), ctx.emit, ctx.cancel)


def _file_ids(text: str | None, flag: str = "--file-ids") -> list[int] | None:
    if text is None:
        return None
    try:
        ids = json.loads(text)
    except ValueError:
        ids = None
    if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids):
        raise WorkerError(ExitCode.BAD_ARGS, "config", f"{flag} は正の整数の JSON 配列にしてください", repr(text))
    return ids


def _load_models(models_dir: Path, face_model: str, emit: Emitter) -> Any:
    """The pipeline.Models analysis uses with this meta.face_model and the files there are (probe.models_for)."""
    missing = probe.models_for(models_dir, face_model)
    if missing:
        emit.item(
            "warn",
            f"新しいモデルのファイルがないので、古い顔のモデルだけで解析します（{models_dir}）: "
            + probe.names_of(missing, models_dir),
        )
    # heavy (onnxruntime, PyAV, OpenCV): only for this command
    from pmm_worker.analysis import models, pipeline

    def load() -> Any:
        old_face = face_model == "buffalo_l"
        face = models.load_face_model(models_dir, recognition=old_face)
        return pipeline.Models(face, old_face, None if missing else pipeline.load_new_models(models_dir))

    return _load(load)


def _load(load: Callable[[], Any]) -> Any:
    try:
        return load()
    except Exception as e:
        raise WorkerError(
            ExitCode.GPU_ABORTED,
            "gpu",
            "モデルを GPU に読み込めませんでした。worker probe で確かめてください",
            f"{type(e).__name__}: {e}",
        ) from e


def _analyze(ctx: Context) -> dict[str, Any]:
    settings = config.load(ctx.config)
    file_ids = _file_ids(ctx.args.file_ids)
    sql = f"SELECT EXISTS (SELECT 1 FROM files WHERE {db.PENDING_MEDIA}"
    params: list[Any] = []
    if file_ids is not None:
        sql += " AND id IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(file_ids))
    if not ctx.conn.execute(sql + ")", params).fetchone()[0]:
        # nothing to analyze: done without the models (a demo or a data_dir set up without them)
        ctx.emit.phase("analyze", "解析", 0)
        return {"done": 0, "errors": 0, "retried": 0, "timings": {}}
    loaded = _load_models(settings.models.path(ctx.data_dir), db.face_model(ctx.conn), ctx.emit)
    from pmm_worker.analysis import pipeline

    try:
        report = pipeline.analyze(
            ctx.conn, settings, ctx.data_dir, loaded, ctx.emit, ctx.cancel, limit=ctx.args.limit, file_ids=file_ids
        )
    except pipeline.AnalysisAborted as e:
        raise WorkerError(
            ExitCode.GPU_ABORTED,
            "gpu",
            "GPU で解析できなくなったので止めました（解析の済んだファイルは残っています）",
            str(e),
        ) from e
    return report.summary()


def _reembed(ctx: Context) -> dict[str, Any]:
    settings = config.load(ctx.config)
    models_dir = settings.models.path(ctx.data_dir)
    todo = ctx.conn.execute(f"SELECT EXISTS (SELECT 1 FROM files WHERE {db.LACKS_NEW_VECTORS})").fetchone()[0]
    if todo:  # with nothing to do it needs no models
        probe.check_model_files(models_dir, ("face", *probe.NEW_MODELS))
    from pmm_worker.analysis import pipeline, reembed  # heavy (onnxruntime, PyAV, OpenCV): only for this command

    loaded = _load(lambda: reembed.load_models(models_dir)) if todo else None
    try:
        report = reembed.reembed(ctx.conn, settings, ctx.data_dir, loaded, ctx.emit, ctx.cancel, limit=ctx.args.limit)
    except pipeline.AnalysisAborted as e:
        raise WorkerError(
            ExitCode.GPU_ABORTED,
            "gpu",
            "GPU で特徴を作れなくなったので止めました（済んだファイルの特徴は残っています）",
            str(e),
        ) from e
    return report.summary()


def _thumbs(ctx: Context) -> dict[str, Any]:
    from pmm_worker import thumbnails  # heavy (PyAV, OpenCV): only for this command

    ids = _file_ids(ctx.args.file_ids) or []
    return thumbnails.make_thumbs(ctx.conn, config.load(ctx.config), ctx.data_dir, ids, ctx.emit, ctx.cancel).summary()


def _crops(ctx: Context) -> dict[str, Any]:
    from pmm_worker import crops  # heavy (PyAV, OpenCV): only for this command

    ids = _file_ids(ctx.args.face_ids, "--face-ids") or []
    if ctx.args.size > crops.MAX_SIZE:
        raise WorkerError(
            ExitCode.BAD_ARGS, "config", f"--size は {crops.MAX_SIZE} 以下にしてください", str(ctx.args.size)
        )
    return crops.make_crops(
        ctx.conn, config.load(ctx.config), ctx.data_dir, ids, ctx.args.size, ctx.emit, ctx.cancel
    ).summary()


def _folder_stats(ctx: Context) -> dict[str, Any]:
    from pmm_worker import folder_stats  # numpy and scipy: only for this command

    return folder_stats.folder_stats(ctx.conn, config.load(ctx.config), ctx.data_dir, ctx.emit, ctx.cancel).summary()


def _what(text: str) -> set[str]:
    from pmm_worker.match_people import WHAT

    parts = {p.strip() for p in text.split(",") if p.strip()}
    if not parts or not parts <= set(WHAT):
        raise WorkerError(
            ExitCode.BAD_ARGS, "config", f"--what は {','.join(WHAT)} から選んでカンマで区切ってください", repr(text)
        )
    return parts


def _match_people(ctx: Context) -> dict[str, Any]:
    from pmm_worker import match_people  # numpy (and the GPU search): only for this command

    what = _what(ctx.args.what)
    return match_people.match_people(
        ctx.conn,
        config.load(ctx.config),
        ctx.data_dir,
        ctx.emit,
        ctx.cancel,
        ctx.run_id,
        what,
        use_gpu=not ctx.args.cpu,
        scene=ctx.args.scene,
    ).summary()


def _compare_models(ctx: Context) -> dict[str, Any]:
    from pmm_worker import compare_models  # numpy and scipy (and the GPU search): only for this command

    return compare_models.compare_models(
        ctx.conn, config.load(ctx.config), ctx.data_dir, ctx.emit, ctx.cancel, use_gpu=not ctx.args.cpu
    )


def _framegrab(ctx: Context) -> dict[str, Any]:
    settings = config.load(ctx.config)
    if ctx.args.measure:
        if ctx.args.limit is not None:
            raise WorkerError(ExitCode.BAD_ARGS, "config", "--limit は --measure と一緒には使えません", "--limit")
        from pmm_worker.framegrab import measure  # numpy (and the GPU search): only for this command

        return measure.measure(ctx.conn, settings, ctx.data_dir, ctx.emit, ctx.cancel, use_gpu=not ctx.args.cpu)
    from pmm_worker.framegrab import run  # PyAV, OpenCV (and the GPU search): only for this command

    report = run.framegrab(
        ctx.conn, settings, ctx.data_dir, ctx.emit, ctx.cancel, use_gpu=not ctx.args.cpu, limit=ctx.args.limit
    )
    return report.summary(settings)


def _serve(ctx: Context) -> dict[str, Any]:
    from pmm_worker import demo_faces, serve  # numpy, OpenCV (the models only once a request needs them)
    from pmm_worker.cancel import stdin_lines

    loader = demo_faces.load_models if demo_faces.is_demo(ctx.conn) else serve.load_models
    server = serve.Server(ctx.conn, config.load(ctx.config), ctx.data_dir, loader)
    return serve.serve(server, stdin_lines(), ctx.emit)


COMMANDS: dict[str, Command] = {
    "ping": Command(_ping, lock=None),
    # writes nothing, so no DB (it can run before migrate); the GPU lock keeps it off a running analysis
    "probe": Command(_probe, lock="gpu", opens_db=False),
    "scan": Command(_scan, lock="fs"),
    "analyze": Command(_analyze, lock="gpu"),
    "reembed": Command(_reembed, lock="gpu"),
    # in the app's GPU slot (design doc 5.4): the lock keeps it off a running analysis, whose faces it reads
    "folder-stats": Command(_folder_stats, lock="gpu"),
    "match-people": Command(_match_people, lock="gpu"),
    "compare-models": Command(_compare_models, lock="gpu"),
    "framegrab": Command(_framegrab, lock="gpu"),
    # no lock: they write only tool files under data_dir (each through a temporary file of its own), and the app
    # runs one at a time in its CPU slot (design doc 5.4)
    "thumbs": Command(_thumbs, lock=None),
    "crops": Command(_crops, lock=None),
    # no lock: it only reads; the app stops it before a GPU command starts (design doc 4.5)
    "serve": Command(_serve, lock=None, serves=True),
    "migrate": Command(_migrate, lock="fs", opens_db=False),
    # no lock: a lock file would be written into the folder that has to stay empty until demo (init) checks it
    "demo": Command(_demo, lock=None, opens_db=False),
    "init": Command(_init, lock=None, opens_db=False),
}


def _positive(text: str) -> int:
    try:
        n = int(text)
    except ValueError:
        n = 0
    if n < 1:
        raise argparse.ArgumentTypeError(f"not a positive integer: {text!r}")
    return n


def _parser() -> argparse.ArgumentParser:
    config_arg = _Parser(add_help=False)
    config_arg.add_argument("--config", type=Path, help="既定は <data-dir>/pmm.toml")
    common = _Parser(add_help=False, parents=[config_arg])
    common.add_argument("--data-dir", type=Path, required=True)
    p = _Parser(prog="pmm-worker", description="pmm のワーカー（stdout は JSON Lines だけ）")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=_Parser)
    ping = sub.add_parser("ping", parents=[common], help="ワーカーが動くかを確かめる（ファイルには触らない）")
    ping.add_argument("--steps", type=int, default=3)
    ping.add_argument("--step-ms", type=int, default=0)
    ping.add_argument("--lock", choices=sorted(locks.LOCK_FILES), help=argparse.SUPPRESS)
    ping.add_argument("--fail", choices=["gpu", "internal"], help=argparse.SUPPRESS)
    ping.add_argument("--noise", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("probe", parents=[common], help="解析できるかを確かめる（CUDA・モデルファイル・PyAV。何も書かない）")
    sc = sub.add_parser("scan", parents=[common], help="最上位フォルダを歩いて files と folders を合わせる（読むだけ）")
    sc.add_argument("--roots", help="走査する最上位フォルダの名前（カンマ区切り。既定はすべて）")
    an = sub.add_parser("analyze", parents=[common], help="未解析の画像と動画を解析する（顔・場面のベクトル・サムネ）")
    an.add_argument("--file-ids", help="解析するファイルの id（JSON の配列。既定は未解析のすべて）")
    an.add_argument("--limit", type=_positive, help="解析するファイルの数の上限")
    re = sub.add_parser(
        "reembed",
        parents=[common],
        help="解析済みのファイルを読み直し、新しいモデルの特徴だけを足す（顔とコマの行は変えない）",
    )
    re.add_argument("--limit", type=_positive, help="読み直すファイルの数の上限")
    sub.add_parser(
        "folder-stats",
        parents=[common],
        help="人物別のフォルダの統計を作り、役割を推定する（持ち主が決めた役割は変えない）",
    )
    mp = sub.add_parser(
        "match-people",
        parents=[common],
        help="振り分け・統合・混入の候補を作り直す",
    )
    mp.add_argument("--what", default="pre,pairs,outliers", help="作るもの（pre,pairs,outliers。既定はすべて）")
    # asked for by the app: one older than the 「場面」 mark would take these candidates for faces
    mp.add_argument(
        "--scene", action="store_true", help="顔のないファイルに、場面の似ている人物も候補に出す（pre と一緒に）"
    )
    mp.add_argument("--cpu", action="store_true", help="GPU を使わずに探す（遅い。答えは同じ）")
    cm = sub.add_parser(
        "compare-models",
        parents=[common],
        help="新旧の顔のモデルと場面のモデルの当たり具合を比べる（候補も判断も変えない。数字だけ）",
    )
    cm.add_argument("--cpu", action="store_true", help="GPU を使わずに探す（遅い。答えは同じ）")
    fg = sub.add_parser("framegrab", parents=[common], help="動画のコマを切り出した画像を探す")
    fg.add_argument(
        "--measure",
        action="store_true",
        help="見つかっている切り抜きで、粗い絞り込みのしきい値ごとの見つかり方と調べる量を数える（何も書かない）",
    )
    fg.add_argument("--cpu", action="store_true", help="GPU を使わずに探す（遅い。答えは同じ）")
    fg.add_argument("--limit", type=_positive, help="精査する画像の数の上限（似ている順。速さを測るとき）")
    th = sub.add_parser(
        "thumbs", parents=[common], help="未解析のファイルのサムネだけを作る（CPU。あるサムネは変えない）"
    )
    th.add_argument("--file-ids", required=True, help="ファイルの id（JSON の配列）")
    cr = sub.add_parser("crops", parents=[common], help="顔の切り抜きを元のファイルから作る（data_dir/crops）")
    cr.add_argument("--face-ids", required=True, help="顔の id（JSON の配列）")
    cr.add_argument("--size", type=_positive, default=160, help="切り抜きの一辺（px。既定は 160）")
    sub.add_parser(
        "serve",
        parents=[common],
        help="常駐して stdin の要求に答える（検索の顔の切り出し・人物とファイルを探す・同じ中身。何も書かない）",
    )
    mg = sub.add_parser(
        "migrate",
        parents=[config_arg],
        help="旧 pmm（版 25）の DB と data_dir から新しい data_dir を作る（旧には書かない）",
    )
    mg.add_argument("--from", dest="from_db", type=Path, required=True, help="旧 pmm.sqlite")
    mg.add_argument("--from-data", type=Path, required=True, help="旧 data_dir")
    # the new data_dir is this command's --data-dir: an existing folder without pmm.sqlite (the config may be in it)
    mg.add_argument("--to-data", dest="data_dir", type=Path, required=True, help="新しい data_dir（あるフォルダ）")
    mg.add_argument("--dry-run", action="store_true", help="検査と件数だけ（何も作らない）")
    dm = sub.add_parser("demo", help="作り物のデモ（data_dir と最上位フォルダ）を空のフォルダに作る")
    # the folder is this command's --data-dir; the data_dir itself is made inside it (<to>\data)
    dm.add_argument("--to", dest="data_dir", type=Path, required=True, help="空のフォルダ（あるもの）")
    dm.set_defaults(config=None)
    it = sub.add_parser("init", help="新しい data_dir（空の DB と pmm.toml）を空のフォルダに作る")
    it.add_argument("--data-dir", type=Path, required=True, help="空のフォルダ（あるもの）")
    it.add_argument("--person-root", type=Path, required=True, help="人物ごとのフォルダがある最上位フォルダ")
    it.add_argument("--unsorted-root", type=Path, help="まだ振り分けていないファイルの最上位フォルダ")
    it.set_defaults(config=None)
    return p


def _load_config(data_dir: Path, given: Path | None) -> dict[str, Any]:
    path = given if given is not None else data_dir / "pmm.toml"
    if not path.is_file():
        if given is not None:
            raise WorkerError(ExitCode.BAD_ARGS, "config", "設定ファイルがありません", f"no config at {path}")
        return {}
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise WorkerError(ExitCode.BAD_ARGS, "config", "設定ファイルを読めません", f"{path}: {e}") from e


def _args_json(args: argparse.Namespace) -> dict[str, Any]:
    return {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()}


def _worker_version() -> str:
    try:
        return importlib.metadata.version("pmm-worker")
    except importlib.metadata.PackageNotFoundError:
        return "0+unknown"


_BYE_STATUS = {ExitCode.GPU_ABORTED: "aborted", ExitCode.CANCELLED: "cancelled"}


def _status_of(e: BaseException) -> str:
    if isinstance(e, Cancelled):
        return "cancelled"
    if isinstance(e, WorkerError):
        return _BYE_STATUS.get(e.code, "failed")
    return "failed"


def _run(argv: list[str] | None, emit: Emitter) -> tuple[ExitCode, str]:
    try:
        with ExitStack() as stack:
            args = _parser().parse_args(argv)
            command = COMMANDS[args.cmd]
            data_dir: Path = args.data_dir
            if not data_dir.is_dir():
                raise WorkerError(ExitCode.BAD_ARGS, "config", "データの場所がありません", f"no directory {data_dir}")
            config = _load_config(data_dir, args.config)
            lock = command.lock or getattr(args, "lock", None)
            if lock is not None:
                stack.enter_context(locks.hold(data_dir, lock))
            if not command.opens_db:
                emit.hello(
                    cmd=args.cmd, run_id=None, worker_version=_worker_version(), schema_version=db.SCHEMA_VERSION
                )
                cancel = CancelWatch()
                cancel.start()
                summary = command.run(Context(args, data_dir, config, None, 0, emit, cancel))
                emit.result(summary)
                return ExitCode.OK, "done"
            conn = db.open_db(data_dir)
            stack.callback(conn.close)
            if command.serves:
                emit.hello(
                    cmd=args.cmd,
                    run_id=None,
                    worker_version=_worker_version(),
                    schema_version=db.SCHEMA_VERSION,
                    ready=True,
                )
                summary = command.run(Context(args, data_dir, config, conn, 0, emit, CancelWatch()))
                emit.result(summary)
                return ExitCode.OK, "done"
            run_id = db.start_run(conn, args.cmd, _args_json(args))
            emit.hello(cmd=args.cmd, run_id=run_id, worker_version=_worker_version(), schema_version=db.SCHEMA_VERSION)
            cancel = CancelWatch()
            cancel.start()
            try:
                summary = command.run(Context(args, data_dir, config, conn, run_id, emit, cancel))
            except BaseException as e:
                try:
                    db.finish_run(conn, run_id, _status_of(e), None)
                except Exception:  # noqa: BLE001 - keep the original failure; this one only goes to the log
                    traceback.print_exc()
                raise
            emit.result(summary)
            db.finish_run(conn, run_id, "done", summary)
        return ExitCode.OK, "done"
    except Cancelled:
        return ExitCode.CANCELLED, "cancelled"
    except WorkerError as e:
        emit.error(code=e.code, kind=e.kind, message=e.message, detail=e.detail)
        return e.code, _status_of(e)
    except Exception as e:  # noqa: BLE001 - any other failure is exit code 1 with an `error` line, as the protocol says
        traceback.print_exc()
        emit.error(
            code=ExitCode.FAILED,
            kind="internal",
            message="想定外のエラーで止まりました",
            detail=f"{type(e).__name__}: {e}",
        )
        return ExitCode.FAILED, "failed"


def main(argv: list[str] | None = None) -> int:
    started = time.monotonic()
    emit = Emitter(take_stdout())
    code, status = _run(argv, emit)
    emit.bye(status, time.monotonic() - started)
    return int(code)


def entry() -> None:
    """The pmm-worker executable: main(), then end at once. The cancel watch blocks reading stdin, which the app
    keeps open; a normal interpreter shutdown would wait on that read and die with "Fatal Python error"
    (a crash after bye). stdout is unbuffered, so everything is written by now."""
    code = main()
    sys.stderr.flush()
    os._exit(code)


if __name__ == "__main__":
    entry()
