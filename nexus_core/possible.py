"""The states a model can be in, and the statements that cannot hold together.

The reference solver takes what is stated and computes what follows: where that is one value it
says it, where nothing follows it says "undetermined", and where two statements disagree it
keeps one and dismisses the other. This module asks the other question of the same model, said
as a problem (problem.py): of all the values the variables could take, which satisfy every
relation and every limit at once?

Nothing is optimised for its own sake. The solver of linear programs (HiGHS, through SciPy) is
used to search: is there any state; and for a variable, how low and how high it can go while
everything else still holds. That is a range, not a best value. A limit or a "not negative"
that stops a variable at an end of its range is said: it is what binds there.

When no state exists, some statements cannot hold together. A smallest such set is looked for:
statements that clash as a set, while any one of them left out lets the others hold. There may
be several such sets; one statement of each found is let go (the one the policy ranks last) to
look for the next.

What is assumed, and can be changed when asking:

    not negative    amounts are not below zero (flows, funds and stocks are quantities)
    tolerance       how far an observed value may be from what is written, in percent; 0 by default
    dismissed       for ranges, the statements the reference solver dismissed are left out, so that
                    the question is asked of the model as it was solved; for clashes all are kept

Relations that are not linear are left out, and the answer says how many.
"""
import numpy as np
import scipy.sparse as sp
from scipy.optimize import linprog

from . import problem, store

MOST_RANGES = 300       # variables whose range is worked out in one answer: two searches each
MOST_FILTER = 600       # statements among which a smallest clashing set is looked for one by one
MOST_CLASHES = 12
SMALL = 1e-7


def _rows(found, tolerance=0.0, dismissed=()):
    """The statements of a problem view as rows  low <= sum of coef * variable <= high."""
    column = {v["id"]: i for i, v in enumerate(found["variables"])}
    rows, not_linear = [], 0
    for r in found["relations"]:
        if not r["linear"]:
            not_linear += 1
            continue
        if r["implied"] or r["target"] not in column or (r["target"], r["id"]) in dismissed:
            continue
        terms = {column[r["target"]]: 1.0}
        for v, c in r["terms"]:
            if v in column:
                terms[column[v]] = terms.get(column[v], 0.0) - c
        low = high = r["const"]
        if tolerance and r["origin"] == "observed" and not r["terms"]:
            low, high = sorted((r["const"] * (1 - tolerance), r["const"] * (1 + tolerance)))
        rows.append({"cols": list(terms), "vals": list(terms.values()), "low": low, "high": high, "kind": "relation",
                     "rank": r["rank"], "text": r["text"], "line": r["line"], "file": r["file"],
                     "observer": r["observer"], "origin": r["origin"], "target": r["target"], "id": r["id"]})
    for b in found["bounds"]:
        if b["variable"] in column:
            rows.append({"cols": [column[b["variable"]]], "vals": [1.0],
                         "low": -np.inf if b["op"] == "<=" else b["value"], "high": b["value"] if b["op"] == "<=" else np.inf,
                         "kind": "limit", "rank": -1, "text": b["text"], "line": b["line"], "file": b["file"],
                         "observer": "", "origin": "limit", "target": b["variable"], "id": b["id"]})
    return rows, column, not_linear


def _matrices(rows, n):
    """Rows as what the solver takes: equalities, and inequalities each with the row it came from."""
    eq, ub, eq_b, ub_b, ub_of = [], [], [], [], []
    for at, r in enumerate(rows):
        if r["low"] == r["high"]:
            eq.append(at)
            eq_b.append(r["high"])
            continue
        if np.isfinite(r["high"]):
            ub.append((at, 1.0))
            ub_b.append(r["high"])
            ub_of.append(at)
        if np.isfinite(r["low"]):
            ub.append((at, -1.0))
            ub_b.append(-r["low"])
            ub_of.append(at)

    def matrix(picked):
        data, i, j = [], [], []
        for k, (at, sign) in enumerate(picked):
            data += [sign * v for v in rows[at]["vals"]]
            i += [k] * len(rows[at]["cols"])
            j += rows[at]["cols"]
        return sp.csr_matrix((data, (i, j)), shape=(len(picked), n)) if picked else None
    return matrix([(at, 1.0) for at in eq]), np.array(eq_b), matrix(ub), np.array(ub_b), ub_of


