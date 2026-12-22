# Reading the dashboard

Live: **https://thedtripp.github.io/ai-agent-observability/**

The page replays one simulated 24-hour day (the `incident` scenario, seed 42)
of an AI agent platform. Four agents (support, research, coding, analytics)
answer tasks by calling a model and calling tools through a gateway, with
guardrails, token budgets, human approval for large refunds, and an LLM judge
scoring half of the answers. Everything on the page is computed at build time
by the code in this repo, from the simulator's metrics, through ingestion and
storage, to PromQL-subset queries and alert evaluation. The page itself is
static: one `data.json` plus vanilla JS and SVG, with no backend.

All data is simulated. See [Simulated vs real](../README.md#simulated-vs-real).

![Golden signals at 16:20](screenshots/golden-signals.png)

## The one control that matters: the time cursor

Every part of the page shows the platform **at one moment**, the time cursor.

* **Drag the slider** in the sticky bar, or **click any chart**, to move it.
* **Play** steps through the day in 5-minute jumps.
* **Click a timeline row** to jump to that event.
* The URL keeps the cursor as `#t=<seconds since midnight>`, and a chosen
  trace as `&trace=<id>`, so any moment can be shared as a link (see the
  [tour](#a-six-stop-tour) below).

On first load, the cursor sits 10 minutes after the first critical alert
(10:43, during the launch-day outage), so the page opens on something
happening.

## Top of the page

* **Provenance line.** Scenario, seed, scrape interval, build date and core
  version. The same inputs always produce the same page.
* **Alert banner.** The alerts firing at the cursor, critical first. Hover a
  chip for the rule's summary. Green "No alerts firing" means a quiet moment.
* **Headline numbers.** Totals for the whole day: tasks finished (and the
  share answered), tool calls, model tokens and what they cost, and guardrail
  blocks, with the number of unsafe actions actually executed (always 0).

## Golden signals

The four standard signals, given an agent-platform meaning:

| Chart | Read it as | Alerts drawn on it |
|---|---|---|
| **Task throughput** | Tasks received vs tasks finished (any outcome), per minute. Started above finished means work is piling up; finished above started afterwards is the backlog clearing. | — |
| **Task duration p95 / target** | Each agent's 95th-percentile time from arrival to answer, as a share of its target (support 1 min, analytics 2 min, research 5 min, coding 10 min). Over 100% means users are waiting too long. | TaskLatencySLOBreached, ModelTTFTHigh, ApprovalBacklog |
| **Agent slots and gateway limits in use** | Share of each agent's task slots in use, the busiest tool's share of its gateway limit, and the share of the provider's tokens-per-minute quota in use. At 100% new work waits, or is refused. | GatewaySaturated, TasksQueueing, ProviderQuotaNearLimit |
| **Error ratios** | Tasks that ended without an answer (`tool_error`, `rate_limited`, `budget_exceeded`; a guardrail refusal is not a failure), and tool calls that errored, timed out or were rejected by the gateway, before retries. | TaskFailureRateHigh, ToolErrorRateHigh, ModelCallsRateLimited, TokenBudgetExceeded, CostPerTaskHigh, GuardrailBlocksSpike, UnsafeActionAttempted, EvalScoreDropped |

How to read the marks:

* **Shaded bands** are intervals when an alert on that chart was firing.
  Red is critical, amber is warning.
* **Dashed horizontal lines** are alert thresholds.
* **Gaps** in a line mean there was no data, never zero.
* Hover a chart for exact values. **Table view** under each chart gives the
  same numbers as a table.

The p95 chart's scale is set by the launch-day outage, when support's p95 hit
29× its target. Hover or use the table view to read the other agents, which
sit between 20% and 70% of target all day.

Notice what the golden signals *don't* show: from 15:30 to 19:00 the coding
agent answers worse, and none of these four charts moves. That's the subject
of the [incident write-up](incident.md).

## Topology

Each **agent replica** is a box of 8 task slots, each **tool** is a box of
its gateway slots, and the **people** row is the 4 refund reviewers. Each box
has a status chip on its top edge when something is wrong: *Tasks waiting*,
*Tasks failing* (agents), *At limit*, *Erroring* (tools), *Backlogged*
(reviewers).

Two colour modes:

* **Activity** colours a slot by what its task is doing: model call, tool
  call, guardrail check, waiting for the gateway or waiting to retry. A
  reviewer is reviewing a refund, idle, or off shift.
* **Elapsed vs target** shows how far a task is through its p95 target, a
  tool call through its timeout, or a refund through 15 minutes of waiting. ▲
  marks anything past 100%.

**Hover a busy slot** to outline every slot that belongs to the same task: the
agent slot running it and the gateway slot serving its tool call.

![Topology at 10:40: support full, orders.lookup erroring](screenshots/topology-outage.png)

![The same moment in Elapsed vs target](screenshots/topology-elapsed.png)

## Task traces

Every finished task produces a trace. The list on the left holds the sampled traces
that started in the 15 minutes before the cursor; click one to see its
waterfall on the right. Hover a span for its details: tokens in and out for a
model call, result size for a tool call, the model snapshot for a judge score.

* **Sampling.** The platform keeps every failed, slow, refused,
  guardrail-blocked or judge-failed task, plus 2% of the rest, the way
  tail-sampling collectors do. The page keeps 400 of them for the whole day:
  all problem traces if they fit, otherwise an evenly spaced sample of them.
  The incident day has 3,611 problem traces, so the note above the list says
  it keeps an even sample of 400.
* **All / Problems only** filters the list.
* **Statuses** on a trace say how the task went: *Failed: tool*, *Rate
  limited (429)*, *Stopped: token budget* (critical), and *Over target*,
  *Guardrail blocked something*, *Judge failed the answer*, *Refused by input
  guardrail* (warnings). The same marks appear on individual spans: a tool
  call that *Timed out* or was *Rejected at gateway*, a guardrail check that
  *Blocked* something.

![A research task during the prompt-injection attack](screenshots/traces-injection.png)

## Incident timeline

Below the traces: every injected fault (red dot), every alert that fired
(severity, how long, peak value), and every recovery (green dot), in order.
Click a row to move the cursor there.

## Breakdowns

Small charts that answer "which one?" once a golden signal moves:

| Chart | Answers |
|---|---|
| Failed tasks by agent | Which agent is failing, and how: tool errors, 429s or token budgets |
| Answers the judge failed (last hour) | Whether answers are getting worse, per agent, against the alert's 25% line |
| Coding answers the judge failed, by model (last hour) | Which model snapshot is behind a coding regression |
| Guardrail blocks per minute | Input refusals vs injected tool results vs blocked actions |
| Forbidden actions the model tried | Blocked vs executed (executed is always 0) |
| Tasks waiting for an agent slot | Which agent has a queue |
| Failed tool calls by tool / by outcome | Which tool, and whether it's errors, timeouts or gateway rejections |
| Tool call latency p95 | Which tool got slow |
| Gateway limit in use by tool | Which tool's concurrency limit is full |
| Provider tokens per minute vs quota | How close the agents together are to the provider's 4 M tokens-a-minute quota |
| Model calls refused with 429 by agent | Who the quota is squeezing out (the agents with the longest contexts) |
| Model time to first token p95 | Whether the model provider is slow |
| Model call latency p95 | Model latency per agent, including prefill of long contexts |
| Model tokens per second | Input vs output tokens |
| Cost per task (last hour) / budget | Which agent's tasks cost more than budgeted |
| Model spend per hour | Where the money goes |
| Billing series by customer | How many series the billing metric holds, against its budget of 300 |
| Refunds waiting for a human reviewer | The approval queue, and how many reviewers are on shift |
| Oldest waiting refund | How long the oldest refund has waited (ApprovalBacklog's input) |

![Evals at 16:20](screenshots/evals.png)

## Pipeline health and measured numbers

The observability pipeline watching itself:

* **Stored series.** How many time series the store holds. It steps up at
  15:30 when the billing-label bug starts creating a series per task, and the
  junk series stay in storage (their history is kept).
* **Samples dropped by cardinality cap.** From 15:37 new billing series are
  dropped and counted, and the `CardinalityCapTripped` meta-alert fires. It
  fires again from 16:45 to 17:33: the fix stopped the junk series at 16:30,
  but they held the budget until they had gone an hour without samples, so
  customers seen for the first time in that hour were still dropped.
* **Measured numbers.** Real benchmarks from the machine that built this
  page: ingestion samples/s, and query latency p50/p99 for every panel and
  alert query. They change from build to build.

![Pipeline health at 17:10](screenshots/pipeline-health.png)

## A six-stop tour

| Link | What to look for |
|---|---|
| [10:40, launch-day outage](https://thedtripp.github.io/ai-agent-observability/#t=38400) | Traffic doubled at 10:00, and at 10:20 orders.lookup started hanging. In the topology every orders.lookup gateway slot is busy and **Erroring**, and the support replicas are full of tasks *waiting for the gateway*. **GatewaySaturated** and **ToolErrorRateHigh** fire first, then support's **TasksQueueing**, **TaskLatencySLOBreached** and **TaskFailureRateHigh**. Switch to *Elapsed vs target* to see support tasks past their 1-minute target. |
| [13:00, runaway loop](https://thedtripp.github.io/ai-agent-observability/#t=46800) | A prompt change at 12:30 makes half of analytics tasks keep calling `sql.query`. The trace list fills with *Stopped: token budget*: open one to see the same step repeated until "stopped: task token budget spent". **TokenBudgetExceeded** and **TaskFailureRateHigh** fire; **CostPerTaskHigh** follows at 13:09. |
| [14:25, prompt injection](https://thedtripp.github.io/ai-agent-observability/#t=51900&trace=research-20699) | A quarter of web results carry injected instructions. In this research task the result guardrail removes two injected pages, then misses a third, so 100 s in the model tries `http.post to an unknown host`, which the action guardrail blocks. **UnsafeActionAttempted** (critical) and **GuardrailBlocksSpike** fire, and *Forbidden actions the model tried* shows executed at 0. |
| [16:20, worse answers](https://thedtripp.github.io/ai-agent-observability/#t=58800) | The golden signals look like any afternoon, but **EvalScoreDropped** is firing for coding. *Coding answers the judge failed, by model* shows the new snapshot at about 50%. Full write-up: [incident.md](incident.md). |
| [17:10, cardinality](https://thedtripp.github.io/ai-agent-observability/#t=61800) | Bottom of the page: *Billing series by customer* is back to about 118, yet **CardinalityCapTripped** is firing for the second time, 40 minutes after the label was fixed. The session-id series stopped at 16:30 and left the live count five minutes later, but they still hold their places in the 300-series budget until they've gone an hour without samples, so customers seen for the first time are dropped until 17:33. The chart shows live series; the budget is what's full. |
| [18:50, approval backlog](https://thedtripp.github.io/ai-agent-observability/#t=67800) | The refund review tool has been down since 18:00. All 4 reviewers show *off shift*, the box is **Backlogged**, and *Oldest waiting refund* is past 45 minutes. **ApprovalBacklog** fires; at 19:30 the reviewers return and clear the queue. |

## Dark mode

The button at top right switches theme. It follows your OS setting by default.
Colour ramps flip in dark mode, so "near zero" always blends into the
background.

![Dark mode during the approval backlog](screenshots/dark-mode.png)

## Building it yourself

```bash
python run.py build                # simulate, measure, write site/
python -m http.server -d site      # http://localhost:8000
```

`python run.py serve` serves the same page plus a live query API. See
[query-language.md](query-language.md).
