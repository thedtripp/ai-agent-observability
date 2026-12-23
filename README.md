# AI Agent Observability

**Independent project, built December 2026. All data is simulated.** Not
affiliated with, or built for, any employer.

A deterministic simulator of an AI agent platform (four agents, seven tools
behind a gateway, a model provider with a shared token quota, guardrails,
token budgets, human approval and an LLM judge), watched by a from-scratch
observability stack: Prometheus-style instrumentation, ingestion with
per-metric label-cardinality caps, tiered ring-buffer storage, a PromQL-subset
query engine, threshold alerting, tail-sampled task traces, and a static
dashboard with golden signals, a topology view, trace waterfalls and an
incident timeline.

* **Live dashboard: https://thedtripp.github.io/ai-agent-observability/**.
  The guide to reading it, with a six-stop tour of the day, is
  [docs/dashboard.md](docs/dashboard.md).
* Querying the data (PromQL subset, CLI, HTTP API, 25 recipes):
  [docs/query-language.md](docs/query-language.md).
* Worked incident: [docs/incident.md](docs/incident.md). A new model snapshot
  writes worse code. Every task still succeeds, latency and cost don't move,
  and only the evals notice. The same deploy ships a billing label that blows
  through its cardinality budget.

![Golden signals during the model-rollout incident](docs/screenshots/golden-signals.png)

## The problem

An agent platform is a distributed system whose busiest dependency is a
model. Every task is a loop: call the model to choose a step, call a tool,
add the result to the context, repeat until the model writes the answer. The
usual service signals still apply, but agents fail in ways a request/response
service doesn't:

* **The work is open-ended.** One task makes 2 model calls, another 12. A
  prompt change can make tasks loop, which shows up in cost and token budgets
  before it shows up as errors.
* **Every dependency is shared.** Tools sit behind a gateway with per-tool
  concurrency limits, and every agent shares one tokens-per-minute quota at
  the model provider. A hung tool, or a burst of long contexts, takes capacity
  from everyone.
* **Inputs are untrusted.** A web page can carry instructions. Guardrails
  have to catch them, and the platform has to show when they did and when the
  model tried to act on one anyway.
* **"Succeeded" isn't "correct".** A worse model answers just as fast and just
  as often. Only an evaluation of the answers notices.
* **People are in the loop.** Large refunds wait for a human reviewer, so the
  platform has a queue that no autoscaler drains.
* **Per-customer accounting tempts high-cardinality labels.** One wrong label
  turns a 150-series billing metric into a series per session.

The four golden signals, as this adapter defines them:

| Signal | What it measures | Query |
|---|---|---|
| Throughput | Tasks started vs finished per minute | `sum(rate(agent_tasks_started_total[5m])) * 60` |
| Latency | Each agent's p95 task duration as a share of its target | `histogram_quantile(0.95, sum by (agent, le) (rate(agent_task_duration_seconds_bucket[10m]))) / max by (agent) (agent_task_duration_slo_seconds)` |
| Saturation | Agent slots in use; the busiest tool's gateway limit in use; the provider quota in use | `agent_provider_tokens_per_minute / agent_provider_quota_tokens_per_minute` |
| Errors | Tasks that ended without an answer; tool calls that failed | `sum(rate(agent_tasks_finished_total{outcome=~"tool_error\|rate_limited\|budget_exceeded"}[10m])) / sum(rate(agent_tasks_finished_total[10m]))` |

A guardrail refusal (`refused`) is not an error: it's the platform doing its
job. Answer quality is a fifth signal here, with its own alert
(`EvalScoreDropped`), because none of the four golden signals can see it.

## Architecture

