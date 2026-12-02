"""Render the evidence PNGs for one test phase into docs/evidence/screenshots/<phase>/.

    python scripts/evidence_images.py --phase phase3-spike --start 2026-12-03T10:00:00+05:30 --end 2026-12-03T10:45:00+05:30 \\
        --k6-csv build/loadtest/k6.csv --results docs/evidence/upgrade-3.3-load-after.json --cost build/cost.json --xray
    python scripts/evidence_images.py --phase phase5-restore --start ... --end ... --timeline build/restore-timeline.json
    python scripts/evidence_images.py --self-test        # synthetic data, no AWS, writes to a temp dir

What it draws (each image on its own: one failure is reported and the rest carry on):
  * CloudWatch graphs for the window, rendered by CloudWatch itself (GetMetricWidgetImage, the same call
    collect_evidence.py uses for the dashboard), absolute start/end, IST (+0530) axis:
      api-requests-4xx-5xx, api-latency, sfn-executions, sfn-duration, lambda-invocations-errors, lambda-throttles,
      lambda-duration-p95, sqs-queues, sqs-age, sqs-dlqs, dynamodb-capacity, dynamodb-throttles
  * --k6-csv   k6 `--out csv=...` file, streamed row by row (millions of rows, bounded memory):
      k6-requests-per-second (http_reqs, 429s, accepted orders), k6-latency-percentiles (p50/p95/p99 per 10 s)
  * --results  one or more upgrade-3.3-load-<label>.json files (scripts/loadtest_report.py):
      completion-time-histogram, results-table
  * --cost     scripts/evidence_cost.py --json output: cost-breakdown (bar + table)
  * --xray     X-Ray service graph for the window: service-graph.json + xray-service-map
  * --timeline JSON list of {"label", "time"} events (e.g. a DynamoDB restore drill): timeline

Redaction: every string drawn into an image or written to JSON goes through redact(): 12-digit numbers (AWS account
IDs), email addresses and Cognito user pool IDs are masked. Metric labels are always set explicitly so CloudWatch never
prints a dimension value (the state machine ARN contains the account ID) into a legend.
Read-only: it never changes any AWS resource.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import re
import sys
import tempfile
import traceback
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # headless: no display needed, same output on Windows and Linux
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCREENSHOTS = ROOT / "docs" / "evidence" / "screenshots"
REGION = "ap-south-1"
PREFIX = "order-saga"
IST = timezone(timedelta(hours=5, minutes=30), "IST")
WIDGET_TZ = "+0530"  # GetMetricWidgetImage's timezone field for IST

# The saga's Lambdas worth graphing (order-saga-<name>), in the order an order meets them.
KEY_FUNCTIONS = ["create-order", "start-workflow", "reserve-inventory", "request-payment", "payment-provider",
                 "payment-webhook", "fulfill-item", "refund-payment", "release-inventory"]
WORK_QUEUES = ["orders-queue", "psp-requests"]
DLQS = ["orders-dlq", "psp-dlq", "outbox-dlq"]
TABLES = ["orders", "inventory", "wallets", "wallet-txns", "payments"]

# ---------------------------------------------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------------------------------------------
_ACCOUNT = re.compile(r"(?<!\d)\d{12}(?!\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_USER_POOL = re.compile(r"\b[a-z]{2}(?:-[a-z]+)+-\d_[A-Za-z0-9]{6,}\b")  # e.g. ap-south-1_AbCdEf123


def redact(text: object) -> str:
    """Mask account IDs, emails and Cognito pool IDs in any text that ends up in an image or a JSON file."""
    text = _EMAIL.sub("<email>", str(text))
    text = _USER_POOL.sub("<user-pool>", text)
    return _ACCOUNT.sub("************", text)


def redact_json(value: object) -> str:
    """Serialize, then redact the whole document (catches IDs inside ARNs, keys and nested values alike)."""
    return redact(json.dumps(value, indent=2, default=str))


# ---------------------------------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------------------------------
def parse_time(value: str) -> datetime:
    """ISO 8601 -> aware datetime; a naive time is taken as IST (the timezone the demos are run in)."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=IST)


def pct(values: list[float], p: float) -> float:
    """Nearest-rank percentile, the same definition loadtest_report.py uses."""
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(p / 100 * len(ordered) + 0.5) - 1))]


def titled(args: argparse.Namespace, text: str) -> str:
    return redact(f"{args.title}: {text}" if args.title else text)


class Results:
    """Collects produced / failed files so one broken image never stops the others."""

    def __init__(self) -> None:
        self.produced: list[Path] = []
        self.failed: list[tuple[str, str]] = []

    def run(self, name: str, render, *a, **kw) -> None:
        try:
            written = render(*a, **kw)
            self.produced += written if isinstance(written, list) else [written]
        except Exception as exc:  # noqa: BLE001 - report and move on to the next image
            self.failed.append((name, redact(f"{type(exc).__name__}: {exc}")))
            traceback.print_exc(limit=1, file=sys.stderr)

    def report(self) -> int:
        print(f"\nProduced {len(self.produced)} file(s):")
        for path in self.produced:
            print(f"  {path}")
        if self.failed:
            print(f"Failed {len(self.failed)}:")
            for name, reason in self.failed:
                print(f"  {name}: {reason}")
        return 1 if self.failed else 0


def save(fig, path: Path) -> Path:
    fig.savefig(path, dpi=130, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return path


def time_axis(ax) -> None:
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=IST))
    ax.set_xlabel("Time (IST)")
    ax.grid(alpha=0.3)


