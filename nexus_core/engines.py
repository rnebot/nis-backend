"""Engines: what a part of a model can be asked of.

NIS does not repeat what mature methods already do. It states a part of a model (a selection),
hands it to an engine, and lets the analyst decide what to do with the answer. An engine may
be native (it runs here, on the build) or outside (another tool, in its own environment).

Every engine states six things, in words, before it is asked anything:

    accepts   which parts of a model it can be asked about
    mapping   how what NIS has is turned into what the engine reads
    gives     what comes back
    sure      how far the answer can be trusted, and what it leaves out
    runs      where and how it runs, and how long it takes
    needs     what has to be there: a solved scenario, an installed tool, a database

What an engine accepts is also worked out on the model, processor by processor, so that a
diagram can show what can be picked for it before anything is picked: the engine is chosen
first, then the part.

Engines are reached through questions. A question is said in plain words, has a scope (what it
is asked of) and a shape of answer; several engines may answer the same question, and because
the shape is that of the question their answers can be set side by side. A question no engine
answers yet is still listed: it says what the tool is meant to be asked.

    scope   part    a part of the model, cut out: what crosses its edge is taken as it is
            focus   the whole model is worked on; a selection says what the answer is read of
            whole   the whole model, nothing to pick
    shape   structure (processors or selections, as text for a model), table, ranges (numbers
            that are not single values), states (several ways the model can be), split (shares
            among those who claim)

An answer is never merged by itself. The analyst takes it into the model literally (as text,
under a comment that says where it came from) or keeps it by reference (a file of the case
study, in `contributions/`). Both carry the same provenance: the engine and its version, when
it was asked, of which part, on which build, with which options.
"""
import datetime
import json
import os
import re
import subprocess
from pathlib import Path

from . import __version__, loops, possible, selections, sharing, store

FOLDER = "contributions"


class EngineError(Exception):
    pass


# -- what a model looks like to an engine -----------------------------------------------------

def _model(directory):
    processors = [p for p in store.rows(store.read_table(directory, "processors")) if not p["archetype"]]
    paths = sorted(p["path"] for p in processors)
    leaves = {p for p in paths if not any(o.startswith(p + ".") for o in paths)}
    gives, takes = set(), set()
    exchanges = store.rows(store.read_table(directory, "exchanges"))
    for e in exchanges:
        gives.add(e["provider_node"])
        takes.add(e["receiver_node"])
    return paths, leaves, gives, takes, exchanges


# -- native: the part as one processor -----------------------------------------------------------

def _box_admits(directory):
    paths = _model(directory)[0]
    return {p: "" for p in paths}


def _box(directory, part, options):
    name = re.sub(r"\W", "_", options.get("name") or part["spec"].get("selection") or "Part") or "Part"
    text = selections.as_processor(part["box"], name)
    known = sum(1 for b in part["box"] if b["value"] is not None)
    return {"summary": f"{len(part['members'])} processors stand as one, '{name}', with {len(part['box'])} interfaces "
                       f"({known} with an amount)" + ("" if part["scenario"] else "; nothing is solved, so no amounts"),
            "tables": [{"title": "What it takes, gives and holds",
                        "columns": ["role", "direction", "carrier", "value", "unit", "from"],
                        "rows": [[b["role"], b["direction"], b["carrier"], b["value"], b["unit"], b["from"]] for b in part["box"]]}],
            "text": text}


# -- native: loops ---------------------------------------------------------------------------------

def _loops_admits(directory):
    paths, leaves, gives, takes, _ = _model(directory)
    out = {}
    for p in paths:
        if p not in leaves:
            out[p] = "It has parts: a loop is looked for among the parts"
        elif p not in gives or p not in takes:
            out[p] = "It does not both take from and give to another processor, so no loop passes through it"
        else:
            out[p] = ""
    return out


