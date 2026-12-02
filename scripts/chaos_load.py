"""Scale-evidence Phase 2: chaos UNDER LOAD. One k6 run (loadtest/k6/orders.js) while the fault injector is live.

    python scripts/loadtest_prep.py                         # products, buyers, tokens, "before" facts
    python scripts/chaos_load.py --orders 10000 --rate 22   # faults + k6 + background auditor
    python scripts/loadtest_report.py --label scale-2-chaos # completion, money, auditor, DLQs (as for Phase 1)

Needs CHAOS_ENABLED=true on the saga Lambdas (terraform apply -var chaos_enabled=true; back to false right after).

The injector (src/common/chaos.py) reads ONE fault configuration, so the run has two back-to-back fault windows:
  A  first half of the orders:  error 25% on the 9 saga Lambdas (as step 3.2's E1, at load instead of 30 orders);
  B  second half of the orders: delay 8 s on 50% of payment_provider invocations (its timeout is 20 s, so this
     slows payments down without turning them into timeouts).
Both reuse chaos_run.Fault: the configuration carries this run's id (only orders with chaosRun = that id are
touched, never storefront orders), expires after at most 15 minutes, and is removed at once if the stop-condition
alarm order-saga-invariant-violation fires. The auditor Lambda runs every 90 s in the background so that alarm has
fresh data during the run. Warm containers cache the configuration for 30 s, so for ~30 s after the switch some
invocations still see window A.

Writes build/loadtest/chaos-load.json (fault windows, auditor results); k6 writes its usual summary and CSV.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
import uuid
from pathlib import Path

import chaos_run as cr

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build" / "loadtest"

WINDOWS = {
    "L2A": {"functions": cr.SAGA_FUNCTIONS, "action": "error", "percent": 25, "delayMs": 0, "minutes": 15},
    "L2B": {"functions": ["payment_provider"], "action": "delay", "percent": 50, "delayMs": 8_000, "minutes": 15},
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--orders", type=int, default=10_000)
    parser.add_argument("--rate", type=int, default=22, help="orders/s offered (keep < 25: webhook shares the limit)")
    args = parser.parse_args()

    run_id = f"evidence-L2-{uuid.uuid4().hex[:8]}"
    cr.FAULTS.update(WINDOWS)  # Fault() looks its spec up by experiment name
    seconds = math.ceil(args.orders / args.rate)
    assert seconds / 2 + 60 < 15 * 60, "each fault window must fit in the injector's 15-minute limit"

    auditor = cr.AuditLoop(every=90)
    auditor.start()
    fault = cr.Fault("L2A", run_id)
    fault.begin()  # waits 35 s so warm containers pick it up before the first order
    windows = []

    cmd = ["k6", "run", "-q", "--no-color", "-e", f"ORDERS={args.orders}", "-e", f"RATE={args.rate}", "-e", f"CHAOS_RUN={run_id}",
           "--summary-export", str(BUILD / "k6-summary.json"), "--out", f"csv={BUILD / 'k6.csv'}",
           str(ROOT / "loadtest" / "k6" / "orders.js")]
    started = cr.now_iso()
    with open(BUILD / "k6-stdout.txt", "w", encoding="utf-8") as out:
        k6 = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT)
        print(f"k6 started {started}: {args.orders} orders at {args.rate}/s (~{seconds} s), chaos run {run_id}")

        # Switch to window B halfway through the orders, unless the stop condition already ended window A.
        fault.done.wait(seconds / 2)
        fault.finish("completed", "switched to the delay window")  # no-op if the stop condition ended it
        windows.append(fault.record)
        window_b = None
        if fault.record["status"] == "stopped":
            print("Stop condition fired: no further faults; letting k6 finish")
        else:
            window_b = cr.Fault("L2B", run_id)
            window_b.begin()
        code = k6.wait()
    ended = cr.now_iso()
    if window_b is not None:
        window_b.finish("completed", "k6 finished")  # no-op if the stop condition ended it
        windows.append(window_b.record)
    auditor.stop()

    record = {"chaosRun": run_id, "k6Started": started, "k6Ended": ended, "k6Exit": code,
              "orders": args.orders, "rate": args.rate, "faultWindows": windows, "auditorDuringRun": auditor.results}
    (BUILD / "chaos-load.json").write_text(json.dumps(record, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({k: record[k] for k in ("chaosRun", "k6Started", "k6Ended", "k6Exit")}))
    for w in windows:
        print(f"  window {w['config']['action']} {w['config']['percent']}%: {w['startedAt']} -> {w.get('endedAt')} ({w['status']}: {w['reason']})")
    for a in auditor.results:
        print(f"  audit {a['at']}: violations {a.get('violations')}, stuck {a.get('stuck')}, error {a.get('error')}")
    return code


if __name__ == "__main__":
    sys.exit(main())