# ---------------------------------------------------------------------------------------------------------------
# 1. CloudWatch metric graphs (rendered by CloudWatch: GetMetricWidgetImage)
# ---------------------------------------------------------------------------------------------------------------
class Aws:
    """Lazily-created boto3 clients and resource identifiers (nothing touches AWS until a graph needs it)."""

    def __init__(self, region: str) -> None:
        import boto3  # imported here so --self-test runs without AWS libraries configured

        self.region = region
        self.session = boto3.session.Session(region_name=region)
        self.cloudwatch = self.session.client("cloudwatch")
        self._outputs: dict | None = None

    def outputs(self) -> dict:
        """terraform outputs when terraform is available here; {} otherwise (we then look resources up by name)."""
        if self._outputs is None:
            try:
                from tf_outputs import load_outputs

                self._outputs = load_outputs()
            except Exception:  # noqa: BLE001 - no terraform / no state on this machine
                self._outputs = {}
        return self._outputs

    def api_id(self) -> str:
        """HTTP API id: the api_url subdomain (as loadtest_report.py does), else apigatewayv2 GetApis by name."""
        url = self.outputs().get("api_url")
        if url:
            return url.split("//")[1].split(".")[0]
        client = self.session.client("apigatewayv2")
        kwargs: dict = {}
        while True:
            page = client.get_apis(**kwargs)
            for api in page["Items"]:
                if api["Name"] == f"{PREFIX}-api":
                    return api["ApiId"]
            if not page.get("NextToken"):
                raise LookupError(f"HTTP API {PREFIX}-api not found")
            kwargs["NextToken"] = page["NextToken"]

    def state_machine_arn(self) -> str:
        arn = self.outputs().get("state_machine_arn")
        if arn:
            return arn
        for page in self.session.client("stepfunctions").get_paginator("list_state_machines").paginate():
            for machine in page["stateMachines"]:
                if machine["name"] == f"{PREFIX}-workflow":
                    return machine["stateMachineArn"]
        raise LookupError(f"state machine {PREFIX}-workflow not found")


def widget_period(start: datetime, end: datetime) -> int:
    """Seconds per datapoint: a multiple of 60 giving at most ~300 points across the window."""
    seconds = (end - start).total_seconds()
    return max(60, math.ceil(seconds / 300 / 60) * 60)


def metric_specs(aws: Aws, args: argparse.Namespace, start: datetime, end: datetime) -> dict[str, dict]:
    """file name -> {title, metrics, yAxis?, fallback?}. Every metric carries a label (no raw dimension values)."""
    period = widget_period(start, end)
    api_dims = ["ApiId", aws.api_id()] + (["Stage", args.api_stage] if args.api_stage else [])
    sm = ["StateMachineArn", aws.state_machine_arn()]
    fn = lambda name: ["FunctionName", f"{PREFIX}-{name}"]  # noqa: E731
    queue = lambda name: ["QueueName", f"{PREFIX}-{name}"]  # noqa: E731
    table = lambda name: ["TableName", f"{PREFIX}-{name}"]  # noqa: E731

    capacity = []
    for i, name in enumerate(TABLES):
        # Consumed*CapacityUnits are sums per period: divide by PERIOD() to get units per second
        capacity += [
            ["AWS/DynamoDB", "ConsumedReadCapacityUnits", *table(name), {"stat": "Sum", "id": f"r{i}", "visible": False}],
            ["AWS/DynamoDB", "ConsumedWriteCapacityUnits", *table(name), {"stat": "Sum", "id": f"w{i}", "visible": False}],
            [{"expression": f"r{i}/PERIOD(r{i})", "label": f"{name} RCU/s", "id": f"er{i}"}],
            [{"expression": f"w{i}/PERIOD(w{i})", "label": f"{name} WCU/s", "id": f"ew{i}", "yAxis": "right"}],
        ]
    throttle_events = []
    for name in TABLES:
        throttle_events += [
            ["AWS/DynamoDB", "ReadThrottleEvents", *table(name), {"stat": "Sum", "label": f"{name} read throttle events"}],
            ["AWS/DynamoDB", "WriteThrottleEvents", *table(name), {"stat": "Sum", "label": f"{name} write throttle events"}],
        ]
    # ThrottledRequests only exists per (TableName, Operation): one SEARCH sums every operation of every saga table.
    throttled_search = [[{
        "expression": f"SUM(SEARCH('{{AWS/DynamoDB,Operation,TableName}} MetricName=\"ThrottledRequests\" "
                      f"TableName=\"{PREFIX}-\"', 'Sum', {period}))",
        "label": "ThrottledRequests (all saga tables, all operations)", "id": "tr",
    }]]

    return {
        "api-requests-4xx-5xx.png": {"title": "API Gateway requests, 4xx, 5xx", "metrics": [
            ["AWS/ApiGateway", "Count", *api_dims, {"stat": "Sum", "label": "Requests"}],
            ["AWS/ApiGateway", "4xx", *api_dims, {"stat": "Sum", "label": "4xx (incl. 429 throttled)", "color": "#ff7f0e"}],
            ["AWS/ApiGateway", "5xx", *api_dims, {"stat": "Sum", "label": "5xx", "color": "#d62728"}],
        ]},
        "api-latency.png": {"title": "API Gateway latency (ms)", "metrics": [
            ["AWS/ApiGateway", "Latency", *api_dims, {"stat": s, "label": s}] for s in ("p50", "p95", "p99")
        ]},
        "sfn-executions.png": {"title": f"Step Functions {PREFIX}-workflow executions", "metrics": [
            ["AWS/States", f"Executions{s}", *sm, {"stat": "Sum", "label": s}]
            for s in ("Started", "Succeeded", "Failed", "TimedOut", "Aborted")
        ]},
        "sfn-duration.png": {"title": "Step Functions execution time (ms)", "metrics": [
            ["AWS/States", "ExecutionTime", *sm, {"stat": s, "label": s}] for s in ("p50", "p95")
        ]},
        "lambda-invocations-errors.png": {"title": "Lambda invocations (left) and errors (right)", "metrics": [
            m for name in KEY_FUNCTIONS for m in (
                ["AWS/Lambda", "Invocations", *fn(name), {"stat": "Sum", "label": f"{name} invocations"}],
                ["AWS/Lambda", "Errors", *fn(name), {"stat": "Sum", "label": f"{name} errors", "yAxis": "right"}],
            )
        ]},
        "lambda-throttles.png": {"title": "Lambda throttles", "metrics": [
            ["AWS/Lambda", "Throttles", *fn(name), {"stat": "Sum", "label": name}] for name in KEY_FUNCTIONS
        ]},
        "lambda-duration-p95.png": {"title": "Lambda duration p95 (ms)", "metrics": [
            ["AWS/Lambda", "Duration", *fn(name), {"stat": "p95", "label": name}] for name in KEY_FUNCTIONS
        ]},
        "sqs-queues.png": {"title": "SQS messages visible (max)", "metrics": [
            ["AWS/SQS", "ApproximateNumberOfMessagesVisible", *queue(q), {"stat": "Maximum", "label": q}] for q in WORK_QUEUES
        ]},
        "sqs-age.png": {"title": "SQS age of oldest message (s, max)", "metrics": [
            ["AWS/SQS", "ApproximateAgeOfOldestMessage", *queue(q), {"stat": "Maximum", "label": q}] for q in WORK_QUEUES
        ]},
        "sqs-dlqs.png": {"title": "Dead-letter queues: messages visible (max)", "metrics": [
            ["AWS/SQS", "ApproximateNumberOfMessagesVisible", *queue(q), {"stat": "Maximum", "label": q}] for q in DLQS
        ]},
        "dynamodb-capacity.png": {"title": "DynamoDB consumed RCU/s (left) and WCU/s (right)", "metrics": capacity},
        "dynamodb-throttles.png": {"title": "DynamoDB throttles", "metrics": throttle_events + throttled_search,
                                   "fallback": throttle_events},  # if SEARCH is refused, the per-table events alone
    }