def _search(cost, rows, n, floor):
    a_eq, b_eq, a_ub, b_ub, ub_of = _matrices(rows, n)
    result = linprog(cost, A_ub=a_ub, b_ub=b_ub if a_ub is not None else None, A_eq=a_eq,
                     b_eq=b_eq if a_eq is not None else None, bounds=(0.0 if floor else None, None), method="highs")
    return result, ub_of


def _exists(rows, n, floor):
    return _search(np.zeros(n), rows, n, floor)[0].status == 0


def _dismissed(directory, scenario, period):
    path = directory / "results" / f"{scenario}.arrow"
    if not path.exists():
        return set()
    return {(r["var"], r["definition"]) for r in store.rows(store.read_table(directory / "results", scenario))
            if r["period"] == period and r["resolution"] == "dismissed"}


def _said(row, model):
    alone = row["kind"] == "relation" and len(row["cols"]) == 1 and row["low"] == row["high"]
    return {"statement": " ".join(row["text"].split()), "says": row["high"] if alone else None,
            "kind": row["kind"], "observer": row["observer"],
            "file": row["file"] or model, "line": row["line"]}


def states(directory, scenario="base", period=None, focus=None, tolerance=0.0, floor=True, keep_dismissed=False):
    """Is there a state of the model that satisfies everything; and how low and high its variables can go.
    "focus": only the variables of these processors (and of what is inside them) are given a range."""
    found = problem.view(directory, scenario, period)
    dismissed = set() if keep_dismissed else _dismissed(directory, scenario, found["period"])
    rows, column, not_linear = _rows(found, tolerance, dismissed)
    n = len(column)
    answer = {"scenario": scenario, "period": found["period"], "variables": n, "statements": len(rows),
              "not_linear": not_linear, "left_out": len(dismissed), "exists": False, "ranges": [], "more": 0}
    if not n or not _exists(rows, n, floor):
        return answer
    answer["exists"] = True
    wanted = found["variables"]
    if focus is not None:
        focus = set(focus)
        wanted = [v for v in wanted if v["processor"] in focus or any(v["processor"].startswith(f + ".") for f in focus)]
    # Those a single statement fixes need no search: they are what it says. Nor do, when nothing is
    # let move, those the reference solver determined: every statement it used holds, so they are that
    fixed = {}
    if not tolerance and not keep_dismissed:
        path = directory / "results" / f"{scenario}.arrow"
        for r in store.rows(store.read_table(directory / "results", scenario)) if path.exists() else []:
            if r["period"] == found["period"] and r["scope"] == "total" and r["resolution"] != "dismissed" \
                    and r["value"] == r["value"] and not r["partial"] and r["var"] in column:
                fixed[column[r["var"]]] = r["value"]
    for r in rows:
        if r["low"] == r["high"] and len(r["cols"]) == 1:
            fixed[r["cols"][0]] = r["high"] / r["vals"][0]
    open_ = [v for v in wanted if column[v["id"]] not in fixed]
    answer["more"] = max(0, len(open_) - MOST_RANGES)
    for v in wanted:
        at = column[v["id"]]
        if at in fixed:
            ends, held = (fixed[at], fixed[at]), ("", "")
        elif v in open_[:MOST_RANGES]:
            ends, held = [], []
            for sign in (1.0, -1.0):
                cost = np.zeros(n)
                cost[at] = sign
                result, ub_of = _search(cost, rows, n, floor)
                if result.status != 0:
                    ends.append(None)             # it can go on without end
                    held.append("")
                    continue
                ends.append(float(result.x[at]))
                binding = []
                if a_marginals := getattr(result, "ineqlin", None):
                    for k in np.flatnonzero(np.abs(a_marginals.marginals) > SMALL)[:3]:
                        binding.append(" ".join(rows[ub_of[k]]["text"].split()))
                if floor and abs(result.x[at]) <= SMALL and sign > 0:
                    binding.append("amounts are not negative")
                held.append("; ".join(dict.fromkeys(binding)))
        else:
            continue
        low, high = ends
        answer["ranges"].append({"variable": v["name"], "processor": v["processor"], "interface": v["interface"],
                                 "carrier": v["carrier"], "unit": v["unit"], "low": low, "high": high,
                                 "one value": low is not None and high is not None and abs(high - low) <= SMALL * max(1, abs(high)),
                                 "held low by": held[0], "held high by": held[1]})
    return answer