def _loops(directory, part, options):
    members = set(part["members"])
    inside = [(e["provider"].rsplit(".", 1)[0], e["receiver"].rsplit(".", 1)[0], e) for e in part["inside"]]
    groups = loops.components(sorted(members), [(a, b) for a, b, e in inside
                                                 if loops.among_peers(a, b, e["provider"], e["receiver"])])
    cycles, rows, text = [], [], []
    declared = store.read_table(directory, "selections")
    taken = {s["name"]: s["members"] for s in (store.rows(declared) if declared is not None else [])}
    n = 0
    for group in groups:
        # A loop already in the model under a name keeps it; a new one takes a name not in use
        name = next((k for k, members in taken.items() if members == ", ".join(group)), "")
        while not name:
            n += 1
            name = "" if f"Loop{n}" in taken else f"Loop{n}"
        own = [e for a, b, e in inside if a in group and b in group]
        amounts = [e["amount"] for e in own]
        told = all(a is not None for a in amounts)
        cycles.append({"name": name, "known": name in taken, "processors": group, "exchanges": len(own),
                      "carriers": sorted({e["carrier"] for e in own}), "determined": told})
        for e in own:
            rows.append([name, e["provider"], e["receiver"], e["carrier"], e["amount"]])
        if name in taken:
            continue
        text.append(f"selection {name} \"A loop of {len(group)} processors found on {datetime.date.today().isoformat()}\" of "
                    + ", ".join(group))
    if not groups:
        summary = "No loop: no processor of this part is reached again from itself"
    else:
        open_ = sum(1 for g in cycles if not g["determined"])
        summary = f"{len(groups)} loop{'s' if len(groups) != 1 else ''}, of {sum(len(g) for g in groups)} processors in all" \
                  + (f"; in {open_} some amount going round is not determined" if open_ and part["scenario"] else "")
    return {"summary": summary,
            "tables": [{"title": "Loops", "columns": ["loop", "processors", "exchanges", "carriers", "amounts"],
                        "rows": [[g["name"], ", ".join(g["processors"]), g["exchanges"], ", ".join(g["carriers"]),
                                  "not solved" if not part["scenario"] else "all determined" if g["determined"]
                                  else "not all determined"] for g in cycles]},
                       {"title": "What goes round", "columns": ["loop", "from", "to", "carrier", "amount"], "rows": rows}],
            "text": "\n".join(text) + ("\n" if text else "")}


# -- native: the account of a loop, and how far outflows are taken up --------------------------

def _account_admits(directory):
    paths, _, _, _, exchanges = _model(directory)
    inside = {p for group in loops.components(paths, [
        (e["provider_node"], e["receiver_node"]) for e in exchanges
        if loops.among_peers(e["provider_node"], e["receiver_node"], e["provider_interface"], e["receiver_interface"])])
        for p in group}
    return {p: "" if p in inside else "It is in no loop" for p in paths}


def _account(directory, part, options):
    if not part["scenario"]:
        raise EngineError("Nothing is solved yet: the account of a loop reads the amounts of a solved scenario")
    found = loops.account(directory, part["scenario"], part["period"], within=part["members"])
    if not found["loops"]:
        return {"summary": "No loop lies wholly within this part", "tables": [], "text": ""}
    cycling = [r for r in found["rows"] if r["line"] == "cycling" and r["value"]]
    most = max(cycling, key=lambda r: r["value"], default=None)
    summary = f"{len(found['loops'])} loop{'s' if len(found['loops']) != 1 else ''}" + (
        f"; most comes back of {most['carrier']} in {most['loop']}: {most['value']:.0%} of what its processors take"
        if most else "; nothing comes back in any of them")
    return {"summary": summary,
            "tables": [{"title": "Loops", "columns": ["loop", "processors", "carriers"],
                        "rows": [[g["name"], ", ".join(g["processors"]), ", ".join(g["carriers"])] for g in found["loops"]]},
                       {"title": "The account", "columns": ["loop", "carrier", "line", "value", "unit", "note"],
                        "rows": [[r["loop"], r["carrier"], r["line"], r["value"], r["unit"], r["note"]] for r in found["rows"]]}],
            "text": ""}


def _taken_admits(directory):
    paths = _model(directory)[0]
    processors = {p["id"]: p["path"] for p in store.rows(store.read_table(directory, "processors")) if not p["archetype"]}
    gives = {processors[i["processor_id"]] for i in store.rows(store.read_table(directory, "interfaces"))
             if i["processor_id"] in processors and i["role"] == "flow" and i["direction"] == "out"}
    return {p: "" if p in gives else "It gives nothing: it has no flow out" for p in paths}


