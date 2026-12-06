"""The account of a loop, and how far what processors give is taken up.

A loop is a set of processors each of which is reached again from itself by exchanges. An
exchange between a whole and one of its parts does not count for that: a whole handing down to
its parts and gathering from them is one thing seen at two levels, not a loop. Nor does an
exchange of an interface with itself. Its
account is bookkeeping on a solved scenario: nothing is solved here and nothing is judged.
For each loop and each carrier that touches it:

    enters            what its processors take from outside the loop
    goes between      what they pass to one another
    comes back        of what they take, what had already been in the loop (see below)
    cycling           comes back, as a share of all they take
    met inside        of all they take, the share that comes from another processor of the loop
    used up or kept   what enters and neither leaves nor goes nowhere: the model does not say more
    leaves            what they give to processors outside the loop
    goes nowhere      what they give that the model ties to nothing
    holds             the funds and stocks of its processors, by carrier

"Comes back" is worked out as in ecological network analysis (the cycling index of Finn): of
what a processor takes of a carrier, the part that left it before and returned, following the
shares in which each processor passes on what it takes. It is told carrier by carrier, since
amounts of different carriers do not add; a carrier that only enters the loop and is used up
there (the energy that runs it) has nothing coming back, and its row says what closing the loop
takes. A processor that passes on more of a carrier than it takes makes that carrier, and the
shares are then not shares: the row says "not told" instead of a number.

Nothing here says the loop is good. A loop can return much and take more than it saves.

How far outflows are taken up is told for every flow a processor gives: how much of it other
processors take, and how much goes nowhere in the model. Which outflows are waste is for the
analyst to say; the table has them all.
"""
from collections import defaultdict

import numpy as np

from . import store


def components(nodes, edges):
    """Sets of nodes that reach one another (Tarjan), those of more than one node or with an edge to itself."""
    after = {n: [] for n in nodes}
    for a, b in edges:
        if a in after and b in after:
            after[a].append(b)
    index, low, on, stack, found, count = {}, {}, set(), [], [], [0]
    for root in nodes:
        if root in index:
            continue
        work = [(root, iter(after[root]))]
        index[root] = low[root] = count[0]
        count[0] += 1
        stack.append(root)
        on.add(root)
        while work:
            node, rest = work[-1]
            moved = False
            for nxt in rest:
                if nxt not in index:
                    index[nxt] = low[nxt] = count[0]
                    count[0] += 1
                    stack.append(nxt)
                    on.add(nxt)
                    work.append((nxt, iter(after[nxt])))
                    moved = True
                    break
                if nxt in on:
                    low[node] = min(low[node], index[nxt])
            if moved:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == index[node]:
                group = []
                while True:
                    top = stack.pop()
                    on.discard(top)
                    group.append(top)
                    if top == node:
                        break
                if len(group) > 1 or node in after[node]:
                    found.append(sorted(group))
    return sorted(found)


def among_peers(provider, receiver, provider_interface="", receiver_interface=" "):
    """Does an exchange go between two processors neither of which is inside the other, or, within
    one processor, between two interfaces of it?"""
    if provider == receiver:
        return provider_interface != receiver_interface
    return not (provider.startswith(receiver + ".") or receiver.startswith(provider + "."))


def _solved(directory, scenario, period):
    """Of a solved scenario and period: the value of each variable, and what each exchange carries
    (as it arrives, and as it leaves the provider)."""
    value = {}
    for r in store.rows(store.read_table(directory / "results", scenario)):
        if r["period"] == period and r["scope"] == "total" and r["resolution"] != "dismissed" and r["value"] == r["value"]:
            value[r["var"]] = r["value"]
    arrives, leaves = {}, {}
    for r in store.rows(store.read_table(directory / "results", f"{scenario}.exchanges")):
        if r["period"] == period:
            if r["amount"] == r["amount"]:
                arrives[r["exchange"]] = r["amount"]
            gone = r["share"] * r["provider_value"] if r["share"] == r["share"] and r["provider_value"] == r["provider_value"] else None
            if gone is not None:
                leaves[r["exchange"]] = gone
    return value, arrives, leaves


def _came_back(members, flows):
    """Of what each processor takes of a carrier, what had been in the loop before (Finn).
    "flows" are (from, to, amount) among the members and from outside (from None)."""
    at = {m: i for i, m in enumerate(members)}
    takes = np.zeros(len(members))
    for _, to, amount in flows:
        takes[at[to]] += amount
    passes = np.zeros((len(members),) * 2)
    for origin, to, amount in flows:
        if origin is not None and takes[at[origin]] > 0:
            passes[at[to], at[origin]] += amount / takes[at[origin]]
    if not passes.any():
        return 0.0, float(takes.sum())
    # A processor that passes on more than it takes makes the carrier: the shares are not shares
    if (passes.sum(axis=0) > 1 + 1e-9).any():
        return None, float(takes.sum())
    try:
        through = np.linalg.inv(np.eye(len(members)) - passes)
    except np.linalg.LinAlgError:
        return None, float(takes.sum())
    diagonal = np.diag(through)
    if not np.isfinite(through).all() or (diagonal < 1 - 1e-9).any():
        return None, float(takes.sum())
    return float(np.sum(takes * (diagonal - 1) / diagonal)), float(takes.sum())


