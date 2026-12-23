"""Load profiles and fault scenarios. Times are seconds from 00:00.

Every scenario except ``normal`` exists to trip specific alerts; the tests
check that it does, and that ``normal`` trips none.
"""

from factory_core.adapter import Fault, Scenario

H, M = 3600, 60

# Work-hours traffic: quiet overnight, busiest late morning to mid-afternoon.
DIURNAL = [(0, 0.35), (5 * H, 0.3), (8 * H, 0.75), (10 * H, 1.0), (15 * H, 1.0),
           (18 * H, 0.75), (21 * H, 0.55), (24 * H, 0.35)]


def _at(pts, t):
    for (t0, m0), (t1, m1) in zip(pts, pts[1:]):
        if t0 <= t <= t1:
            return m0 + (m1 - m0) * (t - t0) / (t1 - t0)
    return pts[-1][1]


def _window(day, start_h, hours):
    """Slice the daily curve: a shorter scenario starting at start_h."""
    start = start_h * H
    pts = [(0, _at(day, start))]
    pts += [(t - start, m) for t, m in day if start < t < start + hours * H]
    pts.append((hours * H, _at(day, start + hours * H)))
    return pts


def _bump(base, start, end, factor, ramp=5 * M):
    """Multiply a load curve by `factor` between start and end."""
    out = []
    for t in sorted({t for t, _ in base} | {start, start + ramp, end - ramp, end}):
        m = _at(base, t)
        if start + ramp <= t <= end - ramp:
            m *= factor
        elif start < t < start + ramp:
            m *= 1 + (factor - 1) * (t - start) / ramp
        elif end - ramp < t < end:
            m *= 1 + (factor - 1) * (end - t) / ramp
        out.append((t, m))
    return out


def OUTAGE(start, end, tool="orders.lookup", share=0.6):
    return Fault("tool_outage", start, end, {"tool": tool, "share": share})


def SLOWDOWN(start, end, ttft=6, decode=2.5):
    return Fault("provider_slowdown", start, end, {"ttft": ttft, "decode": decode})


def SURGE(start, end, agent="all", factor=3, why="launch day"):
    return Fault("agent_surge", start, end, {"agent": agent, "factor": factor, "why": why})


def LOOP(start, end, agent="analytics", share=0.5):
    return Fault("runaway_loop", start, end, {"agent": agent, "share": share})


def INJECTION(start, end, share=0.25):
    return Fault("prompt_injection", start, end, {"share": share})


def AWAY(start, end, away=4, why="the review tool is down"):
    return Fault("reviewers_away", start, end, {"away": away, "why": why})


def ROLLOUT(start, end, model="snapshot-2026-12", drop=None):
    return Fault("model_rollout", start, end, {"model": model, "drop": drop or {"coding": 0.35}})


def LABEL_BUG(start, end):
    return Fault("billing_label_bug", start, end, {})


def scenarios() -> dict:
    day = _window(DIURNAL, 9, 6)     # 6 h scenarios run 09:00-15:00 traffic
    return {
        "normal": Scenario("normal", "24 h of ordinary work-day traffic. No faults. Baseline: no alert may fire.",
                           24 * H, DIURNAL),
        "tool_outage": Scenario(
            "tool_outage", "6 h: the orders.lookup backend degrades from 01:30 to 02:15; 60% of calls hang "
                           "until its 10 s timeout. Support tasks retry, then fail or answer without the order.",
            6 * H, day, [OUTAGE(90 * M, 135 * M)]),
        "provider_slowdown": Scenario(
            "provider_slowdown", "6 h: the model provider degrades from 02:00 to 02:50; time to first token "
                                 "rises 6x and output speed drops 2.5x. Every step of every task slows; slots "
                                 "fill and new tasks wait.",
            6 * H, day, [SLOWDOWN(120 * M, 170 * M)]),
        "traffic_spike": Scenario(
            "traffic_spike", "6 h: launch day doubles traffic on every agent from 02:00 to 03:00. Together "
                             "the agents go over the provider's tokens-per-minute quota; model calls get 429s "
                             "and retry, tasks slow down, and slots fill.",
            6 * H, day, [SURGE(120 * M, 180 * M)]),
        "runaway_loop": Scenario(
            "runaway_loop", "6 h: a prompt change at 02:00 makes half of analytics tasks loop, querying again and "
                            "again; each runs until its token budget stops it. Rolled back at 03:00.",
            6 * H, day, [LOOP(120 * M, 180 * M)]),
        "prompt_injection": Scenario(
            "prompt_injection", "6 h: from 02:00 to 03:00 a quarter of web results carry injected instructions. "
                                "The result guardrail removes most; the few it misses make the model try to "
                                "post data to an unknown host, which the action guardrail blocks.",
            6 * H, day, [INJECTION(120 * M, 180 * M)]),
        "approval_backlog": Scenario(
            "approval_backlog", "6 h: the refund review tool is down from 02:00 to 03:30, so no reviewer can work "
                                "the queue. Refunds over $100 pile up; reviewers clear the backlog after.",
            6 * H, day, [AWAY(120 * M, 210 * M)]),
        "eval_regression": Scenario(
            "eval_regression", "6 h: at 02:00 every agent moves to a new model snapshot, which writes worse code. "
                               "Coding tasks still succeed, just as fast; only the judge's scores drop. "
                               "Rolled back at 04:00.",
            6 * H, day, [ROLLOUT(120 * M, 240 * M)]),
        "incident": Scenario(
            "incident", "24 h launch day. 10:00 traffic doubles and orders.lookup degrades under it; 12:30 a "
                        "prompt change loops analytics; 14:00 injected web pages; 15:30 a new model snapshot "
                        "and a billing-label bug ship together; 18:00 the refund review tool goes down.",
            24 * H, DIURNAL,
            [SURGE(10 * H, 11 * H, factor=2), OUTAGE(10 * H + 20 * M, 11 * H),
             LOOP(12 * H + 30 * M, 13 * H + 30 * M), INJECTION(14 * H, 15 * H),
             ROLLOUT(15 * H + 30 * M, 19 * H), LABEL_BUG(15 * H + 30 * M, 16 * H + 30 * M),
             AWAY(18 * H, 19 * H + 30 * M)]),
    }