def render_widget(aws: Aws, args: argparse.Namespace, out: Path, name: str, spec: dict, start: datetime, end: datetime) -> Path:
    base = {
        "view": "timeSeries", "stacked": False, "region": aws.region, "timezone": WIDGET_TZ,
        "start": start.isoformat(), "end": end.isoformat(), "period": widget_period(start, end),
        "width": 1000, "height": 420, "title": titled(args, spec["title"]),
        "legend": {"position": "bottom"}, "yAxis": {"left": {"min": 0}, "right": {"min": 0}},
    }
    try:
        png = aws.cloudwatch.get_metric_widget_image(MetricWidget=json.dumps({**base, "metrics": spec["metrics"]}))
    except Exception:
        if "fallback" not in spec:
            raise
        png = aws.cloudwatch.get_metric_widget_image(MetricWidget=json.dumps({**base, "metrics": spec["fallback"]}))
    path = out / name
    path.write_bytes(png["MetricWidgetImage"])
    return path


def render_cloudwatch(aws: Aws, args: argparse.Namespace, out: Path, results: Results) -> None:
    try:
        specs = metric_specs(aws, args, args.start, args.end)
    except Exception as exc:  # noqa: BLE001 - e.g. API / state machine lookup failed: no CloudWatch graphs at all
        results.failed.append(("cloudwatch graphs", redact(f"{type(exc).__name__}: {exc}")))
        return
    for name, spec in specs.items():
        results.run(name, render_widget, aws, args, out, name, spec, args.start, args.end)


# ---------------------------------------------------------------------------------------------------------------
# 2. k6 CSV (streamed: one pass, per-second counters + a bounded reservoir per 10 s latency bucket)
# ---------------------------------------------------------------------------------------------------------------
RESERVOIR = 2000  # samples kept per 10 s bucket: percentiles stay accurate, memory stays flat


def _epoch(value: str) -> float:
    """k6 CSV timestamps are unix seconds by default; RFC 3339 when run with K6_CSV_TIME_FORMAT=rfc3339."""
    try:
        return float(value)
    except ValueError:
        return parse_time(value).timestamp()


def aggregate_k6(path: Path, bucket_s: int = 10, seed: int = 7) -> dict:
    rng = random.Random(seed)
    per_second: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    samples: dict[int, list[float]] = {}
    seen: dict[int, int] = defaultdict(int)
    has_status = False
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            metric = row.get("metric_name")
            if metric not in ("http_reqs", "http_req_duration", "orders_accepted", "orders_throttled", "orders_failed"):
                continue
            t = _epoch(row["timestamp"])
            second = int(t)
            if metric == "http_req_duration":
                bucket = second - second % bucket_s
                seen[bucket] += 1
                keep = samples.setdefault(bucket, [])
                value = float(row["metric_value"])
                if len(keep) < RESERVOIR:
                    keep.append(value)
                else:  # Algorithm R: replace with probability RESERVOIR / seen
                    j = rng.randrange(seen[bucket])
                    if j < RESERVOIR:
                        keep[j] = value
                continue
            per_second[metric][second] += int(float(row["metric_value"]))
            if metric == "http_reqs" and row.get("status"):
                has_status = True
                if row["status"] == "429":
                    per_second["status_429"][second] += int(float(row["metric_value"]))
    latency = {b: {p: pct(v, p) for p in (50, 95, 99)} | {"n": seen[b]} for b, v in sorted(samples.items())}
    return {"per_second": {k: dict(v) for k, v in per_second.items()}, "latency": latency, "has_status": has_status}


