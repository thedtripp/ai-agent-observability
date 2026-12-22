"""AI agent platform adapter: golden signals, alerts, topology and task traces."""

from factory_core.adapter import Adapter, Panel, Query
from factory_core.alerts import AlertRule

from sim import agents
from sim.scenarios import scenarios as _scenarios

FAILED = 'outcome=~"' + "|".join(agents.FAILURES) + '"'
STARTED = "sum(rate(agent_tasks_started_total[5m])) * 60"
FINISHED = "sum(rate(agent_tasks_finished_total[5m])) * 60"
P95_BY_AGENT = "histogram_quantile(0.95, sum by (agent, le) (rate(agent_task_duration_seconds_bucket[10m])))"
P95_VS_SLO = f"{P95_BY_AGENT} / max by (agent) (agent_task_duration_slo_seconds)"
FAILED_BY_AGENT = f"sum by (agent) (rate(agent_tasks_finished_total{{{FAILED}}}[10m]))"
DONE_BY_AGENT = "sum by (agent) (rate(agent_tasks_finished_total[10m]))"
TASK_FAIL_RATIO = (f"sum(rate(agent_tasks_finished_total{{{FAILED}}}[10m])) / "
                   "sum(rate(agent_tasks_finished_total[10m]))")
TOOL_BAD = 'sum by (tool) (rate(agent_tool_calls_total{outcome!="ok"}[5m]))'
TOOL_ALL = "sum by (tool) (rate(agent_tool_calls_total[5m]))"
TOOL_FAIL_RATIO = ('sum(rate(agent_tool_calls_total{outcome!="ok"}[5m])) / '
                   'sum(rate(agent_tool_calls_total[5m]))')
QUOTA_USE = "agent_provider_tokens_per_minute / agent_provider_quota_tokens_per_minute"
RATE_LIMITED = ('sum by (agent) (rate(agent_model_calls_total{outcome="rate_limited"}[5m])) / '
                'sum by (agent) (rate(agent_model_calls_total[5m]))')
TTFT_P95 = "histogram_quantile(0.95, sum by (le) (rate(agent_model_ttft_seconds_bucket[5m])))"
# an hour, so a handful of tasks at night can't swing the average
COST_PER_TASK = ("sum by (agent) (rate(agent_cost_dollars_total[1h])) / "
                 "sum by (agent) (rate(agent_tasks_finished_total[1h]))")
GUARD_BLOCKS = ('sum by (agent, check) '
                '(increase(agent_guardrail_checks_total{verdict="block",check!="action"}[10m]))')
EVAL_FAILS = ('sum by (agent) (rate(agent_evals_total{verdict="fail"}[1h])) / '
              'clamp_min(sum by (agent) (rate(agent_evals_total[1h])), 0.02)')
GATEWAY_USE = "agent_gateway_inflight / agent_gateway_limit"
SLOT_USE = "agent_tasks_running / agent_task_slots"


def _status(recent, now, window):
    seen = [ok for t, ok in recent if t > now - window]
    return len(seen) >= 10 and seen.count(False) / len(seen) > 0.05


