"""Results kept with a case study.

A build and what was solved on it live in the cache, by the hash of the text: a change of the
text and they are another build. What is worth keeping is saved here instead, inside the case
study, as a run: a folder `results/<run>/` with a `run.json` (which solver, when, on what) and
datasets, each a table in one file (Parquet, or CSV as another program left it). Opening the
case study again finds them as they were, whatever happened to the text since.

The datasets of a run of this solver:

    values             one row per interface, scenario, period and scope
    exchanges          what each exchange carries
    indicators         the indicators of the model, per scenario and period
    local indicators   those worked out processor by processor
    matrix <name>      each matrix the model asks for
    comparison         value by value against another run of the same case study, when there is one

A run brought from the old NIS keeps the files it wrote, under the same names where they mean
the same (values, exchanges).
"""
import csv
import json
import re
import shutil
import time
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from . import __version__, cases, store

RESULTS = "results"
RUN = "run.json"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.,()-]*\Z")
MAX_DISTINCT = 80
AGGREGATES = {"sum": "sum", "mean": "avg", "min": "min", "max": "max", "count": "count"}
OLD_FILES = {"flow_graph_solution.csv": "values", "flow_graph_solution_sankey.csv": "exchanges",
             "flow_graph_solution_edges.csv": "edges", "params.csv": "parameters"}
# What the charts take from a dataset when the user has said nothing: the column that is a
# path of processors, the amount, the two ends of what goes from one to another, the columns of
# which one value must be chosen for the amounts to add up, and the values chosen to begin with
HINTS = {
    "values": {"path": "processor", "value": "value", "single": ["scenario", "period", "scope"],
               "defaults": {"scope": "total"}},
    "exchanges": {"source": "provider", "target": "receiver", "value": "amount", "single": ["scenario", "period"]},
    "indicators": {"path": "indicator", "value": "value", "single": ["scenario", "period"]},
    "local indicators": {"path": "processor", "value": "value", "single": ["scenario", "period", "indicator"]},
    "comparison": {"path": "processor", "value": "new", "single": ["scenario", "period", "scope"]},
    "loop account": {"path": "line", "value": "value", "single": ["scenario", "period", "loop", "carrier"]},
    "outflows taken up": {"path": "processor", "value": "goes nowhere", "single": ["scenario", "period", "carrier"]},
}
OLD_HINTS = {
    "values": {"path": "Processor", "value": "Value", "single": ["Scenario", "Period", "Scope", "Conflict"],
               "defaults": {"Scope": "Total", "Conflict": "No"}},
    "exchanges": {"source": "OriginProcessor", "target": "DestinationProcessor", "value": "Quantity",
                  "single": ["Scenario", "Period"]},
    "edges": {"source": "source_processor", "target": "target_processor", "value": "Value",
              "single": ["Scenario", "Period", "Scope"]},
}


class SavedError(Exception):
    pass


def checked(name, what="name"):
    if not NAME.match(name or "") or ".." in name:
        raise SavedError(f"'{name}' is not a {what}: letters, digits, spaces and _ . , ( ) -")
    return name


def runs_folder(root, case_id):
    return cases.folder_of(root, case_id) / RESULTS


def run_folder(root, case_id, run):
    folder = runs_folder(root, case_id) / checked(run, "name of a run")
    if not (folder / RUN).is_file():
        raise KeyError(run)
    return folder


def dataset_file(folder, dataset):
    checked(dataset, "name of a dataset")
    for suffix in (".parquet", ".csv"):
        if (folder / (dataset + suffix)).is_file():
            return folder / (dataset + suffix)
    raise KeyError(dataset)


def relation(file):
    """A dataset as DuckDB reads it from its file."""
    con = duckdb.connect()
    path = "'" + str(file).replace("'", "''") + "'"      # a view takes no parameters
    if file.suffix == ".parquet":
        con.execute(f"CREATE VIEW d AS SELECT * FROM read_parquet({path})")
    else:
        con.execute(f"CREATE VIEW d AS SELECT * FROM read_csv_auto({path}, header = true, sample_size = -1)")
    return con


def write(folder, name, rows, columns=None):
    """Rows (dictionaries) as a dataset of a run. Nothing is written for no rows."""
    if not rows:
        return
    columns = columns or list(rows[0])
    table = pa.table({c: [r.get(c) for r in rows] for c in columns})
    pq.write_table(table, folder / f"{name}.parquet")


def listing(root, case_id):
    """The runs saved with a case study, the newest first, each with its datasets."""
    folder = runs_folder(root, case_id)
    found = []
    for said in sorted(folder.glob(f"*/{RUN}")) if folder.is_dir() else []:
        try:
            run = json.loads(said.read_text())
        except ValueError:
            continue
        run["name"] = said.parent.name
        run["datasets"] = sorted(p.stem for p in said.parent.iterdir() if p.suffix in (".parquet", ".csv"))
        run["layers"] = sorted(p.stem for p in said.parent.iterdir() if p.suffix == ".geojson")
        found.append(run)
    return sorted(found, key=lambda r: r.get("when", ""), reverse=True)


