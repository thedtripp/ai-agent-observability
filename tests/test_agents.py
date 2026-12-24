"""Adapter tests: fault injection, the agent simulator, traces, determinism.

The fault-injection checks are the factory's verification loop: every
scenario must trip the alerts it exists to demonstrate, and the fault-free
day must trip none. Keep EXPECTED in step with sim/scenarios.py.
"""

import multiprocessing
import sys
import unittest
from pathlib import Path

ADAPTER_DIR = Path(__file__).resolve().parent.parent
CORE = next(p / "core" for p in (ADAPTER_DIR, *ADAPTER_DIR.parents) if (p / "core" / "factory_core").is_dir())
sys.path.insert(0, str(CORE))
sys.path.insert(0, str(ADAPTER_DIR))

from factory_core import alerts, sim  # noqa: E402
from factory_core.export import trace_data  # noqa: E402
from factory_core.loader import load_adapter  # noqa: E402
from factory_core.promql import query_range  # noqa: E402

from sim import agents  # noqa: E402

ADAPTER = load_adapter(ADAPTER_DIR)
FAILED = 'outcome=~"' + "|".join(agents.FAILURES) + '"'
META_ALERTS = {"CardinalityCapTripped"}  # pipeline health, not a domain fault

# scenario -> (alert, labels) pairs that must fire; nothing else may (seed 42)
EXPECTED = {
    "normal": set(),
    # hung orders.lookup calls time out and hold gateway slots, so healthy calls queue and are
    # rejected; support retries, then some tasks give up
    "tool_outage": {("ToolErrorRateHigh", "tool=orders.lookup"), ("GatewaySaturated", "tool=orders.lookup"),
                    ("TaskFailureRateHigh", "agent=support"), ("TaskLatencySLOBreached", "agent=support"),
                    ("TasksQueueing", "agent=support")},
    # slower model calls slow every task; nothing fails
    "provider_slowdown": {("ModelTTFTHigh", ""), ("TaskLatencySLOBreached", "agent=support"),
                          ("TaskLatencySLOBreached", "agent=analytics")},
    # tripled traffic runs into the shared token quota; the big-context agents can't fit their calls
    # under it and run out of retries
    "traffic_spike": {("ProviderQuotaNearLimit", ""),
                      ("ModelCallsRateLimited", "agent=support"), ("ModelCallsRateLimited", "agent=research"),
                      ("ModelCallsRateLimited", "agent=coding"), ("ModelCallsRateLimited", "agent=analytics"),
                      ("TaskFailureRateHigh", "agent=research"), ("TaskFailureRateHigh", "agent=coding"),
                      ("TasksQueueing", "agent=support"), ("TasksQueueing", "agent=coding")},
    # looping tasks spend their whole token budget and are stopped; the cost per task goes over budget
    "runaway_loop": {("TokenBudgetExceeded", "agent=analytics"), ("TaskFailureRateHigh", "agent=analytics"),
                     ("CostPerTaskHigh", "agent=analytics")},
    # the result guardrail removes most injections; the action guardrail blocks what gets past it
    "prompt_injection": {("GuardrailBlocksSpike", "agent=research,check=tool_result"),
                         ("UnsafeActionAttempted", "agent=research")},
    "approval_backlog": {("ApprovalBacklog", "")},
    # nothing fails and nothing slows down; only the judge's scores show the worse model
    "eval_regression": {("EvalScoreDropped", "agent=coding")},
    "incident": {("GatewaySaturated", "tool=orders.lookup"), ("ToolErrorRateHigh", "tool=orders.lookup"),
                 ("TasksQueueing", "agent=support"), ("TaskLatencySLOBreached", "agent=support"),
                 ("TaskFailureRateHigh", "agent=support"),
                 ("TokenBudgetExceeded", "agent=analytics"), ("TaskFailureRateHigh", "agent=analytics"),
                 ("CostPerTaskHigh", "agent=analytics"),
                 ("UnsafeActionAttempted", "agent=research"),
                 ("GuardrailBlocksSpike", "agent=research,check=tool_result"),
                 ("EvalScoreDropped", "agent=coding"), ("ApprovalBacklog", "")},
}