def render_k6(args: argparse.Namespace, out: Path, data: dict) -> list[Path]:
    written = []
    to_dt = lambda s: datetime.fromtimestamp(s, IST)  # noqa: E731
    per_second = data["per_second"]

    fig, ax = plt.subplots(figsize=(11, 4.5))
    lines = [("http_reqs", "HTTP requests/s", "#1f77b4"), ("status_429", "429 throttled/s", "#ff7f0e"),
             ("orders_accepted", "orders accepted/s", "#2ca02c"), ("orders_failed", "orders failed/s", "#d62728")]
    if data["has_status"]:
        lines = [line for line in lines if line[0] != "orders_throttled"]
    elif "orders_throttled" in per_second:  # no status tag in the CSV: the custom counter is the 429 count
        lines[1] = ("orders_throttled", "429 throttled/s (orders_throttled)", "#ff7f0e")
    if not per_second:
        raise ValueError("no http_reqs / orders_* rows in the k6 CSV")
    first, last = min(min(v) for v in per_second.values()), max(max(v) for v in per_second.values())
    for key, label, color in lines:
        if key not in per_second:
            continue
        seconds = range(first, last + 1)
        ax.plot([to_dt(s) for s in seconds], [per_second[key].get(s, 0) for s in seconds], label=label, color=color, lw=1)
    ax.set_ylabel("per second")
    ax.set_title(titled(args, "k6: requests per second"))
    time_axis(ax)
    ax.legend(loc="upper left")
    written.append(save(fig, out / "k6-requests-per-second.png"))

    latency = data["latency"]
    if latency:
        fig, ax = plt.subplots(figsize=(11, 4.5))
        xs = [to_dt(b) for b in latency]
        for p, color in ((50, "#2ca02c"), (95, "#ff7f0e"), (99, "#d62728")):
            ax.plot(xs, [v[p] for v in latency.values()], label=f"p{p}", color=color, marker=".", lw=1.2)
        ax.set_ylabel("http_req_duration (ms)")
        ax.set_title(titled(args, "k6: request latency percentiles per 10 s"))
        time_axis(ax)
        ax.legend(loc="upper left")
        written.append(save(fig, out / "k6-latency-percentiles.png"))
    return written


# ---------------------------------------------------------------------------------------------------------------
# 3. loadtest_report.py results (upgrade-3.3-load-<label>.json)
# ---------------------------------------------------------------------------------------------------------------
def result_label(path: Path) -> str:
    """upgrade-3.3-load-after.json -> 'after'; any other file -> its stem."""
    return path.stem.rsplit("-load-", 1)[-1]


def render_completion(args: argparse.Namespace, out: Path, runs: list[tuple[str, dict]]) -> Path:
    """A true histogram when a file carries raw times (completionTimesS: [seconds] or {kind: [seconds]});
    loadtest_report.py only stores p50 / p95 / max per scenario, so otherwise those are drawn as grouped bars."""
    raw = {label: r["completionTimesS"] for label, r in runs if r.get("completionTimesS")}
    fig, ax = plt.subplots(figsize=(11, 4.8))
    if raw:
        for label, times in raw.items():
            groups = times if isinstance(times, dict) else {"all": times}
            for kind, values in groups.items():
                ax.hist(values, bins=60, alpha=0.55, label=redact(f"{label} {kind} (n={len(values)})"))
        ax.set_xlabel("completion time: createdAt -> terminal status (s)")
        ax.set_ylabel("orders")
        ax.set_yscale("log")
        ax.set_title(titled(args, "Order completion time histogram"))
    else:
        bars = []  # (x label, p50, p95, max)
        for label, r in runs:
            for kind, stats in (r.get("completionS") or {}).items():
                bars.append((f"{label}\n{kind}\n(n={stats.get('n', '?')})", stats.get("p50", 0), stats.get("p95", 0), stats.get("max", 0)))
        if not bars:
            raise ValueError("no completionS / completionTimesS in the results files")
        xs = range(len(bars))
        width = 0.27
        for offset, index, name, color in ((-width, 1, "p50", "#2ca02c"), (0, 2, "p95", "#ff7f0e"), (width, 3, "max", "#d62728")):
            heights = [b[index] for b in bars]
            rects = ax.bar([x + offset for x in xs], heights, width, label=name, color=color)
            ax.bar_label(rects, fmt="%.1f", fontsize=7)
        ax.set_xticks(list(xs), [redact(b[0]) for b in bars], fontsize=8)
        ax.set_ylabel("seconds (log scale)")
        ax.set_yscale("log")
        ax.set_title(titled(args, "Order completion time (createdAt -> terminal status): p50 / p95 / max"))
    ax.grid(alpha=0.3, axis="y")
    ax.legend()
    return save(fig, out / "completion-time-histogram.png")