def free_name(root, case_id, wanted):
    folder = runs_folder(root, case_id)
    name, n = wanted, 2
    while (folder / name).exists():
        name, n = f"{wanted} ({n})", n + 1
    return name


# -- a run of this solver -------------------------------------------------------------

def save(root, case_id, name=None, scenarios=None, compare=True, build_id=None, model=None):
    """A run of the solver kept with a case study: the scenarios it solved, one or many, and
    what each gave.

    Without "build_id" the model of the case study is built as it is on disk and the scenarios
    asked (all, when none is) are solved here. With it, the run is one the solver has just made
    on that build, with whatever was chosen for it, and it is kept as it stands.
    """
    from .api import VARIABLES, database, said_by
    from .build import build
    from .solve import STATUS, solve
    case = cases.detail(root, case_id)
    if model:
        # One of the models of the case study, when it has several: the run is of that one
        if model not in [m["main"] for m in case["alternatives"]]:
            raise SavedError(f"'{model}' is not a model of this case study")
        case = {**case, "main": model, "main_path": f"{case_id}/{model}"}
    if build_id:
        directory = store.build_dir(build_id)
        if not build_id.isalnum() or not directory.exists():
            raise SavedError("Build not found; build the model again")
        meta = store.read_meta(directory)
        known = [s["name"] for s in meta["scenarios"]]
        names = [s for s in (scenarios or known) if s in known and (directory / "results" / f"{s}.json").exists()]
        if not names:
            raise SavedError("Nothing solved on this build for the scenarios asked")
        summaries = [json.loads((directory / "results" / f"{s}.json").read_text()) for s in names]
        result = {"build_id": build_id}
    else:
        if not case["main_path"]:
            raise SavedError("The case study has no model text")
        result = build(root / case["main_path"])
        if not result["build_id"]:
            errors = [i for i in result["issues"] if i["severity"] == "error"]
            raise SavedError(f"The model does not build: line {errors[0]['line']}: {errors[0]['message']}"
                             if errors else "The model does not build")
        directory = store.build_dir(result["build_id"])
        known = [s["name"] for s in result["meta"]["scenarios"]]
        names = [s for s in (scenarios or known) if s in known]
        summaries = [solve(directory, scenario) for scenario in names]

    stem = Path(case["main"]).stem
    name = checked(name, "name of a run") if name else free_name(
        root, case_id, (f"{stem} " if len(case["alternatives"]) > 1 else "") + time.strftime("%Y-%m-%d %H.%M"))
    folder = runs_folder(root, case_id) / name
    if folder.exists():
        raise SavedError(f"There is already a run '{name}'")
    folder.mkdir(parents=True)

    con = database(directory, "processors", "interfaces", "populations", "members", "carriers")
    con.execute(VARIABLES)
    said = said_by(directory)
    values, carried, indicators, local, matrices = [], [], [], [], {}
    judgements = []
    claimed, beyond, outside, unmet = [], [], [], []
    exchanges = {e["id"]: e for e in store.rows(store.read_table(directory, "exchanges"))}
    for scenario, summary in zip(names, summaries):
        con.register("r", store.read_table(directory / "results", scenario))
        cursor = con.execute(
            "SELECT CAST(r.period AS VARCHAR), CAST(r.scope AS VARCHAR), CAST(r.resolution AS VARCHAR), v.processor, "
            "v.interface, v.carrier, v.unit, v.role, v.direction, v.system, v.side, v.level, v.sphere, r.value, "
            "r.status, r.definition FROM r JOIN variables v ON v.var = r.var ORDER BY r.period, r.scope, v.var")
        for (period, scope, resolution, processor, interface, carrier, unit, role, direction, system, side, level,
             sphere, value, status, definition) in cursor.fetchall():
            how = said.get(definition, {})
            values.append({"scenario": scenario, "period": period, "scope": scope, "conflict": resolution,
                           "processor": processor, "interface": interface, "carrier": carrier, "unit": unit,
                           "role": role, "direction": direction, "system": system, "side": side, "level": level,
                           "sphere": sphere, "value": None if value != value else value, "status": STATUS[status],
                           "origin": how.get("origin", ""), "rule": how.get("rule", ""),
                           "observer": how.get("observer", "")})
        con.unregister("r")
        for r in store.rows(store.read_table(directory / "results", f"{scenario}.exchanges")):
            e = exchanges[r["exchange"]]
            carried.append({"scenario": scenario, "period": r["period"], "provider": e["provider_node"],
                            "provider_interface": e["provider_interface"], "receiver": e["receiver_node"],
                            "receiver_interface": e["receiver_interface"], "carrier": e["carrier"],
                            "kind": e["kind"], "amount": _number(r["amount"]), "share": _number(r["share"]),
                            "origin": _number(r["origin"])})
        for c in summary.get("claims", []):
            claimed.append({"scenario": scenario, "period": c["period"], "claim": c["name"], "words": c["words"],
                         "stakeholders": c["stakeholders"], "asserts": c["text"], "value": _number(c["value"]),
                         "target": _number(c["target"]), "unit": c["unit"], "verdict": c["verdict"],
                         "because": c.get("because") or "", "said in": c.get("origin") or "",
                         "change to turn (%)": _number(100 * c["change"]) if c.get("change") is not None else None})
        for a in summary.get("alarms", []):
            beyond.append({"scenario": scenario, "period": a.get("period", ""), "interface": a.get("interface", ""),
                           "op": a.get("op", ""), "limit": _number(a.get("limit")), "value": _number(a.get("value")),
                           "description": a.get("description", "")})
        for a in summary.get("unmet", []):
            unmet.append({"scenario": scenario, "period": a.get("period", ""), "exchange": a.get("exchange", ""),
                          "asked": _number(a.get("asked")), "least": _number(a.get("least")), "most": _number(a.get("most")),
                          "unit": a.get("unit", ""), "short by": _number(a.get("short")), "under by": _number(a.get("idle")),
                          "cut": "yes" if a.get("cut") else "", "note": a.get("note", "")})
        for a in summary.get("outside_scope", []):
            outside.append({"scenario": scenario, "period": a.get("period", ""), "what": a.get("where", ""),
                            "interface": a.get("interface", ""), "value": _number(a.get("value")),
                            "holds for": a.get("holds", ""), "unit": a.get("unit", ""),
                            "members": a.get("members"), "stated as": a.get("text", ""),
                            "file": a.get("file", ""), "line": a.get("line")})
        for i in summary.get("indicators", []):
            # Every judgement of it apart: a benchmark belongs to its stakeholders, and each has a say
            for j in i.get("benchmarks", []) or []:
                judgements.append({"scenario": scenario, "period": i.get("period", ""), "indicator": i.get("name", ""),
                                   "value": _number(i.get("value")), "unit": i.get("unit", ""),
                                   "benchmark": j.get("benchmark", ""), "point of view": j.get("group", ""),
                                   "category": j.get("category") or j.get("label", ""), "color": j.get("color") or "",
                                   "stakeholders": j.get("stakeholders") or "",
                                   "because": j.get("because") or "", "said in": j.get("origin") or "",
                                   # What the judgement rests on: the nearest threshold and what lies beyond it
                                   "nearest threshold": _number((j.get("edge") or {}).get("threshold")),
                                   "change to cross it (%)": _number(100 * j["edge"]["change"]) if j.get("edge") else None,
                                   "would turn": (j.get("edge") or {}).get("turns", ""),
                                   "turning color": (j.get("edge") or {}).get("color", "")})
            indicators.append({"scenario": scenario, "period": i.get("period", ""), "indicator": i.get("name", ""),
                               "kind": "measure" if i.get("measure") else "indicator",
                               "value": _number(i.get("value")), "unit": i.get("unit", ""),
                               "category": ", ".join(j.get("category") or j.get("label", "")
                                                     for j in i.get("benchmarks", []) or []),
                               "color": next((j.get("color") for j in i.get("benchmarks", []) or [] if j.get("color")), ""),
                               "stakeholders": "; ".join(dict.fromkeys(
                                   j.get("stakeholders") for j in i.get("benchmarks", []) or [] if j.get("stakeholders"))),
                               "description": i.get("description", "")})
        for r in store.rows(store.read_table(directory / "results", f"{scenario}.local")):
            local.append({"scenario": scenario, **{k: r[k] for k in ("period", "processor", "indicator")},
                          "value": _number(r["value"]), "unit": r["unit"], "category": r["category"],
                          "color": r.get("color") or "", "stakeholders": r.get("stakeholders") or ""})
        asked = directory / "results" / f"{scenario}.matrices.json"
        for m in json.loads(asked.read_text()) if asked.exists() else []:
            for line in m["rows"]:
                matrices.setdefault(m["name"], []).append(
                    {"scenario": scenario, "period": m["period"], "processor": line["processor"],
                     **{c: v if isinstance(v, str) else _number(v) for c, v in zip(m["columns"], line["values"])}})
    for rows_ in matrices.values():
        # A column with words in it (something said of the processors) is of words all through
        for c in {k for r in rows_ for k, v in r.items() if isinstance(v, str)} - {"scenario", "period", "processor"}:
            for r in rows_:
                r[c] = None if r.get(c) is None else str(r[c])
    # The datasets the model prepares (its queries), as they were for this run: a reference
    # for what the processors and their values were made from
    prepared = []
    for q in store.rows(store.read_table(directory, "queries")):
        table = store.read_table(directory, f"query_{q['id']}")
        if table is not None and len(table):
            safe = "dataset " + re.sub(r"[^A-Za-z0-9 _-]", "_", q["name"])
            pq.write_table(table, folder / f"{safe}.parquet")
            prepared.append(safe)
    # Whose judgement each benchmark is, and the colour of each of its categories
    judging = [{"benchmark": b["benchmark"], "point of view": b["group"], "stakeholders": b.get("stakeholders") or "",
                "range": f"{b['left']}{b['low']:g}, {b['high']:g}{b['right']}", "unit": b["unit"],
                "category": b["category"], "label": b["label"], "color": b.get("color") or ""}
               for b in store.rows(store.read_table(directory, "benchmarks"))]
    write(folder, "benchmarks", judging)
    layers = geolayers(directory, folder, values)
    write(folder, "values", values)
    write(folder, "exchanges", carried)
    # The model as compiled: what the specification became and was sent to be solved. It is a
    # result of the run, not a part of the specification
    compiled, sizes = [], {}
    try:
        from . import problem
        for scenario in names:
            for period in store.read_meta(directory).get("periods") or [""]:
                found = problem.view(directory, scenario, period)
                sizes.setdefault("specified", found["counts"]["specified"])
                sizes.setdefault("compiled", found["counts"]["variables"])
                sizes.setdefault("relations", found["counts"]["relations"])
                sizes.setdefault("populations", [{"name": p["name"], "members": p["members"]} for p in found["populations"]])
                sizes.setdefault("expanded", found["expanded"])
                of = {v["id"]: v for v in found["variables"]}
                for r in found["relations"]:
                    v = of.get(r["target"])
                    if v is None:
                        continue
                    if not r["linear"]:
                        gives = "not linear: " + ", ".join(of[x]["name"] for x in r["reads"] if x in of)
                    elif len(r["terms"]) > 6:
                        gives = f"{r['const']:g} + {len(r['terms'])} terms" if r["const"] else f"sum of {len(r['terms'])} terms"
                    else:
                        gives = " + ".join(([f"{r['const']:g}"] if r["const"] or not r["terms"] else [])
                                           + [f"{c:g} × {of[x]['name']}" if c != 1 else of[x]["name"]
                                              for x, c in r["terms"] if x in of])
                    compiled.append({"scenario": scenario, "period": period, "processor": v["processor"],
                                     "interface": v["interface"], "carrier": v["carrier"], "unit": v["unit"],
                                     "made from": v.get("population", "written in the model"), "is": gives,
                                     "origin": r["origin"], "rule": r["rule"], "observer": r["observer"],
                                     "implied": r["implied"], "statement": r["text"],
                                     "file": r["file"] or case["main"], "line": r["line"]})
    except (ValueError, KeyError, OSError):
        compiled = []
    write(folder, "compiled model", compiled)
    # The loops of the model, each with its account, and how far what processors give is taken up
    accounts, outflows = [], []
    try:
        from . import loops
        for scenario in names:
            for period in store.read_meta(directory).get("periods") or [""]:
                found = loops.account(directory, scenario, period)
                accounts += [{"scenario": scenario, "period": period, **r} for r in found["rows"]]
                outflows += [{"scenario": scenario, "period": period, **r} for r in found["outflows"]]
    except (ValueError, KeyError, OSError):
        accounts, outflows = [], []
    write(folder, "loop account", accounts)
    write(folder, "outflows taken up", outflows)
    write(folder, "indicators", indicators)
    write(folder, "judgements", judgements)
    write(folder, "claims", claimed)
    write(folder, "limits gone beyond", beyond)
    write(folder, "outside scope", outside)
    write(folder, "commitments not met", unmet)
    # What is said in words is the same in every scenario: kept once
    words = summaries[0] if summaries else {}
    write(folder, "framing", [{"question": f["question"], "by": f["by"], "for": f["for"],
                               "after": f.get("after", ""), "why it was written again": f.get("after_why", ""),
                               "left out": "; ".join(x["what"] + (f" ({x['why']})" if x["why"] else "") for x in f["left_out"]),
                               "file": f["file"]} for f in words.get("framing", [])])
    write(folder, "not heard", [{"stakeholder": s["stakeholder"], "who": s["description"], "why": s["why"]}
                                for s in words.get("absent", [])])
    write(folder, "objections", [{"objection": o["name"], "stakeholders": o["stakeholders"], "to": o["to"] or "the model",
                                  "words": o["words"], "said in": o["from"]} for o in words.get("objections", [])])
    write(folder, "local indicators", local)
    hints = dict(HINTS)
    hints.update({name: {} for name in prepared})
    for matrix, rows in matrices.items():
        safe = "matrix " + re.sub(r"[^A-Za-z0-9 _-]", "_", matrix)
        write(folder, safe, rows)
        numbers = [c for c in rows[0] if c not in ("scenario", "period", "processor")]
        hints[safe] = {"path": "processor", "value": numbers[0] if numbers else "", "single": ["scenario", "period"]}
    run = {"format": "nis-run", "version": 1, "solver": f"nexus_core {__version__}", "kind": "nexus_core",
           "when": time.strftime("%Y-%m-%d %H:%M:%S"), "build": result["build_id"], "scenarios": names,
           "model": case["main"], "hints": hints, "layers": layers, "compiled": sizes,
           # What the solver was told for each scenario of the run
           "policy": {s["scenario"]: s.get("policy", {}) for s in summaries},
           "samples": max((s.get("samples", {}).get("asked", 0) for s in summaries), default=0),
           "status": {k: sum(s["status"].get(k, 0) for s in summaries)
                      for k in ("determined", "multiply determined", "undetermined", "conflict")},
           "note": ""}
    if compare:
        other = next((r for r in listing(root, case_id)
                      if r.get("kind") == "nexinfosys" and "values" in r["datasets"]), None)
        if other is not None:
            from .workbook import against
            rows = against(dataset_file(runs_folder(root, case_id) / other["name"], "values"), directory)
            write(folder, "comparison", rows)
            counts = {}
            for r in rows:
                counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
            run["comparison"] = {"with": other["name"], "values": len(rows), **counts}
    (folder / RUN).write_text(json.dumps(run, indent=1) + "\n")
    return {**run, "name": name}


