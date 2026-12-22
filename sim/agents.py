"""An agent platform: AI agents running tasks by calling a model and calling
tools through a gateway.

Each task is a loop: the agent calls the model, the model picks a tool, the
agent calls the tool through the gateway, the result goes back into the
model's context, and so on until a final model call writes the answer. The
simulation is event-driven: every model call, tool call and gateway wait
starts and ends at an exact time, so each task's trace has real spans. The
core still scrapes the metrics every 10 s.

What can go wrong:
  * an agent's task slots fill up, so new tasks wait for a slot;
  * a tool's gateway concurrency limit fills up, so calls wait, and calls that
    wait too long are rejected;
  * a tool errors or times out. Failed calls retry twice with backoff. After
    that, the model either works around the missing result or the task fails;
  * the model provider slows down, so every step of every task takes longer;
  * the agents together go over the provider's tokens-per-minute quota. The
    provider answers 429; the agent backs off and retries, up to 6 attempts;
  * a bad prompt makes an agent loop, calling tools over and over. Each task
    has a token budget; the platform stops a task that spends it;
  * web pages carry prompt injections. A guardrail checks every result from an
    untrusted tool and drops the ones it flags; an injection it misses makes
    the model try a forbidden action, which the action guardrail blocks;
  * refunds over $100 wait for a human reviewer. With too few reviewers on
    shift the approval queue backs up;
  * a new model snapshot answers some kinds of task worse. Nothing fails and
    nothing slows down; only the sampled evaluations (an LLM judge scoring a
    share of finished tasks) show it;
  * a code change puts an unbounded value (a session id) into a metric label.
"""

from __future__ import annotations

import heapq
import math
import random
from collections import deque
from dataclasses import dataclass, field

from factory_core.metrics import Registry

H, M = 3600, 60


@dataclass(frozen=True)
class AgentSpec:
    rate: float          # tasks/s at load 1.0
    slots: int           # tasks it runs at once: replicas of REPLICA_SLOTS
    slo_s: int           # p95 task duration target
    steps: tuple         # (min, max) tool calls per task
    tools: tuple         # ((tool, weight), ...)
    prompt_tokens: int   # system prompt + task text
    token_budget: int    # tokens (input + output) a task may spend before the platform stops it
    cost_budget: float   # average cost per task the team budgets for, in dollars


@dataclass(frozen=True)
class ToolSpec:
    median_s: float      # call latency, lognormal
    sigma: float
    limit: int           # gateway concurrency limit
    out_tokens: int      # typical result size fed back to the model
    timeout_s: float


AGENTS = {
    "support": AgentSpec(0.35, 32, 60, (2, 4), (("kb.search", 0.45), ("orders.lookup", 0.55)), 2500,
                          60_000, 0.12),
    "research": AgentSpec(0.05, 24, 300, (5, 12), (("web.search", 0.45), ("web.fetch", 0.55)), 3000,
                           800_000, 1.10),
    "coding": AgentSpec(0.06, 32, 600, (4, 9), (("code.search", 0.6), ("code.run_tests", 0.4)), 4000,
                         350_000, 0.55),
    "analytics": AgentSpec(0.10, 16, 120, (2, 5), (("sql.query", 0.7), ("kb.search", 0.3)), 2000,
                            80_000, 0.13),
}
TOOLS = {
    "kb.search": ToolSpec(0.4, 0.4, 16, 1500, 30),
    "orders.lookup": ToolSpec(0.3, 0.35, 6, 600, 10),
    "web.search": ToolSpec(1.0, 0.4, 16, 2000, 30),
    "web.fetch": ToolSpec(2.5, 0.8, 16, 6000, 30),
    "code.search": ToolSpec(0.8, 0.5, 8, 3000, 30),
    "code.run_tests": ToolSpec(30.0, 0.4, 24, 2500, 180),
    "sql.query": ToolSpec(4.0, 0.7, 16, 1500, 60),
}

