# Scale evidence, Phase 1: cost calibration (5,000 orders)

Run `LT-f2f1c885`, 2026-12-02 19:51:53 to 19:55:40 IST (14:21:53 to 14:25:40 UTC), ap-south-1, live stack.
Goal: measure the real cost per order and the system's behaviour at a steady rate just under the API limit,
then size the later runs (chaos, spike, soak) from measured numbers instead of guesses.

## How it was run

```
python scripts/loadtest_prep.py                                   # 20 LOAD-* products, 160 buyers, tokens, "before" audit
k6 run -e ORDERS=5000 -e RATE=22 --summary-export build/loadtest/k6-summary.json \
       --out csv=build/loadtest/k6.csv loadtest/k6/orders.js       # constant arrival rate, 22 orders/s, ~228 s
python scripts/loadtest_report.py --label scale-1-calibration     # waits for every saga, money, auditor, CloudWatch
python scripts/evidence_cost.py --start 2026-12-02T14:21:00Z --end 2026-12-02T14:32:00Z \
       --orders 5017 --transitions-per-order 13.09 --refresh-prices
python scripts/evidence_images.py --phase phase1-calibration ...  # images below
```

Rate choice: the API stage allows 50 req/s and each order costs two requests (`POST /orders` and DemoPay's webhook
callback), so the ceiling is ~25 orders/s. 22 orders/s (~44 req/s) keeps the webhook callbacks out of 429 territory,
so the run measures cost and latency, not throttling (that is Phase 3, the spike test).
Order mix (unchanged from step 3.3): ~80% normal (1-3 lines), ~10% partial fulfillment, ~10% payment declined.

## Results

| Metric | Value |
|---|---|
| Orders offered / accepted / 429 / failed | 5,017 / **5,017** / 0 / 0 |
| Throughput, best 3 min / peak 10 s | 22.2 / 25.1 orders/s |
| API latency (accepted) p50 / p95 / p99 / max | 300.6 / 332.2 / 350.0 / 1,221 ms |
| Completion time (order created to terminal status) p50 / p95 / max | **4.7 / 6.1 / 12.7 s** |
| Outcomes | normal -> COMPLETED 4,038; partial -> PARTIALLY_FULFILLED 483; declined -> FAILED 496 |
| Orders off their expected path / not terminal | **0 / 0** |
| Money (INR): debits - credits = fulfilled | 26,93,150 - 1,46,910 = 25,46,240 = 25,46,240; **lost 0** |
| Invariant auditor (I1-I9) before / after | 0 violations, 0 stuck (42.1 s) / 0 violations, 0 stuck (45.8 s) |
| DLQ depth before -> after (orders, outbox, psp) | 0 -> 0, 0 -> 0, 0 -> 0 |
| Lambda concurrency peak / throttles | 60 of 400 / 0 |
| Step Functions started per minute (peak) / throttled | 1,321 / 0 |
| API 4xx / 5xx | 0 / 0 |

The 483 `fulfill-item` Lambda errors are the simulated damaged items of the partial scenario (one per partial order),
and the 496 failed executions are the simulated card declines: both are designed outcomes, compensated by the saga.

### State transitions per order (measured)

150 executions sampled at random from the 5,017 in the window; billed transitions = `*StateEntered` events in each
history: **13.09 on average** (SUCCEEDED 13.4, range 12-17, n = 136; FAILED 10.0, n = 14). Task retries add one
transition each and are not in this count (none were needed in this run).

## Cost

Estimated from CloudWatch usage metrics x ap-south-1 list prices pulled from the AWS Pricing API on 2026-12-02
(free tier ignored, so this is an upper bound). Window 14:21 to 14:32 UTC.

| Service | Usage | Est. cost (USD) |
|---|---:|---:|
| Step Functions (Standard) | 65,673 state transitions | 1.8717 |
| DynamoDB writes | 314,238 WRU | 0.2231 |
| CloudWatch Logs | 0.251 GB ingested | 0.1680 |
| X-Ray (estimate: = API requests) | 10,065 traces | 0.0503 |
| DynamoDB reads | 139,159 RRU | 0.0198 |
| SQS (approx.) | 31,481 requests | 0.0126 |
| Lambda compute | 806 GB-seconds | 0.0108 |
| API Gateway (HTTP) | 10,065 requests | 0.0106 |
| Lambda requests | 46,083 requests | 0.0092 |
| SNS publishes | 5,017 | 0.0025 |
| EventBridge Pipes | 5,017 requests | 0.0020 |
| Fixed (alarms, dashboard, custom metrics), prorated | 0.18 h | 0.0018 |
| **Total** | | **2.3825** |

- **Cost per order: $0.000475. Cost per 1,000 orders: $0.47.** Step Functions is 79% of it.
- Same figure from the step 3.3 run re-priced today (12,704 orders, 12 transitions assumed): $0.45 / 1,000. The two
  agree within 6%.

### Projection (usage only, same order mix, no fault injection)

| Orders | Projected cost (USD) |
|---:|---:|
| 10,000 | 4.75 |
| 50,000 | 23.73 |
| 100,000 | **47.45** |
| 1,000,000 (extrapolation) | 474.5 |

Step Functions Standard dominates and scales linearly with orders x transitions; nothing in this run suggests a
non-linear term at this rate (no throttles, no retries, flat latency).

## Images

`docs/evidence/screenshots/phase1-calibration/` (generated from CloudWatch/k6/X-Ray, account details redacted):
api-requests-4xx-5xx, api-latency, sfn-executions, sfn-duration, lambda-invocations-errors, lambda-throttles,
lambda-duration-p95, sqs-queues, sqs-age, sqs-dlqs, dynamodb-capacity, dynamodb-throttles, k6-requests-per-second,
k6-latency-percentiles, completion-time-histogram, results-table, cost-breakdown, xray-service-map (+ service-graph.json).

Known weakness: the generated X-Ray map draws ~50 nodes on one circle and is hard to read; use the console's X-Ray
service map screenshot for the README instead.

Raw results: [scale-1-calibration.json](scale-1-calibration.json).