def geolayers(directory, folder, values):
    """The maps the model asks for, each written as a GeoJSON file of the run: a shape for each
    processor its source has one for, scenario and period, with the values of its interfaces.
    Returns their names."""
    from . import tables
    from .solve import selected
    asked = store.read_table(directory, "geolayers")
    sources = {s["name"]: s for s in store.rows(store.read_table(directory, "sources"))}
    by_processor = {}
    for v in values:
        if v["scope"] == "total" and v["conflict"] != "dismissed" and v["value"] is not None:
            by_processor.setdefault(v["processor"], {}).setdefault((v["scenario"], v["period"]), {})[v["interface"]] = v["value"]
    written = []
    for g in store.rows(asked) if asked is not None else []:
        source = sources.get(g["source"])
        if not source or not source["path"] or not Path(source["path"]).exists():
            continue
        try:
            table = tables.read(source["path"], source["sheet"] or None).to_pylist()
        except tables.TableError:
            continue
        chosen = set(selected(g["selector"], list(by_processor)))
        columns = [c for c in g["columns"].split(", ") if c]
        # A shape is of the processor its key names, by its whole path or by its own name
        by_name = {}
        for path in chosen:
            by_name.setdefault(path, path)
            by_name.setdefault(path.split(".")[-1], path)
        features = []
        for row in table:
            path = by_name.get(str(row.get(g["key"])))
            if path is None or not row.get(tables.GEOMETRY):
                continue
            for (scenario, period), told in sorted(by_processor[path].items()):
                kept = {k: v for k, v in told.items() if not columns or k in columns}
                features.append({"type": "Feature", "geometry": json.loads(row[tables.GEOMETRY]),
                                 "properties": {"processor": path, "scenario": scenario, "period": period, **kept}})
        safe = re.sub(r"[^A-Za-z0-9 _-]", "_", g["name"])
        (folder / f"{safe}.geojson").write_text(json.dumps(
            {"type": "FeatureCollection", "name": g["name"], "description": g["description"], "features": features}))
        written.append(safe)
    return written