def result_rows(r: dict) -> dict[str, str]:
    """Key facts of one run, tolerant of missing keys (older runs lack some): a missing value is drawn as '-'."""
    get = lambda *keys: _dig(r, keys)  # noqa: E731
    both = lambda *values: " / ".join("-" if v is None else str(v) for v in values) if any(v is not None for v in values) else "-"  # noqa: E731
    rows = {"orders": both(get("orders"))}
    for outcome, n in sorted((r.get("outcomes") or {}).items()):
        rows[f"outcome {outcome}"] = n
    auditor = get("after", "auditor")
    mismatches = get("money", "mismatches")
    rows |= {
        "not terminal": both(get("notTerminal")),
        "money lost (INR)": both(get("money", "lost")),
        "money mismatches": "-" if mismatches is None else len(mismatches),
        "unexpected declines": both(get("unexpectedDeclineCount")),
        "auditor violations / stuck": both(get("after", "auditor", "violations"), get("after", "auditor", "stuck")),
        "auditor error": "-" if auditor is None else auditor.get("error") or "none",
        "throughput sustained 3 min (/s)": both(get("throughput", "sustained3minPerS")),
        "throughput peak 10 s (/s)": both(get("throughput", "peak10sPerS")),
        "k6 attempts / accepted": both(get("k6", "attempts"), get("k6", "accepted")),
        "k6 throttled 429 / failed": both(get("k6", "throttled429"), get("k6", "failed")),
        "API accept latency p50 / p95 (ms)": both(get("k6", "acceptLatencyMs", "med"), get("k6", "acceptLatencyMs", "p(95)")),
        "completion p50 / p95 / max (s)": both(*(get("completionS", "all", p) for p in ("p50", "p95", "max"))),
        "DLQ depth before -> after": _dlq_change(r),
        "Lambda throttles / SFN throttled": both(get("cloudwatch", "lambdaThrottles"), get("cloudwatch", "sfnThrottled")),
    }
    return {k: redact(v) for k, v in rows.items()}


def _dig(data: dict, keys: tuple, default: object = None) -> object:
    for key in keys:
        if not isinstance(data, dict) or data.get(key) is None:
            return default
        data = data[key]
    return data


def _dlq_change(r: dict) -> str:
    before, after = _dig(r, ("before", "dlq"), {}), _dig(r, ("after", "dlq"), {})
    return ", ".join(f"{q} {before.get(q, '?')}->{after.get(q, '?')}" for q in sorted(set(before) | set(after))) or "-"


def render_results_table(args: argparse.Namespace, out: Path, runs: list[tuple[str, dict]]) -> Path:
    per_run = [result_rows(r) for _, r in runs]
    keys = list(dict.fromkeys(k for rows in per_run for k in rows))  # union, first-seen order
    cells = [[rows.get(k, "") for rows in per_run] for k in keys]
    fig, ax = plt.subplots(figsize=(4 + 3.2 * len(runs), 0.5 + 0.32 * len(keys)))
    ax.axis("off")
    table = ax.table(cellText=cells, rowLabels=[redact(k) for k in keys], colLabels=[redact(label) for label, _ in runs],
                     loc="center", cellLoc="left")
    table.auto_set_font_size(False)
    table.set_fontsize(8.5)
    table.scale(1, 1.25)
    for (row, _), cell in table.get_celld().items():
        if row == 0:
            cell.set_facecolor("#dde6f0")
    ax.set_title(titled(args, "Load test results"), pad=12)
    return save(fig, out / "results-table.png")


# ---------------------------------------------------------------------------------------------------------------
# 4. Cost (scripts/evidence_cost.py --json)
# ---------------------------------------------------------------------------------------------------------------
def render_cost(args: argparse.Namespace, out: Path, cost: dict) -> Path:
    services = [s for s in cost.get("services") or [] if isinstance(s, dict)]
    services.sort(key=lambda s: float(s.get("cost_usd") or 0), reverse=True)
    fig, (bar_ax, table_ax) = plt.subplots(1, 2, figsize=(14, 0.9 + 0.38 * max(len(services), 4)),
                                           gridspec_kw={"width_ratios": [1, 1.3]})
    names = [redact(s.get("service", "?")) for s in services]
    values = [float(s.get("cost_usd") or 0) for s in services]
    rects = bar_ax.barh(names[::-1], values[::-1], color="#1f77b4")
    bar_ax.bar_label(rects, fmt="$%.4f", fontsize=8, padding=2)
    bar_ax.set_xlabel("cost (USD)")
    bar_ax.grid(alpha=0.3, axis="x")
    bar_ax.margins(x=0.25)

    table_ax.axis("off")
    rows = [[n, redact(s.get("usage", "")), f"${float(s.get('cost_usd') or 0):.4f}"] for n, s in zip(names, services)]
    if cost.get("total_usd") is not None:
        rows.append(["TOTAL", "", f"${float(cost['total_usd']):.4f}"])
    if cost.get("cost_per_order_usd") is not None:
        rows.append(["per order", "", f"${float(cost['cost_per_order_usd']):.6f}"])
    if rows:
        table = table_ax.table(cellText=rows, colLabels=["Service", "Usage", "Cost"], loc="center", cellLoc="left",
                               colWidths=[0.42, 0.4, 0.18])
        table.auto_set_font_size(False)
        table.set_fontsize(8.5)
        table.scale(1, 1.3)
    fig.suptitle(titled(args, "Cost breakdown"))
    return save(fig, out / "cost-breakdown.png")