def _taken(directory, part, options):
    if not part["scenario"]:
        raise EngineError("Nothing is solved yet: this reads the amounts of a solved scenario")
    rows = loops.account(directory, part["scenario"], part["period"], within=part["members"])["outflows"]
    nowhere = [r for r in rows if r["goes nowhere"]]
    return {"summary": f"{len(rows)} outflows; {len(nowhere)} go nowhere in the model, wholly or in part",
            "tables": [{"title": "What is given, and how far it is taken up",
                        "columns": ["processor", "interface", "carrier", "gives", "taken by others", "share taken",
                                    "goes nowhere", "unit", "taken by"],
                        "rows": [[r["processor"], r["interface"], r["carrier"], r["gives"], r["taken by others"],
                                  r["share taken"], r["goes nowhere"], r["unit"], r["taken by"]] for r in rows]}],
            "text": ""}


# -- native: the states that are possible, and the statements that clash -------------------------

def _all_admitted(directory):
    return {p: "" for p in _model(directory)[0]}


def _assumed(options):
    try:
        tolerance = float(options.get("tolerance") or 0) / 100
    except ValueError:
        raise EngineError("How far observed values may be off is a number, in percent")
    if not 0 <= tolerance < 1:
        raise EngineError("How far observed values may be off is between 0 and 100 percent")
    return tolerance, (options.get("not negative") or "yes").lower() not in ("no", "false", "0")


POSSIBLE_OPTIONS = [
    {"name": "tolerance", "title": "Observed values may be off by (%)", "help": "0: exactly as written"},
    {"name": "not negative", "title": "Amounts are not negative", "help": "yes or no", "choices": ["yes", "no"]}]


def _states(directory, part, options):
    tolerance, floor = _assumed(options)
    scenario = part["scenario"] or "base"
    whole = len(part["members"]) == part["of"]
    try:
        found = possible.states(directory, scenario, part["period"] or None, None if whole else part["members"], tolerance, floor)
    except ValueError as e:
        raise EngineError(str(e))
    said = f"{found['statements']} statements on {found['variables']} variables"
    if not found["exists"]:
        return {"summary": f"No state satisfies them all ({said}); ask which statements cannot hold together",
                "tables": [], "text": ""}
    moving = [r for r in found["ranges"] if not r["one value"]]
    endless = sum(1 for r in moving if r["low"] is None or r["high"] is None)
    summary = f"A state exists ({said}). Of {len(found['ranges'])} variables looked at, {len(found['ranges']) - len(moving)} " \
              f"can only be one value and {len(moving)} can move" + (f", {endless} of them without end" if endless else "") \
              + (f"; {found['more']} more were not looked at" if found["more"] else "") \
              + (f"; {found['left_out']} statements the solver dismissed are left out" if found["left_out"] else "") \
              + (f"; {found['not_linear']} relations that are not linear are left out" if found["not_linear"] else "")
    def row(r):
        return [r["processor"], r["interface"], r["carrier"], r["low"], r["high"], r["unit"], r["held low by"], r["held high by"]]
    columns = ["processor", "interface", "carrier", "low", "high", "unit", "held low by", "held high by"]
    return {"summary": summary,
            "tables": [{"title": "What can move, and what holds it", "columns": columns, "rows": [row(r) for r in moving]},
                       {"title": "What can only be one value", "columns": columns[:6],
                        "rows": [row(r)[:6] for r in found["ranges"] if r["one value"]][:500]}],
            "text": ""}


def _clashes(directory, part, options):
    tolerance, floor = _assumed(options)
    try:
        found = possible.clashes(directory, part["scenario"] or "base", part["period"] or None, tolerance, floor)
    except ValueError as e:
        raise EngineError(str(e))
    if not found["clashes"]:
        return {"summary": f"All {found['statements']} statements can hold together", "tables": [], "text": ""}
    rows = []
    for n, clash in enumerate(found["clashes"], 1):
        for s in clash["statements"]:
            rows.append([n, "smallest set" if clash["smallest"] else "would have to give", s["statement"], s["says"],
                         s["observer"], s["kind"], s["file"], s["line"]])
    return {"summary": f"{len(found['clashes'])} sets of statements cannot hold together"
                       + (", and there are more" if found["more"] else "")
                       + (f"; {found['not_linear']} relations that are not linear are left out" if found["not_linear"] else ""),
            "tables": [{"title": "Statements that cannot hold together: leave any one of a set out and the rest of it can",
                        "columns": ["set", "", "statement", "says", "observer", "kind", "file", "line"], "rows": rows}],
            "text": ""}


