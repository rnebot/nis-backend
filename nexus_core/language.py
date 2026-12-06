"""Front end: text to a parsed model, with issues that carry a position."""
import os
import re
from dataclasses import dataclass, asdict
from functools import lru_cache
from pathlib import Path

from textx import get_model, metamodel_from_file
from textx.exceptions import TextXError
from textx.scoping import providers

GRAMMAR = Path(__file__).parent / "grammar" / "nexus_core.tx"

ERROR, WARNING, INFO = "error", "warning", "info"


@dataclass
class Issue:
    severity: str
    message: str
    line: int = 0
    col: int = 0
    file: str = ""

    def as_dict(self):
        return asdict(self)


def library_folders():
    """Where an import is looked for after the folder of the file that writes it."""
    folders = os.environ.get("NIS_LIBRARIES", "")
    return tuple(str(Path(f).expanduser().resolve()) for f in folders.split(os.pathsep) if f)


class Names(providers.FQNImportURI):
    """Names by their qualified form, as textX resolves them, and one case more: two things of
    different kinds may be called alike in the same place (a processor and an interface of the
    processor it is in, a reference and a source). The first found is then not always the one
    meant; the others are tried, and the one of the kind the statement asks for is taken."""

    def __call__(self, obj, attr, obj_ref):
        from textx import textx_isinstance
        try:
            found = super().__call__(obj, attr, obj_ref)
        except Exception:
            found = None
        if found is not None:
            return found

        def named(container, name):
            for key, value in vars(container).items():
                if key.startswith("_") or key == "parent":
                    continue
                for inner in value if isinstance(value, (list, tuple)) else [value]:
                    if getattr(inner, "name", None) == name and hasattr(inner, "_tx_position"):
                        yield inner

        def search(container, names):
            if not names:
                return container if textx_isinstance(container, obj_ref.cls) else None
            for inner in named(container, names[0]):
                match = search(inner, names[1:])
                if match is not None:
                    return match
            return None
        names = obj_ref.obj_name.split(".")
        start, seen = obj, []
        while start is not None:
            seen.append(start)
            match = search(start, names)
            if match is not None:
                return match
            start = getattr(start, "parent", None)
        from textx.scoping import get_included_models
        for model in get_included_models(seen[-1]):
            if model is not seen[-1]:
                match = search(model, names)
                if match is not None:
                    return match
        return None


@lru_cache(maxsize=4)
def metamodel(libraries=(), tools=False):
    """The language. "tools" also records where every reference is written (used by edits)."""
    mm = metamodel_from_file(str(GRAMMAR), autokwd=True, memoization=True, textx_tools_support=tools)
    # Names resolve by qualified name (Agriculture.DairyFarm.herd), searching
    # outward from where the reference is written, and across imported files.
    mm.register_scope_providers({"*.*": Names(search_path=list(libraries))})
    return mm


def shown(path, main):
    """A file as issues and tables name it: relative to the folder of the main file."""
    path, main = Path(path), Path(main)
    if path == main:
        return main.name
    return os.path.relpath(path, main.parent)


def import_line(text, name):
    found = re.search(r'^[ \t]*import\s+"' + re.escape(name) + '"', text, re.MULTILINE)
    return text.count("\n", 0, found.start()) + 1 if found else 0


def load(path, text=None, tools=False):
    """Parse a model file with the files it imports; raises what textX raises."""
    mm = metamodel(library_folders(), tools)
    if text is None:
        return mm.model_from_file(str(path))
    return mm.model_from_str(text, file_name=str(path) if path else None)


def parse(path, text=None):
    """Parse a model file. "text" replaces the content on disk (unsaved editor text).

    Returns (model, issues). The model is None when the text does not parse;
    textX stops at the first error, so there is then exactly one issue.
    """
    path = Path(path).resolve()
    try:
        model = load(path, text)
    except TextXError as e:
        message = getattr(e, "message", None) or str(e)
        file = shown(e.filename, path) if getattr(e, "filename", None) else path.name
        return None, [Issue(ERROR, message, e.line or 0, e.col or 0, file)]
    except OSError as e:
        # An import that names no file. textX does not say where it is written.
        name = str(e.filename or "")
        own = text if text is not None else path.read_text()
        return None, [Issue(ERROR, f"Imported file '{Path(name).name if os.path.isabs(name) else name}' "
                                   f"not found, beside the model or in a library folder",
                            import_line(own, name), 1, path.name)]
    except RecursionError:
        return None, [Issue(ERROR, "Imports go in a circle", 0, 0, path.name)]
    return model, []


def imported(model):
    """The files a model is made of, each once, imported ones before the one importing them.

    Returns (models, circle): circle is the first file found importing itself
    through others, or None.
    """
    order, done, open_, circle = [], set(), [], [None]

    def visit(m):
        if id(m) in done:
            return
        if id(m) in open_:
            circle[0] = circle[0] or m
            return
        open_.append(id(m))
        for statement in getattr(m, "imports", ()):
            for other in getattr(statement, "_tx_loaded_models", ()):
                visit(other)
        open_.pop()
        done.add(id(m))
        order.append(m)
    visit(model)
    return order, circle[0]


def position(obj):
    """(line, column) where a model object starts, both counted from 1, in its own file."""
    line, col = get_model(obj)._tx_parser.pos_to_linecol(obj._tx_position)
    return line, col


def text_of(obj):
    """The text a model object was parsed from."""
    return get_model(obj)._tx_parser.input[obj._tx_position:obj._tx_position_end].strip()


def kind(obj):
    return type(obj).__name__
