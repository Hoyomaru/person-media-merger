"""Check the review app's pages: accessibility (axe-core), keyboard focus, and screenshots compared with a baseline.

Runs against the demo server (scripts/ui_demo.py), never against real data. Needs Playwright and a copy of
axe-core; both are tools only, kept out of the app's own environment:

    python -m venv <tools-venv>; <tools-venv>\\Scripts\\pip install playwright
    npm pack axe-core   (then unpack; the file is package/axe.min.js)

    <tools-venv>\\Scripts\\python.exe scripts\\ui_check.py --axe <axe.min.js> --out <folder> [--baseline <folder>]
        [--chrome <chrome.exe>] [--base http://127.0.0.1:8791] [--base-notags http://127.0.0.1:8792]

--base-notags is a second demo started with `ui_demo.py --no-tags --port 8792` (no feature-tag run): the
"tags not computed yet" states of the assign screen, a person's page and the move preview.

Writes <out>/<scheme>-<page>.png and <out>/report.json. With --baseline, each screenshot is compared with the
same file there and the share of changed pixels is reported. Exit code 1 if axe finds problems, a Tab stop has
no visible focus, or a screenshot changed by more than --max-diff.
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

PAGES = [
    "/", "/dups?lane=normal", "/dups?lane=attention", "/dups?lane=sure", "/dups?lane=normal&view=list",
    "/dups?lane=attention&view=list", "/dups?lane=sure&view=list", "/moves/preview?kind=dup_retreat", "/moves",
    "/people?lane=pairs", "/people?lane=pairs&sub=attention", "/people?lane=files", "/people?lane=mix",
    "/people?lane=kinds", "/people/decisions?lane=pairs", "/people/decisions?lane=files",
    "/structure", "/structure/main", "/moves/preview?kind=person_move", "/moves/preview?kind=person_move&single=1",
    "/moves/preview?kind=person_move&additions=1", "/people?lane=pairs&new=1", "/people?lane=files&new=1", "/search",
    # feature tags (stage 1c-2): tags on the rows, narrowed by two tags, narrowed to nobody, a person whose name tags
    # differ from the live ones, a person with a tag taken off
    "/structure?cat=2", "/structure?tags=hair_black", "/structure?tags=hair_black,face_glasses",
    "/structure?tags=hair_black,face_glasses,place_pool", "/structure/person/1", "/structure/person/2",
]
NO_TAG_PAGES = ["/structure", "/structure/person/1", "/moves/preview?kind=person_move&cats=2"]


def open_tag_menu(page) -> None:
    page.click("details.tag-add summary")


def search_with_a_picture(page) -> None:
    """Give the demo's fake face model a plain picture: it finds the faces of two demo people, with their tags."""
    import struct
    import zlib

    w, h = 80, 60  # a plain grey PNG written by hand (the tools environment has no imaging library)
    raw = b"".join(bytes([0]) + bytes([128, 128, 128]) * w for _ in range(h))

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    png = (bytes([137]) + b"PNG" + bytes([13, 10, 26, 10]) + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    page.set_input_files("#pick", {"name": "query.png", "mimeType": "image/png", "buffer": png})
    page.wait_for_selector("#cands .cand", timeout=30000)


# states that need a click or an upload first: (name, page, what to do)
STATES = [("tag-menu", "/structure", open_tag_menu), ("tag-menu-narrowed", "/structure?tags=hair_black", open_tag_menu),
          ("search-candidates-with-tags", "/search", search_with_a_picture)]
TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice"]

AXE_RUN = """async (tags) => {
  const r = await axe.run(document, {runOnly: {type: 'tag', values: tags}});
  return r.violations.map(v => ({id: v.id, impact: v.impact, help: v.help, count: v.nodes.length,
    nodes: v.nodes.slice(0, 3).map(n => ({target: n.target.join(' '), summary: (n.failureSummary || '').slice(0, 240)}))}));
}"""

FOCUS = """() => { const e = document.activeElement; if (!e || e === document.body) return null;
  const s = getComputedStyle(e); const r = e.getBoundingClientRect();
  return {tag: e.tagName, name: (e.innerText || e.getAttribute('aria-label') || e.value || '').trim().slice(0, 30),
          ring: (s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0) || s.boxShadow !== 'none',
          onscreen: r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < innerHeight}; }"""

# share of pixels whose colour moved by more than a small step, computed in the page from two PNG data URLs
DIFF = """async ([a, b]) => {
  const load = (src) => new Promise((ok, no) => { const i = new Image(); i.onload = () => ok(i); i.onerror = no; i.src = src; });
  const [ia, ib] = await Promise.all([load(a), load(b)]);
  if (ia.width !== ib.width || ia.height !== ib.height) return 1;
  const px = (img) => { const c = document.createElement('canvas'); c.width = img.width; c.height = img.height;
    const g = c.getContext('2d'); g.drawImage(img, 0, 0); return g.getImageData(0, 0, c.width, c.height).data; };
  const da = px(ia), db = px(ib); let changed = 0;
  for (let i = 0; i < da.length; i += 4) {
    if (Math.abs(da[i] - db[i]) + Math.abs(da[i + 1] - db[i + 1]) + Math.abs(da[i + 2] - db[i + 2]) > 24) changed++;
  }
  return changed / (da.length / 4);
}"""


def slug(path: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", path.lower()).strip("-") or "home"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--axe", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--baseline", type=Path)
    ap.add_argument("--chrome", type=Path, help="a Chromium to use instead of Playwright's own download")
    ap.add_argument("--base", default="http://127.0.0.1:8791")
    ap.add_argument("--base-notags", help="the demo started with --no-tags (see the top of this file)")
    ap.add_argument("--max-diff", type=float, default=0.002, help="largest share of changed pixels that still passes")
    args = ap.parse_args()
    axe = args.axe.read_text(encoding="utf-8")
    args.out.mkdir(parents=True, exist_ok=True)
    report = {"axe": [], "keyboard": [], "diff": []}

    n_shots = [len(PAGES)]
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=str(args.chrome) if args.chrome else None)
        for scheme in ("dark",):  # the light table has one appearance
            ctx = browser.new_context(viewport={"width": 1920, "height": 940}, color_scheme=scheme,
                                      reduced_motion="reduce")
            ctx.add_cookies([{"name": "pmm_session", "value": "demo-token", "url": args.base}])
            page = ctx.new_page()
            for path in PAGES:
                page.goto(args.base + path)
                page.wait_for_load_state("networkidle")
                shot = args.out / f"{scheme}-{slug(path)}.png"
                page.screenshot(path=str(shot))
                page.add_script_tag(content=axe)
                for v in page.evaluate(AXE_RUN, TAGS):
                    report["axe"].append({"scheme": scheme, "page": path, **v})
                if args.baseline and (args.baseline / shot.name).exists():
                    urls = ["data:image/png;base64," + base64.b64encode(f.read_bytes()).decode()
                            for f in (args.baseline / shot.name, shot)]
                    share = page.evaluate(DIFF, urls)
                    report["diff"].append({"file": shot.name, "changed": round(share, 5)})
            def check(base, path, name, before=None):
                page.goto(base + path)
                page.wait_for_load_state("networkidle")
                if before:
                    before(page)
                shot = args.out / f"{scheme}-{name}.png"
                page.screenshot(path=str(shot))
                page.add_script_tag(content=axe)
                for v in page.evaluate(AXE_RUN, TAGS):
                    report["axe"].append({"scheme": scheme, **v, "page": name})
                if args.baseline and (args.baseline / shot.name).exists():
                    urls = ["data:image/png;base64," + base64.b64encode(f.read_bytes()).decode()
                            for f in (args.baseline / shot.name, shot)]
                    report["diff"].append({"file": shot.name, "changed": round(page.evaluate(DIFF, urls), 5)})
                n_shots[0] += 1

            for name, path, before in STATES:
                check(args.base, path, name, before)
            if args.base_notags:
                ctx.add_cookies([{"name": "pmm_session", "value": "demo-token", "url": args.base_notags}])
                for path in NO_TAG_PAGES:
                    check(args.base_notags, path, "notags-" + slug(path))
            page.goto(args.base + "/dups?kind=video")
            for _ in range(60):
                page.keyboard.press("Tab")
                stop = page.evaluate(FOCUS)
                if stop is None:
                    break
                report["keyboard"].append({"scheme": scheme, **stop})
            ctx.close()
        browser.close()

    (args.out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    bad_focus = [k for k in report["keyboard"] if not (k["ring"] and k["onscreen"])]
    changed = [d for d in report["diff"] if d["changed"] > args.max_diff]
    for v in report["axe"]:
        print(f"axe [{v['scheme']}] {v['page']}: {v['id']} ({v['impact']}, {v['count']}) {v['help']}")
        for n in v["nodes"]:
            print("    ", n["target"], "|", n["summary"].replace("\n", " ")[:160])
    for k in bad_focus:
        print(f"focus [{k['scheme']}] {k['tag']} {k['name']!r}: ring={k['ring']} onscreen={k['onscreen']}")
    for d in report["diff"]:
        print(f"diff {d['file']}: {d['changed'] * 100:.2f}% changed{'  <-- over the limit' if d in changed else ''}")
    print(f"axe problems: {len(report['axe'])}, tab stops: {len(report['keyboard'])} ({len(bad_focus)} without visible focus),"
          f" screenshots: {n_shots[0]} in {args.out}, changed over limit: {len(changed)}")
    return 1 if report["axe"] or bad_focus or changed else 0


if __name__ == "__main__":
    sys.exit(main())