# -- native: sharing a limit among those who claim it -----------------------------------------

def _share_options(directory=None):
    return [{"name": "limit", "title": "Limit", "help": "The text of one limit, as the model writes it; empty for all"}]


def _share(directory, part, options):
    if not part["scenario"]:
        raise EngineError("Nothing is solved yet: the claims are the amounts of a solved scenario")
    found = sharing.shares(directory, part["scenario"], part["period"] or None, " ".join((options.get("limit") or "").split()) or None)
    if not found["limits"]:
        return {"summary": "The model has no limit with an upper end" + (" written so" if options.get("limit") else ""),
                "tables": [], "text": ""}
    short = [l for l in found["limits"] if l.get("short")]
    rows, about = [], []
    for l in found["limits"]:
        about.append([l["limit"], l["there is"], l.get("claimed"), l.get("short"), l["unit"],
                      l["why"] or ("to be shared" if l.get("short") else "enough for all that is claimed"), l["file"], l["line"]])
        for c in l["claimants"] if l.get("short") else []:
            rows.append([l["limit"], c["claimant"], c["claims"], *[c[rule] for rule in sharing.RULES], l["unit"]])
    return {"summary": f"{len(found['limits'])} limit{'s' if len(found['limits']) != 1 else ''}; "
                       + (f"{len(short)} with less than is claimed, shared by {len(sharing.RULES)} rules side by side"
                          if short else "none has less than is claimed of it"),
            "tables": [{"title": "The limits", "columns": ["limit", "there is", "claimed", "short by", "unit", "", "file", "line"],
                        "rows": about},
                       {"title": "What each would get, rule by rule",
                        "columns": ["limit", "claimant", "claims", *sharing.RULES, "unit"], "rows": rows}],
            "text": ""}


# -- outside: Brightway --------------------------------------------------------------------------

BW_PYTHON = Path(os.environ.get("NIS_BRIGHTWAY_PYTHON", Path.home() / ".venvs" / "nis-bw" / "bin" / "python"))
BW_DATA = Path(os.environ.get("NIS_BRIGHTWAY_DIR", Path.home() / ".cache" / "nis-bw"))
BW_SCRIPT = r'''
import json, sys
import bw2data as bd
ask = json.loads(sys.stdin.read())
out = {"version": ".".join(str(v) for v in bd.__version__) if isinstance(bd.__version__, tuple) else str(bd.__version__)}
if ask["what"] == "projects":
    found = []
    for p in bd.projects:
        bd.projects.set_current(p.name)
        found += [f"{p.name} / {d}" for d in bd.databases if "biosphere" not in d]
    out["databases"] = found
else:
    project, database = ask["database"].split(" / ", 1)
    bd.projects.set_current(project)
    db = bd.Database(database)
    hits = db.search(ask["words"])[:8]
    out["hits"] = [{"name": a["name"], "unit": a.get("unit", ""), "location": a.get("location", ""), "code": a["code"]} for a in hits]
    chosen = next((a for a in hits if a["code"] == ask.get("code")), hits[0] if hits else None)
    if chosen is not None:
        out["chosen"] = {"name": chosen["name"], "unit": chosen.get("unit", ""), "code": chosen["code"]}
        inputs = [{"name": e.input["name"], "unit": e.input.get("unit", ""), "amount": float(e["amount"])}
                  for e in chosen.technosphere() if e.input != chosen]
        inputs.sort(key=lambda i: -abs(i["amount"]))
        out["inputs"] = inputs
        out["nature"] = len(list(chosen.biosphere()))
print("\n@@" + json.dumps(out))
'''


def _brightway(ask):
    if not BW_PYTHON.exists():
        raise EngineError(f"Brightway is not installed where it is looked for ({BW_PYTHON})")
    try:
        done = subprocess.run([str(BW_PYTHON), "-c", BW_SCRIPT], input=json.dumps(ask), capture_output=True, text=True,
                              timeout=180, env={**os.environ, "BRIGHTWAY2_DIR": str(BW_DATA)})
    except subprocess.TimeoutExpired:
        raise EngineError("Brightway did not answer in three minutes")
    marked = [line for line in done.stdout.splitlines() if line.startswith("@@")]
    if done.returncode or not marked:
        raise EngineError("Brightway failed: " + (done.stderr.strip().splitlines() or ["no answer"])[-1][:300])
    return json.loads(marked[-1][2:])


