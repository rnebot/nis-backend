"""The problem view: a whole model as variables, relations and bounds.

The reference solver works a model by propagation: it takes what is stated, computes what
follows, and stops where nothing more follows. Other methods (a search for the states that
are possible, ranges, sharing, equilibrium) need the model said another way: everything that
holds, at once. This module says it that way, once, for any engine to read.

It is of the whole model, in one scenario and one period. A selection does not cut it: a
selection is what an answer is read of.

    variables   one per interface written one by one: processor.interface, carrier, unit
    relations   target = const + sum of coef * variable, one per definition of the model:
                what is observed (target = number), and what follows (a sum of parts, a
                scale, an exchange). Each carries the line of the model it comes from.
    bounds      the limits of the model: variable <= number, variable >= number
    claims      what stakeholders claim of indicators; said, not turned into relations

Things to know when reading it:

  - In the reference solver, several definitions of one variable are alternatives ranked by
    a policy; the ones not taken are dismissed. Here they are all relations, and all are
    meant to hold. Where two disagree there is no state at all: that is a finding, not a
    fault of the view. `origin`, `observer` and `rank` let an engine leave some out.
  - A relation marked `implied` says again, backwards, what another says (what an exchange
    delivers, told back to who gave it). It adds nothing and can be left out.
  - A relation that is not linear is told by the variables it reads and its text; it is not
    written in the LP file.
  - The view is of the model as compiled, not as specified. A model may say one processor and
    tie it to a table; what is solved are the thousand processors the table makes of it. Those
    members are written out here one by one, each with its variables and relations, because
    that is the problem another tool has to be given. Beyond MOST variables they are counted
    and left out, with the sums that reach into them, and the view says so.

`check` sets the solution of the reference solver against the view: every linear relation
whose variables are all known either holds, or is one the solver dismissed, or is a sum the
solver made of the parts known at the time ("missing zero") and marked as partial, of which a
part became known afterwards. Such a sum is where a whole and its part depend on each other:
propagation cannot settle it, and it is listed. Anything else would be a fault in the view or
in the solver.
"""
import json
import re

import numpy as np

from . import expressions as ex
from . import store
from .solve import SUMS, Problem, part
from .store import EXPLICIT

TOLERANCE = 1e-6
MOST = 500_000          # variables written out one by one; a larger model is told by its counts


def _parameters(directory, scenario):
    overrides = {s["parameter"]: s["expr"] for s in store.rows(store.read_table(directory, "scenarios"))
                 if s["scenario"] == scenario}
    return ex.parameter_values(store.rows(store.read_table(directory, "parameters")), overrides)


