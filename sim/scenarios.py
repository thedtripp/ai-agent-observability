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


def scenarios() -> dict:
    day = _window(DIURNAL, 9, 6)     # 6 h scenarios run 09:00-15:00 traffic
    return {
        "normal": Scenario("normal", "24 h of ordinary work-day traffic. No faults. Baseline: no alert may fire.",
                           24 * H, DIURNAL),
        "tool_outage": Scenario(
            "tool_outage", "6 h: the orders.lookup backend degrades from 01:30 to 02:15; 60% of calls hang "
                           "until its 10 s timeout. Support tasks retry, then fail or answer without the order.",
            6 * H, day, [OUTAGE(90 * M, 135 * M)]),
    }
