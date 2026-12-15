"""Write tests/golden/*.json: what the old pmm's code answers for the rules the rewrite must keep (design doc 6.2).
The Rust side (pmm-core, pmm-domain) and the worker test against these files.

    .venv\\Scripts\\python scripts\\export_golden.py          # write the files
    .venv\\Scripts\\python scripts\\export_golden.py --check  # stop (exit 1) if a file differs from a new export

Runs with the old pmm's environment and only calls its pure functions: no settings file, DB or media is read.
Every input is made up here. The JSON is ASCII (\\u escapes), so no editor or tool can change the normalization of
a name. path_root.json is made on Windows (ntpath.normcase lower-cases with the OS's rules).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pmm.config import LookupSettings
from pmm.fs.naming import MAX_NAME_BYTES, name_key, pick_free_name_keys
from pmm.lookup.index import LookupIndex
from pmm.lookup.view import judge
from pmm.move.relocate import split

GOLDEN = Path(__file__).resolve().parents[1] / "tests" / "golden"
NFD_GA = "\u304b\u3099"  # が as か + the combining voiced mark
NFC_GA = "\u304c"


def _name(stem_char: str, total_bytes: int, ext: str = ".jpg") -> str:
    """A name of exactly total_bytes UTF-8 bytes: stem_char repeated, "a" for the bytes left over, and ext."""
    room = total_bytes - len(ext.encode())
    size = len(stem_char.encode())
    return stem_char * (room // size) + "a" * (room % size) + ext


def name_key_cases() -> list[dict[str, Any]]:
    names = [
        "",
        "IMG_0001.JPG",
        "img_0001.jpg",
        "Straße.png",  # casefold: ss
        "STRASSE.png",
        "ﬁle.jpg",  # the fi ligature casefolds to "fi"
        "ＡＢＣ１２３.jpg",  # full width letters: lower-cased, not narrowed
        "花子",
        "女優\\花子",
        NFD_GA + ".jpg",  # NFC makes it one character
        NFC_GA + ".jpg",
        "e\u0301clair.jpg",  # e + combining acute
        "\u212b.jpg",  # the angstrom sign: NFC makes it Å, then å
        "\u01c5",  # Dž, a title case letter
        "ΣΑΣ",  # casefold gives σ at the end too (not ς)
        "İstanbul",  # dotted capital I: "i" + combining dot
        "Ꭰ",  # Cherokee: casefold maps to the capital
        "\u1100\u1161.jpg",  # Hangul jamo: NFC makes one syllable
        "😀Smile.JPG",
        "👨\u200d👩\u200d👧.jpg",  # a ZWJ sequence stays as it is
        "a b\u3000c.jpg",  # an ideographic space stays
        _name("あ", 255),
        _name("A", 255, ".JPG"),
    ]
    return [{"in": n, "out": name_key(n)} for n in names]


def numbering_cases() -> list[dict[str, Any]]:
    """pick_free_name_keys: the name itself if free, else "stem (2).ext", "stem (3).ext"... up to `limit` names in
    all, never longer than MAX_NAME_BYTES UTF-8 bytes; None when none is free. `taken` is compared by name_key."""
    seq = ["a.jpg"] + [f"a ({n}).jpg" for n in range(2, 100)]
    cases: list[tuple[str, list[str], int]] = [
        ("a.jpg", [], 100),
        ("a.jpg", ["b.jpg"], 100),
        ("a.jpg", ["A.JPG"], 100),
        ("a.jpg", ["a.jpg", "a (2).jpg"], 100),
        ("a.jpg", ["a.jpg", "A (3).JPG"], 100),
        ("a.jpg", seq, 100),  # a (100).jpg is the 100th name
        ("a.jpg", seq + ["a (100).jpg"], 100),
        ("a.jpg", ["a.jpg", "a (2).jpg"], 2),
        ("README", ["readme"], 100),
        (".hidden", [".hidden"], 100),  # a dot at the start is not an extension
        ("archive.tar.gz", ["archive.tar.gz"], 100),
        ("name.", ["name."], 100),
        ("photo (2).jpg", ["photo (2).jpg"], 100),  # an existing number is not counted on
        (NFD_GA + ".jpg", [NFC_GA + ".jpg"], 100),
        ("😀.png", ["😀.PNG"], 100),
        ("女優\u3000花子.mp4", ["女優\u3000花子.mp4", "女優\u3000花子 (2).mp4"], 100),
        (_name("A", MAX_NAME_BYTES), [], 100),
        (_name("A", MAX_NAME_BYTES), [_name("A", MAX_NAME_BYTES)], 100),  # every numbered name is too long
        (_name("A", MAX_NAME_BYTES + 1), [], 100),  # too long even free
        (_name("A", MAX_NAME_BYTES - 4), [_name("A", MAX_NAME_BYTES - 4)], 100),  # " (2)" just fits
        (_name("A", MAX_NAME_BYTES - 4), [_name("A", MAX_NAME_BYTES - 4), _name("A", MAX_NAME_BYTES - 4)[:-4] + " (2).jpg"], 100),
        (_name("A", MAX_NAME_BYTES - 5), [_name("A", MAX_NAME_BYTES - 5)] + [_name("A", MAX_NAME_BYTES - 5)[:-4] + f" ({n}).jpg" for n in range(2, 10)], 100),  # " (10)" just fits
        (_name("あ", 252), [_name("あ", 252)], 100),  # 3-byte characters: " (2)" makes 256 bytes
        (_name("あ", 251), [_name("あ", 251)], 100),
        (_name("😀", 255), [], 100),
    ]
    out = []
    for name, taken, limit in cases:
        got = pick_free_name_keys(name, {name_key(t) for t in taken}, limit)
        out.append({"name": name, "taken": taken, "limit": limit, "out": got})
    return out


ROOTS = [
    ("人物", "X:\\Media\\人物"),
    ("Pre", "X:\\Media\\Pre"),
    ("PreSub", "X:\\Media\\Pre\\sub"),  # inside Pre: the longest match wins
    ("Share", "\\\\server\\share\\photos"),
    ("Slash", "Y:/Data/Ä/"),  # forward slashes and a trailing one in the setting
]


def path_root_cases() -> list[dict[str, Any]]:
    """relocate.split: an absolute path -> [root name, the path under it] by the longest root (compared with
    ntpath.normcase after ntpath.normpath; the rest keeps its case), or None. The root folder itself is None."""
    settings = SimpleNamespace(roots=[SimpleNamespace(name=n, path=p) for n, p in ROOTS])
    paths = [
        "X:\\Media\\Pre\\a.jpg",
        "x:\\media\\pre\\A.JPG",
        "X:/Media/Pre/a/b.jpg",
        "X:\\Media\\Pre\\\\a\\\\b.jpg",
        "X:\\Media\\Pre\\x\\..\\y.jpg",
        "X:\\Media\\Pre\\.\\y.jpg",
        "X:\\Media\\Pre",
        "X:\\Media\\Pre\\",
        "X:\\Media\\Pre2\\a.jpg",
        "X:\\Media\\Prefix.jpg",
        "X:\\Media\\Pre\\sub\\a.jpg",
        "X:\\Media\\Pre\\subway\\a.jpg",
        "X:\\Media\\PRE\\SUB\\a.jpg",
        "X:\\Media\\人物\\女優\\花子\\写真.jpg",
        "X:\\Media\\人物\\😀\\" + NFD_GA + ".jpg",  # the rest is not normalized
        "\\\\server\\share\\photos\\2024\\a.jpg",
        "\\\\SERVER\\Share\\Photos\\a.jpg",
        "Y:\\Data\\Ä\\a.jpg",
        "Y:\\data\\ä\\a.jpg",
        "W:\\Media\\Pre\\a.jpg",
        "Media\\Pre\\a.jpg",
        "",
    ]
    out = []
    for p in paths:
        got = split(settings, p)
        out.append({"path": p, "out": None if got is None else list(got)})
    return out


LOOKUP = LookupSettings()


def judge_cases() -> list[dict[str, Any]]:
    """lookup.view.judge over one folder's files. rows: file -> its most alike person ([root, folder]), how alike
    (at least `mid` to count), and the face pair; same: file -> the persons with a file of the same content.
    Out: up to 3 candidates (most files, then most same files, then the highest median, then the person key) and
    whether the top one makes the folder a candidate (1 file of 1, else at least 2 and folder_share of the files
    with a face or a same file; any same file of the top person is enough)."""
    a, b, c, d = ("人物", "女優\\花子"), ("人物", "女優\\桜"), ("人物", "モデル\\B"), ("人物", "A")

    def row(person, score, q=None, r=None):
        return [list(person), score, q, r]

    cases: list[tuple[str, list[int], dict[int, list], dict[int, list]]] = [
        ("empty", [], {}, {}),
        ("one face file, mid", [1], {1: row(a, 0.65, 11, 21)}, {}),
        ("one face file, below mid", [1], {1: row(a, 0.55)}, {}),
        ("exactly mid counts", [1], {1: row(a, LOOKUP.mid)}, {}),
        ("faceless files do not count", [1, 2, 3], {1: row(a, 0.8)}, {}),
        ("2 of 10: below folder_share", list(range(1, 11)), {i: row(a if i <= 2 else b, 0.9 if i <= 2 else 0.5) for i in range(1, 11)}, {}),
        ("3 of 10: at folder_share", list(range(1, 11)), {i: row(a if i <= 3 else b, 0.9 if i <= 3 else 0.5) for i in range(1, 11)}, {}),
        ("2 of 7: need 2.1", list(range(1, 8)), {i: row(a if i <= 2 else b, 0.8 if i <= 2 else 0.1) for i in range(1, 8)}, {}),
        ("3 of 7", list(range(1, 8)), {i: row(a if i <= 3 else b, 0.8 if i <= 3 else 0.1) for i in range(1, 8)}, {}),
        ("median at high", [1, 2], {1: row(a, 0.65, 1, 2), 2: row(a, 0.75, 3, 4)}, {}),
        ("median below high", [1, 2, 3], {1: row(a, 0.62), 2: row(a, 0.69), 3: row(a, 0.95)}, {}),
        ("the best pair is kept", [1, 2, 3], {1: row(a, 0.7, 10, 20), 2: row(a, 0.9, 11, 21), 3: row(a, 0.8, 12, 22)}, {}),
        ("tie on files: higher median first", [1, 2, 3, 4], {1: row(a, 0.61), 2: row(a, 0.62), 3: row(b, 0.8), 4: row(b, 0.9)}, {}),
        ("tie on everything: person key order", [1, 2], {1: row(b, 0.8), 2: row(a, 0.8)}, {}),
        ("tie on everything: key order of roots too", [1, 2], {1: row(("人物", "x"), 0.8), 2: row(("Pre", "x"), 0.8)}, {}),
        ("top 3 only", [1, 2, 3, 4, 5, 6, 7], {1: row(a, 0.8), 2: row(a, 0.8), 3: row(b, 0.8), 4: row(b, 0.7), 5: row(c, 0.9), 6: row(d, 0.99), 7: row(d, 0.98)}, {}),
        ("same file only", [1], {}, {1: [list(a)]}),
        ("same file makes the top a candidate", list(range(1, 11)), {i: row(b, 0.5) for i in range(2, 11)}, {1: [list(a)]}),
        ("same file of the second does not", list(range(1, 13)), {**{i: row(a, 0.8) for i in (1, 2, 3)}, 4: row(b, 0.8), **{i: row(c, 0.5) for i in range(6, 13)}}, {5: [list(b)]}),
        ("a same file breaks a tie of files", [1, 2, 3, 4], {1: row(a, 0.9), 2: row(a, 0.9), 3: row(b, 0.6)}, {4: [list(b)]}),
        ("same beats face on a tie of files", [1], {1: row(a, 0.8)}, {1: [list(b)]}),
        ("same and face of one person count once", [1, 2], {1: row(a, 0.8), 2: row(a, 0.7)}, {1: [list(a), list(b)]}),
        ("a file with two same persons", [1, 2, 3], {}, {1: [list(a), list(b)], 2: [list(b)]}),
    ]
    out = []
    for title, fids, rows, same in cases:
        index = LookupIndex(
            roots={},
            files={},
            rows={f: [(tuple(r[0]), r[1], r[2], r[3])] for f, r in rows.items()},
            people={},
            lookup=LOOKUP,
            same={f: tuple(tuple(p) for p in ps) for f, ps in same.items()},
        )
        cands, has = judge(index, fids)
        out.append({
            "title": title,
            "files": fids,
            "rows": {str(f): r for f, r in sorted(rows.items())},
            "same": {str(f): ps for f, ps in sorted(same.items())},
            "out": {
                "cands": [
                    {"person": list(x.person), "name": x.name, "level": x.level, "n_files": x.n_files,
                     "n_same": x.n_same, "pre_face": x.pre_face, "ref_face": x.ref_face}
                    for x in cands
                ],
                "has_candidate": has,
            },
        })
    return out


def files() -> dict[str, dict[str, Any]]:
    about = "made by scripts/export_golden.py from the old pmm's code; do not edit by hand"
    return {
        "name_key.json": {"about": about, "rule": "pmm.fs.naming.name_key: NFC, then casefold",
                          "cases": name_key_cases()},
        "numbering.json": {"about": about, "rule": "pmm.fs.naming.pick_free_name_keys",
                           "max_name_bytes": MAX_NAME_BYTES, "cases": numbering_cases()},
        "path_root.json": {"about": about + " (on Windows)", "rule": "pmm.move.relocate.split",
                           "roots": [{"name": n, "path": p} for n, p in ROOTS], "cases": path_root_cases()},
        "judge.json": {"about": about, "rule": "pmm.lookup.view.judge",
                       "lookup": {"high": LOOKUP.high, "mid": LOOKUP.mid, "folder_share": LOOKUP.folder_share},
                       "cases": judge_cases()},
    }


def render(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=True, indent=1) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--check", action="store_true", help="書き出さずに、今のファイルと同じかだけを確かめる")
    a = p.parse_args(argv)
    if sys.platform != "win32":
        print("path_root.json は Windows で作ります（ntpath.normcase が OS の規則で小文字にする）", file=sys.stderr)
        return 2
    differ = []
    for name, data in files().items():
        text, path = render(data), GOLDEN / name
        if a.check:
            if not path.is_file() or path.read_text(encoding="ascii") != text:
                differ.append(name)
        else:
            path.write_text(text, encoding="ascii", newline="\n")
            print(f"wrote {path}")
    if differ:
        print(f"tests/golden の {', '.join(differ)} が旧 pmm の答えと違います: "
              r".venv\Scripts\python scripts\export_golden.py で書き直して、差分を確かめてください", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