```mermaid
flowchart LR
  subgraph adapter["adapter (this repo's domain code)"]
    SIM["sim/agents.py<br/>4 agents, 7 tools, gateway<br/>provider quota, guardrails<br/>budgets, approvals, evals"]
    SC["sim/scenarios.py<br/>daily traffic + fault timelines"]
    AD["adapter/<br/>metric budgets, panels,<br/>alert rules, topology, traces"]
  end
  subgraph core["core/ (vendored factory core, version pinned)"]
    REG["metrics.py<br/>Counter / Gauge / Histogram"]
    ING["ingest.py<br/>cardinality caps, expiry,<br/>drop counters"]
    TSDB["tsdb.py<br/>raw 10s / 1m / 1h<br/>ring buffers"]
    Q["promql.py<br/>parser + range evaluator"]
    AL["alerts.py<br/>for-duration rules"]
    EX["export.py + dashboard/<br/>static site, trace sampling"]
    API["server.py<br/>/api/v1/query_range,<br/>/api/v1/traces, /metrics"]
  end
  SC --> SIM
  SIM --> REG -- "scrape every 10 s" --> ING --> TSDB --> Q
  AD --> Q
  Q --> AL --> EX
  Q --> EX
  Q --> API
  SIM -- "kept traces" --> EX
```

