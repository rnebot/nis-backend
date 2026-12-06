"""Case studies of a workspace.

A case study is a folder of the workspace with a `case.json` in it: a name, a description and
the main text of its model. The model is one: the main text and what it imports. Beside them are
the tables the model reads and the diagrams, which are views of the model.

Nothing is deleted for good from here: what is taken away goes to `.trash` in the workspace.
"""
import json
import re
import shutil
import time
from pathlib import Path

MANIFEST = "case.json"
TRASH = ".trash"
RESULTS = "results"
QUOTED = re.compile(r'"([^"\n]+)"')
HIDDEN = (MANIFEST, ".converted", "selections.json")


class CaseError(Exception):
    pass


def slug(name):
    found = re.sub(r"[^A-Za-z0-9_-]+", "_", name.strip()).strip("_")
    if not found:
        raise CaseError("A case study needs a name with letters or digits")
    return found


def kind_of(path):
    name = path.name
    if name.endswith(".nxm"):
        return "model"
    if name.endswith(".diagram.json"):
        return "diagram"
    if name.endswith(".lock.json"):
        return "lock"
    if path.suffix in (".csv", ".tsv", ".parquet", ".xlsx"):
        return "table"
    return "other"


def needs(model, seen=None):
    """Files a model text names that are there, beside it: what it imports and the tables it reads."""
    seen = set() if seen is None else seen
    found = []
    try:
        text = model.read_text(errors="replace")
    except OSError:
        return found
    for quoted in QUOTED.findall(text):
        if "://" in quoted or quoted.startswith("/"):
            continue
        path = (model.parent / quoted)
        if path.is_file() and path.resolve() not in seen:
            seen.add(path.resolve())
            found.append(path)
            if path.suffix == ".nxm":
                found += needs(path, seen)
    return found


def read(folder):
    try:
        said = json.loads((folder / MANIFEST).read_text())
    except (OSError, ValueError):
        said = {}
    said = said if isinstance(said, dict) else {}
    models = sorted(p.name for p in folder.glob("*.nxm"))
    main = said.get("main") if (folder / str(said.get("main") or "")).is_file() else (models[0] if models else "")
    return {"name": str(said.get("name") or folder.name), "description": str(said.get("description") or ""),
            "main": main}


def write(folder, case):
    (folder / MANIFEST).write_text(json.dumps(
        {"format": "nis-case", "version": 1, "name": case["name"], "description": case["description"],
         "main": case["main"]}, indent=1) + "\n")


def gather(root):
    """Models lying loose in the workspace become case studies, each in its folder.

    The model, its diagrams and its lock are moved; what it imports and the tables it reads are
    copied, since other models may read them too. Nothing is deleted.
    """
    for model in sorted(root.glob("*.nxm")):
        folder = root / model.stem
        if folder.exists():
            continue
        folder.mkdir()
        for needed in needs(model):
            try:
                to = folder / needed.resolve().relative_to(root.resolve())
            except ValueError:
                continue
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(needed, to)
        for beside in (model, model.with_suffix(".diagram.json"), model.with_suffix(".lock.json")):
            if beside.is_file():
                shutil.move(str(beside), str(folder / beside.name))
        write(folder, {"name": model.stem.replace("_", " "), "description": "", "main": model.name})


def folders(root):
    return sorted(p.parent for p in root.glob(f"*/{MANIFEST}") if not p.parent.name.startswith("."))


def files(root, folder):
    found = []
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.name not in HIDDEN and kind_of(path) != "lock" \
                and not {"results", "contributions"} & set(path.relative_to(folder).parts[:1]):
            found.append({"path": str(path.relative_to(root)), "name": str(path.relative_to(folder)),
                          "kind": kind_of(path), "size": path.stat().st_size, "modified": path.stat().st_mtime})
    return found