def view(directory, scenario="base", period=None, expand=True):
    """The whole model as variables, relations and bounds, in one scenario and one period.
    With "expand", the members of populations are written out one by one: the compiled model."""
    meta = store.read_meta(directory)
    periods = meta.get("periods") or [""]
    period = periods[0] if period is None else period
    if period not in periods:
        raise ValueError(f"The model has no period '{period}'")
    if scenario not in [s["name"] for s in meta["scenarios"]]:
        raise ValueError(f"The model has no scenario '{scenario}'")
    parameters = _parameters(directory, scenario)
    problem = Problem(directory, parameters, scenario, period)
    problem.assemble()
    definitions = {d["id"]: d for d in store.rows(store.read_table(directory, "definitions"))}
    processors = {p["id"]: p for p in store.rows(store.read_table(directory, "processors"))}

    variables = []
    for i in store.rows(store.read_table(directory, "interfaces")):
        owner = processors.get(i["processor_id"])
        if i["var"] is None or i["var"] < 0 or i["var"] >= problem.n_explicit or owner is None or owner["archetype"]:
            continue
        variables.append({"id": int(i["var"]), "name": f"{owner['path']}.{i['name']}", "processor": owner["path"],
                          "interface": i["name"], "carrier": i["carrier"], "role": i["role"], "direction": i["direction"],
                          "unit": i["unit"], "line": i["line"], "file": owner["file"]})
    variables.sort(key=lambda v: v["id"])
    # The compiled model: every member of a population is a processor of its own
    populations = store.rows(store.read_table(directory, "populations"))
    feeds = store.rows(store.read_table(directory, "feeds"))
    expand = expand and problem.n_vars <= MOST
    specified = len(variables)
    if expand and populations:
        local = {}
        for i in store.rows(store.read_table(directory, "interfaces")):
            local[(i["processor_id"], i["local"])] = i
        named = {}
        for m in store.rows(store.read_table(directory, "members")):
            named[(m["population_id"], m["idx"])] = m["name"]
        for p in populations:
            for member in range(p["size"]):
                path = f"{p['node'] or p['name']}.{named.get((p['id'], member), member)}"
                for idx in range(p["n_interfaces"]):
                    i = local.get((p["archetype_id"], idx))
                    if i is None:
                        continue
                    variables.append({"id": p["var_base"] + member * p["n_interfaces"] + idx, "name": f"{path}.{i['name']}",
                                      "processor": path, "interface": i["name"], "carrier": i["carrier"], "role": i["role"],
                                      "direction": i["direction"], "unit": i["unit"], "line": p["line"], "file": p["file"],
                                      "population": p["name"]})
    known = {v["id"] for v in variables}
    written = {v["id"]: v for v in variables}
    for at, feed in enumerate(feeds):        # what a table feeds is observed, as a number written in the model is
        definitions[problem.n_definitions + at] = {
            "origin": "observed", "rule": "", "observer": feed["observer"], "text": feed["text"],
            "line": feed["line"], "file": feed["file"]}

    def told(def_id, target, **more):
        d = definitions[int(def_id)]
        return {"id": int(def_id), "target": int(target), "origin": d["origin"], "rule": d["rule"], "observer": d["observer"],
                "rank": int(problem.rank_of[def_id]), "sum": d["rule"] in SUMS, "text": d["text"],
                # What the model does not write in a line of its own (a whole as the sum of its parts)
                # is traced to where its variable is written
                "line": d["line"] or written.get(int(target), {}).get("line", 0),
                "file": d["file"] if d["line"] else written.get(int(target), {}).get("file", d["file"]), **more}

    relations, left_out = [], []
    a = problem.a.tocsr()
    for row in range(len(problem.e_tgt)):
        lo, hi = a.indptr[row], a.indptr[row + 1]
        relations.append(told(problem.e_def[row], problem.e_tgt[row], linear=True, const=float(problem.e_b[row]),
                              terms=[[int(c), float(v)] for c, v in zip(a.indices[lo:hi], a.data[lo:hi])],
                              implied=bool(problem.e_quiet[row])))
    def every(pop, idx):
        """The variables of one interface over all the members of a population."""
        p = populations[pop]
        return [p["var_base"] + m * p["n_interfaces"] + idx for m in range(p["size"])]

    for row in problem.sums:
        if row.tree is not None:
            reads = [int(ref[1]) for ref in row.needs if ref[0] == EXPLICIT]
            if len(reads) == len(row.needs):
                relations.append(told(row.id, row.target[1], linear=False, reads=reads, implied=False))
                continue
        elif expand:
            # A sum over a population: every member is a term of it
            terms = []
            for ref, coef in row.terms:
                terms += [[int(v), float(coef)] for v in ([ref[1]] if ref[0] == EXPLICIT else every(*ref))]
            relations.append(told(row.id, row.target[1], linear=True, const=float(row.const), terms=terms, implied=False))
            continue
        left_out.append({"id": int(row.id), "why": "It reaches into a population", "text": definitions[row.id]["text"],
                         "line": definitions[row.id]["line"], "file": definitions[row.id]["file"]})
    members = 0
    for pop, groups in problem.member.items():
        p = populations[pop]
        size, n, base = p["size"], p["n_interfaces"], p["var_base"]
        for idx, rows in groups.items():
            for row in rows:
                if not expand:
                    members += 1
                    continue
                absent = np.asarray(row.done[:size], dtype=bool)        # members a table has no value for
                if row.tree is not None:
                    for m in np.flatnonzero(~absent):
                        reads = [int(ref[1]) if ref[0] == EXPLICIT else int(base + m * n + ref[1]) for ref in row.needs]
                        relations.append(told(row.id, base + m * n + idx, linear=False, reads=reads, implied=False, member=int(m)))
                    continue
                const = np.broadcast_to(np.asarray(part(row.const, 0, size), dtype=float), (size,))
                coefs = [(ref, np.broadcast_to(np.asarray(part(c, 0, size), dtype=float), (size,))) for ref, c in row.terms]
                for m in np.flatnonzero(~absent):
                    terms = [[int(ref[1]) if ref[0] == EXPLICIT else int(base + m * n + ref[1]), float(c[m])] for ref, c in coefs]
                    relations.append(told(row.id, base + m * n + idx, linear=True, const=float(const[m]), terms=terms,
                                          implied=False, member=int(m)))
    relations.sort(key=lambda r: (r["id"], r.get("member", -1)))

    bounds = []
    for r in store.rows(store.read_table(directory, "limits")):
        if r["period"] not in ("", period):
            continue
        if r["tgt_pop"] != EXPLICIT and expand:
            targets = every(r["tgt_pop"], r["tgt_idx"])
        elif r["tgt_pop"] == EXPLICIT and r["tgt_idx"] in known:
            targets = [r["tgt_idx"]]
        else:
            left_out.append({"id": None, "why": "A limit on the members of a population", "text": r["text"],
                             "line": r["line"], "file": r["file"]})
            continue
        try:
            def only_parameters(k, v):
                if k != "param":
                    raise ValueError
                return parameters[v]
            value = float(ex.evaluate(json.loads(r["expr"]), only_parameters)) * r["factor"]
        except (ValueError, TypeError, ZeroDivisionError, KeyError):
            left_out.append({"id": None, "why": "A limit that is not a number known beforehand", "text": r["text"],
                             "line": r["line"], "file": r["file"]})
            continue
        if np.isfinite(value):
            bounds += [{"id": int(r["id"]), "variable": int(target), "op": r["op"], "value": value, "unit": r["unit"],
                        "text": r["text"], "description": r["description"], "line": r["line"], "file": r["file"]}
                       for target in targets]

    stated = store.read_table(directory, "claims")
    claims = [{"name": c["name"], "words": c["words"], "stakeholders": c["stakeholders"], "text": c["text"],
               "line": c["line"], "file": c["file"]}
              for c in (store.rows(stated) if stated is not None else []) if c["period"] in ("", period)]
    return {"format": "nis-problem", "version": 1, "build": directory.name, "model": meta.get("model", ""),
            "scenario": scenario, "period": period, "parameters": {k: _plain(v) for k, v in parameters.items()},
            "variables": variables, "relations": relations, "bounds": bounds, "claims": claims,
            "left_out": left_out, "population_relations": members,
            "expanded": bool(expand), "populations": [{"name": p["name"], "members": p["size"], "source": p["source"],
                                                       "line": p["line"], "file": p["file"]} for p in populations],
            "counts": {"specified": specified, "variables": len(variables), "relations": len(relations),
                       "linear": sum(r["linear"] for r in relations), "implied": sum(r["implied"] for r in relations),
                       "observed": sum(r["origin"] == "observed" for r in relations),
                       "bounds": len(bounds), "left_out": len(left_out) + members}}


