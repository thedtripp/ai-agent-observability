# Querying the data: PromQL subset, CLI and HTTP API

Every chart and alert on the dashboard is a query in a small subset of PromQL,
evaluated by [`core/factory_core/promql.py`](../core/factory_core/promql.py).
You can run the same queries yourself from the command line or over HTTP.

## Three ways to run a query

**CLI** (simulates the scenario, then evaluates):

```bash
python run.py query 'sum by (agent, outcome) (rate(agent_tasks_finished_total[10m]))' --scenario incident
python run.py query 'sum by (model, verdict) (increase(agent_evals_total{agent="coding"}[1h]))' --scenario eval_regression --step 900
```

Flags: `--scenario` (default `incident`; see `python run.py alerts` for the
list), `--seed` (default 42), `--hours` (shorten the run), `--step` (seconds
between points, default 600). Prints the storage tier used, and min/mean/max
for each series.

**HTTP API** (`python run.py serve` simulates once, then answers on
`127.0.0.1:8000`):

| Endpoint | Returns |
|---|---|
| `GET /api/v1/query_range?query=&start=&end=&step=` | `{"status": "success", "data": {timestamps, tier, series: [{labels, values}], took_ms}}`. Times are seconds since the start of the run. `start` defaults to 0, `end` to the run end, `step` to 60. |
| `GET /api/v1/golden?step=` | All four golden-signal panels with their queries and results |
| `GET /api/v1/alerts` | Firing intervals for every alert rule |
| `GET /api/v1/traces?start=&end=&status=` | The sampled task traces that start in the window, optionally of one status (`tool_error`, `budget_exceeded`, `eval_fail`, ...) |
| `GET /api/v1/series` | Store statistics (series count, points held per tier) |
| `GET /metrics` | Prometheus text exposition of the simulator's final state |
| `GET /` | The dashboard |

```bash
# judge failures by model for coding while the new snapshot was live (15:00 to 20:00)
curl -g 'localhost:8000/api/v1/query_range?query=sum%20by%20(model)%20(rate(agent_evals_total{agent="coding",verdict="fail"}[1h]))&start=54000&end=72000&step=300'

# every task stopped by its token budget during the runaway loop
curl 'localhost:8000/api/v1/traces?start=45000&end=50400&status=budget_exceeded'
```

Use `curl -g`, or curl will try to expand the `[1h]` and `{...}` as URL
patterns, and encode spaces as `%20`. A bad query returns HTTP 400 with
`{"status": "error", "error": "..."}`.

**Python:**

```python
from factory_core.promql import query_range
res = query_range(run.tsdb, 'agent_provider_tokens_per_minute', 0, 86400, 300)
```

## What the language supports

```
selector    metric{label="v", label!="v", label=~"re", label!~"re"}
range       metric[15m]                    durations: s m h d
functions   rate  increase  avg_over_time  max_over_time   (take a range)
            histogram_quantile(φ, v)   clamp_min(v, s)   clamp_max(v, s)
aggregate   sum  avg  max  min  count      with "by (labels)" before or after
arithmetic  + - * /  and parentheses, between vectors and/or numbers
```

Where it behaves like Prometheus:

* Regex matchers are anchored: `outcome=~"tool_error|rate_limited"` means the
  whole value is one of those.
* `rate`/`increase` handle counter resets (a drop is read as a restart).
* `histogram_quantile` interpolates linearly inside a bucket, the same way
  Prometheus does. Use it on `sum by (le) (rate(..._bucket[w]))`.
* A missing label matches as the empty string.

Where it's simpler (deliberately):

* **No extrapolation** in `rate`/`increase` to the edges of the window, so an
  `increase` over a window can come out fractional. Over a full window the
  difference is small.
* **Vector-to-vector arithmetic matches only on identical label sets.** There
  is no `on()`, `ignoring()` or `group_left`. That's why each target is its
  own metric with the same labels as what it measures
  (`agent_task_duration_slo_seconds{agent}`,
  `agent_cost_per_task_budget_dollars{agent}`,
  `agent_gateway_limit{tool}`): they divide directly. Otherwise, aggregate
  both sides to the same labels first, as `max by (agent) (...)` does in the
  latency signal.
* **Missing data is a gap (`null`), never 0.** Division by zero is also a gap,
  not `Inf`/`NaN`.