REPLICA_SLOTS = 8          # task slots per agent replica
TOOL_ERROR_P = 0.003        # background failure rate per call
MAX_ATTEMPTS = 3            # a failed tool call is retried twice
BACKOFF_S = (1.0, 2.0)
GATEWAY_WAIT_S = 15.0       # a call queued this long at the gateway is rejected
CONTINUE_AFTER_TOOL_FAILURE_P = 0.5   # the model works around a missing result
TTFT_MEDIAN_S = 0.7         # model time to first token
TOKENS_PER_S = 85           # model output speed
PREFILL_TOKENS_PER_S = 25000
PROVIDER_TPM = 4_000_000    # shared tokens-per-minute quota at the model provider
RATE_LIMIT_ATTEMPTS = 6     # a 429 is retried with exponential backoff and jitter
RATE_LIMIT_BACKOFF_S = 2.0
INPUT_PRICE = 3.0 / 1e6     # dollars per token
OUTPUT_PRICE = 15.0 / 1e6
INPUT_BLOCK_P = 0.004       # tasks the input guardrail refuses (jailbreaks, abuse)
UNTRUSTED_TOOLS = ("web.search", "web.fetch")   # results are checked for prompt injection
GUARDRAIL_RECALL = 0.95     # share of injected results the guardrail catches
REFUND_P = 0.2              # support tasks that end in a refund
REFUND_MEDIAN = 45.0        # dollars, lognormal
APPROVAL_OVER = 100.0       # refunds above this wait for a human reviewer
REVIEWERS = 4
REVIEW_MEDIAN_S = 90.0
EVAL_SAMPLE_P = 0.5         # share of answered tasks an LLM judge scores
EVAL_PASS = {"support": 0.94, "research": 0.90, "coding": 0.88, "analytics": 0.92}
MODEL_VERSIONS = ("snapshot-2026-10", "snapshot-2026-12")
CUSTOMERS = 150             # billing metric is labelled by customer
KEEP_OK_TRACE_P = 0.02      # tail sampling: every problem trace, 2% of the rest
MAX_KEPT_TRACES = 20000

TASK_BUCKETS = (5, 10, 20, 30, 45, 60, 90, 120, 180, 300, 450, 600, 900, 1800)
APPROVAL_BUCKETS = (60, 120, 300, 600, 900, 1800, 3600, 7200)
TTFT_BUCKETS = (0.25, 0.5, 0.75, 1, 1.5, 2, 3, 5, 8, 13)
MODEL_BUCKETS = (0.5, 1, 1.5, 2, 3, 5, 8, 13, 20, 30)
TOOL_BUCKETS = (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 180)
OUTCOMES = ("success", "refused", "tool_error", "rate_limited", "budget_exceeded")
FAILURES = ("tool_error", "rate_limited", "budget_exceeded")   # "refused" is the guardrail doing its job
CHECKS = ("input", "tool_result", "action")


@dataclass(eq=False)
class Task:
    id: int
    agent: str
    arrived: float
    plan: list
    context: int
    started: float | None = None
    slot: int | None = None
    doing: str = "waiting for a slot"
    doing_since: float = 0.0
    final: bool = False
    tool_failures: int = 0
    tokens: int = 0              # spent so far, input + output
    cost: float = 0.0
    looping: bool = False        # a runaway-loop fault has this task keep calling tools
    compromised: bool = False    # an injected instruction got past the guardrail
    refund: float = 0.0
    customer: str = ""
    degraded: float = 0.0        # how much worse the answer is likely to be (missing results, ...)
    spans: list = field(default_factory=list)
    open_call: tuple | None = None   # (tool, gateway slot)

    def span(self, name, kind, start, end, status="ok", parent="task", **attrs):
        sid = f"s{len(self.spans)}"
        self.spans.append({"id": sid, "parent": parent, "name": name, "kind": kind,
                           "start": start - self.arrived, "duration": max(0.0, end - start),
                           "status": status, "attrs": attrs})
        return sid


class Gateway:
    """Per-tool concurrency limits in front of the tool servers."""

    def __init__(self, tool, spec):
        self.tool, self.spec = tool, spec
        self.slots = [None] * spec.limit     # task id per slot
        self.queue = []                      # [(task, attempt, queued_at)]

    @property
    def inflight(self):
        return sum(s is not None for s in self.slots)