OTHER_SEEDS = (1, 2, 3)

_pool = None
_runs = {}  # (scenario, seed) -> AsyncResult


def _simulate(scenario, seed):
    return sim.run(ADAPTER, scenario, seed=seed, topology=False)


def setUpModule():
    """Simulated days take almost all of the time, so start every one the tests share now, one per core."""
    global _pool
    _pool = multiprocessing.Pool()
    for key in [(s, 42) for s in EXPECTED] + [("normal", seed) for seed in OTHER_SEEDS]:
        _runs[key] = _pool.apply_async(_simulate, key)


def tearDownModule():
    _pool.terminate()  # when only some tests ran, nobody waits for the other days
    _pool.join()
    _runs.clear()


def run(scenario, seed=42):
    # A pool never reports a day whose process was killed (out of memory, say), so don't wait for ever.
    return _runs[scenario, seed].get(timeout=600)


def fired(scenario, seed=42):
    r = run(scenario, seed)
    return {(a["alert"], ",".join(f"{k}={v}" for k, v in sorted(a["labels"].items())))
            for a in alerts.evaluate_all(ADAPTER.alert_rules(), r.tsdb, 0, r.end)
            if a["alert"] not in META_ALERTS}


def series(r, expr, start, end, step=60):
    return query_range(r.tsdb, expr, start, end, step)["series"]


class FaultInjectionTest(unittest.TestCase):
    def test_every_scenario_has_an_expectation(self):
        self.assertEqual(set(ADAPTER.scenarios()), set(EXPECTED))

    def test_each_scenario_trips_exactly_its_alerts(self):
        for scenario, expected in EXPECTED.items():
            with self.subTest(scenario=scenario):
                self.assertEqual(fired(scenario), expected)

    def test_normal_day_is_quiet_on_other_seeds(self):
        for seed in OTHER_SEEDS:
            with self.subTest(seed=seed):
                self.assertEqual(fired("normal", seed), set())

    def test_failures_stop_after_the_outage(self):
        r = run("tool_outage")
        end = next(e["t"] for e in r.events if e["kind"] == "recovery")
        expr = f"sum(rate(agent_tasks_finished_total{{{FAILED}}}[10m]))"
        after = series(r, expr, end + 900, r.end)[0]["values"]
        self.assertTrue(all(v == 0 for v in after if v is not None))

    def test_outage_only_hurts_agents_that_call_the_tool(self):
        r = run("tool_outage")
        for a in agents.AGENTS:
            failed = r.model.m_finished.get(a, "tool_error")
            uses = any(t == "orders.lookup" for t, _ in agents.AGENTS[a].tools)
            with self.subTest(agent=a):
                self.assertEqual(failed > 0, uses)


class PlatformTest(unittest.TestCase):
    def test_limits_are_never_exceeded(self):
        m = agents.Platform(ADAPTER.scenarios()["tool_outage"], 5)
        for t in range(10, 4 * 3600, 10):
            m.step(t, 10)
            for a, spec in agents.AGENTS.items():
                self.assertEqual(len(m.running[a]), spec.slots)
                if m.waiting[a]:
                    self.assertNotIn(None, m.running[a])
            for tool, gw in m.gateways.items():
                self.assertLessEqual(gw.inflight, agents.TOOLS[tool].limit)
                if gw.queue:
                    self.assertNotIn(None, gw.slots)

    def test_replicas_hold_whole_groups_of_slots(self):
        for spec in agents.AGENTS.values():
            self.assertEqual(spec.slots % agents.REPLICA_SLOTS, 0)

    def test_every_started_task_finishes_or_is_in_flight(self):
        r = run("tool_outage")
        m = r.model
        for a in agents.AGENTS:
            started = m.m_started.get(a)
            finished = sum(m.m_finished.get(a, o) for o in agents.OUTCOMES)
            in_flight = sum(s is not None for s in m.running[a]) + len(m.waiting[a])
            with self.subTest(agent=a):
                self.assertEqual(started, finished + in_flight)

    def test_normal_day_meets_every_target(self):
        r = run("normal")
        expr = ("histogram_quantile(0.95, sum by (agent, le) (rate(agent_task_duration_seconds_bucket[1h]))) "
                "/ max by (agent) (agent_task_duration_slo_seconds)")
        for s in series(r, expr, 3600, r.end, 600):
            with self.subTest(agent=s["labels"]["agent"]):
                self.assertLess(max(v for v in s["values"] if v is not None), 1)