def summary(root, folder):
    inside = files(root, folder)
    case = read(folder)
    return {"id": folder.name, **case, "main_path": f"{folder.name}/{case['main']}" if case["main"] else "",
            "models": sum(f["kind"] == "model" for f in inside), "tables": sum(f["kind"] == "table" for f in inside),
            "modified": max([f["modified"] for f in inside], default=folder.stat().st_mtime)}


def listing(root):
    gather(root)
    return [summary(root, folder) for folder in folders(root)]


def folder_of(root, case_id):
    folder = root / case_id
    if "/" in case_id or case_id.startswith(".") or not (folder / MANIFEST).is_file():
        raise KeyError(case_id)
    return folder


def models(root, folder):
    """The models of a case study: its texts that no other text of it imports. One is as a rule
    all there is; several are alternatives, different ways to the same end, that may import a
    text they share (carriers, measures, indicators, benchmarks, claims) so as to be compared."""
    texts = sorted(p for p in folder.rglob("*.nxm") if RESULTS not in p.relative_to(folder).parts[:1])
    imported = set()
    for text in texts:
        try:
            said = text.read_text(errors="replace")
        except OSError:
            continue
        for quoted in re.findall(r'^[ \t]*import\s+"([^"\n]+)"', said, re.M):
            imported.add((text.parent / quoted).resolve())
    main = read(folder)["main"]
    found = [{"name": p.stem, "main": str(p.relative_to(folder)), "path": str(p.relative_to(root))}
             for p in texts if p.resolve() not in imported and p.parent == folder]
    return sorted(found, key=lambda m: (m["main"] != main, m["main"]))


def detail(root, case_id):
    folder = folder_of(root, case_id)
    return {**summary(root, folder), "files": files(root, folder), "alternatives": models(root, folder)}


def add_model(root, case_id, name, like=None):
    """Another model in a case study: a copy of one of its models to change, or, with none
    named, a text that begins by importing what the main one imports."""
    folder = folder_of(root, case_id)
    stem = slug(name)
    target = folder / f"{stem}.nxm"
    if target.exists():
        raise CaseError(f"There is already a text '{target.name}'")
    if like:
        source = folder / like
        if not source.is_file() or source.suffix != ".nxm":
            raise CaseError(f"'{like}' is not a model of this case study")
        text = re.sub(r"^(\s*model\s+)\w+", lambda m: m.group(1) + stem, source.read_text(), count=1, flags=re.M)
    else:
        main = folder / read(folder)["main"]
        shared = re.findall(r'^[ \t]*import\s+"[^"\n]+"[ \t]*$', main.read_text(), re.M) if main.is_file() else []
        text = f"// {name.strip()}\nmodel {stem}\n" + "".join(line.strip() + "\n" for line in shared)
    target.write_text(text)
    return detail(root, case_id)


def create(root, name, description=""):
    folder = root / slug(name)
    if folder.exists():
        raise CaseError(f"There is already a folder '{folder.name}' in the workspace")
    folder.mkdir(parents=True)
    main = "model.nxm"
    (folder / main).write_text(f"// {name.strip()}\nmodel {slug(name)}\n")
    write(folder, {"name": name.strip(), "description": description.strip(), "main": main})
    return detail(root, folder.name)


def change(root, case_id, name=None, description=None, main=None):
    folder = folder_of(root, case_id)
    case = read(folder)
    if name is not None:
        if not name.strip():
            raise CaseError("A case study needs a name")
        case["name"] = name.strip()
    if description is not None:
        case["description"] = description.strip()
    if main is not None:
        if not (folder / main).is_file() or not main.endswith(".nxm"):
            raise CaseError(f"'{main}' is not a model text of this case study")
        case["main"] = main
    write(folder, case)
    return detail(root, case_id)


def discard(root, path):
    """A file or a folder out of the way, into the trash of the workspace. Returns where it went."""
    trash = root / TRASH
    trash.mkdir(exist_ok=True)
    to = trash / f"{time.strftime('%Y%m%d-%H%M%S')}-{path.name}"
    shutil.move(str(path), str(to))
    return str(to.relative_to(root))
