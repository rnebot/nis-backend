"""The things a model is made of, by kind: how many there are, a list of each kind, one in detail.

Read from the store of a build. A kind is told by a list of rows with a key; the detail of
a row is its own fields and the rows of other kinds that have to do with it.
"""
import json
from collections import Counter, defaultdict

from . import store

OUTSIDE = ("external", "externalenvironment")
# kind, title, what it is
KINDS = [
    ("systems", "Systems", "Wholes that are accounted apart, each with its inside and its outside"),
    ("processors", "Processors", "What takes and gives flows and holds funds, nested in one another"),
    ("archetypes", "Archetypes", "Processors written once and made many times"),
    ("populations", "Populations", "Processors made from the rows of a table"),
    ("interfaces", "Interfaces", "Where a carrier meets a processor: a flow, a fund or a stock"),
    ("carriers", "Carriers", "What flows or is held: food, land, water, energy, hours"),
    ("exchanges", "Exchanges", "From an output of a processor to an input of another"),
    ("parameters", "Parameters", "Numbers named once and used in many places"),
    ("scenarios", "Scenarios", "Other values for the parameters, each solved apart"),
    ("variations", "Variations", "Many cases of the model at once"),
    ("sources", "Sources", "Where the numbers come from: tables, statistical offices, references"),
    ("queries", "Queries", "Parts of a source, asked once and named"),
    ("taxonomies", "Code lists", "Codes of a classification, nested"),
    ("limits", "Limits", "What there is of a fund or a flow; going beyond one is an alarm"),
    ("benchmarks", "Benchmarks", "Scales that judge an indicator into categories"),
    ("indicators", "Indicators", "What is read of the results"),
    ("selections", "Selections", "Named parts of the model"),
    ("claims", "Claims", "What someone says will hold, checked by every run"),
    ("stakeholders", "Stakeholders", "Who judges: benchmarks say whose judgement they are"),
    ("objections", "Objections", "What a stakeholder says against, in words"),
    ("framing", "Framing", "The question the model answers, by whom, for whom, what was left out"),
    ("commitments", "Commitments", "What the ends of an exchange can count on: a floor, a ceiling, where it is cut"),
    ("geolayers", "Maps", "The results on the shapes of a geographic source"),
    ("matrices", "Matrices", "Tables of the results: a row for each processor, a column for each interface or indicator"),
]


def _tables(directory):
    def rows(name):
        table = store.read_table(directory, name)
        return store.rows(table) if table is not None else []
    return rows