def layer(root, case_id, run, name):
    """A map of a run, as the GeoJSON it was written as."""
    file = run_folder(root, case_id, run) / (checked(name, "name of a map") + ".geojson")
    if not file.is_file():
        raise KeyError(name)
    return json.loads(file.read_text())


def _number(value):
    return None if value is None or isinstance(value, str) or value != value else float(value)


def keep_old(root, case_id, source, name="old NIS", note=""):
    """What the old NIS wrote for a workbook, kept as a run of the case study made from it."""
    source = Path(source)
    folder = runs_folder(root, case_id) / checked(name, "name of a run")
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    kept = []
    for file, dataset in OLD_FILES.items():
        if (source / file).is_file() and (source / file).stat().st_size:
            shutil.copy2(source / file, folder / f"{dataset}.csv")
            kept.append(dataset)
    issues = (source / "issues.txt").read_text(errors="replace").strip() if (source / "issues.txt").is_file() else ""
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(source.stat().st_mtime))
    run = {"format": "nis-run", "version": 1, "solver": "nis-backend (nexinfosys), as it is in this repository",
           "kind": "nexinfosys", "when": when, "scenarios": [], "hints": {k: v for k, v in OLD_HINTS.items() if k in kept},
           "note": note, "issues": issues[:20000]}
    (folder / RUN).write_text(json.dumps(run, indent=1) + "\n")
    return kept


