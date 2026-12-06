"""Selections: a part of a model.

A selection is some processors, the relations among them, and what crosses its edge. It can be
narrowed to a carrier (a perspective). Because it has an inside and an edge, it is itself a
black box: collapsed, it is one processor that takes and gives what crosses.

A selection is made from any of these, and the processors it names are those that pass all
that are given:

    selection  one the model declares by name (`selection Uplands of ... where ...`)
    paths      selectors of processors, as "Region.*" or "..Farm"; their union
    processors paths written one by one, as picked by hand or shown by a diagram; added to them
    level, system, side   a property of the processors
    carrier    only what is of this carrier or a kind of it (narrows the edge, not the members)
    file       the text they are written in: what came with an import
    result     "undetermined" or "conflict": those with such a value in a solved scenario

Named selections are kept with the case study, in `selections.json`.
"""
import json
from collections import defaultdict

from . import store
from .solve import selected

FILE = "selections.json"
KEYS = ("paths", "processors", "selection", "level", "system", "side", "carrier", "file", "result", "scenario")
STATUS = {"undetermined": 0, "conflict": 3}


class SelectionError(Exception):
    pass


def clean(spec):
    """A selection as it is kept: known keys only, lists as lists of texts, the rest as text."""
    spec = spec if isinstance(spec, dict) else {}
    out = {}
    for key in ("paths", "processors"):
        values = spec.get(key) or []
        values = [v.strip() for v in (values.split(",") if isinstance(values, str) else values) if str(v).strip()]
        if values:
            out[key] = values
    for key in KEYS[2:]:
        if str(spec.get(key) or "").strip():
            out[key] = str(spec[key]).strip()
    if out.get("result") and out["result"] not in STATUS:
        raise SelectionError(f"A selection by result is of: {', '.join(STATUS)}")
    return out


# -- kept with a case study ---------------------------------------------------------------

def saved(folder):
    try:
        found = json.loads((folder / FILE).read_text())
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def keep(folder, name, spec):
    name = (name or "").strip()
    if not name or len(name) > 80 or any(c in name for c in '\n"\\'):
        raise SelectionError("A selection needs a short name, without quotes")
    found = saved(folder)
    if spec is None:
        found.pop(name, None)
    else:
        found[name] = clean(spec)
    (folder / FILE).write_text(json.dumps(found, indent=1) + "\n")
    return found


# -- worked out on a build ------------------------------------------------------------------

def choices(directory):
    """What a selection can be made by, as this model has it."""
    processors = [p for p in store.rows(store.read_table(directory, "processors")) if not p["archetype"]]
    carriers = store.rows(store.read_table(directory, "carriers"))
    declared = store.read_table(directory, "selections")
    return {"selections": [{**{k: s[k] for k in ("name", "description", "selectors", "condition", "carrier", "size", "line", "file")},
                            "elements": s.get("elements") or "processors"}
                           for s in (store.rows(declared) if declared is not None else [])],
            "levels": sorted({p["level"] for p in processors if p["level"]}),
            "systems": sorted({p["system"] for p in processors if p["system"]}),
            "sides": sorted({p["side"] for p in processors if p["side"]}),
            "files": sorted({p["file"] for p in processors if p["file"]}),
            "carriers": [c["name"] for c in carriers],
            "scenarios": [s["name"] for s in store.read_meta(directory)["scenarios"]]}


