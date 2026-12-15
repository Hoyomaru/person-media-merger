"""M0 T7: a stand-in for pmm-worker that only prints JSON Lines progress.

No dependencies and no files touched. Lines look like
    {"type": "progress", "done": 12, "total": 4500, "msg": "顔を探しています 12/4500"}
and the last one is {"type": "done"}.

    python fake_worker.py --rate 5 --seconds 60        # normal pace
    python fake_worker.py --rate 1000 --seconds 60     # a flood of lines
    python fake_worker.py --rate 5 --crash-at 15       # exit with code 3 after 15 lines
"""

import argparse
import json
import sys
import time


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--rate", type=int, default=5, help="lines per second")
    p.add_argument("--seconds", type=float, default=60)
    p.add_argument("--crash-at", type=int, default=0, help="exit with code 3 after this many lines (0 = never)")
    a = p.parse_args()

    sys.stdout.reconfigure(encoding="utf-8")  # a pipe would otherwise get the ANSI code page
    out = sys.stdout
    total = max(1, int(a.rate * a.seconds))
    tick = 0.01 if a.rate > 100 else 1.0 / a.rate  # flush in 10 ms batches when flooding
    per_tick = max(1, round(a.rate * tick))
    start = time.perf_counter()
    done = 0
    while done < total:
        for _ in range(per_tick):
            done += 1
            line = {"type": "progress", "done": done, "total": total, "msg": f"顔を探しています {done}/{total}"}
            out.write(json.dumps(line, ensure_ascii=False) + "\n")
            if a.crash_at and done >= a.crash_at:
                out.flush()
                print("fake worker: crashing on purpose", file=sys.stderr, flush=True)
                return 3
            if done >= total:
                break
        out.flush()
        # Sleep until the next tick on the schedule, so the rate holds over time.
        wait = start + (done / per_tick) * tick - time.perf_counter()
        if wait > 0:
            time.sleep(wait)
    out.write(json.dumps({"type": "done"}) + "\n")
    out.flush()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError, KeyboardInterrupt:
        sys.exit(1)