def account(directory, scenario="base", period=None, within=None):
    """The loops of a model with their accounts, and how far outflows are taken up, in one solved
    scenario and period. "within": only the loops all of whose processors are among these."""
    meta = store.read_meta(directory)
    periods = meta.get("periods") or [""]
    period = periods[0] if period is None else period
    if not (directory / "results" / f"{scenario}.arrow").exists():
        raise ValueError(f"Scenario '{scenario}' is not solved")
    value, arrives, leaves = _solved(directory, scenario, period)
    processors = {p["id"]: p for p in store.rows(store.read_table(directory, "processors")) if not p["archetype"]}
    paths = sorted(p["path"] for p in processors.values())
    interfaces = [i for i in store.rows(store.read_table(directory, "interfaces")) if i["processor_id"] in processors]
    units = {}
    for i in interfaces:
        units.setdefault(i["carrier"], i["unit"])
    exchanges = [e for e in store.rows(store.read_table(directory, "exchanges"))
                 if not e["period"] or period in e["period"].split(", ")]
    declared = store.read_table(directory, "selections")
    named = {s["members"]: s["name"] for s in (store.rows(declared) if declared is not None else [])}

    touched = set()
    for e in exchanges:
        touched.add((e["provider_node"], e["provider_interface"]))
        touched.add((e["receiver_node"], e["receiver_interface"]))
    groups = components(paths, [(e["provider_node"], e["receiver_node"]) for e in exchanges
                                if among_peers(e["provider_node"], e["receiver_node"],
                                               e["provider_interface"], e["receiver_interface"])])
    if within is not None:
        within = set(within)
        groups = [g for g in groups if set(g) <= within]

    loops, rows, n = [], [], 0
    for group in groups:
        name = named.get(", ".join(group), "")
        while not name:
            n += 1
            name = "" if f"Loop{n}" in named.values() else f"Loop{n}"
        inside = set(group)
        enters, leaves_, between, nowhere, holds = (defaultdict(float) for _ in range(5))
        flows, unknown = defaultdict(list), set()
        for e in exchanges:
            a, b = e["provider_node"] in inside, e["receiver_node"] in inside
            if not (a or b):
                continue
            amount = arrives.get(e["id"])
            if amount is None:
                unknown.add(e["carrier"])
                continue
            if a and b:
                between[e["carrier"]] += amount
                flows[e["carrier"]].append((e["provider_node"], e["receiver_node"], amount))
            elif b:
                enters[e["carrier"]] += amount
                flows[e["carrier"]].append((None, e["receiver_node"], amount))
            else:
                leaves_[e["carrier"]] += leaves.get(e["id"], amount)
        for i in interfaces:
            path = processors[i["processor_id"]]["path"]
            if path not in inside or i["var"] is None or i["var"] < 0:
                continue
            amount = value.get(i["var"])
            if i["role"] != "flow":
                if amount is not None:
                    holds[i["carrier"]] += amount
            elif (path, i["name"]) not in touched:
                if amount is None:
                    unknown.add(i["carrier"])
                elif i["direction"] == "in":
                    enters[i["carrier"]] += amount            # taken, from nobody the model names
                    flows[i["carrier"]].append((None, path, amount))
                else:
                    nowhere[i["carrier"]] += amount
        carriers = sorted(set(enters) | set(leaves_) | set(between) | set(nowhere) | set(holds) | unknown)
        loops.append({"name": name, "processors": group, "carriers": carriers})
        for carrier in carriers:
            back, taken = _came_back(group, flows[carrier]) if flows[carrier] else (0.0, 0.0)
            said = {"enters": enters[carrier], "goes between": between[carrier], "comes back": back,
                    "cycling": (back / taken if back is not None and taken else None),
                    "met inside": (between[carrier] / taken if taken else None),
                    "used up or kept": max(enters[carrier] - leaves_[carrier] - nowhere[carrier], 0.0),
                    "leaves": leaves_[carrier], "goes nowhere": nowhere[carrier], "holds": holds[carrier]}
            for line, amount in said.items():
                share = line in ("cycling", "met inside")
                if not share and not amount and line not in ("comes back",):
                    continue
                if share and amount is None and not taken:
                    continue
                if line == "comes back" and not between[carrier]:
                    continue
                rows.append({"loop": name, "processors": ", ".join(group), "carrier": carrier, "line": line,
                             "value": amount, "unit": "share" if share else units.get(carrier, ""),
                             "note": ("not told: a processor of the loop makes this carrier" if amount is None
                                      else "some amounts of this carrier are not determined" if carrier in unknown else "")})

    # How far what processors give is taken up by others
    taken_up = defaultdict(lambda: [0.0, set(), False])
    for e in exchanges:
        slot = taken_up[(e["provider_node"], e["provider_interface"])]
        gone = leaves.get(e["id"])
        if gone is None:
            slot[2] = True
        else:
            slot[0] += gone
        slot[1].add(e["receiver_node"])
    outflows = []
    for i in interfaces:
        path = processors[i["processor_id"]]["path"]
        if i["role"] != "flow" or i["direction"] != "out" or i["var"] is None or i["var"] < 0:
            continue
        if within is not None and path not in within:
            continue
        gives = value.get(i["var"])
        amount, receivers, open_ = taken_up.get((path, i["name"]), [0.0, set(), False])
        outflows.append({"processor": path, "interface": i["name"], "carrier": i["carrier"], "unit": i["unit"],
                         "gives": gives, "taken by others": None if open_ else amount,
                         "share taken": (amount / gives if gives and not open_ else None),
                         "goes nowhere": (max(gives - amount, 0.0) if gives is not None and not open_ else None),
                         "taken by": ", ".join(sorted(receivers))})
    return {"scenario": scenario, "period": period, "loops": loops, "rows": rows, "outflows": outflows}
