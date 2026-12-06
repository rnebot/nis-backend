"""Sharing a limit among those who claim it.

A limit says an amount may not go beyond a number: the water a town may draw. What adds into
that amount (the parts of the town, the kinds of the carrier, what arrives by exchange) each
needs its own share, and when the needs add up to more than the limit there is a shortage to
share. The needs are the claims; the limit is what there is.

How to share what is not enough is an old question with no single answer. Each rule is fair in
its own sense, and they are all shown side by side; none is chosen:

    proportional     each gets the same fraction of what it claims
    equal awards     each gets the same amount, but no more than it claims: small claims are met whole
    equal losses     each loses the same amount, but no more than it claims: large claims keep most
    Talmud           equal awards of half-claims while there is less than half of all that is
                     claimed, equal losses of half-claims above that: nobody gets more than half
                     its claim before everybody has half

The claims are the amounts of a solved scenario, as the model states or computes them. A claim
a stakeholder makes on an indicator (the `claim` statement) is not what is shared here.
"""
import numpy as np

from . import problem, store


def proportional(estate, claims):
    total = claims.sum()
    return claims * (estate / total) if total else claims * 0.0


def equal_awards(estate, claims):
    """Each the same, capped by its claim: the level at which the capped claims add up to the estate."""
    if estate >= claims.sum():
        return claims.copy()
    left, order = float(estate), np.argsort(claims)
    out = np.zeros(len(claims))
    for at, i in enumerate(order):
        level = left / (len(claims) - at)
        if claims[i] <= level:
            out[i] = claims[i]
            left -= claims[i]
        else:
            out[order[at:]] = level
            break
    return out


def equal_losses(estate, claims):
    return claims - equal_awards(claims.sum() - estate, claims)


def talmud(estate, claims):
    half = claims / 2
    return equal_awards(estate, half) if estate <= half.sum() else half + equal_losses(estate - half.sum(), half)


RULES = {"proportional": proportional, "equal awards": equal_awards, "equal losses": equal_losses, "Talmud": talmud}


def shares(directory, scenario="base", period=None, only=None):
    """For each limit of the model with an upper end: who adds into what it limits, what each
    claims, and what each would get by each rule. "only": the text of one limit."""
    if not (directory / "results" / f"{scenario}.arrow").exists():
        raise ValueError(f"Scenario '{scenario}' is not solved")
    found = problem.view(directory, scenario, period)
    of = {v["id"]: v for v in found["variables"]}
    value = {}
    for r in store.rows(store.read_table(directory / "results", scenario)):
        if r["period"] == found["period"] and r["scope"] == "total" and r["resolution"] != "dismissed" and r["value"] == r["value"]:
            value[r["var"]] = r["value"]
    adds = {}
    for r in found["relations"]:
        # What gives the limited amount from others: a sum of parts or of kinds, or what exchanges bring
        if r["linear"] and not r["implied"] and r["terms"] and r["origin"] != "observed":
            adds.setdefault(r["target"], r)
    out = []
    for b in found["bounds"]:
        text = " ".join(b["text"].split())
        if b["op"] != "<=" or (only and text != only):
            continue
        one = {"limit": text, "description": b["description"], "variable": of[b["variable"]]["name"], "unit": b["unit"],
               "there is": b["value"], "line": b["line"], "file": b["file"] or found["model"], "claimants": [], "why": ""}
        out.append(one)
        relation = adds.get(b["variable"])
        if relation is None:
            one["why"] = "Nothing adds into it in the model: there is nobody to share among"
            continue
        names, claims = [], []
        for v, c in relation["terms"]:
            if v in of and value.get(v) is not None and c * value[v] > 0:
                names.append(of[v]["name"])
                claims.append(c * value[v])
        missing = sum(1 for v, _ in relation["terms"] if v in of and value.get(v) is None)
        if missing:
            one["why"] = f"{missing} of what adds into it has no value: the claims are not all known"
            continue
        claims = np.asarray(claims, dtype=float)
        one["claimed"] = float(claims.sum())
        one["short"] = float(max(claims.sum() - b["value"], 0.0))
        got = {rule: (work(b["value"], claims) if one["short"] else claims) for rule, work in RULES.items()}
        one["claimants"] = [{"claimant": n, "claims": float(c), **{rule: float(got[rule][i]) for rule in RULES}}
                            for i, (n, c) in enumerate(zip(names, claims))]
    return {"scenario": scenario, "period": found["period"], "limits": out}
