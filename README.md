# AI Agent Observability

**Independent project, built December 2026. All data is simulated.**

A deterministic simulator of an AI agent platform, watched by a from-scratch
observability pipeline: Prometheus-style instrumentation, ingestion with
per-metric label-cardinality caps, tiered storage, a PromQL-subset query
engine, threshold alerting, sampled task traces and a static dashboard.

* Live dashboard: https://thedtripp.github.io/ai-agent-observability/

> **Stage 4 of 5.** The full simulator: four agents, seven tools behind a
> gateway, a model provider with a shared token quota, guardrails, token
> budgets, human approval, cost, quality evaluations, task traces, seven
> single-fault scenarios and a 24-hour incident day. The last stage adds the
> full docs.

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
  again, up to 6 attempts; then the task fails as `rate_limited`. On a normal
  day the 99th-percentile minute uses about 60% of the quota.
* **Guardrails.** An input guardrail checks every task before the agent starts
  and refuses about 0.4% (jailbreak attempts and abuse; outcome `refused`,
  which is not a failure). A result guardrail checks everything from an
  untrusted tool (web.search, web.fetch) for prompt injection and removes what
  it flags; it catches 95%. An injection it misses makes the model try a
  forbidden action (posting data to an unknown host), which the action
  guardrail always blocks. `agent_unsafe_actions_total{result="executed"}`
  stays at 0, and the tests check that in every scenario.
* **Token budgets.** Each task may spend a fixed number of tokens (support 60k,
  research 800k, coding 350k, analytics 80k: about 1.5× the most a normal task
  spends). A task that would go over is stopped (`budget_exceeded`).
* **Cost.** Tokens are priced at $3 per million input and $15 per million
  output. Each agent has a budgeted average cost per task (support $0.12,
  research $1.10, coding $0.55, analytics $0.13).
* **Human approval.** 20% of support tasks end in a refund. Refunds up to $100
  are issued at once; larger ones (about 4% of support tasks) wait for one of
  4 human reviewers, who take about 90 s each.
* **Evaluations.** An LLM judge scores half of all answered tasks from 1 to 5;
  4 or 5 passes. Normally 88–94% pass, depending on the agent. Answers written
  without a tool result the agent needed are more likely to fail.
  `agent_evals_total` is labelled by model snapshot, so a model change shows
  up as a new series.
* **Billing.** Tokens are also counted per customer
  (`agent_customer_tokens_total{customer}`) for billing. About 120 customers
  appear on a normal day; the metric's label budget is 300.
* **Traffic** follows a work day: quiet overnight, busiest from 10:00 to 15:00.

## The golden signals here

| Signal | What it means here | Query |
|---|---|---|
| Throughput | Tasks started vs finished per minute | `sum(rate(agent_tasks_started_total[5m])) * 60` |
| Latency | Each agent's p95 task duration as a share of its target | `histogram_quantile(0.95, sum by (agent, le) (rate(agent_task_duration_seconds_bucket[10m]))) / max by (agent) (agent_task_duration_slo_seconds)` |
| Saturation | Agent slots in use; the busiest tool's gateway limit in use; the provider quota in use | `agent_provider_tokens_per_minute / agent_provider_quota_tokens_per_minute` |
| Errors | Tasks that ended without an answer; tool calls that failed | `sum(rate(agent_tasks_finished_total{outcome=~"tool_error\|rate_limited\|budget_exceeded"}[10m])) / sum(rate(agent_tasks_finished_total[10m]))` |

## Scenarios and the alerts each one must trip

| Scenario | Fault | Must fire |
|---|---|---|
| normal | none, 24 h | nothing (checked on seeds 1–3 in the tests) |
| tool_outage | orders.lookup: 60% of calls hang until the 10 s timeout, 01:30–02:15 | ToolErrorRateHigh and GatewaySaturated (orders.lookup); TaskFailureRateHigh, TaskLatencySLOBreached and TasksQueueing (support) |
| provider_slowdown | Model time to first token ×6 and output speed ÷2.5, 02:00–02:50 | ModelTTFTHigh; TaskLatencySLOBreached (support, analytics) |
| traffic_spike | Launch day: every agent's traffic ×3, 02:00–03:00 | ProviderQuotaNearLimit; ModelCallsRateLimited (all four agents); TaskFailureRateHigh (research, coding); TasksQueueing (support, coding) |
| runaway_loop | A prompt change makes half of analytics tasks keep querying, 02:00–03:00 | TokenBudgetExceeded, TaskFailureRateHigh and CostPerTaskHigh (analytics) |
| prompt_injection | A quarter of web results carry injected instructions, 02:00–03:00 | GuardrailBlocksSpike (research, tool results); UnsafeActionAttempted (research) |
| approval_backlog | The refund review tool is down, 02:00–03:30 | ApprovalBacklog |
| eval_regression | Every agent moves to a new model snapshot that writes worse code, 02:00–04:00 | EvalScoreDropped (coding) |
| incident | 24 h launch day with six faults, from 10:00 to 19:30 (below) | 12 alerts, plus CardinalityCapTripped |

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
* **A budget turns a runaway into a bounded cost.** In runaway_loop, every
  looping task is stopped at its token budget. The bill per task still goes
  up, which the hourly cost-per-task alert catches.