def clashes(directory, scenario="base", period=None, tolerance=0.0, floor=True):
    """The smallest sets of statements that cannot hold together, one after another."""
    found = problem.view(directory, scenario, period)
    rows, column, not_linear = _rows(found, tolerance)
    n = len(column)
    model = found["model"]
    answer = {"scenario": scenario, "period": found["period"], "variables": n, "statements": len(rows),
              "not_linear": not_linear, "clashes": [], "more": False}
    if not n:
        return answer
    left = list(rows)
    while len(answer["clashes"]) < MOST_CLASHES and not _exists(left, n, floor):
        # Which statements would have to give, at the least: each is let give, and giving is what costs
        m = len(left)
        cost = np.concatenate([np.zeros(n), np.repeat([1.0 / max(1.0, abs(r["low"]) if np.isfinite(r["low"]) else 0.0,
                                                                abs(r["high"]) if np.isfinite(r["high"]) else 0.0)
                                                         for r in left], 2)])
        data, i, j, b = [], [], [], []
        for k, r in enumerate(left):
            for sign, end, slack in ((1.0, r["high"], n + 2 * k), (-1.0, r["low"], n + 2 * k + 1)):
                if not np.isfinite(end):
                    continue
                row = len(b)
                data += [sign * v for v in r["vals"]] + [-1.0]
                i += [row] * (len(r["cols"]) + 1)
                j += r["cols"] + [slack]
                b.append(sign * end)
        eased = linprog(cost, A_ub=sp.csr_matrix((data, (i, j)), shape=(len(b), n + 2 * m)), b_ub=np.array(b),
                        bounds=[(0.0 if floor else None, None)] * n + [(0.0, None)] * (2 * m), method="highs")
        if eased.status != 0:
            answer["more"] = True
            break
        gave = [k for k in range(m) if eased.x[n + 2 * k] + eased.x[n + 2 * k + 1] > SMALL * max(1.0, 1.0 / cost[n + 2 * k])]
        if not gave:
            break
        # A smallest clashing set is among the statements that share variables with one that gave
        of_col = {}
        for k, r in enumerate(left):
            for c in r["cols"]:
                of_col.setdefault(c, []).append(k)
        near, frontier, group = {gave[0]}, [gave[0]], None
        while frontier and len(near) <= MOST_FILTER:
            step = []
            for k in frontier:
                for c in left[k]["cols"]:
                    for other in of_col[c]:
                        if other not in near:
                            near.add(other)
                            step.append(other)
            frontier = step
            if not _exists([left[k] for k in sorted(near)], n, floor):
                group = sorted(near)
                break
        if group is None or len(group) > MOST_FILTER:
            # Too many to try one by one: what would have to give is told instead
            answer["clashes"].append({"smallest": False, "statements": [_said(left[k], model) for k in gave[:20]]})
            let_go = max(gave, key=lambda k: left[k]["rank"])
        else:
            for k in list(group):
                rest = [x for x in group if x != k]
                if rest and not _exists([left[x] for x in rest], n, floor):
                    group = rest
            answer["clashes"].append({"smallest": True, "statements": [_said(left[k], model) for k in group]})
            let_go = max(group, key=lambda k: (left[k]["rank"], k))
        left.pop(let_go)
    else:
        answer["more"] = len(answer["clashes"]) >= MOST_CLASHES and not _exists(left, n, floor)
    return answer