def _brightway_admits(directory):
    paths, leaves, *_ = _model(directory)
    return {p: "" if p in leaves else "It has parts: Brightway is asked about one processor that is not opened further here" for p in paths}


def _brightway_options():
    try:
        databases = _brightway({"what": "projects"})["databases"]
    except EngineError:
        databases = []
    return [{"name": "database", "title": "Database", "help": "The Brightway project and database searched", "choices": databases},
            {"name": "words", "title": "Words", "help": "What is searched for; empty for the name of the processor"},
            {"name": "code", "title": "Activity", "help": "The code of one of the activities found, to see that one; empty for the first"}]


def _brightway_ask(directory, part, options):
    if not options.get("database"):
        raise EngineError("Which database: choose one of those Brightway has")
    path = part["members"][0]
    words = options.get("words") or re.sub(r"(?<=[a-z])(?=[A-Z])|_", " ", path.rsplit(".", 1)[-1])
    found = _brightway({"what": "activity", "database": options["database"], "words": words, "code": options.get("code") or ""})
    tables = [{"title": f"Activities found for '{words}'", "columns": ["name", "unit", "location", "code"],
               "rows": [[h["name"], h["unit"], h["location"], h["code"]] for h in found["hits"]]}]
    text, summary = "", f"Nothing in {options['database']} is found for '{words}'"
    if found.get("chosen"):
        chosen, inputs = found["chosen"], found["inputs"]
        tables.append({"title": f"What one {chosen['unit']} of '{chosen['name']}' takes from other activities",
                       "columns": ["input", "amount", "unit"], "rows": [[i["name"], i["amount"], i["unit"]] for i in inputs]})
        summary = f"'{chosen['name']}' stands behind {path}: it takes from {len(inputs)} other activities " \
                  f"and has {found['nature']} exchanges with nature"
        top = inputs[:int(options.get("keep") or 8)]
        names = [re.sub(r"\W+", "_", i["name"]).strip("_")[:40] for i in top]
        text = f"// {len(inputs) - len(top)} smaller inputs are left out\n" if len(inputs) > len(top) else ""
        text += f"// per {chosen['unit']} of '{chosen['name']}' ({chosen['code']})\n" + "\n".join(
            f"//   {n} = {i['amount']:g} [{i['unit']}]" for n, i in zip(names, top)) + "\n"
    return {"summary": summary, "tables": tables, "text": text, "engine_version": found.get("version", "")}


# -- the registry ------------------------------------------------------------------------------------

QUESTIONS = [
    {"id": "as_one", "question": "What is this part, seen as one processor?", "scope": "part", "shape": "structure"},
    {"id": "loops", "question": "What loops are there?", "scope": "part", "shape": "structure"},
    {"id": "behind", "question": "What is behind this processor?", "scope": "part", "shape": "table"},
    {"id": "loop_account", "question": "How far does this loop close, and what does closing it take?", "scope": "focus", "shape": "table"},
    {"id": "reusable", "question": "How reusable is this waste?", "scope": "focus", "shape": "table"},
    {"id": "possible", "question": "What states of the model are possible, and what binds?", "scope": "whole", "shape": "ranges"},
    {"id": "clash", "question": "Which statements cannot hold together?", "scope": "whole", "shape": "table"},
    {"id": "share", "question": "How can a limit be shared among those who claim it?", "scope": "focus", "shape": "split"},
    {"id": "holds_together", "question": "Would those who take part in this arrangement stay in it, and what does each add?",
     "scope": "part", "shape": "split"},
    {"id": "preferred", "question": "Which way does each stakeholder prefer, by the weights they give to the indicators?",
     "scope": "whole", "shape": "table"},
]