LIGHTS = {"green": "accepts", "amber": "tolerates", "yellow": "tolerates", "orange": "tolerates", "red": "rejects"}
ORDER = {"rejects": 3, "tolerates": 2, "accepts": 1, "": 0}


NEAR = 10.0     # a judgement within this many percent of a threshold is told as close to it


def _close(change, turns):
    """In words, a change that would turn a judgement; "" when it is not close."""
    if change is None or change != change or abs(change) > NEAR:
        return ""
    how = f"{abs(change):.0f}%" if abs(change) >= 1 else "less than 1%"
    return f"{turns} if {how} {'higher' if change > 0 else 'lower'}"


def accepted(columns, said, missing=None):
    """Who accepts which way. Stakeholders frame indicators with traffic lights: each benchmark is
    theirs, and its colour for a value is their word on it. Green is accepted, amber tolerated, red
    rejected; a claim of theirs that does not hold is rejected too. Nothing is weighed or added up:
    a way is accepted by a stakeholder when none of their lights is red, and by all when that is so
    for every one of them. "said" has, for each column, (stakeholders, colour, what) of each word.

    When no way is accepted by all, it says who stands in the way of whom: two stakeholders each of
    whom accepts some way, but none in common; or one who accepts none.
    """
    missing = missing or [{} for _ in columns]
    people = sorted({s for words in said for names, *_ in words for s in names})
    rows = []
    for person in people:
        cells = []
        for words in said:
            heard = [(LIGHTS.get(colour, ""), what, (near or [""])[0]) for names, colour, what, *near in words
                     if person in names]
            mine = [(v, w) for v, w, _ in heard]
            worst = max((v for v, _ in mine), key=lambda v: ORDER[v], default="")
            cells.append({"verdict": worst or ("not said" if mine else ""),
                          "rejects": [w for v, w in mine if v == "rejects"],
                          "tolerates": [w for v, w in mine if v == "tolerates"],
                          # Words of theirs that a small change of the value would turn
                          "near": [f"{w}: {n}" for _, w, n in heard if n]})
        rows.append({"stakeholder": person, "cells": cells})
    overall = []
    for at in range(len(columns)):
        verdicts = [r["cells"][at]["verdict"] for r in rows]
        against = [r["stakeholder"] for r in rows if r["cells"][at]["verdict"] == "rejects"]
        overall.append({"verdict": "rejected" if against else "tolerated" if "tolerates" in verdicts
                        else "accepted" if "accepts" in verdicts else "not judged", "by": against})
    fine = lambda r: {at for at, c in enumerate(r["cells"]) if c["verdict"] in ("accepts", "tolerates")}
    clashes = []
    if rows and columns and not any(o["verdict"] in ("accepted", "tolerated") for o in overall):
        for r in rows:
            if not fine(r) and any(c["verdict"] == "rejects" for c in r["cells"]):
                clashes.append({"between": [r["stakeholder"]], "why": "accepts none of these ways",
                                "over": sorted({w for c in r["cells"] for w in c["rejects"]})})
        for i, a in enumerate(rows):
            for b in rows[i + 1:]:
                if fine(a) and fine(b) and not fine(a) & fine(b):
                    clashes.append({"between": [a["stakeholder"], b["stakeholder"]],
                                    "why": "each accepts some way, but none in common",
                                    "over": sorted({w for r in (a, b) for c in r["cells"] for w in c["rejects"]})})
        if not clashes and len(rows) > 2:
            clashes.append({"between": [r["stakeholder"] for r in rows if fine(r)],
                            "why": "any two of them have a way in common, but no way suits them all",
                            "over": sorted({w for r in rows for c in r["cells"] for w in c["rejects"]})})
    # Those with a stake who were not heard: an empty place in every way, never an acceptance
    for at, unheard in enumerate(missing):
        overall[at]["not heard"] = sorted(unheard)
    for person in sorted({p for unheard in missing for p in unheard} - set(people)):
        rows.append({"stakeholder": person, "absent": True,
                     "cells": [{"verdict": "not heard" if person in unheard else "", "rejects": [], "tolerates": [],
                                "near": [], "why": unheard.get(person, "")} for unheard in missing]})
    return {"stakeholders": rows, "overall": overall, "clashes": clashes}


