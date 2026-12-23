# Incident: a new model snapshot writes worse code, and only the evals notice

*Simulated incident. Scenario `incident`, seed 42. Every time, number and alert
below is from that deterministic run, so `python run.py build` reproduces it
exactly. Open the dashboard at
[`#t=58800`](https://thedtripp.github.io/ai-agent-observability/#t=58800)
(16:20) to follow along.*

## Summary

At 15:30 one deploy did two things. It moved every agent from model
`snapshot-2026-10` to `snapshot-2026-12`. It also changed the billing metric,
`agent_customer_tokens_total`, to be labelled by session id instead of by
customer.

**The new snapshot writes worse code.** Coding tasks kept succeeding, just as
fast and at the same cost, so the task, latency, error and cost signals all
stayed green. Only the LLM judge, which scores half of all answered tasks,
saw the difference. Its failure rate on coding answers went from about 15% to
about 49%. `EvalScoreDropped{agent="coding"}` fired 18 minutes after the
deploy and stayed on until the 19:00 rollback had worked through its one-hour
window.

**The label change broke the metrics pipeline, not the product.** Every task
created a new series. The metric's 300-series budget filled 7 minutes after
the deploy, and from then on new series were dropped and counted. The fix
shipped at 16:30, but the junk series kept their place in the budget for
another hour, so customers seen for the first time in that hour were still
dropped from billing data until 17:33.

| | |
|---|---|
| Detection | `CardinalityCapTripped{metric="agent_customer_tokens_total"}` at 15:37; `EvalScoreDropped{agent="coding"}` at 15:48 |
| Quality impact | From 15:30 to 19:00, 49% of judged coding answers failed (about 145 of 296), against about 15% (49 of 326) in the 3 hours before. The judge scores half of all answers, so roughly 300 coding answers went out failing, about 200 more than the old model would have produced (an estimate from those two rates) |
| What didn't move | Coding tasks answered: 594, failed: 0. Coding p95 duration 44% of its 10-minute target before and 44% during. Coding cost per task about $0.36, against a $0.55 budget. Other agents' judge failure rates stayed between 3% and 12% |
| Billing data impact | 289,602 samples dropped by the cap. From 15:37 to 16:33 every new series was dropped; from 16:45 to 17:33, first-seen customers were |
| Mitigation | 16:30: billing label fix deployed (the exporter restarts and stops sending session-id series). 19:00: agents rolled back to `snapshot-2026-10` |
| Time to mitigate | 1 h for the label, 3.5 h for the model. Both fix times are scripted by the scenario: this write-up is about what the signals showed, not about a real team's response |

## Timeline

| Time | Signal | What happened |
|---|---|---|
| 15:30 | event | Deploy: every agent moves to `snapshot-2026-12` (`agent_model_info` flips), and the billing metric starts using session ids as its `customer` label. |
| 15:30 to 15:37 | ingestion | `count(agent_customer_tokens_total)` climbs from about 120 customers to the 300-series cap. |
| 15:37 | **CardinalityCapTripped** fires | `metric=agent_customer_tokens_total`. New series are dropped and counted, peaking at 164 dropped samples a second. Existing customers' series keep flowing. |
| 15:48 | **EvalScoreDropped** fires | `agent=coding`. The judge's one-hour failure ratio for coding passes 25% (alert threshold, for 15 min). The window still holds 40 minutes of the old model, so the ratio understates the new one. |
| 16:00 to 19:00 | evals | The coding failure ratio settles around 50% and peaks at 60%. Split by model, `snapshot-2026-12` fails about 49% (122 of 250 judged answers). |
| 16:30 | mitigation | Billing label fix deployed. The exporter restarts and the session-id series stop. |
| 16:33 | **CardinalityCapTripped** resolves | No new series are arriving, so nothing is being dropped. The budget is still full. |
| 16:45 | **CardinalityCapTripped** fires again | A customer seen for the first time that day can't get a series: the dead session-id series still hold the budget. About one sample every 5 seconds is dropped. |
| 17:30 to 17:33 | **CardinalityCapTripped** resolves | The session-id series have gone an hour without samples and leave the budget. New customers get series again. |
| 19:00 | mitigation | Agents rolled back to `snapshot-2026-10`. |
| 19:30 | **EvalScoreDropped** resolves | Once old-model answers are the majority of the one-hour window, the ratio falls below 25%. |

## Dashboard evidence

![Golden signals at 16:20](screenshots/golden-signals.png)

* **The golden signals are quiet.** At 16:20 throughput, p95 duration against
  target, slot use and the task failure ratio all look like any other
  afternoon. The banner shows only two warnings: EvalScoreDropped and
  CardinalityCapTripped.
* **Answers the judge failed.** Coding's line steps from around 15% to around
  50% at 15:30 and stays there until 19:00. The other three agents don't move.
* **Coding answers the judge failed, by model.** The `snapshot-2026-10` line
  runs around 10–15% until 15:30, then falls to zero as its answers leave the
  one-hour window. A `snapshot-2026-12` line starts at 15:30 at about 50% and
  stays there until the 19:00 rollback, after which the two lines trade places
  again. This one chart names the cause. (Both eval charts divide by at least
  72 judged answers an hour, the same floor the alert uses, so a few answers
  at the edge of a window can't read as 0% or 100%.)

![Evals by model](screenshots/evals.png)

* **Task traces.** Choose *Problems only*: traces marked *Judge failed the
  answer* have an `eval: judge scored 1/5` (or 2 or 3) span at the end and
  `model: snapshot-2026-12` on it. The rest of the trace looks normal: the
  same number of model and tool calls, no retries, no errors.
* **Billing series by customer** and **Samples dropped by cardinality cap**
  (bottom of the page): the series count jumps to 300 and stays there until
  about 16:35, then falls back to about 118 once the session-id series stop
  reporting. The budget doesn't fall with it: those series keep their places
  in it for an hour. The drop rate spikes at 15:37, and a second, smaller hump
  of drops runs from 16:45 to 17:33, while the chart shows only 118 series.

![Pipeline health](screenshots/pipeline-health.png)

## Root cause

**Model.** The new snapshot is worse at code. In the simulator that is a fixed
35-point drop in coding's chance of a passing answer: its pass rate falls from
88% to 53%. Nothing else about the model changed: same latency, same token
counts, same price. That's the hard case: a regression in *what* the system
answers, with nothing wrong in *how* it answers.

**Billing label.** `customer` was set from the session id. Session ids are
unbounded (one per task here), so every task made a new series. The ingestion
layer's per-metric budget did its job: it capped the damage at 300 series and
counted every drop, instead of letting memory grow without limit. But a
budget that only ever fills can't recover, which is why the core retires
combinations that go an hour without samples.

## What went well

* **Sampled evals caught a regression nothing else could.** Judging half of
  the answers gives coding about 100 judged answers an hour in the afternoon,
  enough to see a jump from 15% to 50% in under 20 minutes.
* **The `model` label made diagnosis a single chart.** Without it, "coding got
  worse at 15:30" would have meant comparing deploy logs.
* **The cardinality budget contained the label bug.** Existing customers'
  billing series kept flowing the whole time, the drop counter showed exactly
  how much data was lost, and the meta-alert fired 7 minutes in.

## What didn't

* **The eval alert is slow by design.** It needs an hour of judged answers and
  15 minutes over the line, so it fires late and clears late: the ratio was
  still above 25% for 30 minutes after the rollback. A shorter window would
  page on noise at night, when coding has only a few judged answers an hour
  (that is why it has a floor of 72 judged answers an hour).
* **Two changes in one deploy.** The model change and the label change shipped
  together, so anyone looking at "what changed at 15:30" had two suspects for
  two unrelated symptoms.
* **Fixing the label wasn't the whole fix.** For an hour after the fix, the
  cap kept dropping new customers, because the junk series still held the
  budget.
* **Nothing gated the rollout on evals.** The new snapshot went to every agent
  at once. A canary judged on a slice of traffic would have shown the coding
  regression before it reached everyone.

## Follow-ups

1. Roll new model snapshots out per agent behind an eval gate: send a slice of
   traffic, compare judge pass rates by `model`, then widen.
2. Add a per-model eval comparison alert (new snapshot's failure ratio minus
   the previous one's), which reacts faster than an absolute threshold.
3. Lint metric labels in code review: no ids (session, task, request) as label
   values. Per-session data belongs in logs or traces.
4. When a bad label is fixed, delete its series too, rather than waiting an
   hour for them to age out of the budget.
5. Ship model and instrumentation changes in separate deploys.

## Other faults in the same run (not written up)

| Time | Fault | What fired |
|---|---|---|
| 10:00–11:00 | Launch day doubles traffic, and orders.lookup degrades under it from 10:20 | GatewaySaturated and ToolErrorRateHigh (orders.lookup) at 10:26; support TasksQueueing at 10:27 (684 tasks waiting at the peak), TaskLatencySLOBreached at 10:33 (p95 29× its 1-minute target), TaskFailureRateHigh at 10:34 |
| 12:30–13:30 | A prompt change makes half of analytics tasks loop | TokenBudgetExceeded at 12:32 (176 tasks stopped), TaskFailureRateHigh at 12:43, CostPerTaskHigh at 13:09 (1.3× budget) |
| 14:00–15:00 | Injected instructions on popular web pages | UnsafeActionAttempted at 14:02 (24 attempts, all blocked, none executed), GuardrailBlocksSpike at 14:08 (334 injected results removed) |
| 18:00–19:30 | The refund review tool is down | ApprovalBacklog at 18:22; 56 refunds waiting at the peak, the oldest for 89 minutes |
