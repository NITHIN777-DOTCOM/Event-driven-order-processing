"""Estimate what a time window cost on AWS, from CloudWatch metrics, for load-test / scale evidence (step 3.4).

Cost Explorer lags about 24 h and can't isolate a 20-minute run, so this script rebuilds the bill from the usage
metrics each service publishes, times a list price:

    python scripts/evidence_cost.py --start 2026-12-02T10:00:00Z --end 2026-12-02T10:30:00Z \
        --orders 5000 --sample-execution <execution ARN of one typical order> --label scale-5k \
        --md build/cost-5k.md --json build/cost-5k.json
    python scripts/evidence_cost.py --start ... --end ... --transitions-per-order 12      # no sample execution
    python scripts/evidence_cost.py --start ... --end ... --transitions-per-order 12 --refresh-prices
    python scripts/evidence_cost.py --self-test                                          # offline, no AWS calls

Usage per service, summed over [start, end) with CloudWatch GetMetricData (Sum, period 60 s; 300 s once the window
is older than 15 days, 3600 s past 63 days, as CloudWatch rolls up older data). Every resource is found by its
`order-saga-` prefix, never hard-coded:
  * Step Functions (Standard, order-saga-workflow): ExecutionsStarted x transitions per execution. Transitions come
    from --sample-execution (rule: count the *StateEntered events in its history, i.e. one transition per state
    entered, Map iterations included) or from --transitions-per-order.
  * Lambda (every order-saga-* function): Invocations, and GB-seconds = Duration sum / 1000 x memory / 1024, priced
    for the function's architecture (arm64 or x86_64).
  * DynamoDB (every order-saga-* table): ConsumedRead/WriteCapacityUnits, table + each GSI (= RRU / WRU on-demand).
  * SQS (every order-saga-* queue): Sent + Received + Deleted + EmptyReceives messages, as a request estimate.
  * API Gateway HTTP API order-saga-api: Count (dimension ApiId, as loadtest_report.py and the alarms use).
  * CloudWatch Logs: IncomingBytes of the Lambda, Step Functions (vended) and API access log groups.
  * EventBridge Pipes (order-saga-*): Invocations (AWS/EventBridge/Pipes, batch size 1 = one request per event).
  * X-Ray: no traces-recorded metric exists; estimated as API requests (flagged as an estimate).
  * SNS (order-saga-* topics): NumberOfMessagesPublished, plus NumberOfNotificationsDelivered priced as email.
  * Fixed monthly items (alarms, dashboards, custom metrics), prorated to the window as a separate line.

Free tiers are IGNORED on purpose: the result is a conservative upper bound of the on-demand list price.
Set --end a few minutes after the last order finished so the tail of the work is inside the window.
Read-only (CloudWatch, list/describe calls, optional Pricing API). Any 12-digit number (an account ID) is masked
in everything printed or written.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3

PREFIX = "order-saga-"
DEFAULT_REGION = "ap-south-1"
PRICING_LOCATION = "Asia Pacific (Mumbai)"
HOURS_PER_MONTH = 730  # AWS's own convention for monthly -> hourly proration
GB = 1024 ** 3  # CloudWatch Logs bills ingestion per GB (binary)

LOG_GROUP_PREFIXES = [f"/aws/lambda/{PREFIX}", "/aws/vendedlogs/states/order-saga", "/aws/apigateway/order-saga"]
CUSTOM_METRIC_NAMESPACES = ["OrderSaga"]  # metric filters in infra/main/monitoring.tf publish here

# ---------------------------------------------------------------------------------------------------------------
# Prices: ap-south-1 on-demand list prices. `usd` is per `per` units of `unit`.
# Fallback values from the public pricing pages as last known (not re-checked against the page on the as_of date:
# run with --refresh-prices to pull the Pricing API). `api` describes how --refresh-prices finds the same price:
# a service code and a regex on the price list's `usagetype` (region prefix such as APS3- is not hard-coded).
# ---------------------------------------------------------------------------------------------------------------
AS_OF = "list price as last known (2025); verify with --refresh-prices"
PRICES: dict[str, dict] = {
    "lambda_request": {"usd": 0.20, "per": 1_000_000, "unit": "requests", "source": "https://aws.amazon.com/lambda/pricing/",
                       "as_of": AS_OF, "api": ("AWSLambda", r"^[A-Z0-9]+-Request$")},
    "lambda_request_arm64": {"usd": 0.20, "per": 1_000_000, "unit": "requests", "source": "https://aws.amazon.com/lambda/pricing/",
                             "as_of": AS_OF, "api": ("AWSLambda", r"^[A-Z0-9]+-Request-ARM$")},
    "lambda_gbs_x86": {"usd": 0.0000166667, "per": 1, "unit": "GB-second", "source": "https://aws.amazon.com/lambda/pricing/",
                       "as_of": AS_OF, "api": ("AWSLambda", r"^[A-Z0-9]+-Lambda-GB-Second$")},
    "lambda_gbs_arm64": {"usd": 0.0000133334, "per": 1, "unit": "GB-second", "source": "https://aws.amazon.com/lambda/pricing/",
                         "as_of": AS_OF, "api": ("AWSLambda", r"^[A-Z0-9]+-Lambda-GB-Second-ARM$")},
    "sfn_transition": {"usd": 0.025, "per": 1_000, "unit": "state transitions", "source": "https://aws.amazon.com/step-functions/pricing/",
                       "as_of": AS_OF, "api": ("AmazonStates", r"^[A-Z0-9]+-StateTransition$")},
    # DynamoDB on-demand after the Nov 2024 50% cut (Mumbai lists slightly above us-east-1's $0.125 / $0.625).
    "ddb_rru": {"usd": 0.1423, "per": 1_000_000, "unit": "read request units", "source": "https://aws.amazon.com/dynamodb/pricing/on-demand/",
                "as_of": AS_OF, "api": ("AmazonDynamoDB", r"^[A-Z0-9]+-ReadRequestUnits$")},
    "ddb_wru": {"usd": 0.7116, "per": 1_000_000, "unit": "write request units", "source": "https://aws.amazon.com/dynamodb/pricing/on-demand/",
                "as_of": AS_OF, "api": ("AmazonDynamoDB", r"^[A-Z0-9]+-WriteRequestUnits$")},
    "sqs_standard": {"usd": 0.40, "per": 1_000_000, "unit": "requests", "source": "https://aws.amazon.com/sqs/pricing/",
                     "as_of": AS_OF, "api": ("AWSQueueService", r"^[A-Z0-9]+-Requests-Tier1$")},
    "sqs_fifo": {"usd": 0.50, "per": 1_000_000, "unit": "requests", "source": "https://aws.amazon.com/sqs/pricing/",
                 "as_of": AS_OF, "api": ("AWSQueueService", r"^[A-Z0-9]+-Requests-FIFO-Tier1$")},
    "apigw_http": {"usd": 1.00, "per": 1_000_000, "unit": "HTTP API requests (first 300M)", "source": "https://aws.amazon.com/api-gateway/pricing/",
                   "as_of": AS_OF, "api": ("AmazonApiGateway", r"^[A-Z0-9]+-ApiGatewayHttpRequest$")},
    "logs_ingest": {"usd": 0.50, "per": 1, "unit": "GB ingested (Standard class)", "source": "https://aws.amazon.com/cloudwatch/pricing/",
                    "as_of": AS_OF, "api": ("AmazonCloudWatch", r"^[A-Z0-9]+-DataProcessing-Bytes$")},
    "logs_ingest_ia": {"usd": 0.25, "per": 1, "unit": "GB ingested (Infrequent Access class)", "source": "https://aws.amazon.com/cloudwatch/pricing/",
                       "as_of": AS_OF, "api": ("AmazonCloudWatch", r"^[A-Z0-9]+-DataProcessingIA-Bytes$")},
    "logs_vended": {"usd": 0.50, "per": 1, "unit": "GB vended logs (first 10 TB tier)", "source": "https://aws.amazon.com/cloudwatch/pricing/",
                    "as_of": AS_OF, "api": ("AmazonCloudWatch", r"^[A-Z0-9]+-VendedLog-Bytes$")},
    "pipes_request": {"usd": 0.40, "per": 1_000_000, "unit": "Pipes requests (64 KB chunks)", "source": "https://aws.amazon.com/eventbridge/pricing/",
                      "as_of": AS_OF, "api": ("AWSEvents", r"^[A-Z0-9]+-Pipes-Requests$")},
    "xray_trace": {"usd": 5.00, "per": 1_000_000, "unit": "traces recorded", "source": "https://aws.amazon.com/xray/pricing/",
                   "as_of": AS_OF, "api": ("AWSXRay", r"^[A-Z0-9]+-XRay-TracesStored$")},
    "sns_publish": {"usd": 0.50, "per": 1_000_000, "unit": "publish requests", "source": "https://aws.amazon.com/sns/pricing/",
                    "as_of": AS_OF, "api": ("AmazonSNS", r"^[A-Z0-9]+-Requests-Tier1$")},
    "sns_email": {"usd": 20.00, "per": 1_000_000, "unit": "email notifications ($2 per 100k)", "source": "https://aws.amazon.com/sns/pricing/",
                  "as_of": AS_OF, "api": ("AmazonSNS", r"^[A-Z0-9]+-DeliveryAttempts-SMTP$")},
    # Fixed monthly items (prorated by the hour, like AWS bills them).
    "cw_custom_metric": {"usd": 0.30, "per": 1, "unit": "custom metric-month (first 10k)", "source": "https://aws.amazon.com/cloudwatch/pricing/",
                         "as_of": AS_OF, "api": ("AmazonCloudWatch", r"^[A-Z0-9]+-CW:MetricMonitorUsage$")},
    "cw_alarm_standard": {"usd": 0.10, "per": 1, "unit": "standard-resolution alarm-month", "source": "https://aws.amazon.com/cloudwatch/pricing/",
                          "as_of": AS_OF, "api": ("AmazonCloudWatch", r"^[A-Z0-9]+-CW:AlarmMonitorUsage$")},
    "cw_alarm_highres": {"usd": 0.30, "per": 1, "unit": "high-resolution alarm-month", "source": "https://aws.amazon.com/cloudwatch/pricing/",
                         "as_of": AS_OF, "api": ("AmazonCloudWatch", r"^[A-Z0-9]+-CW:HighResAlarmMonitorUsage$")},
    "cw_alarm_composite": {"usd": 0.50, "per": 1, "unit": "composite alarm-month", "source": "https://aws.amazon.com/cloudwatch/pricing/",
                           "as_of": AS_OF, "api": ("AmazonCloudWatch", r"^[A-Z0-9]+-CW:CompositeAlarmMonitorUsage$")},
    "cw_dashboard": {"usd": 3.00, "per": 1, "unit": "dashboard-month", "source": "https://aws.amazon.com/cloudwatch/pricing/",
                     "as_of": AS_OF, "api": ("AmazonCloudWatch", r"^[A-Z0-9]+-DashboardsUsageHour(-Basic)?$")},
}

STATE_ENTERED_RULE = ("billed transitions per order = number of *StateEntered events in the sample execution's history "
                      "(TaskStateEntered, ChoiceStateEntered, PassStateEntered, MapStateEntered, WaitStateEntered, "
                      "SucceedStateEntered, FailStateEntered, ...); AWS bills one transition per state entered, and also "
                      "one per Retry attempt, which this rule does not see (retries are reported separately)")


def mask(text: str) -> str:
    """Hide anything that looks like an AWS account ID (12 digits not part of a longer number).

    Digits right after a decimal point are a float's fraction (e.g. 14954.000000000002), never an account ID:
    masking them would also break the JSON output.
    """
    return re.sub(r"(?<![\d.])\d{12}(?!\d)", "************", text)


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------------------------------------------
# Optional: refresh prices from the AWS Pricing API (served from us-east-1)
# ---------------------------------------------------------------------------------------------------------------
def price_from_list(price_list: list[str], usagetype_re: str) -> float | None:
    """Per-unit USD price of the first non-zero tier among products whose usagetype matches (free tiers skipped)."""
    pattern = re.compile(usagetype_re)
    for raw in price_list:
        product = json.loads(raw)
        if not pattern.match(product.get("product", {}).get("attributes", {}).get("usagetype", "")):
            continue
        dims = [d for term in product.get("terms", {}).get("OnDemand", {}).values() for d in term["priceDimensions"].values()]
        tiers = sorted(dims, key=lambda d: float(d.get("beginRange", "0") or 0))
        for tier in tiers:
            usd = float(tier.get("pricePerUnit", {}).get("USD", "0") or 0)
            if usd > 0:
                return usd
    return None


def refresh_prices(prices: dict[str, dict]) -> dict[str, str]:
    """Override PRICES from the Pricing API where a match parses; returns {key: 'api' | 'fallback (...)'}."""
    pricing = boto3.client("pricing", region_name="us-east-1")
    cache: dict[str, list[str]] = {}
    origin = {}
    for key, entry in prices.items():
        service, usagetype_re = entry["api"]
        try:
            if service not in cache:
                items: list[str] = []
                for page in pricing.get_paginator("get_products").paginate(
                        ServiceCode=service, Filters=[{"Type": "TERM_MATCH", "Field": "location", "Value": PRICING_LOCATION}]):
                    items += page["PriceList"]
                cache[service] = items
            unit_usd = price_from_list(cache[service], usagetype_re)
        except Exception as exc:  # noqa: BLE001 - any API/parse problem just keeps the fallback
            origin[key] = f"fallback (API error: {type(exc).__name__})"
            continue
        if unit_usd is None:
            origin[key] = "fallback (no match in price list)"
            continue
        candidate = unit_usd * entry["per"]
        # Guard against matching the wrong SKU: a real price change is never 5x.
        if not entry["usd"] / 5 <= candidate <= entry["usd"] * 5:
            origin[key] = f"fallback (API value {candidate:.6g} rejected as implausible)"
            continue
        entry["usd"], entry["source"] = candidate, f"AWS Pricing API ({service}, {PRICING_LOCATION})"
        entry["as_of"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        origin[key] = "api"
    return origin


# ---------------------------------------------------------------------------------------------------------------
# CloudWatch: one batched GetMetricData for every metric, summed over the window
# ---------------------------------------------------------------------------------------------------------------
class MetricSums:
    """Collect (namespace, metric, dimensions) queries, then fetch them all with as few API calls as possible."""

    def __init__(self, cloudwatch) -> None:
        self.cloudwatch = cloudwatch
        self.queries: list[dict] = []
        self.sums: dict[str, float] = {}
        self.seen: set[str] = set()  # ids that returned at least one datapoint

    def add(self, namespace: str, metric: str, dims: dict[str, str]) -> str:
        qid = f"m{len(self.queries)}"
        self.queries.append({"Id": qid, "ReturnData": True, "MetricStat": {
            "Metric": {"Namespace": namespace, "MetricName": metric, "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()]},
            "Period": 60, "Stat": "Sum"}})
        return qid

    def fetch(self, start: datetime, end: datetime, period: int) -> None:
        for chunk in range(0, len(self.queries), 500):  # GetMetricData takes at most 500 queries per call
            batch = [dict(q, MetricStat=dict(q["MetricStat"], Period=period)) for q in self.queries[chunk:chunk + 500]]
            kwargs = {"MetricDataQueries": batch, "StartTime": start, "EndTime": end, "ScanBy": "TimestampAscending"}
            while True:
                resp = self.cloudwatch.get_metric_data(**kwargs)
                for result in resp["MetricDataResults"]:
                    self.sums[result["Id"]] = self.sums.get(result["Id"], 0.0) + sum(result.get("Values", []))
                    if result.get("Values"):
                        self.seen.add(result["Id"])
                if not resp.get("NextToken"):
                    break
                kwargs["NextToken"] = resp["NextToken"]

    def __getitem__(self, qid: str) -> float:
        return self.sums.get(qid, 0.0)  # a metric with no datapoints in the window means no usage: 0


def pick_period(start: datetime) -> int:
    """CloudWatch keeps 1-minute data 15 days and 5-minute data 63 days; older windows need coarser periods."""
    age = datetime.now(timezone.utc) - start
    return 60 if age < timedelta(days=15) else 300 if age < timedelta(days=63) else 3600


# ---------------------------------------------------------------------------------------------------------------
# Discovery + usage collection (AWS calls; everything here is read-only)
# ---------------------------------------------------------------------------------------------------------------
def transitions_from_history(events: list[dict]) -> tuple[int, int]:
    """(states entered, retries seen) for one execution history. See STATE_ENTERED_RULE."""
    entered = sum(1 for e in events if e["type"].endswith("StateEntered"))
    task_entered = sum(1 for e in events if e["type"] == "TaskStateEntered")
    scheduled = sum(1 for e in events if e["type"] in ("TaskScheduled", "LambdaFunctionScheduled"))
    # Each Task attempt schedules exactly one task, so attempts beyond one per Task state entered are retries.
    return entered, max(0, scheduled - task_entered)


def sample_transitions(sfn, execution_arn: str) -> tuple[int, int]:
    events: list[dict] = []
    for page in sfn.get_paginator("get_execution_history").paginate(executionArn=execution_arn, includeExecutionData=False):
        events += page["events"]
    return transitions_from_history(events)


def collect_usage(args, region: str, start: datetime, end: datetime) -> tuple[dict, list[str]]:
    """Find every order-saga-* resource, query its metrics, and return (usage, notes)."""
    session = boto3.Session(region_name=region)
    cw = MetricSums(session.client("cloudwatch"))
    notes: list[str] = []
    account = session.client("sts").get_caller_identity()["Account"]

    # Step Functions: executions started on the Standard workflow.
    sfn = session.client("stepfunctions")
    sm_arn = f"arn:aws:states:{region}:{account}:stateMachine:{PREFIX}workflow"
    q_started = cw.add("AWS/States", "ExecutionsStarted", {"StateMachineArn": sm_arn})
    if args.sample_execution:
        per_exec, retries = sample_transitions(sfn, args.sample_execution)
        rule = f"sample execution {args.sample_execution}: {STATE_ENTERED_RULE}"
        notes.append(f"Step Functions: sample execution entered {per_exec} states; {retries} task retries seen (each retry is "
                     f"one more billed transition, not included).")
    else:
        per_exec, retries, rule = args.transitions_per_order, 0, "--transitions-per-order (given on the command line)"

    # Lambda: every order-saga-* function, with its memory size and architecture.
    functions = []
    for page in session.client("lambda").get_paginator("list_functions").paginate():
        for fn in page["Functions"]:
            if fn["FunctionName"].startswith(PREFIX):
                dims = {"FunctionName": fn["FunctionName"]}
                functions.append({"name": fn["FunctionName"], "memoryMB": fn["MemorySize"],
                                  "arch": (fn.get("Architectures") or ["x86_64"])[0],
                                  "_inv": cw.add("AWS/Lambda", "Invocations", dims), "_dur": cw.add("AWS/Lambda", "Duration", dims)})

    # DynamoDB: table-level consumption does NOT include GSIs, so each GSI is queried too.
    ddb = session.client("dynamodb")
    tables = []
    for page in ddb.get_paginator("list_tables").paginate():
        for name in page["TableNames"]:
            if not name.startswith(PREFIX):
                continue
            desc = ddb.describe_table(TableName=name)["Table"]
            targets = [{"TableName": name}] + [{"TableName": name, "GlobalSecondaryIndexName": g["IndexName"]}
                                               for g in desc.get("GlobalSecondaryIndexes", [])]
            tables.append({"name": name, "billingMode": desc.get("BillingModeSummary", {}).get("BillingMode", "PROVISIONED"),
                           "gsis": len(targets) - 1,
                           "_r": [cw.add("AWS/DynamoDB", "ConsumedReadCapacityUnits", t) for t in targets],
                           "_w": [cw.add("AWS/DynamoDB", "ConsumedWriteCapacityUnits", t) for t in targets]})

    # SQS: every order-saga-* queue.
    sqs = session.client("sqs")
    queues = []
    for page in sqs.get_paginator("list_queues").paginate(QueueNamePrefix=PREFIX):
        for url in page.get("QueueUrls", []):
            name = url.rsplit("/", 1)[-1]
            dims = {"QueueName": name}
            queues.append({"name": name, "fifo": name.endswith(".fifo"),
                           "_q": {m: cw.add("AWS/SQS", m, dims) for m in ("NumberOfMessagesSent", "NumberOfMessagesReceived",
                                                                         "NumberOfMessagesDeleted", "NumberOfEmptyReceives")}})

    # API Gateway HTTP API: aggregate Count per ApiId (same dimension as loadtest_report.py and the 5xx alarm).
    apis = [a for page in session.client("apigatewayv2").get_paginator("get_apis").paginate() for a in page["Items"]
            if a["Name"] == f"{PREFIX}api"]
    api = {"name": f"{PREFIX}api", "found": bool(apis), "_q": cw.add("AWS/ApiGateway", "Count", {"ApiId": apis[0]["ApiId"]}) if apis else None}
    if not apis:
        notes.append(f"API Gateway: no HTTP API named {PREFIX}api found; API requests counted as 0.")

    # CloudWatch Logs: ingestion per log group.
    logs_client = session.client("logs")
    groups = []
    for prefix in LOG_GROUP_PREFIXES:
        for page in logs_client.get_paginator("describe_log_groups").paginate(logGroupNamePrefix=prefix):
            for g in page["logGroups"]:
                groups.append({"name": g["logGroupName"], "class": g.get("logGroupClass", "STANDARD"),
                               "vended": g["logGroupName"].startswith("/aws/vendedlogs/"),
                               "_q": cw.add("AWS/Logs", "IncomingBytes", {"LogGroupName": g["logGroupName"]})})

    # EventBridge Pipes: Invocations per pipe (the outbox pipe uses batch size 1, so one invocation = one event).
    pipes = []
    for page in session.client("pipes").get_paginator("list_pipes").paginate(NamePrefix=PREFIX):
        for p in page["Pipes"]:
            pipes.append({"name": p["Name"], "_q": cw.add("AWS/EventBridge/Pipes", "Invocations", {"PipeName": p["Name"]})})

    # SNS: publishes and deliveries per order-saga-* topic; deliveries priced as email only if a topic has email subs.
    sns = session.client("sns")
    topics = []
    for page in sns.get_paginator("list_topics").paginate():
        for t in page["Topics"]:
            name = t["TopicArn"].rsplit(":", 1)[-1]
            if not name.startswith(PREFIX):
                continue
            protocols = {s["Protocol"] for sp in sns.get_paginator("list_subscriptions_by_topic").paginate(TopicArn=t["TopicArn"])
                         for s in sp["Subscriptions"]}
            topics.append({"name": name, "emailSubs": bool(protocols & {"email", "email-json"}),
                           "_pub": cw.add("AWS/SNS", "NumberOfMessagesPublished", {"TopicName": name}),
                           "_del": cw.add("AWS/SNS", "NumberOfNotificationsDelivered", {"TopicName": name})})

    # Fixed monthly items: alarms, dashboards, custom metrics.
    fixed = {"alarmsStandard": 0, "alarmsHighRes": 0, "alarmsComposite": 0, "dashboards": 0, "customMetrics": 0}
    for page in cw.cloudwatch.get_paginator("describe_alarms").paginate(AlarmNamePrefix=PREFIX, AlarmTypes=["MetricAlarm", "CompositeAlarm"]):
        for alarm in page.get("MetricAlarms", []):
            fixed["alarmsHighRes" if alarm.get("Period", 60) < 60 else "alarmsStandard"] += 1
        fixed["alarmsComposite"] += len(page.get("CompositeAlarms", []))
    for page in cw.cloudwatch.get_paginator("list_dashboards").paginate(DashboardNamePrefix=PREFIX):
        fixed["dashboards"] += len(page["DashboardEntries"])
    for namespace in CUSTOM_METRIC_NAMESPACES:
        for page in cw.cloudwatch.get_paginator("list_metrics").paginate(Namespace=namespace):
            fixed["customMetrics"] += len(page["Metrics"])

    period = pick_period(start)
    cw.fetch(start, end, period)

    # Resolve query ids into numbers.
    executions = cw[q_started]
    pipe_rows = [{"name": p["name"], "requests": cw[p["_q"]], "estimate": False} for p in pipes]
    if not any(p["_q"] in cw.seen for p in pipes) and args.orders:
        # No Pipes datapoints (metric missing or pipe renamed): one outbox event per order.
        pipe_rows = [{"name": pipes[0]["name"] if pipes else f"{PREFIX}orders-outbox", "requests": float(args.orders), "estimate": True}]
        notes.append("EventBridge Pipes: no Invocations datapoints; requests estimated as --orders (1 outbox event per order).")
    api_requests = cw[api["_q"]] if api["_q"] else 0.0
    usage = {
        "region": region, "periodSeconds": period, "windowSeconds": (end - start).total_seconds(),
        "sfn": {"stateMachine": f"{PREFIX}workflow", "executions": executions, "transitionsPerExecution": per_exec,
                "retriesInSample": retries, "rule": rule},
        "lambda": [{"name": f["name"], "arch": f["arch"], "memoryMB": f["memoryMB"], "invocations": cw[f["_inv"]],
                    "durationMs": cw[f["_dur"]]} for f in functions],
        "dynamodb": [{"name": t["name"], "billingMode": t["billingMode"], "gsis": t["gsis"],
                      "rru": sum(cw[q] for q in t["_r"]), "wru": sum(cw[q] for q in t["_w"])} for t in tables],
        "sqs": [{"name": q["name"], "fifo": q["fifo"], "breakdown": {m: cw[i] for m, i in q["_q"].items()},
                 "requests": sum(cw[i] for i in q["_q"].values())} for q in queues],
        "api": {"name": api["name"], "requests": api_requests},
        "logs": [{"name": g["name"], "class": g["class"], "vended": g["vended"], "bytes": cw[g["_q"]]} for g in groups],
        "pipes": pipe_rows,
        "xray": {"traces": api_requests, "estimate": True},
        "sns": [{"name": t["name"], "emailSubs": t["emailSubs"], "published": cw[t["_pub"]], "delivered": cw[t["_del"]]} for t in topics],
        "fixed": fixed,
    }
    notes.append(f"CloudWatch: {len(cw.queries)} metrics read (GetMetricData costs $0.01 per 1,000 metrics; not included).")
    return usage, notes


# ---------------------------------------------------------------------------------------------------------------
# Pricing arithmetic (pure: no AWS; this is what --self-test checks)
# ---------------------------------------------------------------------------------------------------------------
def cost(prices: dict, key: str, quantity: float) -> float:
    return quantity * prices[key]["usd"] / prices[key]["per"]


def price_usage(usage: dict, prices: dict, orders: int | None) -> dict:
    """Turn usage numbers into priced lines, per-service rows and totals."""
    items: list[dict] = []  # per-resource detail

    def item(service: str, resource: str, key: str, quantity: float, unit: str, estimate: bool = False) -> None:
        items.append({"service": service, "resource": resource, "priceKey": key, "quantity": quantity, "unit": unit,
                      "costUsd": cost(prices, key, quantity), "estimate": estimate})

    s = usage["sfn"]
    item("Step Functions", s["stateMachine"], "sfn_transition", s["executions"] * s["transitionsPerExecution"], "state transitions")
    for f in usage["lambda"]:
        arm = f["arch"] == "arm64"
        item("Lambda requests", f["name"], "lambda_request_arm64" if arm else "lambda_request", f["invocations"], "requests")
        gb_seconds = f["durationMs"] / 1000 * f["memoryMB"] / 1024
        item("Lambda compute", f"{f['name']} ({f['arch']}, {f['memoryMB']} MB)", "lambda_gbs_arm64" if arm else "lambda_gbs_x86", gb_seconds, "GB-seconds")
    for t in usage["dynamodb"]:
        provisioned = t["billingMode"] != "PAY_PER_REQUEST"  # provisioned tables bill capacity-hours, not consumption
        item("DynamoDB reads", t["name"], "ddb_rru", t["rru"], "RRU", estimate=provisioned)
        item("DynamoDB writes", t["name"], "ddb_wru", t["wru"], "WRU", estimate=provisioned)
    for q in usage["sqs"]:
        item("SQS", q["name"], "sqs_fifo" if q["fifo"] else "sqs_standard", q["requests"], "requests (approx.)", estimate=True)
    item("API Gateway (HTTP)", usage["api"]["name"], "apigw_http", usage["api"]["requests"], "requests")
    for g in usage["logs"]:
        key = "logs_vended" if g["vended"] else "logs_ingest_ia" if g["class"] == "INFREQUENT_ACCESS" else "logs_ingest"
        item("CloudWatch Logs", g["name"], key, g["bytes"] / GB, "GB ingested")
    for p in usage["pipes"]:
        item("EventBridge Pipes", p["name"], "pipes_request", p["requests"], "requests", estimate=p["estimate"])
    item("X-Ray", "traces (= API requests)", "xray_trace", usage["xray"]["traces"], "traces", estimate=usage["xray"]["estimate"])
    for t in usage["sns"]:
        item("SNS publishes", t["name"], "sns_publish", t["published"], "publishes")
        if t["emailSubs"]:
            item("SNS email", t["name"], "sns_email", t["delivered"], "deliveries (as email)", estimate=True)

    # Fixed monthly items, prorated to the window by the hour.
    share = usage["windowSeconds"] / (HOURS_PER_MONTH * 3600)
    fx = usage["fixed"]
    fixed_items = [(k, n) for k, n in (("cw_alarm_standard", fx["alarmsStandard"]), ("cw_alarm_highres", fx["alarmsHighRes"]),
                                       ("cw_alarm_composite", fx["alarmsComposite"]), ("cw_dashboard", fx["dashboards"]),
                                       ("cw_custom_metric", fx["customMetrics"])) if n]
    fixed_cost = sum(cost(prices, k, n * share) for k, n in fixed_items)
    fixed_usage = ", ".join(f"{n} {prices[k]['unit'].split(' (')[0].replace('-month', '')}s" for k, n in fixed_items) or "none"

    # One row per service for the summary table.
    rows: dict[str, dict] = {}
    for it in items:
        row = rows.setdefault(it["service"], {"service": it["service"], "quantity": 0.0, "unit": it["unit"], "resources": 0,
                                               "priceKeys": [], "costUsd": 0.0, "estimate": False})
        row["quantity"] += it["quantity"]
        row["resources"] += 1
        row["costUsd"] += it["costUsd"]
        row["estimate"] |= it["estimate"]
        if it["priceKey"] not in row["priceKeys"]:
            row["priceKeys"].append(it["priceKey"])
    variable = sum(it["costUsd"] for it in items)
    totals = {"variableUsd": variable, "fixedProratedUsd": fixed_cost, "fixedUsage": fixed_usage, "totalUsd": variable + fixed_cost}
    if orders:
        totals.update({"orders": orders, "perOrderUsd": variable / orders, "per1000OrdersUsd": variable / orders * 1000,
                       "per1000OrdersInclFixedUsd": (variable + fixed_cost) / orders * 1000})
    return {"items": items, "rows": list(rows.values()), "totals": totals}


# ---------------------------------------------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------------------------------------------
def fmt_qty(value: float) -> str:
    return f"{value:,.0f}" if value >= 100 or value == int(value) else f"{value:,.3f}"


def fmt_price(prices: dict, key: str) -> str:
    p = prices[key]
    per = {1: "", 1_000: "1k ", 1_000_000: "1M "}.get(p["per"], f"{p['per']:,} ")
    return f"${p['usd']:.10g} / {per}{p['unit']}"


def render_markdown(label: str, start: datetime, end: datetime, usage: dict, priced: dict, prices: dict,
                    origins: dict[str, str], notes: list[str]) -> str:
    t = priced["totals"]
    hours = usage["windowSeconds"] / 3600
    lines = [f"### Cost estimate: {label}", "",
             f"Window {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC ({hours:.2f} h), {usage['region']}, CloudWatch "
             f"period {usage['periodSeconds']} s. On-demand list prices, free tier ignored (upper bound). * = estimate.", "",
             "| Service | Usage | Unit price | Est. cost (USD) |", "|---|---:|---|---:|"]
    for row in sorted(priced["rows"], key=lambda r: -r["costUsd"]):
        unit_price = "; ".join(fmt_price(prices, k) for k in row["priceKeys"])
        mark = " *" if row["estimate"] else ""
        lines.append(f"| {row['service']}{mark} | {fmt_qty(row['quantity'])} {row['unit']} ({row['resources']}) | {unit_price} | "
                     f"{row['costUsd']:.4f} |")
    lines += [f"| **Usage total** | | | **{t['variableUsd']:.4f}** |",
              f"| Fixed monthly, prorated ({t['fixedUsage']}) | {hours:.2f} h of {HOURS_PER_MONTH} h | see prices | {t['fixedProratedUsd']:.4f} |",
              f"| **Total** | | | **{t['totalUsd']:.4f}** |", ""]
    if "orders" in t:
        lines += [f"- Orders: {t['orders']:,}", f"- Cost per order (usage only): ${t['perOrderUsd']:.6f}",
                  f"- Cost per 1,000 orders (usage only): **${t['per1000OrdersUsd']:.4f}** "
                  f"(incl. prorated fixed: ${t['per1000OrdersInclFixedUsd']:.4f})", ""]
    s = usage["sfn"]
    lines += [f"Step Functions: {fmt_qty(s['executions'])} executions x {s['transitionsPerExecution']} transitions "
              f"(source: {s['rule']}).", ""]
    lines += ["#### Per resource (non-zero)", "", "| Service | Resource | Usage | Est. cost (USD) |", "|---|---|---:|---:|"]
    for it in sorted((i for i in priced["items"] if i["quantity"]), key=lambda i: -i["costUsd"]):
        lines.append(f"| {it['service']} | {it['resource']} | {fmt_qty(it['quantity'])} {it['unit']} | {it['costUsd']:.6f} |")
    used = sorted({k for r in priced["rows"] for k in r["priceKeys"]} | {k for k in prices if k.startswith("cw_")})
    lines += ["", "#### Prices used", "", "| Price | Unit price | From | Source | As of |", "|---|---|---|---|---|"]
    for key in used:
        lines.append(f"| {key} | {fmt_price(prices, key)} | {origins.get(key, 'fallback')} | {prices[key]['source']} | {prices[key]['as_of']} |")
    lines += ["", "#### Notes", ""] + [f"- {n}" for n in notes]
    return mask("\n".join(lines) + "\n")


STANDING_NOTES = [
    "Free tiers are ignored: this is the on-demand list price, a conservative upper bound.",
    "Lambda: GB-seconds come from the Duration metric, which excludes INIT (cold start) time; AWS bills INIT too, so cold "
    "starts add a little. Ephemeral storage above 512 MB is not counted.",
    "DynamoDB: consumed capacity = RRU/WRU on on-demand tables (transactions already show as 2x). Table and every GSI are summed. "
    "Streams GetRecords made by Lambda or EventBridge Pipes are free; TTL deletes are free; storage is not counted.",
    "SQS: requests approximated as Sent + Received + Deleted + EmptyReceives messages. Batch calls (up to 10 messages) make this "
    "an over-estimate; per-64 KB chunk billing is ignored (messages here are small).",
    "CloudWatch Logs: ingestion only (storage at 7-day retention is negligible). The Step Functions group is a vended-logs group; "
    "its first tier has the same price as standard ingestion.",
    "X-Ray: no traces-recorded metric exists, so traces are estimated as API requests. Default sampling (1 request/s + 5%) "
    "records fewer; traces started by SQS-triggered or scheduled functions are not counted.",
    "SNS: deliveries are priced as email when a topic has an email subscription (Lambda/SQS deliveries are free).",
    "Not covered (small or flat): Cognito, S3 / CloudFront frontend, EventBridge Scheduler/rules, KMS (AWS-managed), data transfer.",
]


# ---------------------------------------------------------------------------------------------------------------
# Self-test: the arithmetic on fake usage, no AWS
# ---------------------------------------------------------------------------------------------------------------
def self_test() -> int:
    prices = json.loads(json.dumps(PRICES))  # private copy
    usage = {
        "region": DEFAULT_REGION, "periodSeconds": 60, "windowSeconds": 3600,
        "sfn": {"stateMachine": f"{PREFIX}workflow", "executions": 1000, "transitionsPerExecution": 12, "retriesInSample": 0, "rule": "test"},
        "lambda": [{"name": f"{PREFIX}create-order", "arch": "arm64", "memoryMB": 256, "invocations": 1000, "durationMs": 100_000},
                   {"name": f"{PREFIX}legacy", "arch": "x86_64", "memoryMB": 1024, "invocations": 0, "durationMs": 1000}],
        "dynamodb": [{"name": f"{PREFIX}orders", "billingMode": "PAY_PER_REQUEST", "gsis": 1, "rru": 2_000_000, "wru": 1_000_000}],
        "sqs": [{"name": f"{PREFIX}orders-queue", "fifo": False, "breakdown": {}, "requests": 2_500_000}],
        "api": {"name": f"{PREFIX}api", "requests": 1_000_000},
        "logs": [{"name": f"/aws/lambda/{PREFIX}create-order", "class": "STANDARD", "vended": False, "bytes": 2 * GB},
                 {"name": f"/aws/vendedlogs/states/{PREFIX}workflow", "class": "STANDARD", "vended": True, "bytes": GB}],
        "pipes": [{"name": f"{PREFIX}orders-outbox", "requests": 1000, "estimate": False}],
        "xray": {"traces": 1_000_000, "estimate": True},
        "sns": [{"name": f"{PREFIX}notifications", "emailSubs": True, "published": 1_000_000, "delivered": 100_000}],
        "fixed": {"alarmsStandard": 73, "alarmsHighRes": 0, "alarmsComposite": 0, "dashboards": 1, "customMetrics": 0},
    }
    priced = price_usage(usage, prices, orders=1000)
    by = {(i["priceKey"], i["resource"].split(" ")[0]): i["costUsd"] for i in priced["items"]}
    expected = {
        ("sfn_transition", f"{PREFIX}workflow"): 12_000 * 0.025 / 1000,                       # 0.30
        ("lambda_request_arm64", f"{PREFIX}create-order"): 1000 * 0.20 / 1e6,                  # 0.0002
        ("lambda_gbs_arm64", f"{PREFIX}create-order"): 100 * 0.25 * 0.0000133334,              # 25 GB-s
        ("lambda_gbs_x86", f"{PREFIX}legacy"): 1 * 1.0 * 0.0000166667,                          # 1 GB-s
        ("ddb_rru", f"{PREFIX}orders"): 2 * 0.1423, ("ddb_wru", f"{PREFIX}orders"): 0.7116,
        ("sqs_standard", f"{PREFIX}orders-queue"): 2.5 * 0.40, ("apigw_http", f"{PREFIX}api"): 1.00,
        ("logs_ingest", f"/aws/lambda/{PREFIX}create-order"): 2 * 0.50,
        ("logs_vended", f"/aws/vendedlogs/states/{PREFIX}workflow"): 0.50,
        ("pipes_request", f"{PREFIX}orders-outbox"): 1000 * 0.40 / 1e6, ("xray_trace", "traces"): 5.00,
        ("sns_publish", f"{PREFIX}notifications"): 0.50, ("sns_email", f"{PREFIX}notifications"): 2.00,
    }
    failures = [f"{k}: got {by.get(k)!r}, want {v!r}" for k, v in expected.items() if not math.isclose(by.get(k, -1), v, rel_tol=1e-9)]
    variable = sum(expected.values())
    fixed = (73 * 0.10 + 1 * 3.00) / HOURS_PER_MONTH  # one hour of a 730-hour month
    t = priced["totals"]
    for name, got, want in (("variable", t["variableUsd"], variable), ("fixed", t["fixedProratedUsd"], fixed),
                            ("total", t["totalUsd"], variable + fixed), ("per 1k orders", t["per1000OrdersUsd"], variable)):
        if not math.isclose(got, want, rel_tol=1e-9):
            failures.append(f"{name}: got {got!r}, want {want!r}")

    # Transition rule on a fake history: 4 states entered, one Task retried once.
    history = [{"type": t} for t in ("ExecutionStarted", "TaskStateEntered", "TaskScheduled", "TaskFailed", "TaskScheduled",
                                     "TaskSucceeded", "TaskStateExited", "ChoiceStateEntered", "MapStateEntered",
                                     "SucceedStateEntered", "ExecutionSucceeded")]
    if transitions_from_history(history) != (4, 1):
        failures.append(f"transitions_from_history: got {transitions_from_history(history)}, want (4, 1)")
    # Account IDs are masked, other numbers are not.
    if mask("14954.000000000002") != "14954.000000000002":
        failures.append("mask() masked the fraction of a float")
    if mask("arn:aws:states:ap-south-1:123456789012:x 1234567890123 42") != "arn:aws:states:ap-south-1:************:x 1234567890123 42":
        failures.append("mask() did not mask exactly the 12-digit account ID")
    # Pricing API parser: skips the free tier, matches the usagetype regex.
    fake = [json.dumps({"product": {"attributes": {"usagetype": "APS3-Requests-Tier1"}}, "terms": {"OnDemand": {"x": {"priceDimensions": {
        "a": {"beginRange": "0", "pricePerUnit": {"USD": "0"}}, "b": {"beginRange": "1000000", "pricePerUnit": {"USD": "0.0000004"}}}}}}})]
    if price_from_list(fake, r"^[A-Z0-9]+-Requests-Tier1$") != 0.0000004 or price_from_list(fake, r"^nope$") is not None:
        failures.append("price_from_list() parsing")

    md = render_markdown("self-test", datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 1, 1, tzinfo=timezone.utc),
                         usage, priced, prices, {}, STANDING_NOTES)
    print(md)
    for failure in failures:
        print(f"FAIL {failure}")
    print("SELF-TEST " + ("FAILED" if failures else f"PASSED (usage total ${variable:.6f}, fixed ${fixed:.6f})"))
    return 1 if failures else 0


# ---------------------------------------------------------------------------------------------------------------
def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--start", help="window start, ISO 8601 (UTC if no offset)")
    parser.add_argument("--end", help="window end, ISO 8601 (UTC if no offset)")
    parser.add_argument("--orders", type=int, help="orders placed in the window (for cost per order)")
    parser.add_argument("--sample-execution", help="ARN of one typical execution; its states entered = transitions per order")
    parser.add_argument("--transitions-per-order", type=float, help="used when no --sample-execution is given")
    parser.add_argument("--refresh-prices", action="store_true", help="override list prices from the AWS Pricing API")
    parser.add_argument("--json", type=Path, help="write the full result as JSON here")
    parser.add_argument("--md", type=Path, help="write the Markdown report here")
    parser.add_argument("--label", default="window")
    parser.add_argument("--region", default=DEFAULT_REGION)
    parser.add_argument("--self-test", action="store_true", help="check the arithmetic on fake usage, no AWS calls")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not (args.start and args.end):
        parser.error("--start and --end are required")
    if args.sample_execution is None and args.transitions_per_order is None:
        parser.error("give --sample-execution or --transitions-per-order (Step Functions transitions per order)")
    start, end = parse_time(args.start), parse_time(args.end)
    if end <= start:
        parser.error("--end must be after --start")

    prices = json.loads(json.dumps(PRICES))
    origins = {k: "fallback" for k in prices}
    if args.refresh_prices:
        origins.update(refresh_prices(prices))
        from_api = sorted(k for k, v in origins.items() if v == "api")
        print(f"Prices from the Pricing API: {', '.join(from_api) or 'none'}")
        for key in sorted(k for k, v in origins.items() if v != "api"):
            print(f"  {key}: {origins[key]}")

    usage, notes = collect_usage(args, args.region, start, end)
    priced = price_usage(usage, prices, args.orders)
    notes = notes + STANDING_NOTES
    md = render_markdown(args.label, start, end, usage, priced, prices, origins, notes)
    print(md)
    result = {"label": args.label, "start": start.isoformat(), "end": end.isoformat(), "usage": usage, **priced,
              "prices": {k: {f: v for f, v in p.items() if f != "api"} | {"from": origins[k]} for k, p in prices.items()},
              "notes": notes}
    text = mask(json.dumps(result, indent=2, default=str))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(text + "\n", encoding="utf-8")
    if args.md:
        args.md.parent.mkdir(parents=True, exist_ok=True)
        args.md.write_text(md, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
