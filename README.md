# AI Agent Observability

**Independent project, built December 2026. All data is simulated.**

A deterministic simulator of an AI agent platform, watched by a from-scratch
observability pipeline: Prometheus-style instrumentation, ingestion with
per-metric label-cardinality caps, tiered storage, a PromQL-subset query
engine, threshold alerting, sampled task traces and a static dashboard.

* Live dashboard: https://thedtripp.github.io/ai-agent-observability/

> **Stage 2 of 5.** Four agents, seven tools behind a gateway, a model
> provider with a shared token quota, task traces and three faults. Later
> stages add guardrails and cost, quality evaluations, a 24-hour incident day
> and the full docs.

## What is simulated

Four agents take tasks from users. Each task is a loop: the agent calls the
model to choose a step, calls a tool, feeds the result back to the model, and
repeats until the model writes the answer.

| Agent | Tasks / s at peak | Slots (replicas × 8) | p95 target | Steps | Tools |
|---|---|---|---|---|---|
| support | 0.35 | 32 (4 × 8) | 1 min | 2–4 | kb.search, orders.lookup |
| research | 0.05 | 24 (3 × 8) | 5 min | 5–12 | web.search, web.fetch |
| coding | 0.06 | 32 (4 × 8) | 10 min | 4–9 | code.search, code.run_tests |
| analytics | 0.10 | 16 (2 × 8) | 2 min | 2–5 | sql.query, kb.search |

* **Model calls** take time to first token, plus prefill time for the whole
  context, plus decode time for the output. Every tool result is added to the
  context, so later steps in a long task are slower.
* **Tool calls go through a gateway** that caps how many calls each tool runs at
  once. A call that can't get a slot within 15 s is *rejected*.
* **A failed call** (error, timeout or rejection) is retried twice, after 1 s
  and then 2 s. If all three attempts fail, the agent gives up on the task half
  the time (outcome `tool_error`). The other half of the time it tells the model
  the tool failed and carries on.
* **The model provider** admits at most 4 M tokens a minute across all agents
  (input and output). A call that doesn't fit is refused with a 429 straight
  away. The agent backs off (2 s, 4 s, 8 s, … with ±50% jitter) and tries
  again, up to 6 attempts; then the task fails as `rate_limited`. A normal
  day peaks at about 66% of the quota.
* **Traffic** follows a work day: quiet overnight, busiest from 10:00 to 15:00.

## The golden signals here

| Signal | What it means here | Query |
|---|---|---|
| Throughput | Tasks started vs finished per minute | `sum(rate(agent_tasks_started_total[5m])) * 60` |
| Latency | Each agent's p95 task duration as a share of its target | `histogram_quantile(0.95, sum by (agent, le) (rate(agent_task_duration_seconds_bucket[10m]))) / max by (agent) (agent_task_duration_slo_seconds)` |
| Saturation | Agent slots in use; the busiest tool's gateway limit in use; the provider quota in use | `agent_provider_tokens_per_minute / agent_provider_quota_tokens_per_minute` |
| Errors | Tasks that ended without an answer; tool calls that failed | `sum(rate(agent_tasks_finished_total{outcome!="success"}[10m])) / sum(rate(agent_tasks_finished_total[10m]))` |

## Scenarios and the alerts each one must trip

| Scenario | Fault | Must fire |
|---|---|---|
| normal | none, 24 h | nothing (checked on seeds 1–3 in the tests) |
| tool_outage | orders.lookup: 60% of calls hang until the 10 s timeout, 01:30–02:15 | ToolErrorRateHigh and GatewaySaturated (orders.lookup); TaskFailureRateHigh and TaskLatencySLOBreached (support) |
| provider_slowdown | Model time to first token ×6 and output speed ÷2.5, 02:00–02:50 | ModelTTFTHigh; TaskLatencySLOBreached (support, analytics) |
| traffic_spike | Launch day: every agent's traffic ×3, 02:00–03:00 | ProviderQuotaNearLimit; ModelCallsRateLimited (all four agents); TaskFailureRateHigh and TasksQueueing (research, coding) |

`python -m unittest discover -s tests` checks that every scenario trips exactly
these alerts and that nothing fires on a normal day.

Three things these scenarios show:

* **A hung dependency also takes capacity.** In tool_outage, calls that hang
  until their timeout hold orders.lookup's 6 gateway slots, so even calls that
  would have worked queue and get rejected.
* **A slow provider shows up as latency, not errors.** In provider_slowdown
  nothing fails; time to first token is the earliest and clearest signal.
* **A shared quota squeezes out the biggest requests first.** In
  traffic_spike, support's small calls still fit under the quota, while
  research and coding, which resend long contexts on every step, run out of
  retries.

ToolErrorRateHigh divides by at least 6 calls a minute
(`clamp_min(..., 0.1)`), so one unlucky call to a quiet tool at night doesn't
read as a 50% error rate.

## Traces

Every task produces a trace. The root span is the whole task; its children are
each model call, each tool call (with retries labelled), time waiting for a
gateway slot, and time waiting for an agent slot. The platform keeps traces the
way tail-sampling collectors do: **every** failed or over-target task, plus 2%
of the rest. The dashboard lists the traces in the 15 minutes before the time
cursor; click one to see its waterfall.

## Topology

Each agent replica is a box of 8 task slots, and each tool is a box of gateway
slots. *Activity* colours a slot by what its task is doing. *Elapsed vs target*
shows how far a task is through its p95 target (or a tool call through its
timeout). Hovering a busy slot outlines the agent slot and the gateway slot
that belong to the same task.

## Measured numbers

From `python run.py bench`: single-threaded CPython, tool_outage scenario
(6 h simulated, 10 s scrapes).

| | |
|---|---|
| Samples per scrape | 307 |
| Ingestion (storage only) | ~1.27 M samples/s |
| Panel and alert queries, full range at 60 s step | p50 1.5 ms, p99 21 ms |

## Run it

```
python run.py build            # simulate, evaluate alerts, write site/
python run.py serve            # dashboard + query API on localhost:8000
python run.py alerts           # what fires in each scenario
python run.py query 'sum by (tool) (rate(agent_tool_calls_total{outcome!="ok"}[5m]))'
python -m unittest discover -s tests
```

Python 3.10+, standard library only.