ENGINES = [
    {"id": "box", "name": "As one processor", "kind": "native", "answers": "as_one",
     "accepts": "Any part of the model: one processor or many, at any level, seen whole or as one carrier.",
     "mapping": "None: what crosses the edge of the part is added up by carrier and direction; what it holds and ties to "
                "nothing is added too.",
     "gives": "One processor that stands for the part (a surrogate), written in the language, with the amounts of a solved scenario.",
     "sure": "Exact for what the model states. What happens inside is lost on purpose. Amounts not determined stay without a number.",
     "runs": "Here, at once.",
     "needs": "A built model; a solved scenario for the amounts.",
     "rule": {"min": 1, "max": None}, "options": lambda: [
         {"name": "name", "title": "Name", "help": "The name of the processor that stands for the part"}],
     "admits": _box_admits, "ask": _box},
    {"id": "loops", "name": "Loops", "kind": "native", "answers": "loops",
     "accepts": "Two or more processors without parts that both take from and give to others. A processor with parts is "
                "not accepted: its parts are.",
     "mapping": "Processors are nodes, exchanges inside the part are arrows; what crosses the edge of the part is not followed.",
     "gives": "The loops: sets of processors each of which is reached again from itself, the exchanges that go round, and "
              "whether their amounts are determined. Each loop can be taken into the model as a named selection.",
     "sure": "The loops are certain, as far as the exchanges are stated. A loop that closes outside the part is not seen. "
             "It says that amounts go round, not how much settles: the loop is not solved here. A loop the model "
             "already names as a selection keeps that name and is not written again.",
     "runs": "Here, at once.",
     "needs": "A built model; a solved scenario to say which amounts are determined.",
     "rule": {"min": 2, "max": None}, "options": lambda: [], "admits": _loops_admits, "ask": _loops},
    {"id": "account", "name": "Account of a loop", "kind": "native", "answers": "loop_account",
     "accepts": "Processors that are in a loop. The loops that lie wholly within what is picked are accounted.",
     "mapping": "None: the amounts of the exchanges and interfaces of a solved scenario are added up, carrier by carrier.",
     "gives": "For each loop and carrier: what enters, what goes between its processors, what comes back and its share "
              "(the cycling index of Finn), what is used up or kept, what leaves, what goes nowhere, and the funds held.",
     "sure": "Exact bookkeeping of what the model states. It says how the loop is, not whether it is good, nor whether "
             "it could close further. Where a processor makes a carrier, what comes back of it is not told.",
     "runs": "Here, at once.",
     "needs": "A solved scenario.",
     "rule": {"min": 2, "max": None}, "options": lambda: [], "admits": _account_admits, "ask": _account},
    {"id": "taken", "name": "Outflows taken up", "kind": "native", "answers": "reusable",
     "accepts": "Processors that give something: any with a flow out.",
     "mapping": "None: what each flow out gives is set against what the exchanges that leave it carry.",
     "gives": "For each flow out: how much others take, the share, how much goes nowhere in the model, and who takes it.",
     "sure": "Exact for what the model states. It does not know which outflows are waste: all are listed. What could "
             "be taken but is not (for want of quality, capacity or place) is not seen.",
     "runs": "Here, at once.",
     "needs": "A solved scenario.",
     "rule": {"min": 1, "max": None}, "options": lambda: [], "admits": _taken_admits, "ask": _taken},
    {"id": "states", "name": "Possible states", "kind": "native", "answers": "possible",
     "accepts": "The whole model, as compiled. What is picked says which variables are given a range; with nothing "
                "picked, all of them up to a number.",
     "mapping": "Every relation of the model is an equation and every limit a bound, all meant to hold at once "
                "(the problem view). Relations that are not linear are left out.",
     "gives": "Whether any state satisfies everything; and for each variable how low and how high it can go while "
              "the rest still holds, with the limit that stops it at each end.",
     "sure": "Exact for the linear part of the model and for what is assumed (amounts not negative, how far observed "
             "values may be off). A range is what the statements allow, not what is likely. Statements the reference "
             "solver dismissed are left out.",
     "runs": "Here, with a solver of linear programs (HiGHS); two searches for each variable looked at, seconds.",
     "needs": "A built model; a solved scenario, to leave out what was dismissed.",
     "rule": {"min": 1, "max": None}, "options": lambda: POSSIBLE_OPTIONS, "admits": _all_admitted, "ask": _states},
    {"id": "clashes", "name": "Statements that clash", "kind": "native", "answers": "clash",
     "accepts": "The whole model, as compiled; nothing is to be picked.",
     "mapping": "As for the possible states, with every statement kept, also those the reference solver dismissed.",
     "gives": "Sets of statements that cannot hold together, each as small as can be: leave any one of a set out and "
              "the rest of it can hold. Each statement with its line of the model.",
     "sure": "Each set does clash. There may be other sets; after each, the statement the policy ranks last is let go "
             "to look for the next, and that choice shapes what is found after. Very large sets are told as what "
             "would have to give, not as a smallest set.",
     "runs": "Here, with a solver of linear programs (HiGHS); many searches, seconds to a minute.",
     "needs": "A built model.",
     "rule": {"min": 1, "max": None}, "options": lambda: POSSIBLE_OPTIONS, "admits": _all_admitted, "ask": _clashes},
    {"id": "share", "name": "Sharing rules", "kind": "native", "answers": "share",
     "accepts": "The whole model, as compiled; nothing is to be picked. A limit can be named.",
     "mapping": "A limit with an upper end is what there is. What adds into the limited amount (parts of a whole, kinds "
                "of a carrier, what exchanges bring) are those who claim, each for its amount in the solved scenario.",
     "gives": "For each limit: what there is, what is claimed, and, when that is more, what each would get by four "
              "rules side by side: proportional, equal awards, equal losses, and the rule of the Talmud.",
     "sure": "Each rule is exact, and each is fair in its own sense; none is chosen, and choosing is not a matter of "
             "calculation. The claims are taken as the model has them: whether they are needs or wishes it does not say.",
     "runs": "Here, at once.",
     "needs": "A solved scenario, and limits in the model.",
     "rule": {"min": 1, "max": None}, "options": _share_options, "admits": _all_admitted, "ask": _share},
    {"id": "brightway", "name": "Brightway", "kind": "outside", "answers": "behind",
     "accepts": "One processor without parts: a black box whose inside is to be understood.",
     "mapping": "By words: the name of the processor, or words given, are searched for among the activities of a database. "
                "The analyst chooses the activity; NIS does not claim they are the same thing.",
     "gives": "The activities found, and for the one chosen what it takes from other activities per unit, largest first.",
     "sure": "As sure as the database and as the match of the processor with the activity, which is a judgement. "
             "Amounts are per unit of the activity, not scaled to the model.",
     "runs": "Outside, in Brightway's own environment, as a separate process; seconds.",
     "needs": "Brightway installed in its environment, and a project with a database.",
     "rule": {"min": 1, "max": 1}, "options": _brightway_options, "admits": _brightway_admits, "ask": _brightway_ask,
     "available": lambda: "" if BW_PYTHON.exists() else f"Not installed: no {BW_PYTHON}"},
]
POINTS = ("accepts", "mapping", "gives", "sure", "runs", "needs")


