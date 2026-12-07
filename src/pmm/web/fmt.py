"""Template filters."""
from __future__ import annotations


def human_size(n) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def duration(s) -> str:
    if s is None:
        return "-"
    t = int(round(float(s)))
    h, rem = divmod(t, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def clock(s) -> str:
    """Seconds as mm:ss.s (minutes may exceed 59)."""
    if s is None:
        return "-"
    tenths = int(round(float(s) * 10))
    m, rem = divmod(tenths, 600)
    return f"{m:02d}:{rem // 10:02d}.{rem % 10}"


BATCH_KINDS = {"dup_retreat": "重複の退避", "framegrab_retreat": "切り抜きの退避", "person_move": "人物の移動"}

STATES = {
    "planned": "予定", "running": "実行中", "done": "完了", "skipped": "対象外", "ambiguous": "要確認",
    "undone": "元に戻した", "undo_skipped": "戻せなかった", "partially_undone": "一部だけ戻した",
    "recovered": "再開で完了", "executed": "実行済み",
}

REASONS = {
    "no_fingerprint": "指紋がない（解析が済んでいない）",
    "changed": "解析のあとで中身が変わった",
    "cross_device": "別のデータセット（名前の付け替えで動かせない）",
    "src_missing": "元のファイルが見つからない",
    "src_dir_missing": "元のフォルダが見つからない",
    "dst_missing": "退避先にファイルがない",
    "not_present": "スキャンで見つからなかった",
    "name_too_long": "名前やパスが長すぎる",
    "name_exists_retry": "同じ名前があり、番号を付けた",
    "sidecar_name_taken": "付属ファイルの名前が使われている",
    "keep_unavailable": "残す側のファイルが確かめられない",
    "keep_elsewhere": "別のグループでは残すと決めたファイル",
    "keep_missing": "残す側のファイルがない",
    "already_planned": "すでに別の予定に入っている",
    "dst_taken": "同じ移動先に別のファイルが入る予定",
    "already_retreated": "すでに退避済み",
    "parent_not_planned": "本体が予定に入っていない",
    "parent_not_back_yet": "本体がまだ戻っていない（次の取り消しで一緒に戻す）",
    "undo_started": "元に戻し始めた（途中で止まっていたら、次の「元に戻す」で確かめる）",
    "unknown_root": "設定にない最上位フォルダ",
    "unsupported_kind": "扱えない種類",
    "file_row_missing": "データベースに記録がない",
    "resolved_by_user": "ディスクを確かめて記録した",
    "missing_resolved_by_user": "移動元にも移動先にもなかった（確かめて対象外にした）",
    "in_renamed_folder": "名前を付け替える別の人物のフォルダの中にある（この移動のあと「置いてある人物の追加分」で移します）",
}


def batch_kind(k) -> str:
    return BATCH_KINDS.get(k, k or "-")


def state_label(s) -> str:
    return STATES.get(s, s or "-")


def reason_label(r) -> str:
    """Japanese text for a move reason code (the code itself stays shown beside it)."""
    if not r:
        return ""
    head = str(r).split(":", 1)[0]
    return REASONS.get(head, "")


# A batch's state in one vocabulary on every page (home, history, batch). "running" in the database means a run
# started and did not finish: nothing is moving unless the page is mid-request, so it reads as stopped.
BATCH_STATES = {
    "planned": "予定（まだ動かしていない）", "running": "途中で停止", "done": "移動済み",
    "undone": "元に戻した", "partially_undone": "一部だけ戻した",
}


def batch_state(s) -> str:
    return BATCH_STATES.get(s, s or "-")


def when(iso) -> str:
    """An ISO time as 11月11日 22:15 (the date alone when there is no time)."""
    from datetime import datetime
    try:
        d = datetime.fromisoformat(str(iso or ""))
    except ValueError:
        return str(iso or "")
    return f"{d.month}月{d.day}日" + (f" {d.hour}:{d.minute:02d}" if len(str(iso)) > 10 else "")