# ---------------------------------------------------------------------------------------------------------------
# 5. X-Ray service map
# ---------------------------------------------------------------------------------------------------------------
def fetch_service_graph(aws: Aws, start: datetime, end: datetime) -> list[dict]:
    xray = aws.session.client("xray")
    services: dict[int, dict] = {}
    kwargs = {"StartTime": start, "EndTime": end}
    while True:
        page = xray.get_service_graph(**kwargs)
        for service in page.get("Services", []):
            services.setdefault(service["ReferenceId"], service)
        if not page.get("NextToken"):
            return list(services.values())
        kwargs["NextToken"] = page["NextToken"]


def node_name(service: dict) -> str:
    """Short, account-free node name: the last path segment of the name (ARN-like names end in the resource)."""
    name = str(service.get("Name", "?")).rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    kind = str(service.get("Type") or "").replace("AWS::", "")
    return redact(f"{name}\n({kind})" if kind else name)


def render_service_map(args: argparse.Namespace, out: Path, services: list[dict]) -> Path:
    if not services:
        raise ValueError("the X-Ray service graph is empty for this window")
    names = {s["ReferenceId"]: node_name(s) for s in services}
    edges = []  # (from, to, requests, error %)
    for s in services:
        for e in s.get("Edges", []):
            stats = e.get("SummaryStatistics") or {}
            total = stats.get("TotalCount") or 0
            bad = (stats.get("ErrorStatistics") or {}).get("TotalCount", 0) + (stats.get("FaultStatistics") or {}).get("TotalCount", 0)
            if e["ReferenceId"] in names:
                edges.append((s["ReferenceId"], e["ReferenceId"], total, 100 * bad / total if total else 0.0))

    try:  # networkx gives a readable layered layout; without it, a circle is still legible
        import networkx as nx

        graph = nx.DiGraph()
        graph.add_nodes_from(names)
        graph.add_edges_from((a, b) for a, b, _, _ in edges)
        pos = nx.kamada_kawai_layout(graph) if len(names) > 2 else nx.circular_layout(graph)
    except ImportError:
        ids = list(names)
        pos = {ref: (math.cos(2 * math.pi * i / len(ids)), math.sin(2 * math.pi * i / len(ids))) for i, ref in enumerate(ids)}

    fig, ax = plt.subplots(figsize=(12, 8.5))
    for a, b, total, err in edges:
        (x1, y1), (x2, y2) = pos[a], pos[b]
        color = "#d62728" if err >= 5 else "#ff7f0e" if err > 0 else "#7f7f7f"
        ax.annotate("", xy=(x2, y2), xytext=(x1, y1),
                    arrowprops={"arrowstyle": "-|>", "color": color, "lw": 1.2, "shrinkA": 28, "shrinkB": 28,
                                "connectionstyle": "arc3,rad=0.08"})
        ax.text((x1 + x2) / 2, (y1 + y2) / 2, f"{total:,} req\n{err:.1f}% err", fontsize=7, color=color,
                ha="center", va="center", bbox={"boxstyle": "round,pad=0.15", "fc": "white", "ec": "none", "alpha": 0.8})
    for ref, (x, y) in pos.items():
        ax.text(x, y, names[ref], fontsize=8, ha="center", va="center",
                bbox={"boxstyle": "round,pad=0.4", "fc": "#e8f0fa", "ec": "#1f77b4"})
    # only text and arrows are drawn (no data artists), so autoscaling would not see the nodes: set the limits
    xs, ys = [x for x, _ in pos.values()], [y for _, y in pos.values()]
    pad_x, pad_y = 0.2 * (max(xs) - min(xs) or 1), 0.15 * (max(ys) - min(ys) or 1)
    ax.set_xlim(min(xs) - pad_x, max(xs) + pad_x)
    ax.set_ylim(min(ys) - pad_y, max(ys) + pad_y)
    ax.set_axis_off()
    ax.set_title(titled(args, "X-Ray service map (edge labels: requests, error+fault %)"))
    return save(fig, out / "xray-service-map.png")


def render_xray(aws: Aws, args: argparse.Namespace, out: Path) -> list[Path]:
    services = fetch_service_graph(aws, args.start, args.end)
    json_path = out / "service-graph.json"
    json_path.write_text(redact_json({"start": args.start, "end": args.end, "services": services}) + "\n", encoding="utf-8")
    return [json_path, render_service_map(args, out, services)]


# ---------------------------------------------------------------------------------------------------------------
# 6. Timeline (e.g. the DynamoDB point-in-time restore drill)
# ---------------------------------------------------------------------------------------------------------------
def render_timeline(args: argparse.Namespace, out: Path, events: list[dict]) -> Path:
    points = sorted(((parse_time(e["time"]), redact(e.get("label", ""))) for e in events), key=lambda p: p[0])
    if not points:
        raise ValueError("the timeline has no events")
    t0 = points[0][0]
    fig, ax = plt.subplots(figsize=(12, 3.2 + 0.15 * len(points)))
    ax.axhline(0, color="#7f7f7f", lw=1.5, zorder=1)
    for i, (when, label) in enumerate(points):
        level = (1 + (i // 2) % 3 * 0.6) * (1 if i % 2 == 0 else -1)  # stagger labels above / below the line
        elapsed = int((when - t0).total_seconds())
        ax.vlines(when, 0, level, color="#1f77b4", lw=0.8)
        ax.scatter([when], [0], color="#1f77b4", zorder=2)
        ax.text(when, level, f"{label}\n{when.astimezone(IST):%H:%M:%S} IST (+{elapsed // 60}m {elapsed % 60:02d}s)",
                ha="center", va="bottom" if level > 0 else "top", fontsize=8,
                bbox={"boxstyle": "round,pad=0.3", "fc": "white", "ec": "#1f77b4"})
    ax.set_ylim(-3, 3)
    ax.get_yaxis().set_visible(False)
    for side in ("left", "right", "top"):
        ax.spines[side].set_visible(False)
    span = max((points[-1][0] - t0).total_seconds(), 60)
    ax.set_xlim(t0 - timedelta(seconds=span * 0.08), points[-1][0] + timedelta(seconds=span * 0.08))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=IST))
    ax.set_xlabel("Time (IST)")
    ax.set_title(titled(args, f"Timeline (total {int(span) // 60}m {int(span) % 60:02d}s)"))
    return save(fig, out / "timeline.png")