def _names(text):
    return [n.strip().strip('"') for n in re.split(r"[;,]", text or "") if n.strip().strip('"')]


def compared(root, case_id, runs=None):
    """Runs of a case study side by side: a column for each run and scenario, a row for each
    claim, measure and indicator they have by the same name. With no runs named, the newest
    run of each model of the case study."""
    listed = listing(root, case_id)
    if runs:
        chosen = [r for name in runs for r in listed if r["name"] == name]
    else:
        newest = {}
        for r in listed:                        # the newest first
            if r.get("kind") == "nexus_core":
                newest.setdefault(r.get("model", ""), r)
        chosen = sorted(newest.values(), key=lambda r: r.get("model", ""))
    columns, rows, order = [], {}, []
    said = []                    # for each column: (stakeholders, colour, what) of every word on it
    missing = []                 # for each column: the stakeholders not heard, each with why

    def table(run, dataset):
        try:
            return relation(dataset_file(runs_folder(root, case_id) / run["name"], dataset)).execute(
                "SELECT * FROM d").to_arrow_table().to_pylist()
        except KeyError:
            return []

    def cell(kind, name, unit, at, value):
        key = (kind, name)
        if key not in rows:
            rows[key] = {"kind": kind, "name": name, "unit": unit, "cells": {}}
            order.append(key)
        rows[key]["cells"][at] = value

    for run in chosen:
        told = {"claims": table(run, "claims"), "indicators": table(run, "indicators"),
                "beyond": table(run, "limits gone beyond"), "judgements": table(run, "judgements"),
                "outside": table(run, "outside scope"), "unmet": table(run, "commitments not met")}
        unheard = {r["stakeholder"]: r.get("why") or "" for r in table(run, "not heard")}
        against = [(_names(r["stakeholders"]), "red", "objection: " + r["words"]) for r in table(run, "objections")]
        framed = table(run, "framing")
        seen = sorted({(r["scenario"], r["period"]) for part in told.values() for r in part}) or \
            [(s, "") for s in run.get("scenarios") or [""]]
        for scenario, period in seen:
            at = len(columns)
            columns.append({"run": run["name"], "model": Path(run.get("model") or "").stem, "scenario": scenario,
                            "period": period, "when": run.get("when", ""), "framing": framed})
            missing.append(unheard)
            here = lambda part: [r for r in told[part] if (r["scenario"], r["period"]) == (scenario, period)]
            # A run kept before judgements were: the one colour its indicators have
            words = [(_names(r["stakeholders"]), r.get("color") or "", r["indicator"],
                      _close(r.get("change to cross it (%)"), r.get("would turn") or ""))
                     for r in (here("judgements") if told["judgements"] else here("indicators")) if r.get("stakeholders")]
            words += [(_names(r["stakeholders"]), {"holds": "green", "does not hold": "red"}.get(r["verdict"], ""),
                       r["claim"], _close(r.get("change to turn (%)"),
                                          "holds" if r["verdict"] == "does not hold" else "does not hold"))
                      for r in here("claims") if r.get("stakeholders")]
            said.append(words + against)
            for r in here("claims"):
                cell("claim", r["claim"], r["unit"], at, {
                    "value": _clean(r["value"]), "verdict": r["verdict"], "words": r["words"], "asserts": r["asserts"],
                    "stakeholders": r["stakeholders"]})
            for r in here("indicators"):
                cell(r.get("kind") or "indicator", r["indicator"], r["unit"], at, {
                    "value": _clean(r["value"]), "category": r.get("category") or "", "color": r.get("color") or "",
                    "stakeholders": r.get("stakeholders") or "", "description": r.get("description") or ""})
            cell("limits", "Limits gone beyond", "", at, {"value": len(here("beyond")),
                                                           "which": "; ".join(r["interface"] for r in here("beyond"))[:300]})
            if told["unmet"]:
                cell("commitments", "Commitments not met", "", at, {"value": len(here("unmet")), "which": "; ".join(
                    f"{r['exchange']} short by {r['short by']:g} {r['unit']}" if r.get("short by") else
                    f"{r['exchange']} under by {r['under by']:g} {r['unit']}" for r in here("unmet"))[:300]})
            if told["outside"]:
                cell("scope", "Outside scope", "", at, {"value": len(here("outside")), "which": "; ".join(
                    f"{r['what']} {r['interface']}".strip() for r in here("outside"))[:300]})
    rank = {"claim": 0, "measure": 1, "indicator": 2, "limits": 3, "commitments": 4, "scope": 5}
    found = sorted((rows[k] for k in order), key=lambda r: rank.get(r["kind"], 9))
    for r in found:
        r["cells"] = [r["cells"].get(at) for at in range(len(columns))]
    return {"columns": columns, "rows": found, "accepted": accepted(columns, said, missing), "runs": [{"name": r["name"], "model": Path(r.get("model") or "").stem,
                                                           "when": r.get("when", ""), "kind": r.get("kind", "")} for r in listed]}