def resolve(directory, spec):
    """The selection worked out: its processors, what goes between them, what crosses its
    edge, and the selection as one box. Values are those of a solved scenario, when there is one."""
    spec = clean(spec)
    processors = {p["id"]: p for p in store.rows(store.read_table(directory, "processors")) if not p["archetype"]}
    by_path = {p["path"]: p for p in processors.values()}
    interfaces = [i for i in store.rows(store.read_table(directory, "interfaces")) if i["processor_id"] in processors]
    carriers = {c["name"]: c for c in store.rows(store.read_table(directory, "carriers"))}
    meta = store.read_meta(directory)
    scenario = spec.get("scenario") or ""
    solved_ = [s["name"] for s in meta["scenarios"] if (directory / "results" / f"{s['name']}.arrow").exists()]
    scenario = scenario if scenario in solved_ else (solved_[0] if solved_ else "")

    # The values of the scenario: one per interface, and what each exchange carries
    value, status, carried, period = {}, {}, {}, ""
    if scenario:
        table = store.rows(store.read_table(directory / "results", scenario))
        period = (meta.get("periods") or [""])[0]
        for r in table:
            if r["period"] == period and r["scope"] == "total" and r["resolution"] != "dismissed":
                value[r["var"]] = None if r["value"] != r["value"] else r["value"]
                status[r["var"]] = max(status.get(r["var"], 0), r["status"])
            if r["period"] == period and r["resolution"] == "dismissed":
                status[r["var"]] = 3
        for r in store.rows(store.read_table(directory / "results", f"{scenario}.exchanges")):
            if r["period"] == period:
                carried[r["exchange"]] = None if r["amount"] != r["amount"] else r["amount"]

    # Which processors
    named, of_selection = set(), None
    if spec.get("selection"):
        declared = store.read_table(directory, "selections")
        own = next((s for s in (store.rows(declared) if declared is not None else []) if s["name"] == spec["selection"]), None)
        if own is None:
            raise SelectionError(f"The model declares no selection '{spec['selection']}'")
        named |= {m for m in own["members"].split(", ") if m in by_path}
        # A selection of interfaces or of exchanges: its processors are those that have them,
        # and what it names is told beside
        if (own.get("elements") or "processors") != "processors":
            of_selection = {"kind": own["elements"], "names": [n for n in (own.get("names") or "").split("; ") if n]}
        if own["carrier"] and not spec.get("carrier"):
            spec["carrier"] = own["carrier"]
    for pattern in spec.get("paths", []):
        named |= set(selected(pattern, list(by_path)))
    named |= {p for p in spec.get("processors", []) if p in by_path}
    members = named if (spec.get("paths") or spec.get("processors") or spec.get("selection")) else set(by_path)
    for key in ("level", "system", "side", "file"):
        if spec.get(key):
            members = {m for m in members if by_path[m][key] == spec[key]}
    if spec.get("result"):
        if not scenario:
            raise SelectionError("Nothing is solved yet: a selection by result needs a solved scenario")
        wanted = STATUS[spec["result"]]
        hit = {i["processor_id"] for i in interfaces if i["var"] >= 0 and status.get(i["var"]) == wanted}
        members = {m for m in members if by_path[m]["id"] in hit}

    def kind_of(carrier, wanted):
        seen = set()
        while carrier and carrier not in seen:
            if carrier == wanted:
                return True
            seen.add(carrier)
            carrier = (carriers.get(carrier) or {}).get("broader") or ""
        return False
    of_carrier = (lambda c: kind_of(c, spec["carrier"])) if spec.get("carrier") else (lambda c: True)

    # What goes between them, and what crosses
    inside, crossing, touched = [], [], set()
    for e in store.rows(store.read_table(directory, "exchanges")):
        a, b = e["provider_node"] in members, e["receiver_node"] in members
        touched.add((e["provider_node"], e["provider_interface"]))
        touched.add((e["receiver_node"], e["receiver_interface"]))
        if not (a or b) or not of_carrier(e["carrier"]):
            continue
        row = {"provider": f"{e['provider_node']}.{e['provider_interface']}",
               "receiver": f"{e['receiver_node']}.{e['receiver_interface']}", "carrier": e["carrier"],
               "amount": carried.get(e["id"]), "line": e["line"], "file": e["file"]}
        if a and b:
            inside.append(row)
        else:
            crossing.append({**row, "direction": "out" if a else "in", "with": e["receiver_node"] if a else e["provider_node"]})

    # A whole and its parts are the same thing twice: of the members, only those with no member inside
    leaves = {m for m in members if not any(o != m and o.startswith(m + ".") for o in members)}
    # Interfaces with no exchange at all: what the selection takes or gives that the model does not tie to anything
    loose = []
    for i in interfaces:
        path = processors[i["processor_id"]]["path"]
        if path in leaves and (path, i["name"]) not in touched and of_carrier(i["carrier"]) and i["var"] >= 0:
            loose.append({"processor": path, "interface": i["name"], "carrier": i["carrier"], "role": i["role"],
                          "direction": i["direction"], "unit": i["unit"], "value": value.get(i["var"]),
                          "status": {0: "undetermined", 3: "conflict"}.get(status.get(i["var"]), "")})

    # The selection as one box: what crosses, by carrier and direction, and what it holds
    box = defaultdict(lambda: {"value": 0.0, "known": True, "unit": "", "n": 0})
    units = {i["carrier"]: i["unit"] for i in interfaces}
    for c in crossing:
        slot = box[("flow", c["direction"], c["carrier"])]
        slot["n"] += 1
        slot["unit"] = units.get(c["carrier"], "")
        if c["amount"] is None:
            slot["known"] = False
        else:
            slot["value"] += c["amount"]
    for i in loose:
        slot = box[(i["role"], i["direction"] if i["role"] == "flow" else "", i["carrier"])]
        slot["n"] += 1
        slot["unit"] = i["unit"]
        if i["value"] is None:
            slot["known"] = False
        else:
            slot["value"] += i["value"]
    profile = [{"role": role, "direction": direction, "carrier": carrier, "unit": s["unit"], "from": s["n"],
                "value": s["value"] if s["known"] else None}
               for (role, direction, carrier), s in sorted(box.items(), key=lambda kv: (kv[0][0] != "flow", kv[0][1], kv[0][2]))]
    return {"spec": spec, "scenario": scenario, "period": period,
            "members": sorted(members), "leaves": len(leaves), "of": len(by_path),
            "inside": inside, "crossing": sorted(crossing, key=lambda c: (c["direction"], c["carrier"], c["with"])),
            "loose": loose, "box": profile, "text": as_processor(profile), "elements": of_selection}


def as_processor(profile, name="Selection"):
    """The selection collapsed, written as one processor: a surrogate for the part it stands for."""
    lines, values = [], []
    for p in profile:
        own = f"{p['carrier']}_{p['direction']}" if p["role"] == "flow" else p["carrier"]
        head = f"flow {p['direction']}" if p["role"] == "flow" else p["role"]
        lines.append(f"    {head} {own} : {p['carrier']}")
        if p["value"] is not None:
            values.append(f"    {own} = {p['value']:g}")
    return f"processor {name} {{\n" + "\n".join(lines + values) + "\n}\n" if lines else ""