def _plain(value):
    try:
        number = float(value)
        return number if np.isfinite(number) else None
    except (TypeError, ValueError):
        return str(value)


# -- as a file other tools read ---------------------------------------------------------------

def as_lp(found, implied=False):
    """The view as an LP file (the CPLEX format, read by HiGHS, CBC, Gurobi, glpsol and others):
    the linear relations as equalities, the limits as bounds, and no objective, so that what is
    asked is whether a state exists. Each row is under a comment with its line of the model."""
    name = {v["id"]: f"v{v['id']}" for v in found["variables"]}
    out = [f"\\ NIS problem view of '{found['model']}', scenario {found['scenario']}"
           + (f", period {found['period']}" if found["period"] else "") + f", build {found['build']}",
           "\\ Variables:"]
    out += [f"\\   {name[v['id']]} = {v['name']} [{v['unit']}]" for v in found["variables"]]
    out += ["Minimize", " nothing: 0 " + (name[found["variables"][0]["id"]] if found["variables"] else "v0"), "Subject To"]
    for r in found["relations"]:
        if not r["linear"] or (r["implied"] and not implied) or r["target"] not in name:
            continue
        where = f"{r['file'] or found['model']}:{r['line']}"
        out.append(f"\\ {where}  {' '.join(r['text'].split())}" + (f"  (observer {r['observer']})" if r["observer"] else ""))
        terms = "".join(f" {'-' if c > 0 else '+'} {abs(c):.12g} {name[v]}" for v, c in r["terms"] if v in name and c)
        row = f"d{r['id']}" + (f"_{r['member']}" if "member" in r else "")
        out.append(f" {row}: {name[r['target']]}{terms} = {r['const']:.12g}")
    out.append("Bounds")
    out += [f" {n} free" for n in name.values()]
    for b in found["bounds"]:
        out.append(f"\\ {b['file'] or found['model']}:{b['line']}  {' '.join(b['text'].split())}")
        out.append(f" {name[b['variable']]} {b['op']} {b['value']:.12g}")
    return "\n".join(out + ["End", ""])


