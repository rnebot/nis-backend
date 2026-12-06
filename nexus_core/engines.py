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

from . import __version__, selections, store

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


def _components(nodes, edges):
    """Sets of nodes that reach one another (Tarjan), those of more than one node or with an edge to itself."""
    after = {n: [] for n in nodes}
    for a, b in edges:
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


def _loops(directory, part, options):
    members = set(part["members"])
    inside = [(e["provider"].rsplit(".", 1)[0], e["receiver"].rsplit(".", 1)[0], e) for e in part["inside"]]
    groups = _components(sorted(members), [(a, b) for a, b, _ in inside])
    loops, rows, text = [], [], []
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
        loops.append({"name": name, "known": name in taken, "processors": group, "exchanges": len(own),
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
        open_ = sum(1 for g in loops if not g["determined"])
        summary = f"{len(groups)} loop{'s' if len(groups) != 1 else ''}, of {sum(len(g) for g in groups)} processors in all" \
                  + (f"; in {open_} some amount going round is not determined" if open_ and part["scenario"] else "")
    return {"summary": summary,
            "tables": [{"title": "Loops", "columns": ["loop", "processors", "exchanges", "carriers", "amounts"],
                        "rows": [[g["name"], ", ".join(g["processors"]), g["exchanges"], ", ".join(g["carriers"]),
                                  "not solved" if not part["scenario"] else "all determined" if g["determined"]
                                  else "not all determined"] for g in loops]},
                       {"title": "What goes round", "columns": ["loop", "from", "to", "carrier", "amount"], "rows": rows}],
            "text": "\n".join(text) + ("\n" if text else "")}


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
