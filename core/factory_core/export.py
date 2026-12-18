"""Static export: run queries, evaluate alerts, bake everything into data.json
next to a copy of the core dashboard. The result is a plain directory that
GitHub Pages (or any static host, or a file:// URL via a local server) serves
with no build step.
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import re
import shutil
from pathlib import Path

from . import VERSION
from .alerts import evaluate_all
from .promql import query_range

DASHBOARD_DIR = Path(__file__).resolve().parent.parent / "dashboard"
_TEMPLATE = re.compile(r"\{(\w+)\}")


def _round(v, sig=4):
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return None
    if v == 0:
        return 0
    digits = sig - int(math.floor(math.log10(abs(v)))) - 1
    r = round(v, max(digits, 0))
    return int(r) if r == int(r) and abs(r) < 1e15 else r


def _label(template: str, labels: dict) -> str:
    return _TEMPLATE.sub(lambda m: labels.get(m.group(1), m.group(0)), template)


def panel_data(adapter, tsdb, start, end, step):
    panels = []
    for p in adapter.panels():
        series = []
        for q in p.queries:
            res = query_range(tsdb, q.expr, start, end, step)
            for s in res["series"]:
                series.append({
                    "label": _label(q.label, s["labels"]),
                    "labels": s["labels"],
                    "expr": q.expr,
                    "values": [_round(v) for v in s["values"]],
                })
        panels.append({
            "id": p.id, "title": p.title, "signal": p.signal, "unit": p.unit,
            "description": p.description, "y_max": p.y_max, "references": p.references,
            "series": series,
        })
    return panels


def topology_data(adapter, snapshots):
    if not snapshots:
        return None
    first = snapshots[0][1]
    groups = [{"id": g["id"], "label": g["label"], "section": g.get("section"),
               "cells": [c["id"] for c in g["cells"]]} for g in first["groups"]]
    value_keys = sorted({k for _, snap in snapshots for g in snap["groups"]
                         for c in g["cells"] for k in c["values"]})
    tags, tag_index = [], {}
    cats, cat_index = [], {}

    def intern(table, index, value):
        if value is None:
            return -1
        if value not in index:
            index[value] = len(table)
            table.append(value)
        return index[value]

    frames = []
    for t, snap in snapshots:
        frame = {"t": t, "status": [], "tag": [], "category": [],
                 "values": {k: [] for k in value_keys}}
        for g in snap["groups"]:
            frame["status"].append(g["status"])
            for c in g["cells"]:
                frame["tag"].append(intern(tags, tag_index, c.get("tag")))
                frame["category"].append(intern(cats, cat_index, c.get("category")))
                for k in value_keys:
                    frame["values"][k].append(_round(c["values"].get(k), 3))
        frames.append(frame)
    return {"layout": first["layout"], "meta": adapter.topology_meta(), "groups": groups,
            "tags": tags, "categories": cats, "frames": frames}


MAX_TRACES = 400
MAX_SPANS = 80


def _ms(v):
    return round(v, 3)


def _spread(items, n):
    """Up to n items, evenly spaced through the list (which is in time order)."""
    if len(items) <= n:
        return list(items)
    stride = len(items) / n
    return [items[int(i * stride)] for i in range(n)]


def trace_data(adapter, traces, max_traces=MAX_TRACES):
    """Bound the trace sample: every problem trace first, then evenly spaced
    good ones up to ``max_traces``. If there are more problem traces than
    that, keep an evenly spaced sample of them so every part of an incident
    stays represented. Times are rounded to the millisecond."""
    if not traces:
        return None
    meta = adapter.trace_meta()
    levels = {k: v.get("level", "good") for k, v in meta.get("statuses", {}).items()}
    is_problem = lambda tr: levels.get(tr["status"], "good" if tr["status"] == "ok" else "warning") != "good"
    problems = [tr for tr in traces if is_problem(tr)]
    good = [tr for tr in traces if not is_problem(tr)]
    keep = _spread(problems, max_traces)
    room = max_traces - len(keep)
    if room > 0 and good:
        keep += _spread(good, room)
    keep.sort(key=lambda tr: (tr["t"], tr["id"]))
    items = []
    for tr in keep:
        items.append({
            "id": tr["id"], "t": _ms(tr["t"]), "name": tr["name"], "status": tr["status"],
            "duration": _ms(max((s["start"] + s["duration"] for s in tr["spans"]), default=0)),
            "attrs": tr.get("attrs", {}),
            "spans": [{"id": s["id"], "parent": s.get("parent"), "name": s["name"], "kind": s["kind"],
                       "start": _ms(s["start"]), "duration": _ms(s["duration"]),
                       "status": s.get("status", "ok"), "attrs": s.get("attrs", {})}
                      for s in tr["spans"][:MAX_SPANS]],
        })
    return {"meta": meta, "sampled": len(traces), "problems": len(problems), "items": items}


def build_data(run, measured=None, step=60):
    adapter = run.adapter
    tsdb = run.tsdb
    start, end = run.start, run.end
    rules = adapter.alert_rules()
    return {
        "meta": {
            "adapter": adapter.name,
            "title": adapter.title,
            "tagline": adapter.tagline,
            "scenario": {"name": run.scenario.name, "description": run.scenario.description,
                         "duration_s": run.scenario.duration_s},
            "seed": run.seed,
            "scrape_interval_s": run.scrape_interval,
            "core_version": VERSION,
            "built": _dt.date.today().isoformat(),
            "start": start, "end": end, "step": step,
        },
        "stats": adapter.headline_stats(run),
        "measured": {"run": run.timing(), "tsdb": tsdb.stats(), **(measured or {})},
        "panels": panel_data(adapter, tsdb, start, end, step),
        "rules": [{"name": r.name, "expr": r.expr, "op": r.op, "threshold": r.threshold,
                   "for_s": r.for_s, "severity": r.severity, "summary": r.summary,
                   "panel": r.panel, "unit": r.unit} for r in rules],
        "alerts": [{**a, "peak": _round(a["peak"])} for a in evaluate_all(rules, tsdb, start, end, step)],
        "events": run.events,
        "topology": topology_data(adapter, run.snapshots),
        "traces": trace_data(adapter, run.traces),
    }


def build_site(run, out_dir, measured=None, step=60):
    out = Path(out_dir)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(DASHBOARD_DIR, out)
    data = build_data(run, measured, step)
    (out / "data.json").write_text(json.dumps(data, separators=(",", ":")))
    (out / ".nojekyll").write_text("")
    return out, data