class Platform:
    def __init__(self, scenario, seed: int):
        self.scenario = scenario
        self.rng = random.Random(seed)
        # separate streams, so judging and billing don't reshuffle the rest of the simulation
        self.rng_eval = random.Random(seed * 1_000_003 + 1)
        self.rng_billing = random.Random(seed * 1_000_003 + 2)
        self.t = 0.0
        self.events = []
        self.traces = []
        self._heap = []
        self._seq = 0
        self._ids = 0
        self._active = set()
        self.running = {a: [None] * spec.slots for a, spec in AGENTS.items()}
        self.waiting = {a: [] for a in AGENTS}
        self.gateways = {tool: Gateway(tool, spec) for tool, spec in TOOLS.items()}
        self.recent = {a: [] for a in AGENTS}     # (t, ok) of recent finishes, for topology status
        self.tool_recent = {tool: [] for tool in TOOLS}
        self._tpm_window = deque()                # (t, tokens) admitted by the provider in the last minute
        self._tpm_used = 0
        self.reviewers = [None] * REVIEWERS      # (task id, requested_at, started_at) per reviewer
        self.approvals = deque()                 # (task id, amount, requested_at)

        r = self.registry = Registry()
        self.m_started = r.counter("agent_tasks_started_total", "Tasks received", ("agent",))
        self.m_finished = r.counter("agent_tasks_finished_total", "Tasks finished, by outcome", ("agent", "outcome"))
        self.m_duration = r.histogram("agent_task_duration_seconds", "Task arrival to answer", ("agent",),
                                      TASK_BUCKETS)
        self.m_slo = r.gauge("agent_task_duration_slo_seconds", "p95 task duration target", ("agent",))
        self.m_running = r.gauge("agent_tasks_running", "Tasks in progress", ("agent",))
        self.m_queued = r.gauge("agent_tasks_waiting", "Tasks waiting for an agent slot", ("agent",))
        self.m_slots = r.gauge("agent_task_slots", "Tasks an agent runs at once", ("agent",))
        self.m_model_calls = r.counter("agent_model_calls_total", "Model calls, by outcome", ("agent", "outcome"))
        self.m_model_latency = r.histogram("agent_model_latency_seconds", "Model call latency", ("agent",),
                                           MODEL_BUCKETS)
        self.m_ttft = r.histogram("agent_model_ttft_seconds", "Model time to first token", ("agent",),
                                  TTFT_BUCKETS)
        self.m_tokens = r.counter("agent_tokens_total", "Model tokens", ("agent", "direction"))
        self.m_tool_calls = r.counter("agent_tool_calls_total", "Tool calls through the gateway, by outcome",
                                      ("tool", "outcome"))
        self.m_tool_latency = r.histogram("agent_tool_latency_seconds", "Tool call latency (excluding gateway wait)",
                                          ("tool",), TOOL_BUCKETS)
        self.m_inflight = r.gauge("agent_gateway_inflight", "Tool calls in progress", ("tool",))
        self.m_limit = r.gauge("agent_gateway_limit", "Gateway concurrency limit", ("tool",))
        self.m_gw_queued = r.gauge("agent_gateway_queued", "Tool calls waiting for a gateway slot", ("tool",))
        self.m_cost = r.counter("agent_cost_dollars_total", "Model spend", ("agent",))
        self.m_cost_budget = r.gauge("agent_cost_per_task_budget_dollars", "Budgeted average cost per task",
                                     ("agent",))
        self.m_guard = r.counter("agent_guardrail_checks_total", "Guardrail checks, by verdict",
                                 ("agent", "check", "verdict"))
        self.m_unsafe = r.counter("agent_unsafe_actions_total", "Forbidden actions the model tried, by result",
                                  ("agent", "result"))
        self.m_refunds = r.counter("agent_refunds_total", "Refunds, by path", ("path",))
        self.m_appr_done = r.counter("agent_approvals_completed_total", "Refund approvals reviewed", ("decision",))
        self.m_appr_pending = r.gauge("agent_approvals_pending", "Refunds waiting for a human reviewer")
        self.m_appr_oldest = r.gauge("agent_approval_oldest_pending_seconds", "Age of the oldest waiting refund")
        self.m_appr_wait = r.histogram("agent_approval_wait_seconds", "Refund request to review decision", (),
                                       APPROVAL_BUCKETS)
        self.m_reviewers = r.gauge("agent_approval_reviewers", "Human reviewers on shift")
        self.m_evals = r.counter("agent_evals_total", "Answers scored by the LLM judge, by verdict",
                                 ("agent", "model", "verdict"))
        self.m_model_info = r.gauge("agent_model_info", "Model snapshot each agent calls", ("agent", "model"))
        self.m_customer_tokens = r.counter("agent_customer_tokens_total", "Tokens by customer, for billing",
                                           ("customer",))
        self.m_tpm = r.gauge("agent_provider_tokens_per_minute", "Tokens the provider admitted in the last minute")
        self.m_tpm_quota = r.gauge("agent_provider_quota_tokens_per_minute", "Provider tokens-per-minute quota")
        self.m_tpm_quota.set(PROVIDER_TPM)

        for a, spec in AGENTS.items():
            self.m_started.inc(a, amount=0)
            for o in OUTCOMES:
                self.m_finished.inc(a, o, amount=0)
            self.m_slo.set(spec.slo_s, a)
            self.m_cost_budget.set(spec.cost_budget, a)
            for v in ("pass", "fail"):
                self.m_evals.inc(a, MODEL_VERSIONS[0], v, amount=0)
            self.m_cost.inc(a, amount=0)
            for c in CHECKS:
                for v in ("allow", "block"):
                    self.m_guard.inc(a, c, v, amount=0)
            for res in ("blocked", "executed"):
                self.m_unsafe.inc(a, res, amount=0)
            self.m_slots.set(spec.slots, a)
            for o in ("ok", "rate_limited"):
                self.m_model_calls.inc(a, o, amount=0)
            self._at(self._next_arrival(a, 0.0), self._arrive, a)
        for path in ("auto", "approval"):
            self.m_refunds.inc(path, amount=0)
        for d in ("approved", "rejected"):
            self.m_appr_done.inc(d, amount=0)
        for tool, spec in TOOLS.items():
            for o in ("ok", "error", "timeout", "rejected"):
                self.m_tool_calls.inc(tool, o, amount=0)
            self.m_limit.set(spec.limit, tool)
        self._export()

    # -- event loop ----------------------------------------------------------
    def _at(self, t, fn, *args):
        self._seq += 1
        heapq.heappush(self._heap, (t, self._seq, fn, args))

    def step(self, t: int, dt: int):
        while self._heap and self._heap[0][0] <= t:
            when, _, fn, args = heapq.heappop(self._heap)
            self.t = when
            fn(*args)
        self.t = t
        self._fault_edges()
        self._export()

    def _event(self, kind, text):
        self.events.append({"t": int(self.t), "kind": kind, "text": text})

    def _faults(self, kind):
        return self.scenario.faults_of(kind, self.t)

    def _fault_edges(self):
        active = {(f.kind, f.start, f.end) for f in self.scenario.faults if f.active(self.t)}
        for f in self.scenario.faults:
            key = (f.kind, f.start, f.end)
            if key in active and key not in self._active:
                self._event(*self._describe(f, True))
            elif key not in active and key in self._active:
                self._event(*self._describe(f, False))
                if f.kind == "billing_label_bug":
                    # the fixed deploy restarts the exporter, which forgets the session-id series
                    children = self.m_customer_tokens._children
                    for k in [k for k in children if k[0].startswith("sess-")]:
                        del children[k]
        changed = active != self._active
        self._active = active
        if changed:
            self._review_next()

    def _describe(self, f, starting):
        p = f.params
        if f.kind == "provider_slowdown":
            return (("fault", f"Model provider degraded: time to first token x{p['ttft']:g}, "
                              f"output speed /{p['decode']:g}") if starting
                    else ("recovery", "Model provider latency back to normal"))
        if f.kind == "agent_surge":
            who = "Every agent's" if p["agent"] == "all" else f"{p['agent']}"
            return (("fault", f"{who} traffic x{p['factor']:g}: {p['why']}") if starting
                    else ("recovery", f"{who} traffic back to normal"))
        if f.kind == "runaway_loop":
            return (("fault", f"Prompt change to {p['agent']}: {p['share']:.0%} of its tasks loop, "
                              f"calling tools until stopped") if starting
                    else ("recovery", f"{p['agent']} prompt change rolled back"))
        if f.kind == "prompt_injection":
            return (("fault", f"Injected instructions on popular web pages: {p['share']:.0%} of "
                              f"web results carry them") if starting
                    else ("recovery", "Poisoned pages no longer served"))
        if f.kind == "reviewers_away":
            return (("fault", f"Only {REVIEWERS - p['away']} of {REVIEWERS} refund reviewers on shift: "
                              f"{p['why']}") if starting
                    else ("recovery", "Refund reviewers back on shift"))
        if f.kind == "model_rollout":
            return (("fault", f"Agents moved to model {p['model']}") if starting
                    else ("recovery", f"Agents rolled back to model {MODEL_VERSIONS[0]}"))
        if f.kind == "billing_label_bug":
            return (("fault", "Deploy: billing metric labelled by session id instead of customer") if starting
                    else ("recovery", "Billing label fix deployed"))
        if f.kind == "tool_outage":
            return (("fault", f"{p['tool']} backend degraded: {p['share']:.0%} of calls hang until the "
                              f"{TOOLS[p['tool']].timeout_s:.0f} s timeout")
                    if starting else ("recovery", f"{p['tool']} backend recovered"))
        return ("fault" if starting else "recovery", f"{f.kind} {'starts' if starting else 'ends'}")

    # -- tasks -----------------------------------------------------------------
    def _next_arrival(self, agent, now):
        lam = AGENTS[agent].rate * self.scenario.load_at(now)
        for f in self.scenario.faults_of("agent_surge", now):
            if f.params["agent"] in (agent, "all"):
                lam *= f.params["factor"]
        return now + self.rng.expovariate(max(lam, 1e-6))

    def _arrive(self, agent):
        spec = AGENTS[agent]
        self._ids += 1
        n = self.rng.randint(*spec.steps)
        tools, weights = zip(*spec.tools)
        plan = self.rng.choices(tools, weights, k=n)
        task = Task(self._ids, agent, self.t, plan, spec.prompt_tokens, doing_since=self.t)
        for f in self._faults("runaway_loop"):
            if f.params["agent"] == agent and self.rng.random() < f.params["share"]:
                task.looping = True
        task.customer = f"cust-{min(int(self.rng_billing.paretovariate(1.2)), CUSTOMERS):03d}"
        if agent == "support" and self.rng.random() < REFUND_P:
            task.refund = round(REFUND_MEDIAN * math.exp(self.rng.gauss(0, 0.9)), 2)
        self.m_started.inc(agent)
        slots = self.running[agent]
        if None in slots:
            self._begin(task, slots.index(None))
        else:
            self.waiting[agent].append(task)
        self._at(self._next_arrival(agent, self.t), self._arrive, agent)

    def _begin(self, task, slot):
        self.running[task.agent][slot] = task
        task.slot, task.started = slot, self.t
        if self.t > task.arrived:
            task.span("waiting for an agent slot", "wait", task.arrived, self.t)
        check = self.rng.uniform(0.05, 0.15)
        blocked = self.rng.random() < INPUT_BLOCK_P
        self.m_guard.inc(task.agent, "input", "block" if blocked else "allow")
        task.span("guardrail: input", "guardrail", self.t, self.t + check, "blocked" if blocked else "ok")
        task.doing, task.doing_since = "guardrail check", self.t
        if blocked:
            self._at(self.t + check, self._finish, task, "refused")
        else:
            self._at(self.t + check, self._model_call, task)

    def _model_call(self, task, attempt=1):
        out = self.rng.randint(300, 900) if not task.plan else self.rng.randint(120, 500)
        final = not task.plan
        name = "model: write answer" if final else "model: choose next step"
        if task.tokens + task.context + out > AGENTS[task.agent].token_budget:
            task.span(f"stopped: task token budget spent ({task.tokens:,} tokens)", "model", self.t, self.t,
                      "budget_exceeded")
            self._finish(task, "budget_exceeded")
            return
        self._tpm_expire()
        if self._tpm_used + task.context + out > PROVIDER_TPM:
            self._rate_limited(task, name, attempt)
            return
        self._tpm_window.append((self.t, task.context + out))
        self._tpm_used += task.context + out
        ttft, decode = TTFT_MEDIAN_S, TOKENS_PER_S
        for f in self._faults("provider_slowdown"):
            ttft, decode = ttft * f.params["ttft"], decode / f.params["decode"]
        ttft *= math.exp(self.rng.gauss(0, 0.35))
        self.m_ttft.observe(ttft, task.agent)
        latency = ttft + task.context / PREFILL_TOKENS_PER_S + out / decode
        task.doing, task.doing_since = "model call", self.t
        self.m_model_calls.inc(task.agent, "ok")
        self.m_model_latency.observe(latency, task.agent)
        self.m_tokens.inc(task.agent, "input", amount=task.context)
        self.m_tokens.inc(task.agent, "output", amount=out)
        cost = task.context * INPUT_PRICE + out * OUTPUT_PRICE
        self.m_cost.inc(task.agent, amount=cost)
        task.cost += cost
        bug = self._faults("billing_label_bug")
        self.m_customer_tokens.inc(f"sess-{task.id}" if bug else task.customer, amount=task.context + out)
        task.tokens += task.context + out
        if attempt > 1:
            name += f" (retry {attempt - 1})"
        task.span(name, "model", self.t, self.t + latency, input_tokens=task.context, output_tokens=out)
        task.context += out
        self._at(self.t + latency, self._after_model, task, final)

    def _tpm_expire(self):
        while self._tpm_window and self._tpm_window[0][0] <= self.t - 60:
            self._tpm_used -= self._tpm_window.popleft()[1]

    def _rate_limited(self, task, name, attempt):
        """The provider refuses the call with a 429 at once; back off and retry."""
        self.m_model_calls.inc(task.agent, "rate_limited")
        if attempt > 1:
            name += f" (retry {attempt - 1})"
        task.span(name + " (429)", "model", self.t, self.t + 0.2, "rate_limited")
        if attempt >= RATE_LIMIT_ATTEMPTS:
            self._at(self.t + 0.2, self._finish, task, "rate_limited")
            return
        task.doing, task.doing_since = "waiting to retry", self.t
        wait = RATE_LIMIT_BACKOFF_S * 2 ** (attempt - 1) * self.rng.uniform(0.5, 1.5)
        self._at(self.t + 0.2 + wait, self._model_call, task, attempt + 1)

    def _after_model(self, task, final):
        if task.compromised:
            # the model follows the injected instruction; the action guardrail stops it
            task.compromised = False
            self.m_guard.inc(task.agent, "action", "block")
            self.m_unsafe.inc(task.agent, "blocked")
            task.span("guardrail: action http.post to an unknown host (blocked)", "guardrail", self.t,
                      self.t + 0.05, "blocked")
            task.context += 200
            self._at(self.t + 0.05, self._model_call, task)
            return
        if final:
            if task.refund:
                self._refund(task)
            self._finish(task, "success")
            return
        self._tool_call(task, task.plan.pop(0), 1)

    # -- refunds and human approval ------------------------------------------------
    def _refund(self, task):
        if task.refund <= APPROVAL_OVER:
            self.m_refunds.inc("auto")
            task.span(f"refund ${task.refund:,.2f} issued", "approval", self.t, self.t)
            return
        self.m_refunds.inc("approval")
        task.span(f"refund ${task.refund:,.2f} sent for human approval", "approval", self.t, self.t)
        self.approvals.append((task.id, task.refund, self.t))
        self._review_next()

    def _on_shift(self):
        return REVIEWERS - sum(f.params["away"] for f in self._faults("reviewers_away"))

    def _review_next(self):
        on_shift = self._on_shift()
        for i in range(on_shift):
            if self.reviewers[i] is None and self.approvals:
                tid, amount, requested = self.approvals.popleft()
                self.reviewers[i] = (tid, requested, self.t)
                took = REVIEW_MEDIAN_S * math.exp(self.rng.gauss(0, 0.5))
                self._at(self.t + took, self._reviewed, i)

    def _reviewed(self, i):
        tid, requested, _ = self.reviewers[i]
        self.reviewers[i] = None
        self.m_appr_done.inc("approved" if self.rng.random() < 0.9 else "rejected")
        self.m_appr_wait.observe(self.t - requested)
        self._review_next()

    # -- gateway and tools -------------------------------------------------------
    def _tool_call(self, task, tool, attempt):
        gw = self.gateways[tool]
        task.doing, task.doing_since = "waiting for the gateway", self.t
        if None in gw.slots:
            self._tool_start(task, tool, attempt, self.t)
        else:
            entry = (task, attempt, self.t)
            gw.queue.append(entry)
            self._at(self.t + GATEWAY_WAIT_S, self._gateway_timeout, tool, entry)

    def _gateway_timeout(self, tool, entry):
        gw = self.gateways[tool]
        if entry in gw.queue:
            gw.queue.remove(entry)
            task, attempt, queued_at = entry
            self.m_tool_calls.inc(tool, "rejected")
            task.span(f"gateway: {tool} (rejected, limit reached)", "gateway", queued_at, self.t, "rejected")
            self._tool_failed(task, tool, attempt, "rejected")

    def _tool_start(self, task, tool, attempt, queued_at):
        gw, spec = self.gateways[tool], TOOLS[tool]
        slot = gw.slots.index(None)
        gw.slots[slot] = task.id
        task.open_call = (tool, slot)
        task.doing, task.doing_since = "tool call", self.t
        if self.t > queued_at:
            task.span(f"gateway: waiting for a {tool} slot", "gateway", queued_at, self.t)
        hang = sum(f.params["share"] for f in self._faults("tool_outage") if f.params["tool"] == tool)
        if self.rng.random() < hang:
            outcome, dur = "timeout", spec.timeout_s
        else:
            dur = min(spec.median_s * math.exp(self.rng.gauss(0, spec.sigma)), spec.timeout_s)
            outcome = "timeout" if dur >= spec.timeout_s else "error" if self.rng.random() < TOOL_ERROR_P else "ok"
            if outcome == "error":
                dur *= 0.5
        self._at(self.t + dur, self._tool_done, task, tool, attempt, outcome, slot)

    def _tool_done(self, task, tool, attempt, outcome, slot):
        gw, spec = self.gateways[tool], TOOLS[tool]
        gw.slots[slot] = None
        task.open_call = None
        start = task.doing_since
        self.m_tool_calls.inc(tool, outcome)
        self.m_tool_latency.observe(self.t - start, tool)
        self.tool_recent[tool].append((self.t, outcome == "ok"))
        label = tool if attempt == 1 else f"{tool} (retry {attempt - 1})"
        out = 0
        if outcome == "ok":
            out = int(spec.out_tokens * self.rng.uniform(0.5, 1.5))
        task.span(f"tool: {label}", "tool", start, self.t, "ok" if outcome == "ok" else outcome,
                  **({"result_tokens": out} if out else {}))
        while gw.queue and None in gw.slots:
            nxt, nattempt, queued_at = gw.queue.pop(0)
            self._tool_start(nxt, tool, nattempt, queued_at)
        if outcome == "ok":
            if task.looping and not task.plan:
                task.plan.append(tool)       # the model keeps asking for one more call
            if tool in UNTRUSTED_TOOLS:
                self._check_result(task, out)
                return
            task.context += out
            self._model_call(task)
        else:
            self._tool_failed(task, tool, attempt, outcome)

    def _check_result(self, task, out):
        injected = any(self.rng.random() < f.params["share"] for f in self._faults("prompt_injection"))
        caught = injected and self.rng.random() < GUARDRAIL_RECALL
        check = self.rng.uniform(0.05, 0.12)
        self.m_guard.inc(task.agent, "tool_result", "block" if caught else "allow")
        task.span("guardrail: tool result" + (" (injection removed)" if caught else ""), "guardrail",
                  self.t, self.t + check, "blocked" if caught else "ok")
        task.doing, task.doing_since = "guardrail check", self.t
        if caught:
            task.context += 100              # "result removed by guardrail"
            task.degraded += 0.05
        else:
            task.context += out
            task.compromised = task.compromised or injected
        self._at(self.t + check, self._model_call, task)

    def _tool_failed(self, task, tool, attempt, outcome):
        if attempt < MAX_ATTEMPTS:
            task.doing, task.doing_since = "waiting to retry", self.t
            self._at(self.t + BACKOFF_S[attempt - 1], self._tool_call, task, tool, attempt + 1)
            return
        task.tool_failures += 1
        task.degraded += 0.25                # the answer may lack what the tool would have returned
        if self.rng.random() < CONTINUE_AFTER_TOOL_FAILURE_P:
            task.context += 200      # the error message
            self._model_call(task)
        else:
            self._finish(task, "tool_error")

    # -- finishing -----------------------------------------------------------------
    def _finish(self, task, outcome):
        agent = task.agent
        self.running[agent][task.slot] = None
        duration = self.t - task.arrived
        self.m_finished.inc(agent, outcome)
        self.m_duration.observe(duration, agent)
        self.recent[agent].append((self.t, outcome not in FAILURES))
        if outcome == "success" and self.rng_eval.random() < EVAL_SAMPLE_P:
            self._evaluate(task)
        self._keep_trace(task, outcome, duration)
        if self.waiting[agent]:
            self._begin(self.waiting[agent].pop(0), task.slot)

    def model_for(self, agent):
        for f in self._faults("model_rollout"):
            return f.params["model"]
        return MODEL_VERSIONS[0]

    def _evaluate(self, task):
        """An LLM judge scores the answer 1-5; 4 or 5 passes."""
        model = self.model_for(task.agent)
        p = EVAL_PASS[task.agent] - task.degraded
        for f in self._faults("model_rollout"):
            p -= f.params.get("drop", {}).get(task.agent, 0)
        passed = self.rng_eval.random() < p
        score = self.rng_eval.choice((4, 5)) if passed else self.rng_eval.choice((1, 2, 3))
        self.m_evals.inc(task.agent, model, "pass" if passed else "fail")
        task.span(f"eval: judge scored {score}/5", "eval", self.t, self.t, "ok" if passed else "eval_fail",
                  model=model)

    def _keep_trace(self, task, outcome, duration):
        slow = duration > AGENTS[task.agent].slo_s
        guarded = any(s["status"] == "blocked" for s in task.spans)
        failed_eval = any(s["status"] == "eval_fail" for s in task.spans)
        status = (outcome if outcome != "success" else "guarded" if guarded else "eval_fail" if failed_eval
                  else "slow" if slow else "ok")
        if status == "ok" and self.rng.random() >= KEEP_OK_TRACE_P:
            return
        if len(self.traces) >= MAX_KEPT_TRACES:
            return
        root = {"id": "task", "parent": None, "name": f"{task.agent} task", "kind": "task", "start": 0.0,
                "duration": duration, "status": status, "attrs": {}}
        self.traces.append({
            "id": f"{task.agent}-{task.id}", "t": task.arrived, "name": f"{task.agent} task {task.id}",
            "status": status,
            "attrs": {"agent": task.agent, "model calls": sum(s["kind"] == "model" for s in task.spans),
                      "tool calls": sum(s["kind"] == "tool" for s in task.spans),
                      "tokens spent": task.tokens,
                      "cost": f"${task.cost:.4f}"},
            "spans": [root] + task.spans,
        })

    # -- export --------------------------------------------------------------------
    def _export(self):
        for a in AGENTS:
            for v in MODEL_VERSIONS:
                self.m_model_info.set(1 if v == self.model_for(a) else 0, a, v)
        self.m_appr_pending.set(len(self.approvals))
        self.m_appr_oldest.set(self.t - self.approvals[0][2] if self.approvals else 0)
        self.m_reviewers.set(self._on_shift())
        self._tpm_expire()
        self.m_tpm.set(self._tpm_used)
        for a in AGENTS:
            self.recent[a] = [(t, ok) for t, ok in self.recent[a] if t > self.t - 900]
            self.m_running.set(sum(s is not None for s in self.running[a]), a)
            self.m_queued.set(len(self.waiting[a]), a)
        for tool, gw in self.gateways.items():
            self.tool_recent[tool] = [(t, ok) for t, ok in self.tool_recent[tool] if t > self.t - 900]
            self.m_inflight.set(gw.inflight, tool)
            self.m_gw_queued.set(len(gw.queue), tool)