def listing(directory):
    """Every kind as (columns, rows); the first column is the key of a row."""
    rows, meta = _tables(directory), store.read_meta(directory)
    processors = rows("processors")
    by_id = {p["id"]: p for p in processors}
    found = {}

    def place(p):
        return {"path": p["path"], "system": p["system"], "side": p["side"], "level": p["level"],
                "nature": "yes" if p.get("nature") else "", "description": p["description"],
                "line": p["line"], "file": p["file"]}
    columns = ["path", "system", "side", "level", "nature", "description"]
    found["processors"] = (columns, [place(p) for p in processors if not p["archetype"]])
    found["archetypes"] = (columns, [place(p) for p in processors if p["archetype"]])
    systems = defaultdict(lambda: Counter())
    for p in processors:
        if not p["archetype"]:
            systems[p["system"]]["external" if p["side"] in OUTSIDE else "internal"] += 1
    found["systems"] = (["name", "internal processors", "external processors"], [
        {"name": name or "(unnamed)", "internal processors": c["internal"], "external processors": c["external"]}
        for name, c in sorted(systems.items())])
    found["populations"] = (["name", "size", "source", "system", "side", "description"], [
        {**{k: p[k] for k in ("name", "size", "source", "system", "side", "description", "line", "file")},
         "archetype": by_id[p["archetype_id"]]["path"]} for p in rows("populations")])
    found["interfaces"] = (["interface", "carrier", "role", "direction", "unit"], [
        {"interface": f"{by_id[i['processor_id']]['path']}.{i['name']}", "carrier": i["carrier"], "role": i["role"],
         "direction": i["direction"], "unit": i["unit"], "processor": by_id[i["processor_id"]]["path"],
         "line": i["line"], "file": by_id[i["processor_id"]]["file"], "var": i["var"]} for i in rows("interfaces")])
    found["carriers"] = (["name", "unit", "sphere", "broader", "description"], rows("carriers"))
    found["exchanges"] = (["id", "provider", "receiver", "carrier", "stated"], [
        {"id": str(e["id"]), "provider": f"{e['provider_node']}.{e['provider_interface']}",
         "receiver": f"{e['receiver_node']}.{e['receiver_interface']}", "carrier": e["carrier"],
         "stated": f"{e['kind']} {e['weight']}".strip(), "by": e["by"], "back": e["back"], "period": e["period"],
         "line": e["line"], "file": e["file"]} for e in rows("exchanges")])
    found["parameters"] = (["name", "type", "value", "spread", "description"], [
        {"name": p["name"], "type": p["type"], "value": p["text"], "spread": p.get("spread", ""),
         "description": p["description"], "line": p["line"], "file": p["file"]} for p in rows("parameters")])
    settings = Counter(s["scenario"] for s in rows("scenarios"))
    found["scenarios"] = (["name", "parameters set", "description"], [
        {"name": s["name"], "parameters set": settings[s["name"]], "description": s["description"]}
        for s in meta["scenarios"]])
    found["variations"] = (["name", "cases", "parameters", "source", "description"], [
        {**v, "parameters": ", ".join(v["parameters"])} for v in meta.get("variations", [])])
    found["sources"] = (["name", "kind", "location", "fetched"], rows("sources"))
    found["queries"] = (["name", "source", "rows", "description"], rows("queries"))
    codes = defaultdict(list)
    for c in rows("codes"):
        codes[c["taxonomy"]].append(c)
    found["taxonomies"] = (["name", "codes", "levels"], [
        {"name": name, "codes": len(c), "levels": max(x["level"] for x in c), "line": min(x["line"] for x in c),
         "file": c[0]["file"]} for name, c in codes.items()])
    found["limits"] = (["id", "limit", "description"], [
        {"id": str(r["id"]), "limit": r["text"], "interface": r["interface"], "period": r["period"],
         "description": r["description"], "line": r["line"], "file": r["file"]} for r in rows("limits")])
    ranges = defaultdict(list)
    for r in rows("benchmarks"):
        ranges[r["benchmark"]].append(r)
    found["benchmarks"] = (["name", "group", "stakeholders", "categories"], [
        {"name": name, "group": r[0]["group"], "stakeholders": r[0].get("stakeholders") or "",
         "categories": ", ".join(x["category"] for x in r),
         "line": r[0]["line"], "file": r[0]["file"]} for name, r in ranges.items()])
    found["indicators"] = (["name", "formula", "unit", "benchmarks", "description"], [
        {"name": r["name"], "formula": r["text"], "unit": r["unit"], "benchmarks": r.get("benchmarks") or "",
         "description": r["description"], "line": r["line"], "file": r["file"]} for r in rows("indicators")])
    found["selections"] = (["name", "processors", "of which", "seen as", "size", "description"], [
        {"name": r["name"], "processors": (r.get("elements") + " of " if r.get("elements") not in (None, "", "processors") else "") + r["selectors"],
         "of which": r["condition"], "seen as": r["carrier"],
         "size": r["size"], "description": r["description"], "line": r["line"], "file": r["file"]} for r in rows("selections")])
    found["claims"] = (["name", "words", "stakeholders", "asserts", "by"], [
        {"name": r["name"], "words": r["words"], "stakeholders": r["stakeholders"], "asserts": r["text"],
         "by": r["period"], "line": r["line"], "file": r["file"]} for r in rows("claims")])
    found["stakeholders"] = (["name", "description", "heard"], [
        {"name": r["name"], "description": r["description"],
         "heard": ("no" + (f": {r['why']}" if r.get("why") else "")) if r.get("absent") else "",
         "line": r["line"], "file": r["file"]} for r in rows("stakeholders")])
    found["objections"] = (["name", "stakeholders", "to", "words", "said in"], [
        {"name": r["name"], "stakeholders": r["stakeholders"], "to": r["subject"] or "the model", "words": r["words"],
         "said in": r["origin"], "line": r["line"], "file": r["file"]} for r in rows("objections")])
    found["commitments"] = (["name", "says", "cut in", "note"], [
        {"name": r["exchange"], "says": r["text"], "cut in": r["cuts"], "note": r["note"], "line": r["line"],
         "file": r["file"]} for r in rows("commitments")])
    found["framing"] = (["name", "by", "for", "after", "left out"], [
        {"name": r["question"], "by": r["author"], "for": r["stakeholders"], "after": r.get("after") or "",
         "left out": "; ".join(x["what"] for x in json.loads(r["left_out"] or "[]")),
         "line": r["line"], "file": r["file"]} for r in rows("framing")])
    found["geolayers"] = (["name", "source", "key", "processors", "columns", "description"], [
        {"name": r["name"], "source": r["source"], "key": r["key"], "processors": r["selector"] or "all",
         "columns": r["columns"] or "every interface", "description": r["description"], "line": r["line"],
         "file": r["file"]} for r in rows("geolayers")])
    found["matrices"] = (["name", "processors", "scope", "columns", "description"], [
        {"name": r["name"], "processors": r["selector"] or "all", "scope": r["scope"],
         "columns": r["columns"] or "every interface", "description": r["description"], "line": r["line"],
         "file": r["file"]} for r in rows("matrices")])
    return found


