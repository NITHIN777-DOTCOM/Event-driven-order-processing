# Scale-evidence cost ledger

Estimated from CloudWatch metrics with `scripts/evidence_cost.py` (Cost Explorer lags ~24 h).
Budget for all scale runs: **$100 hard cap**, abort if projected total passes **$85**.

Phase 0 (checks, Pricing API, CloudWatch reads) cost well under $0.01. The idle baseline of the deployed stack (~$0.32/day:
hourly auditor, queue polling, alarms, dashboard) runs regardless of these tests and is not in the running total.

| Phase | Window (IST) | Orders | Est. cost (USD) | Running total (USD) | Evidence |
|---|---|---:|---:|---:|---|
| 1 calibration | 2026-12-02 19:51-20:02 | 5,017 | 2.38 | 2.38 | [scale-1-calibration.md](scale-1-calibration.md) |