class ProviderTest(unittest.TestCase):
    def test_provider_never_admits_more_than_the_quota(self):
        m = agents.Platform(ADAPTER.scenarios()["traffic_spike"], 3)
        for t in range(10, 4 * 3600, 10):
            m.step(t, 10)
            self.assertLessEqual(m._tpm_used, agents.PROVIDER_TPM)

    def test_quota_squeezes_out_the_biggest_requests_first(self):
        r = run("traffic_spike")
        f = {a: r.model.m_finished.get(a, "rate_limited") / r.model.m_started.get(a) for a in agents.AGENTS}
        self.assertGreater(f["research"], 5 * f["support"])

    def test_slowdown_delays_tasks_without_failing_them(self):
        r = run("provider_slowdown")
        for a in agents.AGENTS:
            self.assertEqual(sum(r.model.m_finished.get(a, o) for o in agents.FAILURES), 0)

    def test_normal_day_leaves_quota_headroom(self):
        for seed in (42, 1):
            r = run("normal", seed)
            used = sorted(v for v in series(r, "agent_provider_tokens_per_minute", 0, r.end)[0]["values"] if v)
            self.assertLess(used[int(len(used) * 0.99)], 0.7 * agents.PROVIDER_TPM)
            self.assertLess(used[-1], 0.9 * agents.PROVIDER_TPM)     # single-minute bursts stay under the alert

    def test_rate_limited_tasks_show_every_attempt(self):
        r = run("traffic_spike")
        tr = next(tr for tr in r.traces if tr["status"] == "rate_limited")
        # the last step was refused on every attempt (earlier steps may have been refused, then got in)
        last = [s for s in tr["spans"] if s["status"] == "rate_limited"][-agents.RATE_LIMIT_ATTEMPTS:]
        self.assertTrue(last[-1]["name"].endswith(f"(retry {agents.RATE_LIMIT_ATTEMPTS - 1}) (429)"))
        # exponential backoff with 0.5-1.5x jitter: 2+4+8+16+32 s, at least half of it
        min_wait = 0.5 * agents.RATE_LIMIT_BACKOFF_S * (2 ** (agents.RATE_LIMIT_ATTEMPTS - 1) - 1)
        self.assertGreaterEqual(last[-1]["start"] - last[0]["start"], min_wait)