def kinds(directory):
    found = listing(directory)
    return [{"kind": kind, "title": title, "description": description, "count": len(found[kind][1])}
            for kind, title, description in KINDS]


def browse(directory, kind, search="", offset=0, limit=100):
    columns, rows = listing(directory)[kind]
    if search:
        wanted = search.lower()
        rows = [r for r in rows if any(wanted in str(r.get(c, "")).lower() for c in columns)]
    return {"kind": kind, "title": dict((k, t) for k, t, _ in KINDS)[kind], "columns": columns,
            "total": len(rows),
            # "_line" and "_file" say where a row is written, for a jump to it
            "rows": [{**{c: r.get(c) for c in columns}, "_line": r.get("line") or 0, "_file": r.get("file") or ""}
                     for r in rows[offset:offset + limit]]}


def _related(title, kind, found, keep, limit=200):
    columns, rows = found[kind]
    rows = [r for r in rows if keep(r)]
    return {"title": title, "kind": kind, "columns": columns, "total": len(rows),
            "rows": [{c: r.get(c) for c in columns} for r in rows[:limit]]} if rows else None


def detail(directory, kind, key):
    """One row of a kind: its fields, where it is written, and what has to do with it."""
    found = listing(directory)
    columns, rows = found[kind]
    row = next((r for r in rows if str(r[columns[0]]) == key), None)
    if row is None:
        return None
    tables = _tables(directory)
    related = []

    def also(*args, **kwargs):
        section = _related(*args, **kwargs)
        if section:
            related.append(section)

    def under(path):
        return lambda r: r["path"].startswith(path + ".") and "." not in r["path"][len(path) + 1:]

    def touches(path):
        return lambda e: e["provider"].rsplit(".", 1)[0] == path or e["receiver"].rsplit(".", 1)[0] == path
    if kind in ("processors", "archetypes"):
        path = row["path"]
        also("Its interfaces", "interfaces", found, lambda i: i["processor"] == path)
        also("Processors inside it", "processors", found, under(path))
        also("Populations of it", "populations", found, lambda p: p["archetype"] == path)
        also("Exchanges with others", "exchanges", found, touches(path))
        also("Limits", "limits", found, lambda r: r["interface"].rsplit(".", 1)[0] == path)
    elif kind == "systems":
        name = "" if key == "(unnamed)" else key
        also("Its processors", "processors", found, lambda p: p["system"] == name)
        also("Its populations", "populations", found, lambda p: p["system"] == name)
    elif kind == "populations":
        also("What each member is", "archetypes", found, lambda p: p["path"] == row["archetype"])
        also("Interfaces of each member", "interfaces", found, lambda i: i["processor"] == row["archetype"])
        also("Exchanges", "exchanges", found, touches(row["name"]))
    elif kind == "interfaces":
        definitions = [d for d in tables("definitions") if d["tgt_pop"] == -1 and d["tgt_idx"] == row["var"]] \
            if row["var"] >= 0 else []
        if definitions:
            related.append({"title": "What gives it a value", "kind": "", "columns": ["statement", "origin", "rule", "observer"],
                            "total": len(definitions),
                            "rows": [{"statement": d["text"], "origin": d["origin"], "rule": d["rule"],
                                      "observer": d["observer"]} for d in definitions]})
        also("Its processor", "processors", found, lambda p: p["path"] == row["processor"])
        also("Its carrier", "carriers", found, lambda c: c["name"] == row["carrier"])
        also("Exchanges", "exchanges", found, lambda e: key in (e["provider"], e["receiver"]))
        also("Limits", "limits", found, lambda r: r["interface"] == key)
    elif kind == "carriers":
        also("Kinds of it", "carriers", found, lambda c: c["broader"] == key)
        also("Interfaces that carry it", "interfaces", found, lambda i: i["carrier"] == key)
        also("Exchanges of it", "exchanges", found, lambda e: e["carrier"] == key)
    elif kind == "exchanges":
        also("Its ends", "interfaces", found, lambda i: i["interface"] in (row["provider"], row["receiver"]))
    elif kind == "parameters":
        settings = [s for s in tables("scenarios") if s["parameter"] == key]
        if settings:
            related.append({"title": "Scenarios that set it", "kind": "scenarios", "columns": ["name", "value"],
                            "total": len(settings),
                            "rows": [{"name": s["scenario"], "value": s["text"]} for s in settings]})
        also("Variations that vary it", "variations", found, lambda v: key in v["parameters"].split(", "))
    elif kind == "scenarios":
        settings = [s for s in tables("scenarios") if s["scenario"] == key]
        if settings:
            related.append({"title": "What it sets", "kind": "parameters", "columns": ["name", "value"],
                            "total": len(settings),
                            "rows": [{"name": s["parameter"], "value": s["text"]} for s in settings]})
    elif kind == "variations":
        cases = defaultdict(dict)
        for c in tables("cases"):
            if c["variation"] == key:
                cases[c["case"]][c["parameter"]] = c["text"]
        names = row["parameters"].split(", ") if row["parameters"] else []
        related.append({"title": "Its cases", "kind": "", "columns": ["case", *names], "total": len(cases),
                        "rows": [{"case": name, **values} for name, values in list(cases.items())[:200]]})
    elif kind == "sources":
        also("Queries of it", "queries", found, lambda q: q["source"] == key)
        also("Populations made from it", "populations", found, lambda p: p["source"] == key)
        also("Variations made from it", "variations", found, lambda v: v["source"] == key)
    elif kind == "queries":
        also("Its source", "sources", found, lambda s: s["name"] == row["source"])
        also("Populations made from it", "populations", found, lambda p: p["source"] == key)
    elif kind == "taxonomies":
        codes = [c for c in tables("codes") if c["taxonomy"] == key]
        related.append({"title": "Its codes", "kind": "", "columns": ["code", "label", "parent", "level", "weight"],
                        "total": len(codes),
                        "rows": [{k: c[k] for k in ("code", "label", "parent", "level", "weight")} for c in codes[:500]]})
    elif kind == "limits":
        also("The interface it is of", "interfaces", found, lambda i: i["interface"] == row["interface"])
    elif kind == "benchmarks":
        ranges = [r for r in tables("benchmarks") if r["benchmark"] == key]
        related.append({"title": "Its ranges", "kind": "", "columns": ["range", "unit", "category", "label"],
                        "total": len(ranges),
                        "rows": [{"range": f"{r['left']}{r['low']:g}, {r['high']:g}{r['right']}", "unit": r["unit"],
                                  "category": r["category"], "label": r["label"]} for r in ranges]})
        also("Indicators judged by it", "indicators", found, lambda i: key in i["benchmarks"].split(", "))
    elif kind == "indicators":
        also("Benchmarks that judge it", "benchmarks", found, lambda b: b["name"] in row["benchmarks"].split(", "))
    hidden = ("line", "file", "var")
    return {"kind": kind, "title": dict((k, t) for k, t, _ in KINDS)[kind], "key": key,
            "fields": [{"name": k, "value": v} for k, v in row.items() if k not in hidden and v not in ("", None)],
            "line": row.get("line") or 0, "file": row.get("file") or "", "related": related}