# -- the reference solution against the view ----------------------------------------------------

def check(directory, scenario="base"):
    """Set the solution of the reference solver against the view, period by period."""
    results = directory / "results"
    if not (results / f"{scenario}.arrow").exists():
        raise ValueError(f"Scenario '{scenario}' is not solved")
    rows = store.rows(store.read_table(results, scenario))
    report = {"scenario": scenario, "periods": [], "holds": 0, "dismissed": 0, "open": 0, "not_linear": 0,
              "partial": [], "broken": [], "beyond": 0}
    for period in store.read_meta(directory).get("periods") or [""]:
        found = view(directory, scenario, period)
        x, dismissed, partial = {}, set(), set()
        for r in rows:
            if r["period"] != period or r["scope"] != "total":
                continue
            if r["resolution"] == "dismissed":
                dismissed.add(r["definition"])
            elif r["value"] == r["value"]:
                x[r["var"]] = r["value"]
                if r["partial"]:
                    partial.add((r["var"], r["definition"]))
        names = {v["id"]: v["name"] for v in found["variables"]}
        counts = {"period": period, "holds": 0, "dismissed": 0, "open": 0, "not_linear": 0, "partial": 0, "broken": 0}
        for r in found["relations"]:
            if not r["linear"]:
                counts["not_linear"] += 1
                continue
            if r["target"] not in x or any(v not in x for v, _ in r["terms"]):
                counts["open"] += 1
                continue
            right = r["const"] + sum(c * x[v] for v, c in r["terms"])
            size = max(1.0, abs(x[r["target"]]), abs(r["const"]), *(abs(c * x[v]) for v, c in r["terms"]))
            if abs(x[r["target"]] - right) <= TOLERANCE * size:
                counts["holds"] += 1
            elif r["id"] in dismissed or r["implied"]:
                counts["dismissed"] += 1
            else:
                kind = "partial" if (r["target"], r["id"]) in partial else "broken"
                counts[kind] += 1
                report[kind].append({"period": period, "id": r["id"], "variable": names.get(r["target"], str(r["target"])),
                                         "value": x[r["target"]], "relation_gives": right, "rule": r["rule"],
                                         "text": r["text"], "line": r["line"], "file": r["file"]})
        for b in found["bounds"]:
            value = x.get(b["variable"])
            if value is not None and (value > b["value"] if b["op"] == "<=" else value < b["value"]):
                report["beyond"] += 1
        report["periods"].append(counts)
        for key in ("holds", "dismissed", "open", "not_linear"):
            report[key] += counts[key]
    return report


def safe_name(text):
    return re.sub(r"[^\w.-]+", "_", text).strip("_") or "problem"