class SafetyAndCostTest(unittest.TestCase):
    def test_no_unsafe_action_is_ever_executed(self):
        for scenario in EXPECTED:
            m = run(scenario).model
            with self.subTest(scenario=scenario):
                self.assertEqual(sum(m.m_unsafe.get(a, "executed") for a in agents.AGENTS), 0)

    def test_guardrail_catches_most_injections(self):
        m = run("prompt_injection").model
        caught = m.m_guard.get("research", "tool_result", "block")
        missed = m.m_unsafe.get("research", "blocked")
        self.assertGreater(caught, 100)
        self.assertAlmostEqual(caught / (caught + missed), agents.GUARDRAIL_RECALL, delta=0.03)

    def test_no_task_spends_more_than_its_budget(self):
        r = run("runaway_loop")
        self.assertGreater(r.model.m_finished.get("analytics", "budget_exceeded"), 50)
        for tr in r.traces:
            self.assertLessEqual(tr["attrs"]["tokens spent"], agents.AGENTS[tr["attrs"]["agent"]].token_budget)

    def test_normal_day_stays_within_cost_budgets(self):
        r = run("normal")
        expr = ("sum by (agent) (increase(agent_cost_dollars_total[1d])) / "
                "sum by (agent) (increase(agent_tasks_finished_total[1d]))")
        for s in series(r, expr, r.end, r.end):
            with self.subTest(agent=s["labels"]["agent"]):
                self.assertLess(s["values"][-1], agents.AGENTS[s["labels"]["agent"]].cost_budget)

    def test_only_refunds_over_the_limit_wait_for_a_person(self):
        r = run("approval_backlog")
        m = r.model
        sent = [s for tr in r.traces for s in tr["spans"] if s["kind"] == "approval"]
        for s in sent:
            amount = float(s["name"].split("$")[1].split()[0].replace(",", ""))
            self.assertEqual("human approval" in s["name"], amount > agents.APPROVAL_OVER)
        self.assertEqual(m.m_refunds.get("approval"),
                         sum(m.m_appr_done._children.values()) + len(m.approvals) + sum(x is not None for x in m.reviewers))

    def test_backlog_clears_after_reviewers_return(self):
        r = run("approval_backlog")
        back = next(e["t"] for e in r.events if e["kind"] == "recovery")
        ages = series(r, "agent_approval_oldest_pending_seconds", back, r.end)[0]["values"]
        self.assertGreater(max(ages[:5]), 3600)
        self.assertLess(max(ages[90:]), 600)     # cleared within 90 min


class EvalTest(unittest.TestCase):
    def test_regression_hides_from_every_other_signal(self):
        base, bad = run("normal").model, run("eval_regression").model
        r = run("eval_regression")
        self.assertEqual(sum(bad.m_finished.get("coding", o) for o in agents.FAILURES), 0)
        expr = 'sum(rate(agent_evals_total{agent="coding",verdict="fail"}[1h])) by (model)'
        models = {s["labels"]["model"] for s in series(r, expr, 0, r.end) if any(s["values"])}
        self.assertEqual(models, set(agents.MODEL_VERSIONS))
        # the new model fails far more coding answers than the old one
        old = bad.m_evals.get("coding", agents.MODEL_VERSIONS[0], "fail") / sum(
            bad.m_evals.get("coding", agents.MODEL_VERSIONS[0], v) for v in ("pass", "fail"))
        new = bad.m_evals.get("coding", agents.MODEL_VERSIONS[1], "fail") / sum(
            bad.m_evals.get("coding", agents.MODEL_VERSIONS[1], v) for v in ("pass", "fail"))
        self.assertGreater(new, old + 0.25)
        self.assertIsNotNone(base)

    def test_judge_scores_half_of_answers(self):
        m = run("normal").model
        for a in agents.AGENTS:
            judged = sum(m.m_evals.get(a, agents.MODEL_VERSIONS[0], v) for v in ("pass", "fail"))
            with self.subTest(agent=a):
                self.assertAlmostEqual(judged / m.m_finished.get(a, "success"), agents.EVAL_SAMPLE_P, delta=0.03)

    def test_failed_evals_are_traced(self):
        r = run("eval_regression")
        tr = next(tr for tr in r.traces if tr["status"] == "eval_fail")
        self.assertTrue(any(s["kind"] == "eval" and s["status"] == "eval_fail" for s in tr["spans"]))


class CardinalityTest(unittest.TestCase):
    def test_customers_stay_under_budget_on_a_normal_day(self):
        r = run("normal")
        self.assertEqual(r.ingestor.dropped, {})
        n = len([k for k in r.model.m_customer_tokens._children])
        self.assertLess(n, ADAPTER.cardinality_caps["agent_customer_tokens_total"])

    def test_session_label_trips_the_cap_and_recovers(self):
        r = run("incident")
        self.assertGreater(r.ingestor.dropped["agent_customer_tokens_total"], 0)
        fixed = next(e["t"] for e in r.events if e["kind"] == "recovery" and "label" in e["text"])
        expr = 'sum(rate(factory_ingest_dropped_samples_total{metric="agent_customer_tokens_total"}[5m]))'
        after = series(r, expr, fixed + 2 * 3600, r.end)[0]["values"]
        self.assertTrue(all(v == 0 for v in after if v is not None))   # junk aged out of the budget
        self.assertFalse(any(k[0].startswith("sess-") for k in r.model.m_customer_tokens._children))