# ---------------------------------------------------------------------------------------------------------------
# Self-test: every offline renderer on synthetic data (no AWS calls)
# ---------------------------------------------------------------------------------------------------------------
def self_test() -> int:
    rng = random.Random(42)
    out = Path(tempfile.mkdtemp(prefix="evidence-images-"))
    args = argparse.Namespace(title="Self-test 123456789012 admin@example.com")  # must come out masked
    results = Results()
    start = datetime(2026, 12, 3, 4, 30, tzinfo=timezone.utc)

    # k6 CSV: 10 minutes, ramping arrival rate, ~10 % 429s, lognormal latency
    csv_path = out / "k6.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["metric_name", "timestamp", "metric_value", "check", "error", "error_code", "expected_response",
                         "group", "method", "name", "proto", "scenario", "service", "status", "subproto", "tls_version",
                         "url", "extra_tags", "metadata"])
        for second in range(600):
            for _ in range(int(5 + 40 * math.sin(math.pi * second / 600))):
                t = int(start.timestamp()) + second
                status = "429" if rng.random() < 0.1 else "202"
                duration = rng.lognormvariate(5, 0.6)
                common = ["", "", "", "", "true", "", "POST", "POST /orders", "HTTP/1.1", "load", "", status, "", "tls1.3", "", "", ""]
                writer.writerow(["http_reqs", t, 1, *common])
                writer.writerow(["http_req_duration", t, f"{duration:.3f}", *common])
                writer.writerow(["orders_throttled" if status == "429" else "orders_accepted", t, 1, *common])
    results.run("k6", lambda: render_k6(args, out, aggregate_k6(csv_path)))

    # loadtest_report.py-shaped results: one summary-only (as the script writes it), one with raw completion times
    summary_only = {
        "orders": 12704, "outcomes": {"normal->COMPLETED": 10091, "normal->FAILED": 158, "declined->FAILED": 1194},
        "notTerminal": 0, "money": {"lost": "0", "mismatches": []}, "unexpectedDeclineCount": 0,
        "after": {"auditor": {"violations": 0, "stuck": 0, "error": None}, "dlq": {"orders": 43, "psp": 3, "outbox": 0}},
        "before": {"dlq": {"orders": 43, "psp": 3, "outbox": 0}},
        "throughput": {"sustained3minPerS": 25.6, "peak10sPerS": 34.1},
        "k6": {"attempts": 20851, "accepted": 12634, "throttled429": 7503, "failed": 714,
               "acceptLatencyMs": {"med": 154.4, "p(95)": 6625.0}},
        "completionS": {"all": {"p50": 4.7, "p95": 6.4, "max": 121.5, "n": 12704},
                        "normal": {"p50": 4.7, "p95": 6.4, "max": 121.5, "n": 10249}},
    }
    runs = [("before", summary_only), ("after", {"orders": 500, "money": {"lost": "0"}})]
    results.run("results-table", render_results_table, args, out, runs)
    results.run("completion (summary bars)", render_completion, args, out, runs)
    raw_run = [("after", {"completionTimesS": {"normal": [rng.lognormvariate(1.5, 0.3) for _ in range(5000)],
                                                "declined": [rng.lognormvariate(1.4, 0.3) for _ in range(600)]}})]
    (out / "raw").mkdir()  # second completion image (same file name) goes in a sub-folder
    results.run("completion (histogram)", render_completion, args, out / "raw", raw_run)

    cost = {"services": [{"service": "AWS Lambda", "usage": "1.2M requests, 340k GB-s", "cost_usd": 5.91},
                         {"service": "Amazon DynamoDB", "usage": "2.1M WRU", "cost_usd": 2.67},
                         {"service": "AWS Step Functions", "usage": "1.4M transitions", "cost_usd": 34.9},
                         {"service": "Amazon SQS", "cost_usd": 0.4},
                         {"service": "billing contact ops@example.com acct 123456789012"}],
            "total_usd": 43.88, "cost_per_order_usd": 0.000431}
    results.run("cost", render_cost, args, out, cost)

    events = [{"label": "Incident: bad write", "time": "2026-12-03T10:00:00+05:30"},
              {"label": "Restore started (PITR)", "time": "2026-12-03T10:03:12+05:30"},
              {"label": "Restored table ACTIVE", "time": "2026-12-03T10:21:40+05:30"},
              {"label": "Data verified", "time": "2026-12-03T10:25:05+05:30"},
              {"label": "Traffic switched back", "time": "2026-12-03T10:29:30+05:30"}]
    results.run("timeline", render_timeline, args, out, events)

    acct = "123456789012"
    services = [
        {"ReferenceId": 0, "Name": "client", "Type": "client", "Edges": [{"ReferenceId": 1, "SummaryStatistics": {"TotalCount": 20851, "ErrorStatistics": {"TotalCount": 7503}, "FaultStatistics": {"TotalCount": 0}}}]},
        {"ReferenceId": 1, "Name": "order-saga-create-order", "Type": "AWS::Lambda::Function", "Edges": [{"ReferenceId": 2, "SummaryStatistics": {"TotalCount": 12634}}, {"ReferenceId": 3, "SummaryStatistics": {"TotalCount": 12634}}]},
        {"ReferenceId": 2, "Name": f"arn:aws:dynamodb:ap-south-1:{acct}:table/order-saga-orders", "Type": "AWS::DynamoDB::Table", "Edges": []},
        {"ReferenceId": 3, "Name": f"https://sqs.ap-south-1.amazonaws.com/{acct}/order-saga-orders-queue", "Type": "AWS::SQS::Queue", "Edges": [{"ReferenceId": 4, "SummaryStatistics": {"TotalCount": 12634, "FaultStatistics": {"TotalCount": 12}, "ErrorStatistics": {"TotalCount": 0}}}]},
        {"ReferenceId": 4, "Name": "order-saga-start-workflow", "Type": "AWS::Lambda::Function", "Edges": [{"ReferenceId": 5, "SummaryStatistics": {"TotalCount": 12622}}]},
        {"ReferenceId": 5, "Name": f"arn:aws:states:ap-south-1:{acct}:stateMachine:order-saga-workflow", "Type": "AWS::StepFunctions::StateMachine", "Edges": [{"ReferenceId": 6, "SummaryStatistics": {"TotalCount": 12622}}]},
        {"ReferenceId": 6, "Name": "order-saga-reserve-inventory", "Type": "AWS::Lambda::Function", "Edges": [{"ReferenceId": 2, "SummaryStatistics": {"TotalCount": 12622}}]},
    ]
    (out / "service-graph.json").write_text(redact_json({"services": services}) + "\n", encoding="utf-8")
    results.produced.append(out / "service-graph.json")
    results.run("xray map", render_service_map, args, out, services)

    # Redaction checks: nothing identifying in the JSON, the masking regexes do what they say
    leaked = acct in (out / "service-graph.json").read_text(encoding="utf-8")
    assert not leaked, "account ID leaked into service-graph.json"
    assert redact("acct 123456789012 mail a.b@c.io pool ap-south-1_AbCdEf123 ts 1764720000123") == \
        "acct ************ mail <email> pool <user-pool> ts 1764720000123"
    assert "123456789012" not in node_name(services[5]) and node_name(services[5]).startswith("order-saga-workflow")
    print(f"Self-test output: {out}")
    return results.report()