def engine_of(engine_id):
    found = next((e for e in ENGINES if e["id"] == engine_id), None)
    if found is None:
        raise EngineError(f"There is no engine '{engine_id}'")
    return found


def question_of(question_id):
    return next(q for q in QUESTIONS if q["id"] == question_id)


def questions():
    """What the tool can be asked, and by which engines each question is answered; none yet for some."""
    return [{**q, "engines": [e["id"] for e in ENGINES if e["answers"] == q["id"]]} for q in QUESTIONS]


def listing():
    """The engines and what each states of itself."""
    return [{"id": e["id"], "name": e["name"], "kind": e["kind"], "rule": e["rule"], "answers": e["answers"],
             "question": question_of(e["answers"])["question"], "scope": question_of(e["answers"])["scope"],
             "shape": question_of(e["answers"])["shape"],
             "unavailable": e["available"]() if "available" in e else "",
             "statement": [{"point": p, "words": e[p]} for p in POINTS]} for e in ENGINES]


def admitted(directory, engine_id):
    """What of this model the engine can be asked about: every processor, and why not where not."""
    engine = engine_of(engine_id)
    reasons = engine["admits"](directory)
    return {"engine": engine["id"], "rule": engine["rule"], "options": engine["options"](),
            "admitted": sorted(p for p, why in reasons.items() if not why),
            "refused": {p: why for p, why in reasons.items() if why}}