* An instant selector uses the latest sample within the last 5 minutes.
* No `without`, `offset`, `topk`, comparison operators, `and`/`or`/`unless`
  or `bool`. Thresholds live in alert rules instead (`expr`, `op`,
  `threshold`, `for`). Without `and`, a minimum-volume guard is written as
  `clamp_min` on the denominator: see ToolErrorRateHigh and EvalScoreDropped.

## Which resolution you get

Storage keeps three tiers: raw 10 s for 7 days, 1 m for 30 days, 1 h for
395 days. A query reads the coarsest tier whose resolution is at or below
`step` and whose retention still covers `start`. So `step=60` over a day reads
the 1 m tier, and `step=10` reads raw data. The `tier` field in the response
says which tier answered. Gauges roll up to the mean of each bucket, and
counters to the last value, so `rate` stays correct on rolled-up data.

## Recipes

Every one of these runs against the simulator. Metric names and labels are
listed in the README's [Metrics](../README.md#metrics) section.

```promql
# Golden signals, exactly as the dashboard computes them
sum(rate(agent_tasks_started_total[5m])) * 60
histogram_quantile(0.95, sum by (agent, le) (rate(agent_task_duration_seconds_bucket[10m]))) / max by (agent) (agent_task_duration_slo_seconds)
max by (agent) (agent_tasks_running / agent_task_slots)
agent_provider_tokens_per_minute / agent_provider_quota_tokens_per_minute
sum(rate(agent_tasks_finished_total{outcome=~"tool_error|rate_limited|budget_exceeded"}[10m])) / sum(rate(agent_tasks_finished_total[10m]))

# How did tasks end, per agent? ("refused" is the input guardrail, not a failure)
sum by (agent, outcome) (increase(agent_tasks_finished_total[1h]))

# Which tool is failing, and how? (error, timeout, or rejected by a full gateway)
sum by (tool, outcome) (rate(agent_tool_calls_total{outcome!="ok"}[5m])) * 60
agent_gateway_inflight / agent_gateway_limit
max by (tool) (agent_gateway_queued)

# Is the model provider the problem? Time to first token, and 429s by agent
histogram_quantile(0.95, sum by (le) (rate(agent_model_ttft_seconds_bucket[5m])))
sum by (agent) (rate(agent_model_calls_total{outcome="rate_limited"}[5m])) / sum by (agent) (rate(agent_model_calls_total[5m]))

# Are answers getting worse? Judge failures by agent, and by model snapshot
sum by (agent) (rate(agent_evals_total{verdict="fail"}[1h])) / clamp_min(sum by (agent) (rate(agent_evals_total[1h])), 0.02)
sum by (model) (rate(agent_evals_total{agent="coding",verdict="fail"}[1h])) / clamp_min(sum by (model) (rate(agent_evals_total{agent="coding"}[1h])), 0.02)
agent_model_info

# Safety: what the guardrails blocked, and whether anything unsafe ran (should be 0)
sum by (agent, check) (increase(agent_guardrail_checks_total{verdict="block"}[10m]))
sum by (result) (increase(agent_unsafe_actions_total[1h]))

# Cost: spend per hour, and cost per task against its budget
sum by (agent) (rate(agent_cost_dollars_total[15m])) * 3600
sum by (agent) (rate(agent_cost_dollars_total[1h])) / sum by (agent) (rate(agent_tasks_finished_total[1h])) / max by (agent) (agent_cost_per_task_budget_dollars)
sum by (agent) (increase(agent_tasks_finished_total{outcome="budget_exceeded"}[10m]))

# People: the refund approval queue
agent_approvals_pending
agent_approval_oldest_pending_seconds / 60
histogram_quantile(0.95, sum by (le) (rate(agent_approval_wait_seconds_bucket[1h])))

# The pipeline watching itself
factory_tsdb_series
count(agent_customer_tokens_total)
sum by (metric) (rate(factory_ingest_dropped_samples_total[5m])) * 60
```

## Adding a panel or alert

Panels and alert rules are plain data in
[`adapter/__init__.py`](../adapter/__init__.py):

```python
Panel("ttft", "Model time to first token p95", "breakdown", "seconds", [
    Query("All agents", TTFT_P95),
]),

AlertRule("ModelTTFTHigh", TTFT_P95, ">", 3, 5 * 60, "warning",
          "Model p95 time to first token over 3 s for 5 m", "latency", "seconds"),
```

A query label can use `{label}` to take a value from each series, such as
`"{agent}"`. After a change, run `python run.py alerts` to see what fires in
each scenario, and `python -m unittest discover -s tests` to check that the
normal day stays quiet and every fault scenario still trips exactly its
alerts.