# ---------------------------------------------------------------------------------------------------------------
def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--phase", help="folder under docs/evidence/screenshots/ (e.g. phase3-spike)")
    parser.add_argument("--start", type=parse_time, help="window start, ISO 8601 (naive = IST)")
    parser.add_argument("--end", type=parse_time, help="window end, ISO 8601 (naive = IST)")
    parser.add_argument("--k6-csv", type=Path, help="k6 CSV output (k6 run --out csv=build/loadtest/k6.csv ...)")
    parser.add_argument("--results", type=Path, nargs="+", default=[], help="loadtest_report.py JSON file(s)")
    parser.add_argument("--cost", type=Path, help="scripts/evidence_cost.py --json output")
    parser.add_argument("--xray", action="store_true", help="also save the X-Ray service graph (JSON + PNG)")
    parser.add_argument("--timeline", type=Path, help='JSON list of {"label": ..., "time": ISO} events')
    parser.add_argument("--title", default="", help="prefix for every image title (e.g. 'Phase 3 spike')")
    parser.add_argument("--no-cloudwatch", action="store_true", help="skip the CloudWatch graphs (offline inputs only)")
    parser.add_argument("--api-stage", default="",
                        help="add a Stage dimension to the API metrics (default: ApiId only, as the dashboard and alarms use)")
    parser.add_argument("--region", default=REGION)
    parser.add_argument("--self-test", action="store_true", help="render synthetic data into a temp dir, no AWS")
    args = parser.parse_args()

    if args.self_test:
        return self_test()
    if not (args.phase and args.start and args.end):
        parser.error("--phase, --start and --end are required (or use --self-test)")
    if args.end <= args.start:
        parser.error("--end must be after --start")
    if "/" in args.phase or "\\" in args.phase or args.phase.startswith("."):
        parser.error("--phase is a single folder name")

    out = SCREENSHOTS / args.phase
    out.mkdir(parents=True, exist_ok=True)
    results = Results()
    aws = None
    if not args.no_cloudwatch or args.xray:
        aws = Aws(args.region)
    if not args.no_cloudwatch:
        render_cloudwatch(aws, args, out, results)
    if args.k6_csv:
        results.run("k6", lambda: render_k6(args, out, aggregate_k6(args.k6_csv)))
    if args.results:
        runs = [(result_label(p), json.loads(p.read_text(encoding="utf-8"))) for p in args.results]
        results.run("completion-time-histogram.png", render_completion, args, out, runs)
        results.run("results-table.png", render_results_table, args, out, runs)
    if args.cost:
        results.run("cost-breakdown.png", render_cost, args, out, json.loads(args.cost.read_text(encoding="utf-8")))
    if args.xray:
        results.run("xray", render_xray, aws, args, out)
    if args.timeline:
        results.run("timeline.png", render_timeline, args, out, json.loads(args.timeline.read_text(encoding="utf-8")))
    return results.report()


if __name__ == "__main__":
    sys.exit(main())