def discard(root, case_id, run):
    return cases.discard(root, run_folder(root, case_id, run))


# -- reading a dataset ------------------------------------------------------------------

def _columns(con):
    return [(r[0], r[1]) for r in con.execute("DESCRIBE d").fetchall()]


def _quoted(name, columns):
    if name not in [c for c, _ in columns]:
        raise SavedError(f"The dataset has no column '{name}'")
    return '"' + name.replace('"', '""') + '"'


def _where(filters, columns):
    """`filters`: column -> a value, or a list of values, as text. Returns (SQL, arguments)."""
    parts, arguments = [], []
    for column, wanted in (filters or {}).items():
        wanted = wanted if isinstance(wanted, list) else [wanted]
        if not wanted:
            continue
        parts.append(f"coalesce(CAST({_quoted(column, columns)} AS VARCHAR), '') IN ({', '.join('?' * len(wanted))})")
        arguments += [str(w) for w in wanted]
    return (" WHERE " + " AND ".join(parts) if parts else ""), arguments


def _clean(value):
    if isinstance(value, float):
        return None if value != value or value in (float("inf"), float("-inf")) else value
    if value is None or isinstance(value, (int, str, bool)):
        return value
    return str(value)


def describe(root, case_id, run, dataset):
    """The columns of a dataset; of each one that has few different values, which they are."""
    file = dataset_file(run_folder(root, case_id, run), dataset)
    con = relation(file)
    columns = _columns(con)
    total = con.execute("SELECT count(*) FROM d").fetchone()[0]
    found = []
    for name, kind in columns:
        q = _quoted(name, columns)
        number = any(k in kind.upper() for k in ("INT", "DOUBLE", "FLOAT", "DECIMAL"))
        distinct = con.execute(f"SELECT count(DISTINCT {q}) FROM d").fetchone()[0]
        values = None
        if distinct <= MAX_DISTINCT:
            values = [r[0] for r in con.execute(
                f"SELECT DISTINCT coalesce(CAST({q} AS VARCHAR), '') AS v FROM d ORDER BY v").fetchall()]
        found.append({"name": name, "type": "number" if number else "text", "distinct": distinct, "values": values})
    said = json.loads((file.parent / RUN).read_text()).get("hints", {}).get(dataset, {})
    return {"dataset": dataset, "rows": total, "columns": found, "hints": said}