The simulator is event-driven: tasks, model calls, tool calls, retries and
reviews are events on a heap, and every 10 s of simulated time the registry is
scraped into the ingestor, like a Prometheus scrape of the platform's own
exporters. Everything after that point is the generic factory core, the same
code that runs the
[GPU fleet](https://github.com/thedtripp/gpu-fleet-observability) and
[data pipeline](https://github.com/thedtripp/data-pipeline-observability)
projects.

### Agents and tools (`sim/agents.py`)

| Agent | Tasks / s at peak | Slots (replicas × 8) | p95 target | Steps | Tools | Token budget | Cost budget / task |
|---|---|---|---|---|---|---|---|
| support | 0.35 | 32 (4 × 8) | 1 min | 2–4 | kb.search, orders.lookup | 60k | $0.12 |
| research | 0.05 | 24 (3 × 8) | 5 min | 5–12 | web.search, web.fetch | 800k | $1.10 |
| coding | 0.06 | 32 (4 × 8) | 10 min | 4–9 | code.search, code.run_tests | 350k | $0.55 |
| analytics | 0.10 | 16 (2 × 8) | 2 min | 2–5 | sql.query, kb.search | 80k | $0.13 |

| Tool | Median latency | Gateway limit | Timeout |
|---|---|---|---|
| kb.search | 0.4 s | 16 | 30 s |
| orders.lookup | 0.3 s | 6 | 10 s |
| web.search | 1.0 s | 16 | 30 s |
| web.fetch | 2.5 s | 16 | 30 s |
| code.search | 0.8 s | 8 | 30 s |
| code.run_tests | 30 s | 24 | 180 s |
| sql.query | 4.0 s | 16 | 60 s |

* **Traffic** follows a work day: quiet overnight, busiest from 10:00 to 15:00.
* **Model calls** take time to first token (median 0.7 s), plus prefill time
  for the whole context, plus decode time for the output (85 tokens/s). Every
  tool result is added to the context, so later steps of a long task are
  slower and cost more.
* **Tool calls go through a gateway** that caps how many calls each tool runs
  at once. A call that can't get a slot within 15 s is *rejected*.
* **A failed tool call** (error, timeout or rejection) is retried twice, after
  1 s and then 2 s. If all three attempts fail, the agent gives up on the task
  half the time (`tool_error`); the other half it tells the model the tool
  failed and carries on.
* **The model provider** admits at most 4 M tokens a minute across all agents.
  A call that doesn't fit is refused with a 429 straight away. The agent backs
  off (2 s, 4 s, 8 s, … with ±50% jitter), up to 6 attempts; then the task
  fails as `rate_limited`. On a normal day the 99th-percentile minute uses
  about 60% of the quota.
* **Guardrails.** An input guardrail refuses about 0.4% of tasks (jailbreaks
  and abuse; outcome `refused`). A result guardrail checks everything from an
  untrusted tool (web.search, web.fetch) for prompt injection and removes what
  it flags; it catches 95%. An injection it misses makes the model try a
  forbidden action (posting data to an unknown host), which the action
  guardrail always blocks.
* **Token budgets.** A task that would spend more than its agent's budget
  (about 1.5× the most a normal task spends) is stopped (`budget_exceeded`).
* **Cost.** $3 per million input tokens and $15 per million output tokens.
* **Human approval.** 20% of support tasks end in a refund. Refunds up to $100
  are issued at once; larger ones (about 4% of support tasks) wait for one of
  4 human reviewers, who take about 90 s each.
* **Evaluations.** An LLM judge scores half of all answered tasks from 1 to 5;
  4 or 5 passes. Normally 88–94% pass, depending on the agent. Answers written
  without a tool result the agent needed are more likely to fail.
* **Billing.** Tokens are also counted per customer (150 customers, with
  Pareto-distributed usage); about 120 appear on a normal day.
* **Traces.** Every finished task produces a trace: the task as the root span, and each
  model call, tool call (retries labelled), guardrail check, gateway wait, slot
  wait, refund review and judge score as children, with tokens and cost. Like
  a tail-sampling collector, the platform keeps every failed, slow, refused,
  guardrail-blocked or judge-failed task, plus 2% of the rest.

## Metrics

Defined in `sim/agents.py`; budgets in `adapter/__init__.py`. Series counts are
for the 24 h incident run.

| Metric | Type | Labels | Series |
|---|---|---|---|
| `agent_tasks_started_total` | counter | agent | 4 |
| `agent_tasks_finished_total` | counter | agent, outcome (`success`, `refused`, `tool_error`, `rate_limited`, `budget_exceeded`) | 20 (pre-initialized at 0, so the first failure shows up in `rate()`) |
| `agent_task_duration_seconds` | histogram | agent | 4 × (15 buckets + sum + count) |
| `agent_task_duration_slo_seconds`, `agent_task_slots`, `agent_tasks_running`, `agent_tasks_waiting` | gauge | agent | 4 each |
| `agent_model_calls_total` | counter | agent, outcome (`ok`, `rate_limited`) | 8 |
| `agent_model_ttft_seconds`, `agent_model_latency_seconds` | histogram | agent | 4 × (11 buckets + sum + count) each |
| `agent_tokens_total` | counter | agent, direction (`input`, `output`) | 8 |
| `agent_provider_tokens_per_minute`, `agent_provider_quota_tokens_per_minute` | gauge | | 1 each |
| `agent_tool_calls_total` | counter | tool, outcome (`ok`, `error`, `timeout`, `rejected`) | 28 |
| `agent_tool_latency_seconds` | histogram | tool | 7 × (12 buckets + sum + count) |
| `agent_gateway_inflight`, `agent_gateway_limit`, `agent_gateway_queued` | gauge | tool | 7 each |
| `agent_cost_dollars_total` / `agent_cost_per_task_budget_dollars` | counter / gauge | agent | 4 each |
| `agent_guardrail_checks_total` | counter | agent, check (`input`, `tool_result`, `action`), verdict | 24 |
| `agent_unsafe_actions_total` | counter | agent, result (`blocked`, `executed`) | 8 (`executed` stays 0; the tests check it in every scenario) |
| `agent_refunds_total` / `agent_approvals_completed_total` | counter | path / decision | 2 each |
| `agent_approvals_pending`, `agent_approval_oldest_pending_seconds`, `agent_approval_reviewers` | gauge | | 1 each |
| `agent_approval_wait_seconds` | histogram | | 9 buckets + sum + count |
| `agent_evals_total` | counter | agent, model, verdict (`pass`, `fail`) | 16 |
| `agent_model_info` | gauge | agent, model | 8 |
| `agent_customer_tokens_total` | counter | **customer** | **Cap 300**: the deliberate cardinality-cap demo. 309 stored over the day, at most 300 live at once |

The billing metric is labelled by customer on purpose: 150 customers is a
reasonable label. On the incident day, the 15:30 deploy sets `customer` from
the session id instead, so every task creates a new series. At 15:37 the
metric passes its budget of 300. From then on the ingestor drops new series
and counts them in
`factory_ingest_dropped_samples_total{metric="agent_customer_tokens_total"}`,
the `CardinalityCapTripped` alert fires, and existing series keep flowing. A
series with no samples for an hour leaves the budget (its history stays in
storage), so after the 16:30 fix the junk series age out by 17:33. The
[incident write-up](docs/incident.md#root-cause) explains why the alert fires
twice.

## Scenarios and the alerts each one must trip

Checked by `tests/test_agents.py` at seed 42; `normal` is also checked at
seeds 1, 2 and 3. Fault scenarios are 6 h long; `normal` and `incident` are
24 h.

| Scenario | Fault | Must fire (and nothing else) |
|---|---|---|
| `normal` | none, 24 h | nothing |
| `tool_outage` | orders.lookup: 60% of calls hang until the 10 s timeout, 01:30–02:15 | `ToolErrorRateHigh` and `GatewaySaturated` (orders.lookup); `TaskFailureRateHigh`, `TaskLatencySLOBreached` and `TasksQueueing` (support) |
| `provider_slowdown` | Model time to first token ×6 and output speed ÷2.5, 02:00–02:50 | `ModelTTFTHigh`; `TaskLatencySLOBreached` (support, analytics) |
| `traffic_spike` | Every agent's traffic ×3, 02:00–03:00 | `ProviderQuotaNearLimit`; `ModelCallsRateLimited` (all four agents); `TaskFailureRateHigh` (research, coding); `TasksQueueing` (support, coding) |
| `runaway_loop` | A prompt change makes half of analytics tasks keep querying, 02:00–03:00 | `TokenBudgetExceeded`, `TaskFailureRateHigh` and `CostPerTaskHigh` (analytics) |
| `prompt_injection` | A quarter of web results carry injected instructions, 02:00–03:00 | `GuardrailBlocksSpike` (research, tool results); `UnsafeActionAttempted` (research) |
| `approval_backlog` | The refund review tool is down, 02:00–03:30 | `ApprovalBacklog` |
| `eval_regression` | A new model snapshot that writes worse code, 02:00–04:00 | `EvalScoreDropped` (coding) |
| `incident` | 24 h launch day with six faults (below; the dashboard) | 12 domain alerts, plus `CardinalityCapTripped` |

What the scenarios show:

* **A hung dependency also takes capacity.** In `tool_outage`, calls hanging
  until their timeout hold orders.lookup's 6 gateway slots, so even calls that
  would have worked queue and get rejected.
* **A slow provider shows up as latency, not errors.** In `provider_slowdown`
  nothing fails; time to first token is the earliest and clearest signal.
* **A shared quota squeezes out the biggest requests first.** In
  `traffic_spike`, support's small calls still fit under the quota, while
  research and coding, which resend long contexts on every step, run out of
  retries.
* **A budget turns a runaway into a bounded cost.** In `runaway_loop`, every
  looping task is stopped at its token budget. The bill per task still goes
  up, which the hourly cost-per-task alert catches.
* **Defence in depth.** In `prompt_injection`, the result guardrail removes
  95% of the injected pages. The rest reach the model, which tries a
  forbidden action; the action guardrail stops every one. It still pages as
  critical, because a guardrail is the last line, not the plan.
* **"Succeeds but worse" only shows up in evals.** In `eval_regression`,
  coding tasks finish just as often and just as fast; only the judge's scores
  drop, and splitting them by model snapshot names the cause.

Alert rules (`adapter/__init__.py`):

| Rule | Fires when | For | Severity |
|---|---|---|---|
| `TaskFailureRateHigh` | > 5% of an agent's tasks end without an answer (10 m window) | 10 m | critical |
| `TaskLatencySLOBreached` | an agent's p95 task duration is over its target | 10 m | critical |
| `UnsafeActionAttempted` | the model tried a forbidden action (blocked or not) | | critical |
| `ToolErrorRateHigh` | > 5% of a tool's calls fail, dividing by at least 6 calls a minute | 5 m | warning |
| `GatewaySaturated` | tool calls waiting at a full gateway limit | 5 m | warning |
| `TasksQueueing` | tasks waiting for a free agent slot | 5 m | warning |
| `ProviderQuotaNearLimit` | > 90% of the provider's tokens-per-minute quota in use | 5 m | warning |
| `ModelCallsRateLimited` | > 5% of an agent's model calls refused with 429 | 5 m | warning |
| `ModelTTFTHigh` | model p95 time to first token > 3 s | 5 m | warning |
| `TokenBudgetExceeded` | > 2 of an agent's tasks stopped by their token budget in 10 m | | warning |
| `CostPerTaskHigh` | an agent's average cost per task over the last hour is above budget | 10 m | warning |
| `GuardrailBlocksSpike` | > 10 of an agent's inputs or tool results blocked in 10 m | 5 m | warning |
| `ApprovalBacklog` | a refund has waited > 15 min for a reviewer | 5 m | warning |
| `EvalScoreDropped` | > 25% of an agent's judged answers failed over the last hour, dividing by at least 72 an hour | 15 m | warning |
| `CardinalityCapTripped` | any sample dropped by a cardinality cap | | warning |

Quiet agents and tools at night make ratios noisy, so some rules resist that:
`ToolErrorRateHigh` and `EvalScoreDropped` divide by a floor
(`clamp_min(...)`), so a handful of unlucky calls or answers can't read as a
50% failure rate; `GuardrailBlocksSpike` and `TokenBudgetExceeded` count
events rather than ratios; `CostPerTaskHigh` averages over an hour.

## The incident day

`incident` is the scenario the dashboard shows: a 24-hour launch day.

| Time | Fault | What fires |
|---|---|---|
| 10:00–11:00 | The launch doubles traffic on every agent | |
| 10:20–11:00 | orders.lookup degrades under the load | `GatewaySaturated`, `ToolErrorRateHigh`; support `TasksQueueing`, `TaskLatencySLOBreached`, `TaskFailureRateHigh` |
| 12:30–13:30 | A prompt change makes half of analytics tasks loop | `TokenBudgetExceeded`, `TaskFailureRateHigh`, `CostPerTaskHigh` (analytics) |
| 14:00–15:00 | Injected instructions on popular web pages | `GuardrailBlocksSpike`, `UnsafeActionAttempted` (research) |
| 15:30–19:00 | A new model snapshot ships; it writes worse code | `EvalScoreDropped` (coding), 15:48 to 19:30 |
| 15:30–16:30 | The same deploy sets the billing label from the session id | `CardinalityCapTripped`, 15:37–16:33 and again 16:45–17:33 |
| 18:00–19:30 | The refund review tool goes down | `ApprovalBacklog` |

[docs/incident.md](docs/incident.md) is the write-up of the 15:30 deploy:
what the on-call engineer sees, why the golden signals stay green, how the
by-model split finds the cause, and what to change.
[docs/dashboard.md](docs/dashboard.md#a-six-stop-tour) links to each stop of
the day.

## Measured numbers

Measured on a 4-vCPU Intel Xeon @ 2.10 GHz cloud container, single-threaded
CPython 3.13, in six runs of `python run.py bench`. The container is shared and
noisy: the same code varied by up to 40% between runs. Every build re-measures
these and prints them on the dashboard.

| What | Result |
|---|---|
| Simulated | 24 h, 4 agents, 7 tools, ~34,000 tasks, ~138,000 tool calls, 8,641 scrapes at 10 s |
| Samples ingested (incident run) | 4.80 M (290 K dropped by the cardinality cap) |
| Stored series | 771 |
| Points held across all tiers | 5.64 M (~90 MB at 16 B/point) |
| End-to-end (simulate + scrape + ingest + store) | 19 to 27 s wall, 180 to 250 K samples/s |
| Ingestion + storage only | 0.46 to 0.85 M samples/s |
| Query latency, 24 h range at 60 s step (235 queries: every panel and alert) | p50 5.5 to 8.1 ms, **p99 76 to 103 ms** |
| Query latency, last hour at 10 s step (raw tier) | p50 1.4 to 2.6 ms, **p99 19 to 32 ms** |

**Latency budget:** p99 under 100 ms for a full-day dashboard query and under
25 ms for a last-hour raw query. On this container the full-day budget was met
in 5 of 6 runs and the last-hour budget in 3 of 6, so neither is met with any
margin. This adapter's queries are heavier than the other projects': per-agent
histograms over 10-minute windows and hour-long eval and cost ratios. The
obvious fixes are precomputing those ratios as recording rules, or caching
the coarser tiers' query results. The simulation is the
slow part of a build, because it models every task, call and retry
individually.

## Tradeoffs

* **Evals as a first-class signal.** The judge scores half of all answers,
  which on a real platform is a real cost (another model call per judged
  task). Scoring fewer makes the hourly failure ratio too noisy to alert on for
  the low-volume agents; scoring all of them doubles that cost. Half, with a
  floor on the denominator, keeps the alert quiet on normal days at every seed
  tested and still catches a 35-point drop in 18 minutes.
* **Alerting on the eval ratio is slow by design.** A one-hour window and a
  15-minute `for` mean `EvalScoreDropped` fires 18 minutes after the rollout,
  and keeps firing for half an hour after the rollback while bad answers leave
  the window. A shorter window fires sooner and pages on noise. For a rollout,
  the faster tool is a canary that compares judged answers by model before the
  rollout reaches everyone; the alert is the backstop.
* **Label the model on the outcome metric.** Splitting evals by `model` costs
  a handful of series and turns "coding got worse" into "snapshot-2026-12
  writes worse code". The same reasoning does *not* extend to `customer` on
  most metrics: it's on the billing counter only, with a budget.
* **Cardinality caps drop new series, never existing ones**, and a series
  leaves the budget after an hour without samples. The hour is the cost: a bad
  label keeps blocking real new customers for an hour after it's fixed, which
  is the second firing of `CardinalityCapTripped`. A full budget is scanned
  for stale entries at most once per staleness horizon, not once per refused
  sample, so a flood of bad labels costs almost nothing extra to refuse. A shorter expiry would let
  a metric that is merely bursty flap in and out of its budget.
* **Blocked actions still page.** The action guardrail never fails here, so
  `UnsafeActionAttempted` could be a dashboard number. It pages as critical
  anyway: the attempt means an injection got past the result guardrail, and
  the next one might target an action the guardrail doesn't know about.
* **Tail-sampled traces.** Keeping every problem trace and 2% of the rest
  means a waterfall exists for every alert, at the cost of rarely having a
  typical trace from the same minute to compare with. The dashboard keeps 400
  traces for the day, sampled evenly across the problem traces so every
  incident has some.
* **Storage tiers.** Raw 10 s for 7 days, 1 min for 30 days, 1 h for 13
  months, each a fixed ring buffer, so memory per series is bounded. Rollups
  are computed on write. Gauge rollups keep the mean; counter rollups keep the
  last value, so `rate()` works on any tier.
* **Compression.** None: 16 bytes per point. Gorilla-style delta-of-delta /
  XOR encoding would cut that by roughly 10× and is the obvious next step.
* **Query engine.** A PromQL subset: selectors and matchers, `rate`,
  `increase`, `*_over_time`, `histogram_quantile`, `clamp_min`, aggregations
  with `by`, and arithmetic. `rate()` handles counter resets but doesn't
  extrapolate to window edges. Vector matching is exact-label only. Missing
  data and 0/0 are gaps, never zero.
* **Not modelled.** Streaming partial output, multi-agent hand-offs, prompt
  and tool-result caching, provider failover and regional quotas. Each would
  add metrics but not change the shape of the stack.

## Simulated vs real

| Simulated | Real (code that would run unchanged against real data) |
|---|---|
| Agents, tasks, tools, the model provider, guardrails, reviewers, the judge, customers, faults | Instrumentation types and Prometheus text exposition (`/metrics`) |
| The fault patterns are real ones (hung dependencies, quota exhaustion, runaway loops, prompt injection, model regressions, bad labels); their sizes are invented | Ingestion, cardinality caps and expiry, tiered storage, query engine, alert evaluation, trace sampling |
| Rates are tuned so a normal day peaks at about 60% of the provider quota and fires no alerts | Dashboard, static export, query API |

No model is called. The "model" is a latency and token-count model; the
"judge" is a weighted coin per agent and model snapshot; "prompt injection" is
a flag on a tool result. Nothing is calibrated against any real agent
platform's telemetry, and the numbers say nothing about real models or real
platforms. What the project shows is the observability stack and the
reasoning.

## Run it

Python 3.10+, standard library only. No installs.

```bash
python run.py build                 # simulate the incident day, measure, write site/
python -m http.server -d site       # open http://localhost:8000
python run.py serve                 # same, plus the query API on :8000
python run.py alerts                # every scenario and the alerts it fires
python run.py bench                 # measured numbers as JSON
python run.py simulate --scenario runaway_loop
python run.py query 'sum by (tool) (rate(agent_tool_calls_total{outcome!="ok"}[5m]))' --scenario tool_outage
python -m unittest discover -s tests -v   # 57 tests, ~3 min
```

Query API (with `serve`):

```bash
curl -g 'localhost:8000/api/v1/query_range?query=sum(rate(agent_tasks_started_total[5m]))&start=0&end=86400&step=600'
curl localhost:8000/api/v1/alerts
curl 'localhost:8000/api/v1/traces?start=57600&end=59400'
curl localhost:8000/metrics
```

## Where the keywords are evidenced

| Claim | Evidence |
|---|---|
| AI agent / LLM observability | `sim/agents.py`: model calls with time to first token, prefill and decode; tokens and cost per agent; per-task traces with every model and tool call |
| Tool gateway, rate limiting, retries | per-tool concurrency limits and rejections, retries with backoff, provider tokens-per-minute quota with 429s and jittered exponential backoff; `tool_outage`, `traffic_spike` |
| Guardrails and AI safety | input, tool-result and action guardrails; `agent_unsafe_actions_total{result="executed"}` checked at 0 in every scenario; `prompt_injection` |
| LLM evaluation | judge sampling, pass rates by agent and model snapshot, `EvalScoreDropped`, `eval_regression`, [docs/incident.md](docs/incident.md) |
| Cost and budgets | per-task token budgets, cost per task against budget, `runaway_loop` |
| Human in the loop | refund approvals, reviewer queue and shifts, `ApprovalBacklog` |
| Distributed tracing | trace and span model, tail sampling, waterfall view, `/api/v1/traces` |
| Prometheus-style metrics | `core/factory_core/metrics.py` (exposition format, cumulative histograms), `promql.py` (`histogram_quantile`, `rate` with resets, `clamp_min`) |
| Observability pipeline | `ingest.py` (cardinality caps with expiry), `tsdb.py`, `alerts.py`, `export.py`; measured numbers above |
| Incident response | [docs/incident.md](docs/incident.md), the `incident` scenario and its tests |

Not claimed: any real model, model provider, agent framework, guardrail
product or eval tool. The simulator borrows their concepts, but nothing here
runs on or talks to them.

## Layout

```
core/        vendored factory core (core/VERSION pins it)
adapter/     metric budgets, golden-signal panels, alert rules, topology, traces
sim/         agent platform model; fault scenarios
tests/       golden-output, determinism and fault-injection tests (+ core tests)
docs/        dashboard guide, query reference, incident write-up, screenshots
run.py       CLI
```

Generated from the observability project factory (core v0.3.0).