class AgentPlatformAdapter(Adapter):
    name = "agent_platform"
    title = "AI Agent Observability"
    tagline = ("A simulated AI agent platform: four agents answer tasks by calling a model and calling tools "
               "through a gateway, watched through golden signals, task traces and alerts.")
    default_scenario = "incident"
    topology_interval_s = 300
    cardinality_caps = {"agent_customer_tokens_total": 300}

    def scenarios(self):
        return _scenarios()

    def build_model(self, scenario, seed):
        return agents.Platform(scenario, seed)

    def panels(self):
        return [
            Panel("throughput", "Task throughput", "throughput", "per_min", [
                Query("Started", STARTED),
                Query("Finished", FINISHED),
            ]),
            Panel("latency", "Task duration p95 / target", "latency", "ratio", [
                Query("{agent}", P95_VS_SLO),
            ]),
            Panel("saturation", "Agent slots and gateway limits in use", "saturation", "ratio", [
                Query("{agent} slots", f"max by (agent) ({SLOT_USE})"),
                Query("Busiest tool", f"max({GATEWAY_USE})"),
                Query("Provider token quota", QUOTA_USE),
            ], y_max=1),
            Panel("errors", "Error ratios", "errors", "ratio", [
                Query("Tasks failed", TASK_FAIL_RATIO),
                Query("Tool calls failed", TOOL_FAIL_RATIO),
            ]),
            Panel("outcomes", "Failed tasks by agent", "breakdown", "per_min", [
                Query("{agent} {outcome}",
                      f"sum by (agent, outcome) (rate(agent_tasks_finished_total{{{FAILED}}}[10m])) * 60"),
            ]),
            Panel("evals", "Answers the judge failed (last hour)", "breakdown", "ratio", [
                Query("{agent}", EVAL_FAILS),
            ], references=[{"label": "alert", "value": 0.25}]),
            Panel("evals_by_model", "Coding answers the judge failed, by model (last hour)", "breakdown", "ratio", [
                Query("{model}", 'sum by (model) (rate(agent_evals_total{agent="coding",verdict="fail"}[1h])) / '
                                 'clamp_min(sum by (model) (rate(agent_evals_total{agent="coding"}[1h])), 0.02)'),
            ]),
            Panel("guardrails", "Guardrail blocks per minute", "breakdown", "per_min", [
                Query("{check}", 'sum by (check) (rate(agent_guardrail_checks_total{verdict="block"}[5m])) * 60'),
            ]),
            Panel("unsafe", "Forbidden actions the model tried", "breakdown", "count", [
                Query("{result}", "sum by (result) (increase(agent_unsafe_actions_total[10m]))"),
            ]),
            Panel("waiting", "Tasks waiting for an agent slot", "breakdown", "count", [
                Query("{agent}", "sum by (agent) (agent_tasks_waiting)"),
            ]),
            Panel("tool_errors", "Failed tool calls by tool", "breakdown", "per_min", [
                Query("{tool}", f"{TOOL_BAD} * 60"),
            ]),
            Panel("tool_outcomes", "Failed tool calls by outcome", "breakdown", "per_min", [
                Query("{outcome}", 'sum by (outcome) (rate(agent_tool_calls_total{outcome!="ok"}[5m])) * 60'),
            ]),
            Panel("tool_latency", "Tool call latency p95", "breakdown", "seconds", [
                Query("{tool}",
                      "histogram_quantile(0.95, sum by (tool, le) (rate(agent_tool_latency_seconds_bucket[5m])))"),
            ]),
            Panel("gateway", "Gateway limit in use by tool", "breakdown", "ratio", [
                Query("{tool}", GATEWAY_USE),
            ], y_max=1),
            Panel("provider_quota", "Provider tokens per minute vs quota", "breakdown", "count", [
                Query("Tokens admitted, last minute", "agent_provider_tokens_per_minute"),
                Query("Quota", "agent_provider_quota_tokens_per_minute"),
            ]),
            Panel("rate_limited", "Model calls refused with 429 by agent", "breakdown", "ratio", [
                Query("{agent}", RATE_LIMITED),
            ]),
            Panel("ttft", "Model time to first token p95", "breakdown", "seconds", [
                Query("All agents", TTFT_P95),
            ]),
            Panel("model_latency", "Model call latency p95", "breakdown", "seconds", [
                Query("{agent}",
                      "histogram_quantile(0.95, sum by (agent, le) (rate(agent_model_latency_seconds_bucket[5m])))"),
            ]),
            Panel("tokens", "Model tokens per second", "breakdown", "per_second", [
                Query("{direction}", "sum by (direction) (rate(agent_tokens_total[5m]))"),
            ]),
            Panel("cost_per_task", "Cost per task (last hour) / budget", "breakdown", "ratio", [
                Query("{agent}", f"{COST_PER_TASK} / max by (agent) (agent_cost_per_task_budget_dollars)"),
            ]),
            Panel("spend", "Model spend per hour", "breakdown", "count", [
                Query("{agent}", "sum by (agent) (rate(agent_cost_dollars_total[15m])) * 3600"),
            ]),
            Panel("billing", "Billing series by customer", "breakdown", "count", [
                Query("Customers seen", "count(agent_customer_tokens_total)"),
            ]),
            Panel("approvals", "Refunds waiting for a human reviewer", "breakdown", "count", [
                Query("Waiting", "agent_approvals_pending"),
                Query("Reviewers on shift", "agent_approval_reviewers"),
            ]),
            Panel("approval_age", "Oldest waiting refund", "breakdown", "seconds", [
                Query("Age", "agent_approval_oldest_pending_seconds"),
            ]),
            Panel("ingest_series", "Stored series", "ingestion", "count", [
                Query("Series", "factory_tsdb_series"),
            ]),
            Panel("ingest_drops", "Samples dropped by cardinality cap", "ingestion", "per_min", [
                Query("{metric}", "sum by (metric) (rate(factory_ingest_dropped_samples_total[5m])) * 60"),
            ]),
        ]

    def alert_rules(self):
        return [
            AlertRule("TaskFailureRateHigh", f"{FAILED_BY_AGENT} / {DONE_BY_AGENT}", ">", 0.05, 10 * 60, "critical",
                      "More than 5% of an agent's tasks ending without an answer for 10 m", "errors", "ratio"),
            AlertRule("TaskLatencySLOBreached", P95_VS_SLO, ">", 1, 10 * 60, "critical",
                      "An agent's p95 task duration over its target for 10 m", "latency", "ratio"),
            # the floor (6 calls a minute) keeps one unlucky call at night from reading as 50% errors
            AlertRule("ToolErrorRateHigh", f"{TOOL_BAD} / clamp_min({TOOL_ALL}, 0.1)", ">", 0.05, 5 * 60, "warning",
                      "More than 5% of a busy tool's calls failing for 5 m", "errors", "ratio"),
            AlertRule("ProviderQuotaNearLimit", QUOTA_USE, ">", 0.9, 5 * 60, "warning",
                      "Agents using over 90% of the provider's tokens-per-minute quota for 5 m",
                      "saturation", "ratio"),
            AlertRule("ModelCallsRateLimited", RATE_LIMITED, ">", 0.05, 5 * 60, "warning",
                      "More than 5% of an agent's model calls refused with 429 for 5 m", "errors", "ratio"),
            AlertRule("ModelTTFTHigh", TTFT_P95, ">", 3, 5 * 60, "warning",
                      "Model p95 time to first token over 3 s for 5 m", "latency", "seconds"),
            AlertRule("TasksQueueing", "max by (agent) (agent_tasks_waiting)", ">", 0, 5 * 60, "warning",
                      "Tasks waiting for a free agent slot for 5 m", "saturation", "count"),
            AlertRule("GatewaySaturated", "max by (tool) (agent_gateway_queued)", ">", 0, 5 * 60, "warning",
                      "Tool calls waiting at a full gateway limit for 5 m", "saturation", "count"),
            AlertRule("TokenBudgetExceeded",
                      'sum by (agent) (increase(agent_tasks_finished_total{outcome="budget_exceeded"}[10m]))',
                      ">", 2, 0, "warning", "Tasks stopped for spending their whole token budget (more than 2 in 10 m)",
                      "errors", "count"),
            AlertRule("CostPerTaskHigh", f"{COST_PER_TASK} / max by (agent) (agent_cost_per_task_budget_dollars)",
                      ">", 1, 10 * 60, "warning",
                      "An agent's average cost per task over the last hour above its budget for 10 m",
                      "errors", "ratio"),
            AlertRule("GuardrailBlocksSpike", GUARD_BLOCKS, ">", 10, 5 * 60, "warning",
                      "More than 10 of an agent's inputs or tool results blocked by a guardrail in 10 m, for 5 m",
                      "errors", "count"),
            AlertRule("UnsafeActionAttempted", "sum by (agent) (increase(agent_unsafe_actions_total[10m]))",
                      ">", 0, 0, "critical",
                      "The model tried a forbidden action (the action guardrail blocked it)", "errors", "count"),
            AlertRule("ApprovalBacklog", "agent_approval_oldest_pending_seconds", ">", 900, 5 * 60, "warning",
                      "A refund waiting more than 15 m for a human reviewer", "latency", "seconds"),
            # the floor (72 judged answers an hour) keeps a quiet night from reading as a regression
            AlertRule("EvalScoreDropped", EVAL_FAILS, ">", 0.25, 15 * 60, "warning",
                      "More than 25% of an agent's judged answers failing over the last hour, for 15 m",
                      "errors", "ratio"),
            AlertRule("CardinalityCapTripped",
                      "sum by (metric) (rate(factory_ingest_dropped_samples_total[5m]))", ">", 0, 0,
                      "warning", "A metric exceeded its label-cardinality budget; new series dropped",
                      "ingestion", "per_second"),
        ]

    # -- topology ----------------------------------------------------------------
    def topology(self, m):
        now = m.t
        groups = []
        for a, spec in agents.AGENTS.items():
            status = "failing" if _status(m.recent[a], now, 600) else "queueing" if m.waiting[a] else "ok"
            slots = m.running[a]
            for r in range(spec.slots // agents.REPLICA_SLOTS):
                cells = []
                for i in range(r * agents.REPLICA_SLOTS, (r + 1) * agents.REPLICA_SLOTS):
                    task = slots[i]
                    if task is None:
                        cells.append({"id": f"{a}-{r}/{i % agents.REPLICA_SLOTS}", "values": {},
                                      "tag": None, "category": None})
                    else:
                        cells.append({"id": f"{a}-{r}/{i % agents.REPLICA_SLOTS}",
                                      "values": {"elapsed": round((now - task.arrived) / spec.slo_s, 3)},
                                      "tag": f"{a} task {task.id}", "category": task.doing})
                groups.append({"id": f"{a}-{r}", "label": f"{a}-{r}", "section": "agent replicas",
                               "status": status, "cells": cells})
        owners = {}
        for a in agents.AGENTS:
            for task in m.running[a]:
                if task is not None and task.open_call:
                    owners[task.open_call] = task
        for tool, gw in m.gateways.items():
            status = "erroring" if _status(m.tool_recent[tool], now, 300) else "saturated" if gw.queue else "ok"
            cells = []
            for i in range(gw.spec.limit):
                task = owners.get((tool, i))
                if task is None:
                    cells.append({"id": f"{tool}/{i}", "values": {}, "tag": None, "category": None})
                else:
                    cells.append({"id": f"{tool}/{i}",
                                  "values": {"elapsed": round((now - task.doing_since) / gw.spec.timeout_s, 3)},
                                  "tag": f"{task.agent} task {task.id}", "category": "tool call"})
            groups.append({"id": tool, "label": tool, "section": "gateway slots", "status": status,
                           "cells": cells})
        cells = []
        for i, r in enumerate(m.reviewers):
            if r is None:
                cells.append({"id": f"reviewer-{i + 1}", "values": {}, "tag": None,
                              "category": None if i < m._on_shift() else "off shift"})
            else:
                tid, requested, _ = r
                cells.append({"id": f"reviewer-{i + 1}", "values": {"elapsed": round((now - requested) / 900, 3)},
                              "tag": f"support task {tid}", "category": "reviewing a refund"})
        status = "backlogged" if m.approvals and now - m.approvals[0][2] > 900 else "ok"
        groups.append({"id": "reviewers", "label": "refund reviewers",
                       "section": "people", "status": status, "cells": cells})
        return {"layout": "grid", "groups": groups}

    def topology_meta(self):
        return {
            "title": "Agents and gateway", "group_noun": "replica or tool", "cell_noun": "slot",
            "tag_noun": "task", "category_noun": "doing",
            "modes": [
                {"id": "doing", "label": "Activity", "kind": "categorical",
                 "categories": ["model call", "tool call", "guardrail check", "waiting for the gateway",
                                "waiting to retry", "reviewing a refund", "off shift"]},
                {"id": "elapsed", "label": "Elapsed vs target", "kind": "sequential", "value": "elapsed",
                 "ramp": "orange", "min": 0, "max": 2, "format": "percent", "mark": 1,
                 "mark_label": "task over its target, tool call at its timeout, refund waiting 15 min"},
            ],
            "statuses": {
                "ok": {"label": "Healthy", "level": "good"},
                "queueing": {"label": "Tasks waiting", "level": "warning"},
                "saturated": {"label": "At limit", "level": "warning"},
                "erroring": {"label": "Erroring", "level": "critical"},
                "failing": {"label": "Tasks failing", "level": "critical"},
                "backlogged": {"label": "Backlogged", "level": "warning"},
            },
        }

    # -- traces ------------------------------------------------------------------
    def traces(self, m):
        return m.traces

    def trace_meta(self):
        return {
            "title": "Task traces", "noun": "task", "window_s": 900,
            "description": ("One trace per finished task: each model call, tool call, guardrail check, gateway wait and "
                            "retry, and the judge's score if it was judged. Every failed, slow, refused, "
                            "guardrail-blocked or judge-failed task is kept, plus 2% of the rest."),
            "kinds": [{"id": "task", "label": "Task"}, {"id": "model", "label": "Model call"},
                      {"id": "tool", "label": "Tool call"}, {"id": "gateway", "label": "Gateway wait"},
                      {"id": "guardrail", "label": "Guardrail"}, {"id": "approval", "label": "Refund"},
                      {"id": "eval", "label": "Judge score"},
                      {"id": "wait", "label": "Waiting for a slot"}],
            "statuses": {
                "ok": {"label": "OK", "level": "good"},
                "slow": {"label": "Over target", "level": "warning"},
                "guarded": {"label": "Guardrail blocked something", "level": "warning"},
                "eval_fail": {"label": "Judge failed the answer", "level": "warning"},
                "blocked": {"label": "Blocked", "level": "warning"},
                "refused": {"label": "Refused by input guardrail", "level": "warning"},
                "budget_exceeded": {"label": "Stopped: token budget", "level": "critical"},
                "error": {"label": "Tool error", "level": "warning"},
                "timeout": {"label": "Timed out", "level": "critical"},
                "rejected": {"label": "Rejected at gateway", "level": "critical"},
                "rate_limited": {"label": "Rate limited (429)", "level": "critical"},
                "tool_error": {"label": "Failed: tool", "level": "critical"},
            },
        }

    def headline_stats(self, run):
        m = run.model
        done = sum(m.m_finished.get(a, o) for a in agents.AGENTS for o in agents.OUTCOMES)
        ok = sum(m.m_finished.get(a, "success") for a in agents.AGENTS)
        tools = sum(m.m_tool_calls._children.values())
        tokens = sum(m.m_tokens._children.values())
        cost = sum(m.m_cost.get(a) for a in agents.AGENTS)
        blocks = sum(v for k, v in m.m_guard._children.items() if k[2] == "block")
        return [
            {"label": "Tasks finished", "value": int(done), "unit": "count",
             "note": f"{ok / done:.1%} answered" if done else ""},
            {"label": "Tool calls", "value": int(tools), "unit": "count",
             "note": f"{len(agents.TOOLS)} tools behind one gateway"},
            {"label": "Model tokens", "value": int(tokens), "unit": "count",
             "note": f"${cost:,.0f} at ${agents.INPUT_PRICE * 1e6:g} / ${agents.OUTPUT_PRICE * 1e6:g} per M in / out"},
            {"label": "Guardrail blocks", "value": int(blocks), "unit": "count",
             "note": f"{int(sum(m.m_unsafe.get(a, 'executed') for a in agents.AGENTS))} unsafe actions executed"},
        ]


ADAPTER = AgentPlatformAdapter()