def rows(root, case_id, run, dataset, offset=0, limit=200, sort="", descending=False, filters=None):
    con = relation(dataset_file(run_folder(root, case_id, run), dataset))
    columns = _columns(con)
    where, arguments = _where(filters, columns)
    total = con.execute(f"SELECT count(*) FROM d{where}", arguments).fetchone()[0]
    order = f" ORDER BY {_quoted(sort, columns)} {'DESC' if descending else 'ASC'} NULLS LAST" if sort else ""
    found = con.execute(f"SELECT * FROM d{where}{order} LIMIT ? OFFSET ?", arguments + [limit, offset]).fetchall()
    return {"columns": [c for c, _ in columns], "total": total, "offset": offset,
            "rows": [[_clean(v) for v in row] for row in found]}


def grouped(root, case_id, run, dataset, by, value="", aggregate="sum", filters=None, limit=20000):
    """The dataset added up by some of its columns: what a pivot table or a chart is drawn from."""
    if aggregate not in AGGREGATES:
        raise SavedError(f"'{aggregate}' is not one of: {', '.join(AGGREGATES)}")
    con = relation(dataset_file(run_folder(root, case_id, run), dataset))
    columns = _columns(con)
    keys = [_quoted(c, columns) for c in by]
    if not keys:
        raise SavedError("Nothing to group by")
    where, arguments = _where(filters, columns)
    what = "count(*)" if aggregate == "count" or not value else \
        f"{AGGREGATES[aggregate]}(TRY_CAST({_quoted(value, columns)} AS DOUBLE))"
    listed = ", ".join(f"coalesce(CAST({k} AS VARCHAR), '')" for k in keys)
    found = con.execute(f"SELECT {listed}, {what} FROM d{where} GROUP BY {listed} ORDER BY {listed} LIMIT ?",
                        arguments + [limit + 1]).fetchall()
    return {"by": by, "value": value, "aggregate": aggregate, "truncated": len(found) > limit,
            "rows": [[_clean(v) for v in row] for row in found[:limit]]}


def as_csv(root, case_id, run, dataset, filters=None):
    con = relation(dataset_file(run_folder(root, case_id, run), dataset))
    columns = _columns(con)
    where, arguments = _where(filters, columns)
    import io
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow([c for c, _ in columns])
    writer.writerows(con.execute(f"SELECT * FROM d{where}", arguments).fetchall())
    return out.getvalue()