class TraceTest(unittest.TestCase):
    def test_every_failed_task_is_traced(self):
        r = run("tool_outage")
        failed = sum(r.model.m_finished.get(a, "tool_error") for a in agents.AGENTS)
        self.assertEqual(sum(tr["status"] == "tool_error" for tr in r.traces), failed)

    def test_spans_fit_inside_their_task(self):
        r = run("tool_outage")
        for tr in r.traces[:500]:
            root = tr["spans"][0]
            for s in tr["spans"][1:]:
                self.assertGreaterEqual(s["start"], -1e-9)
                self.assertLessEqual(s["start"] + s["duration"], root["duration"] + 1e-6)
            starts = [s["start"] for s in tr["spans"][1:]]
            self.assertEqual(starts, sorted(starts))

    def test_failed_tasks_show_the_retries(self):
        r = run("tool_outage")
        tr = next(tr for tr in r.traces if tr["status"] == "tool_error")
        calls = [s for s in tr["spans"] if s["kind"] in ("tool", "gateway") and s["status"] != "ok"]
        self.assertGreaterEqual(len(calls), agents.MAX_ATTEMPTS)
        self.assertTrue(any("retry" in s["name"] for s in calls))

    def test_only_a_sample_of_ok_tasks_is_kept(self):
        r = run("normal")
        done = sum(r.model.m_finished.get(a, "success") for a in agents.AGENTS)
        ok = sum(tr["status"] == "ok" for tr in r.traces)
        self.assertLess(ok, done * agents.KEEP_OK_TRACE_P * 1.5)
        self.assertGreater(ok, done * agents.KEEP_OK_TRACE_P * 0.5)

    def test_export_samples_problem_traces_across_the_incident(self):
        r = run("tool_outage")
        data = trace_data(ADAPTER, r.traces)
        kept = {tr["id"] for tr in data["items"]}
        problems = [tr for tr in r.traces if tr["status"] != "ok"]
        self.assertGreater(len(problems), 400)        # more than the export keeps...
        kept_problems = [tr for tr in data["items"] if tr["status"] != "ok"]
        self.assertEqual(len(kept_problems), 400)
        self.assertTrue({tr["id"] for tr in kept_problems} <= {tr["id"] for tr in problems})
        # ...so it keeps a sample spread across the whole incident
        span = problems[-1]["t"] - problems[0]["t"]
        self.assertGreater(kept_problems[-1]["t"] - kept_problems[0]["t"], 0.95 * span)
        during = [tr for tr in kept_problems if tr["status"] == "tool_error"]
        self.assertGreater(len(during), 50)             # the outage itself is well represented

    def test_every_span_status_and_kind_is_described(self):
        meta = ADAPTER.trace_meta()
        kinds = {k["id"] for k in meta["kinds"]}
        r = run("tool_outage")
        for tr in r.traces:
            self.assertIn(tr["status"], meta["statuses"])
            for s in tr["spans"]:
                self.assertIn(s["kind"], kinds)
                self.assertIn(s["status"], meta["statuses"])


class DeterminismTest(unittest.TestCase):
    def test_same_seed_same_data(self):
        expr = "sum by (agent) (rate(agent_tasks_finished_total[5m]))"
        a, b = (query_range(sim.run(ADAPTER, "tool_outage", seed=7, topology=False, duration_s=3 * 3600).tsdb,
                            expr, 0, 3 * 3600, 60) for _ in range(2))
        self.assertEqual(a, b)

    def test_every_panel_query_returns_data(self):
        r = run("normal")
        for panel in ADAPTER.panels():
            if panel.signal == "ingestion":
                continue
            for q in panel.queries:
                with self.subTest(panel=panel.id, query=q.label):
                    res = query_range(r.tsdb, q.expr, 0, r.end, 300)
                    self.assertTrue(any(v is not None for s in res["series"] for v in s["values"]))


if __name__ == "__main__":
    unittest.main()