def fit(directory, engine, part):
    """Why this part cannot be asked of this engine; nothing when it can. Processors the engine does
    not admit are left out of the part, and said."""
    reasons = engine["admits"](directory)
    kept = [m for m in part["members"] if not reasons.get(m)]
    low, high = engine["rule"]["min"], engine["rule"]["max"]
    if len(kept) < low:
        return kept, f"'{engine['name']}' needs at least {low} processor{'s' if low != 1 else ''} it accepts; this part has {len(kept)}"
    if high is not None and len(kept) > high:
        return kept, f"'{engine['name']}' is asked about {high} processor{'s' if high != 1 else ''} at a time; this part has {len(kept)}"
    return kept, ""


def ask(directory, engine_id, spec, options=None):
    """Ask an engine about a part. The answer carries where it came from."""
    engine = engine_of(engine_id)
    if "available" in engine and engine["available"]():
        raise EngineError(engine["available"]())
    options = {k: str(v).strip() for k, v in (options or {}).items() if str(v or "").strip()}
    part = selections.resolve(directory, spec)
    kept, problem = fit(directory, engine, part)
    if problem:
        raise EngineError(problem)
    left_out = [m for m in part["members"] if m not in kept]
    if left_out:
        scenario = part["scenario"]
        part = selections.resolve(directory, {"processors": kept, **{k: v for k, v in part["spec"].items()
                                                                      if k in ("carrier", "scenario")}})
        part["spec"] = {**selections.clean(spec), **({"scenario": scenario} if scenario else {})}
    answer = engine["ask"](directory, part, options)
    version = answer.pop("engine_version", "") or __version__
    return {**answer,
            "shape": question_of(engine["answers"])["shape"],
            "provenance": {"question": question_of(engine["answers"])["question"], "engine": engine["id"], "engine_name": engine["name"], "kind": engine["kind"], "version": version,
                           "asked": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                           "build": directory.name, "selection": selections.clean(spec), "options": options,
                           "members": part["members"], "left_out": left_out,
                           "scenario": part["scenario"], "period": part["period"]}}


# -- what the analyst does with an answer ------------------------------------------------------------

def said(provenance):
    """Where an answer came from, in one line."""
    spec = provenance["selection"]
    of = spec.get("selection") or ", ".join(spec.get("paths", []) + spec.get("processors", [])) or "the whole model"
    return f"{provenance['engine_name']} ({provenance['kind']}, {provenance['version']}), asked {provenance['asked']} of {of}" \
        + (f", scenario {provenance['scenario']}" if provenance["scenario"] else "")


def literal(answer, reference=""):
    """The answer as text for a model, under a comment that says where it came from."""
    if not (answer.get("text") or "").strip():
        raise EngineError("This answer has nothing that can be written into a model; keep it by reference")
    head = f"// From {said(answer['provenance'])}" + (f"; kept as {reference}" if reference else "")
    return f"\n{head}\n{answer['text'].rstrip()}\n"


def keep(folder, answer, note=""):
    """Keep an answer by reference, with the case study."""
    provenance = answer.get("provenance") or {}
    if not provenance.get("engine"):
        raise EngineError("Only an answer of an engine can be kept")
    target = folder / FOLDER
    target.mkdir(exist_ok=True)
    stamp = re.sub(r"\D", "", provenance["asked"])[:14]
    name = f"{stamp}-{provenance['engine']}"
    n = 1
    while (target / f"{name}.json").exists():
        n += 1
        name = f"{stamp}-{provenance['engine']}-{n}"
    (target / f"{name}.json").write_text(json.dumps({**answer, "note": note}, indent=1) + "\n")
    return name


def kept(folder, name=None):
    """The answers kept with a case study, newest first; or one of them, whole."""
    target = folder / FOLDER
    if name is not None:
        if not re.fullmatch(r"[\w-]+", name) or not (target / f"{name}.json").exists():
            raise EngineError(f"No answer is kept as '{name}'")
        return {"name": name, **json.loads((target / f"{name}.json").read_text())}
    found = []
    for path in sorted(target.glob("*.json"), reverse=True) if target.is_dir() else []:
        try:
            one = json.loads(path.read_text())
            found.append({"name": path.stem, "summary": one.get("summary", ""), "note": one.get("note", ""),
                          "from": said(one["provenance"]), "provenance": one["provenance"]})
        except (ValueError, KeyError):
            continue
    return found


def drop(folder, name):
    kept(folder, name)
    (folder / FOLDER / f"{name}.json").unlink()
    return kept(folder)