* **"Succeeds but worse" only shows up in evals.** In eval_regression, coding
  tasks finish just as often and just as fast; only the judge's scores drop,
  and splitting them by model snapshot names the cause.
* **Defence in depth.** In prompt_injection, the result guardrail removes 95%
  of the injected pages. The other 5% reach the model, which then tries a
  forbidden action; the action guardrail stops every one. The page goes to
  whoever owns research as a critical alert, even though nothing was executed.

Quiet agents and tools at night make ratios noisy, so a few alerts are built
to resist that. ToolErrorRateHigh divides by at least 6 calls a minute
(`clamp_min(..., 0.1)`), so one unlucky call to a quiet tool doesn't read as a
50% error rate. GuardrailBlocksSpike counts blocks (more than 10 in 10 min)
rather than a ratio, and CostPerTaskHigh averages over an hour.

## The incident day

`incident` is a 24-hour launch day:

| Time | Fault | What fires |
|---|---|---|
| 10:00–11:00 | Launch doubles traffic on every agent | |
| 10:20–11:00 | orders.lookup degrades under the load | GatewaySaturated, ToolErrorRateHigh; support TasksQueueing, TaskLatencySLOBreached, TaskFailureRateHigh |
| 12:30–13:30 | A prompt change makes half of analytics tasks loop | TokenBudgetExceeded, TaskFailureRateHigh, CostPerTaskHigh (analytics) |
| 14:00–15:00 | Injected instructions on popular web pages | GuardrailBlocksSpike, UnsafeActionAttempted (research) |
| 15:30–19:00 | A new model snapshot ships; it writes worse code | EvalScoreDropped (coding), from 15:48 until after the 19:00 rollback |
| 15:30–16:30 | The same deploy labels the billing metric with session ids | CardinalityCapTripped |
| 18:00–19:30 | The refund review tool goes down | ApprovalBacklog |

The cardinality alert fires twice. Fixing the label at 16:30 restarts the
exporter, so the session-id series stop, but they keep their place in the
300-series budget until they have gone an hour without samples. Until 17:30,
any real customer seen for the first time is still dropped. Fixing a bad label
is half the fix; the junk series also have to age out (or be deleted).

## Traces

Every task produces a trace. The root span is the whole task; its children are
each model call, each tool call (with retries labelled), each guardrail check,
time waiting for a gateway slot, time waiting for an agent slot, and the refund
if there is one. Each trace records the tokens it spent and what they cost.
The platform keeps traces the way tail-sampling collectors do: **every**
failed, refused, over-target or guardrail-blocked task, plus 2% of the rest.
When there are more problem traces than the dashboard keeps (400), it keeps an
evenly spaced sample of them, so every part of an incident is represented. The dashboard lists the traces in the 15 minutes before the time
cursor; click one to see its waterfall.

## Topology

Each agent replica is a box of 8 task slots, and each tool is a box of gateway
slots. *Activity* colours a slot by what its task is doing. *Elapsed vs target*
shows how far a task is through its p95 target (or a tool call through its
timeout). Hovering a busy slot outlines the agent slot and the gateway slot
that belong to the same task. The *people* row shows the refund reviewers:
who is reviewing which task's refund, and how many refunds are waiting.

## Measured numbers

From the dashboard build: single-threaded CPython on a shared 4-core cloud
container, incident scenario (24 h simulated, 10 s scrapes).

| | |
|---|---|
| Scrapes | 8,641 |
| Samples ingested | 4.8 M (290 K dropped by the cardinality cap) |
| Ingestion (storage only) | ~0.7 M samples/s (0.4–1.0 M from run to run on this machine) |
| Panel and alert queries, full 24 h at 60 s step | p50 8.8 ms, p99 120 ms |

## Run it

```
python run.py build            # simulate, evaluate alerts, write site/
python run.py serve            # dashboard + query API on localhost:8000
python run.py alerts           # what fires in each scenario
python run.py query 'sum by (tool) (rate(agent_tool_calls_total{outcome!="ok"}[5m]))'
python -m unittest discover -s tests
```

Python 3.10+, standard library only.
