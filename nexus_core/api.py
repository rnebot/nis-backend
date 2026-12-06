"""Service for the user interface: files of a workspace, builds, solving, results.

    python -m nexus_core serve [--port 8087] [--workspace DIRECTORY]

The service holds no model in memory. A build is a directory of the store;
each request opens the tables it needs memory-mapped and queries them with
DuckDB. Solving runs in a separate process that reads the same directory.
"""
import json
from collections import defaultdict
import os
import shutil
import subprocess
import sys
from pathlib import Path

import duckdb
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel

from . import __version__, cases, catalogue, edit, engines, gather, items, problem, providers, saved, selections, sheets, store, tables
from .build import build

MAX_TEXT = 2_000_000
KINDS = {".nxm": "model", ".csv": "table", ".json": "diagram"}

app = FastAPI(title="NIS nexus_core", version=__version__)


def workspace():
    root = Path(os.environ.get("NIS_WORKSPACE") or Path.home() / "nis-workspace")
    if not root.exists() or not any(root.rglob("*.nxm")):
        shutil.copytree(Path(__file__).parent / "examples", root, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    return root


def in_workspace(path):
    root = workspace().resolve()
    full = (root / path).resolve()
    if root != full and root not in full.parents:
        raise HTTPException(400, "Path outside the workspace")
    return full


def directory_of(build_id):
    if not build_id.isalnum():
        raise HTTPException(400, "Not a build identifier")
    directory = store.build_dir(build_id)
    if not directory.exists():
        raise HTTPException(404, "Build not found; build the model again")
    return directory


def database(directory, *tables):
    """A DuckDB connection with the named tables of a build, memory-mapped."""
    con = duckdb.connect()
    for name in tables:
        table = store.read_table(directory, name)
        if table is not None:
            con.register(name, table)
    return con


def records(cursor):
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


VARIABLES = """
    CREATE TEMP VIEW variables AS
    SELECT i.var, p.path AS processor, i.name AS interface, i.unit, i.carrier, i.role,
           i.direction, -1 AS population, i.local, i.line,
           p.system, p.side, p.level, coalesce(k.sphere, '') AS sphere
    FROM interfaces i JOIN processors p ON p.id = i.processor_id
    LEFT JOIN carriers k ON k.name = i.carrier
    WHERE i.var >= 0
    UNION ALL
    SELECT pop.var_base + m.idx * pop.n_interfaces + i.local,
           CASE WHEN c.path IS NULL THEN m.name ELSE c.path || '.' || m.name END,
           i.name, i.unit, i.carrier, i.role, i.direction, pop.id, i.local, pop.line,
           pop.system, pop.side, pop.level, coalesce(k.sphere, '')
    FROM populations pop
    JOIN members m ON m.population_id = pop.id
    JOIN interfaces i ON i.processor_id = pop.archetype_id
    LEFT JOIN processors c ON c.id = pop.container_id
    LEFT JOIN carriers k ON k.name = i.carrier
"""


def said_by(directory):
    """definition number -> how a value was given: origin, rule, observer. Feeds follow definitions."""
    definitions = store.rows(store.read_table(directory, "definitions"))
    found = {d["id"]: {k: d[k] for k in ("origin", "rule", "observer")} for d in definitions}
    for i, feed in enumerate(store.rows(store.read_table(directory, "feeds"))):
        found[len(definitions) + i] = {"origin": "observed", "rule": "", "observer": feed["observer"]}
    return found



# -- files ----------------------------------------------------------------------

@app.get("/api/health")
def health():
    return {"version": __version__, "workspace": str(workspace()), "cache": str(store.cache_root())}


@app.get("/api/files")
def list_files():
    root = workspace()
    found = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix in KINDS:
            found.append({"path": str(path.relative_to(root)), "kind": KINDS[path.suffix],
                          "size": path.stat().st_size, "modified": path.stat().st_mtime})
    return found


@app.get("/api/files/{path:path}")
def read_file(path: str):
    full = in_workspace(path)
    if not full.is_file():
        raise HTTPException(404, "File not found")
    with open(full, "r", errors="replace") as f:
        text = f.read(MAX_TEXT)
    return {"path": path, "text": text, "truncated": full.stat().st_size > MAX_TEXT}


class FileText(BaseModel):
    text: str


@app.put("/api/files/{path:path}")
def write_file(path: str, body: FileText):
    full = in_workspace(path)
    if full.suffix not in KINDS:
        raise HTTPException(400, "Only model, table and diagram files are written")
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(body.text)
    return {"path": path, "size": full.stat().st_size}


@app.delete("/api/files/{path:path}")
def delete_file(path: str):
    """A file out of its case study. It goes to the trash of the workspace, not away for good."""
    full = in_workspace(path)
    if not full.is_file():
        raise HTTPException(404, "File not found")
    root = workspace().resolve()
    case = full.relative_to(root).parts[0] if len(full.relative_to(root).parts) > 1 else ""
    if case and (root / case / cases.MANIFEST).is_file() and \
            cases.read(root / case)["main"] == str(full.relative_to(root / case)):
        raise HTTPException(400, "The main text of a case study is not deleted; delete the case study, "
                                 "or make another text the main one first")
    return {"path": path, "trash": cases.discard(root, full)}


# -- case studies -------------------------------------------------------------------

class CaseBody(BaseModel):
    name: str | None = None
    description: str | None = None
    main: str | None = None


def case_call(work):
    try:
        return work()
    except KeyError:
        raise HTTPException(404, "No such case study")
    except cases.CaseError as e:
        raise HTTPException(422, str(e))


@app.get("/api/cases")
def list_cases():
    """The case studies of the workspace. Models lying loose in it are made case studies first."""
    return cases.listing(workspace())


@app.post("/api/cases")
def create_case(body: CaseBody):
    return case_call(lambda: cases.create(workspace(), body.name or "", body.description or ""))


@app.get("/api/cases/{case_id}")
def read_case(case_id: str):
    return case_call(lambda: cases.detail(workspace(), case_id))


@app.put("/api/cases/{case_id}")
def change_case(case_id: str, body: CaseBody):
    return case_call(lambda: cases.change(workspace(), case_id, body.name, body.description, body.main))


@app.delete("/api/cases/{case_id}")
def delete_case(case_id: str):
    """The whole folder goes to the trash of the workspace; it can be brought back by hand."""
    def work():
        root = workspace()
        return {"id": case_id, "trash": cases.discard(root, cases.folder_of(root, case_id))}
    return case_call(work)


# -- results kept with a case study ---------------------------------------------------

class RunRequest(BaseModel):
    name: str | None = None
    # The model of the case study the run is of, when it has several: its text, within the folder
    model: str | None = None
    scenarios: list[str] | None = None
    # A build the solver has just run on: its results are kept as they stand, not solved again
    build: str | None = None


def saved_call(work):
    try:
        return work()
    except KeyError:
        raise HTTPException(404, "No such case study, run or dataset")
    except (saved.SavedError, cases.CaseError) as e:
        raise HTTPException(422, str(e))
    except duckdb.Error as e:
        raise HTTPException(422, f"The dataset cannot be read that way: {e}")


def filters_of(text):
    try:
        found = json.loads(text) if text else {}
    except ValueError:
        raise HTTPException(400, "filter is not JSON")
    if not isinstance(found, dict):
        raise HTTPException(400, "filter is an object: column -> value or values")
    return found


@app.get("/api/cases/{case_id}/runs")
def list_runs(case_id: str):
    """The runs saved with a case study, the newest first."""
    return saved_call(lambda: saved.listing(workspace(), case_id))


@app.post("/api/cases/{case_id}/runs")
def save_run(case_id: str, body: RunRequest):
    """Keep a run of the solver with the case study: one just made on a build, or, with no
    build named, one made here on the model as it is on disk."""
    return saved_call(lambda: saved.save(workspace(), case_id, body.name, body.scenarios, build_id=body.build,
                                         model=body.model))


@app.delete("/api/cases/{case_id}/runs/{run}")
def delete_run(case_id: str, run: str):
    return saved_call(lambda: {"run": run, "trash": saved.discard(workspace(), case_id, run)})


class ModelBody(BaseModel):
    name: str
    like: str | None = None


@app.post("/api/cases/{case_id}/models")
def add_case_model(case_id: str, body: ModelBody):
    """Another model in the case study: a copy of one of them to change, or a new text."""
    return case_call(lambda: cases.add_model(workspace(), case_id, body.name, body.like))


@app.get("/api/cases/{case_id}/compare")
def compare_runs(case_id: str, runs: str = ""):
    """Runs of a case study side by side by what they share: claims, measures, indicators."""
    return saved_call(lambda: saved.compared(workspace(), case_id, [r for r in runs.split("|") if r]))


@app.get("/api/cases/{case_id}/runs/{run}/layers/{name}")
def run_layer(case_id: str, run: str, name: str):
    """A map kept with a run: GeoJSON, a shape for each processor with its values."""
    return saved_call(lambda: saved.layer(workspace(), case_id, run, name))


@app.get("/api/cases/{case_id}/runs/{run}/{dataset}")
def describe_dataset(case_id: str, run: str, dataset: str):
    return saved_call(lambda: saved.describe(workspace(), case_id, run, dataset))


@app.get("/api/cases/{case_id}/runs/{run}/{dataset}/rows")
def dataset_rows(case_id: str, run: str, dataset: str, offset: int = Query(0, ge=0),
                 limit: int = Query(200, ge=1, le=5000), sort: str = "", descending: bool = False, filter: str = ""):
    return saved_call(lambda: saved.rows(workspace(), case_id, run, dataset, offset, limit, sort, descending,
                                         filters_of(filter)))


@app.get("/api/cases/{case_id}/runs/{run}/{dataset}/grouped")
def dataset_grouped(case_id: str, run: str, dataset: str, by: str, value: str = "", aggregate: str = "sum",
                    filter: str = ""):
    """The dataset added up by the columns in "by" (with commas): for pivot tables and charts."""
    return saved_call(lambda: saved.grouped(workspace(), case_id, run, dataset, [c for c in by.split(",") if c],
                                            value, aggregate, filters_of(filter)))


@app.get("/api/cases/{case_id}/runs/{run}/{dataset}/csv")
def dataset_csv(case_id: str, run: str, dataset: str, filter: str = ""):
    from fastapi.responses import Response
    text = saved_call(lambda: saved.as_csv(workspace(), case_id, run, dataset, filters_of(filter)))
    return Response(text, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{dataset}.csv"'})


# -- model construction -----------------------------------------------------------

class BuildRequest(BaseModel):
    path: str
    text: str | None = None


@app.post("/api/build")
def build_model(body: BuildRequest):
    full = in_workspace(body.path)
    if body.text is None and not full.is_file():
        raise HTTPException(404, "File not found")
    return build(full, body.text)


class FetchRequest(BaseModel):
    path: str
    text: str | None = None
    refresh: bool = False
    sources: list[str] | None = None


@app.post("/api/fetch")
def fetch_data(body: FetchRequest):
    """Ask the providers for what the sources of a model want, and pin it in the lock of the model.

    This is the only place where data comes from outside; a build never fetches.
    """
    full = in_workspace(body.path)
    if body.text is None and not full.is_file():
        raise HTTPException(404, "File not found")
    try:
        return gather.fetch(full, body.text, body.refresh, body.sources)
    except Exception as e:  # the text does not parse, or a file it imports is missing
        raise HTTPException(422, f"The model cannot be read: {getattr(e, 'message', e)}")


class EditRequest(BaseModel):
    text: str
    operations: list[dict]
    path: str | None = None


@app.post("/api/edit")
def edit_text(body: EditRequest):
    """Changes made in a diagram, written into the text of the model. Nothing is saved here."""
    try:
        path = in_workspace(body.path) if body.path else None
        return {"text": edit.apply(body.text, body.operations, path)}
    except edit.EditError as e:
        raise HTTPException(422, str(e))


class SheetRequest(BaseModel):
    text: str
    path: str | None = None
    kind: str | None = None
    rows: list[dict] | None = None


def sheet_call(body, work):
    try:
        return work(in_workspace(body.path) if body.path else None)
    except edit.EditError as e:
        raise HTTPException(422, str(e))


@app.get("/api/sheets")
def sheet_definitions():
    """The sheets a model can be filled in with: their columns and what each takes."""
    return sheets.definitions()


@app.post("/api/sheets/read")
def sheets_read(body: SheetRequest):
    """The parameters, scenarios, indicators, benchmarks and matrices of a text, as rows."""
    return sheet_call(body, lambda path: sheets.read(body.text, path))


@app.post("/api/sheets/check")
def sheets_check(body: SheetRequest):
    """What is wrong in a sheet, cell by cell, while it is filled in."""
    return sheet_call(body, lambda path: sheets.check(body.text, path, body.kind or "", body.rows or []))


@app.post("/api/sheets/write")
def sheets_write(body: SheetRequest):
    """The text with the sheet written into it. Nothing is saved here."""
    return sheet_call(body, lambda path: {"text": sheets.write(body.text, path, body.kind or "", body.rows or [])})


class SelectionBody(BaseModel):
    spec: dict | None = None


def selection_call(work):
    try:
        return work()
    except KeyError:
        raise HTTPException(404, "No such case study")
    except selections.SelectionError as e:
        raise HTTPException(422, str(e))


@app.get("/api/cases/{case_id}/selections")
def list_selections(case_id: str):
    """The named parts of the model kept with a case study."""
    return selection_call(lambda: selections.saved(cases.folder_of(workspace(), case_id)))


@app.put("/api/cases/{case_id}/selections/{name}")
def keep_selection(case_id: str, name: str, body: SelectionBody):
    return selection_call(lambda: selections.keep(cases.folder_of(workspace(), case_id), name, body.spec or {}))


@app.delete("/api/cases/{case_id}/selections/{name}")
def drop_selection(case_id: str, name: str):
    return selection_call(lambda: selections.keep(cases.folder_of(workspace(), case_id), name, None))


@app.get("/api/builds/{build_id}/selection")
def selection_choices(build_id: str):
    """What a selection can be made by in this model: its levels, systems, carriers, scenarios."""
    return selections.choices(directory_of(build_id))


@app.post("/api/builds/{build_id}/selection")
def work_out_selection(build_id: str, body: SelectionBody):
    """A part of the model worked out: its processors, what goes between them, what crosses its
    edge, and the part as one box."""
    return selection_call(lambda: selections.resolve(directory_of(build_id), body.spec or {}))


class AskBody(BaseModel):
    spec: dict | None = None
    options: dict | None = None


class AnswerBody(BaseModel):
    answer: dict
    note: str | None = None


def engine_call(work):
    try:
        return work()
    except KeyError:
        raise HTTPException(404, "No such case study")
    except (engines.EngineError, selections.SelectionError) as e:
        raise HTTPException(422, str(e))


@app.get("/api/builds/{build_id}/problem")
def problem_view(build_id: str, scenario: str = "base", period: str | None = None, format: str = "json"):
    """The whole model as variables, relations and bounds, each traced to its line: what other
    tools are given. `format=lp` gives the linear part as an LP file."""
    try:
        found = problem.view(directory_of(build_id), scenario, period)
    except ValueError as e:
        raise HTTPException(422, str(e))
    if format == "lp":
        name = problem.safe_name(f"{found['model']}-{scenario}" + (f"-{found['period']}" if found["period"] else ""))
        return Response(problem.as_lp(found), media_type="text/plain",
                        headers={"Content-Disposition": f'attachment; filename="{name}.lp"'})
    return found


@app.get("/api/builds/{build_id}/problem/check")
def problem_check(build_id: str, scenario: str = "base"):
    """The solution of the reference solver set against the problem view."""
    try:
        return problem.check(directory_of(build_id), scenario)
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/api/questions")
def list_questions():
    """What a model can be asked, and the engines that answer each question."""
    return engines.questions()


@app.get("/api/engines")
def list_engines():
    """The engines a part of a model can be asked of, and what each states of itself."""
    return engines.listing()


@app.get("/api/builds/{build_id}/engines/{engine_id}")
def engine_admits(build_id: str, engine_id: str):
    """What of this model the engine can be asked about, and the options it takes."""
    return engine_call(lambda: engines.admitted(directory_of(build_id), engine_id))


@app.post("/api/builds/{build_id}/engines/{engine_id}")
def ask_engine(build_id: str, engine_id: str, body: AskBody):
    """Ask an engine about a part of the model. Nothing is changed: the answer comes back with its provenance."""
    return engine_call(lambda: engines.ask(directory_of(build_id), engine_id, body.spec or {}, body.options))


@app.post("/api/engines/literal")
def answer_as_text(body: AnswerBody):
    """An answer as text for a model, under a comment that says where it came from."""
    return engine_call(lambda: {"text": engines.literal(body.answer, body.note or "")})


@app.get("/api/cases/{case_id}/contributions")
def list_contributions(case_id: str):
    return engine_call(lambda: engines.kept(cases.folder_of(workspace(), case_id)))


@app.get("/api/cases/{case_id}/contributions/{name}")
def read_contribution(case_id: str, name: str):
    return engine_call(lambda: engines.kept(cases.folder_of(workspace(), case_id), name))


@app.post("/api/cases/{case_id}/contributions")
def keep_contribution(case_id: str, body: AnswerBody):
    """Keep an answer of an engine by reference, with the case study."""
    def work():
        folder = cases.folder_of(workspace(), case_id)
        return {"name": engines.keep(folder, body.answer, body.note or ""), "kept": engines.kept(folder)}
    return engine_call(work)


@app.delete("/api/cases/{case_id}/contributions/{name}")
def drop_contribution(case_id: str, name: str):
    return engine_call(lambda: engines.drop(cases.folder_of(workspace(), case_id), name))


@app.get("/api/builds/{build_id}")
def build_meta(build_id: str):
    return store.read_meta(directory_of(build_id))


@app.get("/api/builds/{build_id}/graph")
def graph(build_id: str, limit: int = Query(400, ge=1, le=5000)):
    """Processors and exchanges for a diagram. A population is one node, whatever its size."""
    directory = directory_of(build_id)
    processors = {p["id"]: p for p in store.rows(store.read_table(directory, "processors"))}
    interfaces = store.rows(store.read_table(directory, "interfaces"))
    by_processor = {}
    for i in interfaces:
        by_processor.setdefault(i["processor_id"], []).append(
            {k: i[k] for k in ("name", "role", "direction", "carrier", "unit")})
    nodes = []
    for p in processors.values():
        if p["archetype"]:
            continue
        if p["line"] == 0 and p.get("nature") and not by_processor.get(p["id"]):
            continue          # the nature the build made, with nothing to give or take: not drawn
        parent = processors[p["parent_id"]]["path"] if p["parent_id"] >= 0 else None
        nodes.append({"id": p["path"], "parent": parent, "label": p["name"],
                      "kind": "boundary" if p["boundary"] else "processor",
                      "nature": bool(p.get("nature")),
                      # The system it is of, and whether it stands outside that system
                      "system": p.get("system") or "", "side": p.get("side") or "",
                      "description": p["description"], "line": p["line"], "file": p["file"],
                      "interfaces": by_processor.get(p["id"], [])})
    for pop in store.rows(store.read_table(directory, "populations")):
        archetype = processors[pop["archetype_id"]]
        parent = processors[pop["container_id"]]["path"] if pop["container_id"] >= 0 else None
        nodes.append({"id": pop["node"], "parent": parent, "label": pop["name"], "kind": pop["kind"],
                      "description": pop["description"], "line": pop["line"], "file": pop["file"],
                      "archetype": archetype["path"], "archetype_file": archetype["file"],
                      "size": pop["size"], "system": pop.get("system") or "", "side": pop.get("side") or "",
                      "interfaces": by_processor.get(archetype["id"], [])})
    nodes.sort(key=lambda n: (n["id"].count("."), n["id"]))
    truncated = len(nodes) > limit
    nodes = nodes[:limit]
    shown = {n["id"] for n in nodes}
    edges = [{"id": e["id"], "source": e["provider_node"], "target": e["receiver_node"],
              "source_interface": e["provider_interface"], "target_interface": e["receiver_interface"],
              "carrier": e["carrier"], "kind": e["kind"], "weight": e["weight"], "by": e.get("by") or "",
              "back": e.get("back") or "", "line": e["line"], "file": e["file"]}
             for e in store.rows(store.read_table(directory, "exchanges"))
             if e["provider_node"] in shown and e["receiver_node"] in shown]
    carriers = [{k: c[k] for k in ("name", "broader", "unit", "sphere", "description", "line", "file")}
                for c in store.rows(store.read_table(directory, "carriers"))]
    return {"nodes": nodes, "edges": edges, "truncated": truncated, "carriers": carriers}


@app.get("/api/builds/{build_id}/items")
def item_kinds(build_id: str):
    """The kinds of things the model is made of, with how many there are of each."""
    return items.kinds(directory_of(build_id))


@app.get("/api/builds/{build_id}/items/{kind}")
def item_list(build_id: str, kind: str, search: str = "", offset: int = Query(0, ge=0),
              limit: int = Query(100, ge=1, le=1000)):
    if kind not in [k for k, _, _ in items.KINDS]:
        raise HTTPException(404, "No such kind of item")
    return items.browse(directory_of(build_id), kind, search, offset, limit)


@app.get("/api/builds/{build_id}/items/{kind}/{key:path}")
def item_detail(build_id: str, kind: str, key: str):
    if kind not in [k for k, _, _ in items.KINDS]:
        raise HTTPException(404, "No such kind of item")
    found = items.detail(directory_of(build_id), kind, key)
    if found is None:
        raise HTTPException(404, "No such item")
    return found


@app.get("/api/builds/{build_id}/parameters")
def parameters(build_id: str):
    directory = directory_of(build_id)
    return {"parameters": [{k: p[k] for k in ("name", "type", "text", "spread", "description", "line", "file")}
                           for p in store.rows(store.read_table(directory, "parameters"))],
            "settings": [{k: s[k] for k in ("scenario", "parameter", "text")}
                         for s in store.rows(store.read_table(directory, "scenarios"))]}


# -- data ---------------------------------------------------------------------------

@app.get("/api/builds/{build_id}/sources")
def sources(build_id: str):
    directory = directory_of(build_id)
    found = store.rows(store.read_table(directory, "sources"))
    used = {}
    for pop in store.rows(store.read_table(directory, "populations")):
        if pop["source"]:
            used.setdefault(pop["source"], []).append(f"population {pop['name']}")
    for feed in store.rows(store.read_table(directory, "feeds")):
        used.setdefault(feed["source"], []).append(feed["text"].split(" from ")[0])
    queries = store.rows(store.read_table(directory, "queries"))
    for q in queries:
        used.setdefault(q["source"], []).append(f"query {q['name']}")
    for s in found:
        s["available"] = bool(s["path"]) and Path(s["path"]).exists()
        s["used_by"] = used.get(s["name"], [])
        s["rows"] = None
        s["by_scenario"] = False
        s.pop("path")
    # A query is listed with the sources: it is one more table to take data from
    for q in queries:
        asked = f"from {q['source']}" + (f" join {q.get('joins')}" if q.get("joins") else "") \
                + (f" where {q['filter']}" if q["filter"] else "") \
                + (f" classify {q['classify']}" if q["classify"] else "") + (f" sum {q['sums']}" if q["sums"] else "") \
                + (f" aggregate {q.get('aggregates')}" if q.get("aggregates") else "") \
                + (f" columns {q['columns']}" if q["columns"] else "") + (f" order {q.get('order')}" if q.get("order") else "")
        found.append({"name": q["name"], "kind": "query", "location": asked, "sheet": "",
                      # The parts of the query, for a screen that changes it
                      "query": {k: q.get(k) or "" for k in ("source", "joins", "filter", "classify", "sums", "aggregates", "columns", "order",
                                                            "description")},
                      "request": "", "snapshot": "", "fetched": "", "by_scenario": q["by_scenario"],
                      "line": q["line"], "file": q["file"], "available": True,
                      "used_by": used.get(q["name"], []), "rows": q["rows"]})
    return found


@app.get("/api/builds/{build_id}/mapping")
def mapping(build_id: str):
    """What data can be mapped onto: the tables of the model with their columns, the populations
    with the interfaces of their members, the archetypes a new population can be of, and the
    feeds already written.
    """
    directory = directory_of(build_id)
    processors = {p["id"]: p for p in store.rows(store.read_table(directory, "processors"))}
    interfaces = defaultdict(list)
    for i in store.rows(store.read_table(directory, "interfaces")):
        interfaces[i["processor_id"]].append({k: i[k] for k in ("name", "role", "direction", "carrier", "unit")})
    found, said = [], {}
    for s in store.rows(store.read_table(directory, "sources")):
        columns, roles = [], {}
        if s["path"] and Path(s["path"]).exists():
            try:
                # A snapshot says the role of each column; of another table they are guessed
                if s["path"].endswith(".parquet"):
                    import pyarrow.parquet as pq
                    schema = pq.read_schema(s["path"])
                else:
                    schema = tables.read(s["path"], s["sheet"] or None).schema
                columns, roles = schema.names, providers.roles(schema)
            except (tables.TableError, OSError, ValueError):
                pass
        said[s["name"]] = roles
        found.append({"name": s["name"], "kind": s["kind"], "columns": columns, "roles": roles})
    for q in store.rows(store.read_table(directory, "queries")):
        table = store.read_table(directory, f"query_{q['id']}")
        if table is None:       # by scenario: the columns are the same in all of them
            first = sorted(directory.glob(f"query_{q['id']}@*.arrow"))
            table = store.read_table(directory, first[0].stem) if first else None
        # A column a query keeps under its name keeps its role; one it renames has it guessed
        roles = {**providers.roles(table.schema), **{c: r for c, r in said.get(q["source"], {}).items()
                                                     if c in table.column_names}} if table is not None else {}
        said[q["name"]] = roles
        found.append({"name": q["name"], "kind": "query", "columns": table.column_names if table is not None else [],
                      "roles": roles})
    populations = [{"name": p["name"], "archetype": processors[p["archetype_id"]]["path"], "size": p["size"],
                    "source": p["source"], "interfaces": interfaces[p["archetype_id"]]}
                   for p in store.rows(store.read_table(directory, "populations"))]
    return {"tables": found, "populations": populations,
            "archetypes": [{"path": p["path"], "file": p["file"], "interfaces": interfaces[p["id"]]}
                           for p in processors.values() if p["archetype"]],
            "containers": [p["path"] for p in processors.values()
                           if not p["archetype"] and not p["file"] and not p.get("nature")],
            "feeds": [{k: f[k] for k in ("source", "period", "text", "line", "file")}
                      for f in store.rows(store.read_table(directory, "feeds"))]}


@app.get("/api/builds/{build_id}/classifications")
def classifications(build_id: str):
    """The hierarchical code lists of the model, each code with the one it is under, and the
    mappings between lists."""
    directory = directory_of(build_id)
    lists, maps = defaultdict(list), defaultdict(list)
    for c in store.rows(store.read_table(directory, "codes")):
        lists[c["taxonomy"]].append({k: c[k] for k in ("code", "label", "parent", "level", "weight")})
    for m in store.rows(store.read_table(directory, "code_maps")):
        maps[(m["reclassification"], m["from_list"], m["to_list"])].append(
            {k: m[k] for k in ("origin", "destination", "weight")})
    return {"taxonomies": [{"name": n, "codes": codes} for n, codes in lists.items()],
            "reclassifications": [{"name": n, "from": a, "to": b, "maps": rows} for (n, a, b), rows in maps.items()]}


# -- what the providers offer ---------------------------------------------------------

def _offered(call):
    try:
        return call()
    except catalogue.FetchError as e:
        raise HTTPException(502, str(e))


@app.get("/api/providers")
def providers_listed():
    return catalogue.listed(None)


@app.get("/api/providers/{name}/datasets")
def provider_datasets(name: str, search: str = "", offset: int = Query(0, ge=0),
                      limit: int = Query(50, ge=1, le=500), refresh: bool = False, facets: str = ""):
    """The datasets of a provider. Its list is asked the first time, and again on "refresh".

    "facets" narrows the search of a provider that is searched at its place: JSON, {"publisher": ["..."]}.
    """
    try:
        wanted = json.loads(facets) if facets else {}
        if not isinstance(wanted, dict) or not all(isinstance(v, list) for v in wanted.values()):
            raise ValueError
    except ValueError:
        raise HTTPException(422, "facets is not a JSON object of lists")
    return _offered(lambda: catalogue.datasets(name, search, offset, limit, refresh, wanted))


@app.get("/api/providers/{name}/datasets/{code}")
def provider_dataset(name: str, code: str, refresh: bool = False):
    """The dimensions of a dataset, each with its codes: what a source of a model can ask for."""
    return _offered(lambda: catalogue.structure(name, code, refresh))


@app.get("/api/builds/{build_id}/sources/{name}/rows")
def source_rows(build_id: str, name: str, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
                scenario: str = ""):
    directory = directory_of(build_id)
    query = next((q for q in store.rows(store.read_table(directory, "queries")) if q["name"] == name), None)
    if query is not None:
        # What the query gave when the model was built; memory-mapped, so a page costs a page
        table = (scenario.isidentifier() and store.read_table(directory, f"query_{query['id']}@{scenario}")) \
            or store.read_table(directory, f"query_{query['id']}")
        part = table.slice(offset, limit)
        columns, total = table.column_names, len(table)
        rows = [list(r) for r in zip(*[c.to_pylist() for c in part.columns])]
    else:
        source = next((s for s in store.rows(store.read_table(directory, "sources")) if s["name"] == name), None)
        if source is None or not source["path"] or not Path(source["path"]).exists():
            raise HTTPException(404, "No table behind this source")
        try:
            columns, rows, total = tables.page(source["path"], source["sheet"] or None, offset, limit)
        except tables.TableError as e:
            raise HTTPException(422, str(e))
    return {"columns": columns, "rows": [[_cell(v) for v in row] for row in rows], "total": total}


def table_of(directory, name, scenario=""):
    """The table behind a source or a query of a build, whole."""
    query = next((q for q in store.rows(store.read_table(directory, "queries")) if q["name"] == name), None)
    if query is not None:
        return (scenario.isidentifier() and store.read_table(directory, f"query_{query['id']}@{scenario}")) \
            or store.read_table(directory, f"query_{query['id']}")
    source = next((s for s in store.rows(store.read_table(directory, "sources")) if s["name"] == name), None)
    if source is None or not source["path"] or not Path(source["path"]).exists():
        raise HTTPException(404, "No table behind this source")
    try:
        return tables.read(source["path"], source["sheet"] or None)
    except tables.TableError as e:
        raise HTTPException(422, str(e))


def columns_of(table, most=60):
    """Of each column of a table: whether it holds numbers, how many different values, and
    which they are when they are few; for numbers, the least and the greatest."""
    con = duckdb.connect()
    con.register("t", table)
    found = []
    for name, kind in [(r[0], r[1]) for r in con.execute("DESCRIBE t").fetchall()]:
        q = '"' + name.replace('"', '""') + '"'
        number = any(k in kind.upper() for k in ("INT", "DOUBLE", "FLOAT", "DECIMAL"))
        distinct, low, high = con.execute(f"SELECT count(DISTINCT {q}), min({q}), max({q}) FROM t").fetchone()
        values = None
        if distinct <= most:
            values = [_cell(r[0]) for r in con.execute(
                f"SELECT DISTINCT {q} AS v FROM t WHERE {q} IS NOT NULL ORDER BY v").fetchall()]
        found.append({"name": name, "type": "number" if number else "text", "distinct": distinct, "values": values,
                      "low": _cell(low), "high": _cell(high)})
    return found


@app.get("/api/builds/{build_id}/sources/{name}/columns")
def source_columns(build_id: str, name: str):
    """The columns of a source or a query: what a dataset can be shaped from."""
    table = table_of(directory_of(build_id), name)
    return {"rows": len(table), "columns": columns_of(table)}


class PreviewRequest(BaseModel):
    path: str
    text: str
    query: dict


@app.post("/api/preview")
def preview_query(body: PreviewRequest):
    """What a query would give, before it is written into the model: its first rows, how
    many there are, and its columns. The text is the model as it is in the editor."""
    full = in_workspace(body.path)
    spec = {**body.query, "name": "preview__", "op": "put_query"}
    try:
        text = edit.apply(body.text, [spec], full)
    except edit.EditError as e:
        raise HTTPException(422, str(e))
    result = build(full, text)
    told = [i for i in result["issues"] if "preview__" in i["message"]]
    if not result["build_id"]:
        errors = told or [i for i in result["issues"] if i["severity"] == "error"]
        raise HTTPException(422, errors[0]["message"].replace("Query 'preview__': ", "") if errors else "The model does not build")
    directory = store.build_dir(result["build_id"])
    try:
        table = table_of(directory, "preview__")
        part = table.slice(0, 200)
        return {"columns": columns_of(table), "total": len(table),
                "rows": [[_cell(v) for v in row] for row in zip(*[c.to_pylist() for c in part.columns])],
                "warnings": [i["message"].replace("Query 'preview__': ", "") for i in told]}
    finally:
        shutil.rmtree(directory, ignore_errors=True)       # a build made to look, not one of the model


def _cell(value):
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    return str(value)


# -- solving ------------------------------------------------------------------------

class SolveRequest(BaseModel):
    scenarios: list[str] | None = None
    # The policy of the solver for this run; what is left out is its default
    observers: list[str] | None = None
    rules: list[str] | None = None
    aggregation: str | None = None
    missing: str | None = None
    # Times the model is solved again with its values drawn from their spreads; 0 for none
    samples: int = 0
    seed: int = 1
    # Variations whose cases are solved too, on each scenario asked
    variations: list[str] | None = None


@app.post("/api/builds/{build_id}/solve")
def solve_build(build_id: str, body: SolveRequest):
    directory = directory_of(build_id)
    known = [s["name"] for s in store.read_meta(directory)["scenarios"]]
    names = body.scenarios or known
    if any(n not in known for n in names):
        raise HTTPException(400, "Unknown scenario")
    command = [sys.executable, "-m", "nexus_core.solve", str(directory)]
    for name in names:
        command += ["--scenario", name]
    for option, value in (("--observers", body.observers), ("--rules", body.rules)):
        if value:
            if any("," in v or v.startswith("-") for v in value):
                raise HTTPException(400, "Not a list of names")
            command += [option, ",".join(value)]
    for option, value, allowed in (("--aggregation", body.aggregation, ("upper", "lower")),
                                   ("--missing", body.missing, ("zero", "invalidate"))):
        if value:
            if value not in allowed:
                raise HTTPException(400, f"{option[2:]} is one of: {', '.join(allowed)}")
            command += [option, value]
    if not 0 <= body.samples <= 100_000:
        raise HTTPException(400, "samples is between 0 and 100000")
    if body.samples:
        command += ["--samples", str(body.samples), "--seed", str(body.seed)]
    declared = [v["name"] for v in store.read_meta(directory).get("variations", [])]
    for name in body.variations or []:
        if name not in declared:
            raise HTTPException(400, "Unknown variation")
        command += ["--variation", name]
    done = subprocess.run(command, capture_output=True, text=True, cwd=Path(__file__).parent.parent)
    if done.returncode != 0:
        raise HTTPException(500, done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "Solver failed")
    return summaries(build_id)


@app.get("/api/builds/{build_id}/observers")
def observers(build_id: str):
    """The observers the model names, as written: what a run may rank."""
    directory = directory_of(build_id)
    found = [r["observer"] for name in ("definitions", "feeds")
             for r in store.rows(store.read_table(directory, name)) if r["observer"]]
    return list(dict.fromkeys(found))


@app.get("/api/builds/{build_id}/exchanges")
def carried(build_id: str, scenarios: str = "", period: str | None = None):
    """What each exchange carries, with the share it is of each of its ends, per scenario."""
    directory = directory_of(build_id)
    names = solved(directory, scenarios)
    periods = store.read_meta(directory).get("periods") or [""]
    if period not in periods:
        period = periods[0]
    rows = {e["id"]: {"id": e["id"], "provider": f"{e['provider_node']}.{e['provider_interface']}",
                      "receiver": f"{e['receiver_node']}.{e['receiver_interface']}", "carrier": e["carrier"],
                      "kind": e["kind"], "weight": e["weight"], "line": e["line"], "file": e["file"],
                      "amount": [None] * len(names), "share": [None] * len(names),
                      "origin": [None] * len(names)}
            for e in store.rows(store.read_table(directory, "exchanges"))}
    seen = set()
    for n, name in enumerate(names):
        table = store.read_table(directory / "results", f"{name}.exchanges")
        for r in store.rows(table):
            if r["period"] == period:
                seen.add(r["exchange"])
                for key in ("amount", "share", "origin"):
                    rows[r["exchange"]][key][n] = _cell(r[key])
    return {"scenarios": names, "periods": periods, "period": period,
            "rows": [row for id_, row in rows.items() if id_ in seen]}


@app.get("/api/builds/{build_id}/variations")
def variations(build_id: str):
    """The variations of the model, each with the scenarios its cases were solved on."""
    directory = directory_of(build_id)
    meta = store.read_meta(directory)
    return [{**v, "solved": [s["name"] for s in meta["scenarios"]
                             if (directory / "results" / f"{s['name']}@{v['name']}.json").exists()]}
            for v in meta.get("variations", [])]


@app.get("/api/builds/{build_id}/variations/{name}")
def variation(build_id: str, name: str, scenario: str = "base"):
    """What each case of a variation gave, on one scenario."""
    directory = directory_of(build_id)
    meta = store.read_meta(directory)
    if name not in [v["name"] for v in meta.get("variations", [])] or \
            scenario not in [s["name"] for s in meta["scenarios"]]:
        raise HTTPException(404, "No such variation or scenario")
    path = directory / "results" / f"{scenario}@{name}.json"
    if not path.exists():
        raise HTTPException(409, "The cases of this variation are not solved yet on this scenario")
    return json.loads(path.read_text())


@app.get("/api/builds/{build_id}/summaries")
def summaries(build_id: str):
    """What has been solved for this build: one summary per scenario."""
    results = directory_of(build_id) / "results"
    order = [s["name"] for s in store.read_meta(directory_of(build_id))["scenarios"]]
    found = {p.stem: json.loads(p.read_text()) for p in results.glob("*.json")} if results.exists() else {}
    return [found[name] for name in order if name in found]


# -- analysis -----------------------------------------------------------------------

def solved(directory, scenarios):
    names = [n for n in (scenarios.split(",") if scenarios else []) if n]
    results = directory / "results"
    available = [s["name"] for s in store.read_meta(directory)["scenarios"]
                 if (results / f"{s['name']}.arrow").exists()]
    names = [n for n in names if n in available] or available
    if not names:
        raise HTTPException(409, "Nothing solved yet for this build")
    return names


def solved_or_none(directory):
    results = directory / "results"
    return [s["name"] for s in store.read_meta(directory)["scenarios"] if (results / f"{s['name']}.arrow").exists()]


@app.get("/api/builds/{build_id}/results")
def results(build_id: str, scenarios: str = "", search: str = "", status: int = Query(-1, ge=-1, le=3),
            explicit_only: bool = False, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=1000),
            period: str | None = None):
    """One row per variable, one value and one status per scenario asked for, in one period."""
    directory = directory_of(build_id)
    names = solved(directory, scenarios)
    periods = store.read_meta(directory).get("periods") or [""]
    if period not in periods:
        period = periods[0]
    con = database(directory, "processors", "interfaces", "populations", "members", "carriers")
    con.execute(VARIABLES)
    select, joins = [], []
    for n, name in enumerate(names):
        con.register(f"all{n}", store.read_table(directory / "results", name))
        # The value of each variable: the one taken where two disagreed
        con.execute(f"CREATE TEMP TABLE r{n} AS SELECT * FROM all{n} "
                    f"WHERE scope = 'total' AND period = ? AND resolution <> 'dismissed'", [period])
        con.execute(f"CREATE TEMP TABLE o{n} AS SELECT var, value FROM all{n} "
                    f"WHERE scope = 'external' AND period = ?", [period])
        # The range the samples gave, when the run took any
        ranges = store.read_table(directory / "results", f"{name}.spread")
        if ranges is None:
            con.execute(f"CREATE TEMP TABLE g{n} (var BIGINT, sd DOUBLE, low DOUBLE, high DOUBLE)")
        else:
            con.register(f"spread{n}", ranges)
            con.execute(f"CREATE TEMP TABLE g{n} AS SELECT var, sd, low, high FROM spread{n} WHERE period = ?",
                        [period])
        select.append(f"r{n}.value AS v{n}, r{n}.status AS s{n}, r{n}.definition AS d{n}, "
                      f"r{n}.resolution AS x{n}, o{n}.value AS e{n}, g{n}.sd AS sd{n}, g{n}.low AS lo{n}, "
                      f"g{n}.high AS hi{n}")
        joins.append(f"JOIN r{n} ON r{n}.var = v.var LEFT JOIN o{n} ON o{n}.var = v.var "
                     f"LEFT JOIN g{n} ON g{n}.var = v.var")
    where, arguments = ["TRUE"], []
    if search:
        where.append("(v.processor ILIKE ? OR v.interface ILIKE ?)")
        arguments += [f"%{search}%"] * 2
    if status >= 0:
        where.append("(" + " OR ".join(f"r{n}.status = {status}" for n in range(len(names))) + ")")
    if explicit_only:
        where.append("v.population = -1")
    body = f"FROM variables v {' '.join(joins)} WHERE {' AND '.join(where)}"
    total = con.execute(f"SELECT count(*) {body}", arguments).fetchone()[0]
    rows = records(con.execute(
        f"SELECT v.var, v.processor, v.interface, v.unit, v.carrier, v.role, v.direction, "
        f"v.system, v.side, v.level, v.sphere, "
        f"{', '.join(select)} {body} ORDER BY v.var LIMIT ? OFFSET ?", arguments + [limit, offset]))
    said, nothing = said_by(directory), {"origin": "", "rule": "", "observer": ""}
    for row in rows:
        values = [row.pop(f"v{n}") for n in range(len(names))]
        row["values"] = [None if v is None or v != v else v for v in values]
        # Of each value, what sits outside the system; None for the members of a population
        outside = [row.pop(f"e{n}") for n in range(len(names))]
        row["external"] = [None if v is None or v != v else v for v in outside]
        # The range of each value over the samples; None when it did not move or none was taken
        for key, column in (("sd", "sd"), ("low", "lo"), ("high", "hi")):
            row[key] = [_cell(row.pop(f"{column}{n}")) for n in range(len(names))]
        for n in range(len(names)):
            if not row["sd"][n]:
                row["sd"][n] = row["low"][n] = row["high"][n] = None
        row["status"] = [row.pop(f"s{n}") for n in range(len(names))]
        row["resolution"] = [row.pop(f"x{n}") for n in range(len(names))]
        how = [said.get(row.pop(f"d{n}"), nothing) for n in range(len(names))]
        for key in ("origin", "rule", "observer"):
            row[key] = [h[key] for h in how]
    return {"scenarios": names, "periods": periods, "period": period, "total": total, "rows": rows}


@app.get("/api/builds/{build_id}/explain/{var}")
def explain(build_id: str, var: int):
    """The definitions that give a variable its value, with their lines in the text."""
    directory = directory_of(build_id)
    con = database(directory, "processors", "interfaces", "populations", "members", "definitions", "feeds",
                   "carriers")
    con.execute(VARIABLES)
    found = records(con.execute("SELECT * FROM variables WHERE var = ?", [var]))
    if not found:
        raise HTTPException(404, "No such variable")
    v = found[0]
    target = (v["population"], v["local"] if v["population"] >= 0 else var)
    definitions = records(con.execute(
        "SELECT kind, origin, rule, observer, period, text, line, file FROM definitions "
        "WHERE tgt_pop = ? AND tgt_idx = ? ORDER BY id", target))
    if v["population"] >= 0:
        definitions += records(con.execute(
            "SELECT 'feed' AS kind, 'observed' AS origin, '' AS rule, observer, period, text, line, file FROM feeds "
            "WHERE population_id = ? AND local = ?", target))
    # Values that lost against the one taken, in the scenarios solved
    said, dismissed = said_by(directory), []
    texts = {d["id"]: d["text"] for d in store.rows(store.read_table(directory, "definitions"))}
    for scenario in solved_or_none(directory):
        con.register("one", store.read_table(directory / "results", scenario))
        for at, value, definition in con.execute(
                "SELECT period, value, definition FROM one WHERE var = ? AND resolution = 'dismissed'",
                [var]).fetchall():
            dismissed.append({"scenario": scenario, "period": at, "value": value,
                              "text": texts.get(definition, "feed"),
                              **said.get(definition, {})})
        con.unregister("one")
    return {"variable": {k: v[k] for k in ("var", "processor", "interface", "unit", "line", "system", "side",
                                           "level", "sphere")},
            "definitions": definitions, "dismissed": dismissed}
