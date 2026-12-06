"""Edits of a model made in a diagram, applied to its text.

The text is the model. A diagram shows it and lets the user change it, but what changes is the
text: every operation here takes the current text and gives back the new one, touching only the
places involved, so comments and layout written by hand stay as they are.

Operations are dictionaries with an "op" key:

    add_processor   name, parent (path or None), boundary (bool)
    add_carrier     name, unit, broader (the carrier it is a kind of, "" for none)
    set_broader     carrier, broader ("" for none)
    rename_carrier  carrier, name
    delete_carrier  carrier                    only one that nothing names
    add_interface   node, role (flow | fund | stock), direction (in | out | ""), name, carrier, unit
    add_exchange    provider {node, interface}, receiver {node, interface}, kind, weight
    set_exchange    line, kind (share | origin), weight (expression text, "" for none)
    rename          node, name                 a processor, an instance or a population
    rename_interface node, interface, name
    delete          items: [{node} | {node, interface} | {exchange: line}]

and, for data: where it comes from, which part of it, and which interfaces it gives

    add_source      name, kind (table | dataset), location, attributes {name: value | [values]}
    add_query       name, source, where (expression text), columns [{column, alias}]
    put_query       the same, written again when there is one of that name, and: classify
                    [{column, classification, level}], sums [column], aggregates
                    [{function, column, alias}], order [{column, descending}], description,
                    joins [{source, kind (inner | left | right | full), left, right}]
    delete_query    name                       only one that nothing takes its rows from
    add_population  name, archetype, source, key, container (path or None)
    add_feed        population, source, key, at (period, "" for always),
                    bindings [{interface, column, unit}]

A node is named as in the graph of a build: the path of a processor ("Region.OwnCrops"), or the
name of an instance or population, after the path of its container if it has one.
"""
import re
from pathlib import Path

from textx import get_children_of_type, get_model
from textx.exceptions import TextXError

from .language import imported, load, shown

NAME = re.compile(r"[A-Za-z_]\w*\Z")
INDENT = "    "
# Statements that say nothing once one of the things they relate is gone
RELATIONS = ("Exchange", "Scale", "Remainder", "PartOf")


class EditError(Exception):
    pass


def _kind(obj):
    return type(obj).__name__


class _Empty:
    """A text with no statements; textX gives no model object for it."""
    statements = ()
    _pos_crossref_list = ()


def _parse(text, path=None):
    # Parsed with the metamodel that also records where every reference is written.
    # The path of the file is what lets its imports be found.
    if not text.strip():
        return _Empty()
    try:
        model = load(Path(path).resolve() if path else None, text, tools=True)
    except (OSError, TypeError, RecursionError):
        raise EditError("A file imported by the model cannot be read; the diagram cannot change the text")
    return model if hasattr(model, "statements") else _Empty()


class Document:
    """A parsed text with the lookups the operations need."""

    def __init__(self, text, path=None):
        self.text = text
        try:
            self.model = _parse(text, path)
        except TextXError as e:
            raise EditError(f"The text does not parse (line {e.line}): {getattr(e, 'message', e)}")
        self.processors = {}     # path -> Processor, of this text and of the files it imports
        self.path = {}           # id(Processor) -> path
        self.sized = {}          # name -> Instance or Population
        self.named = {}          # start position -> Processor, Interface, Instance or Population
        #                          written in this text: only these can change
        self.elsewhere = {}      # id(object written in an imported file) -> that file
        models = [self.model] if isinstance(self.model, _Empty) else imported(self.model)[0]
        self.file = getattr(self.model, "_tx_filename", None)
        for m in models:
            own = m is self.model
            file = "" if own else shown(m._tx_filename, self.file)
            for s in m.statements:
                if _kind(s) == "Processor":
                    self._walk(s, "", own, file)
                elif _kind(s) in ("Instance", "Population"):
                    self.sized[s.name] = s
                    self._note(s, own, file)

    def _note(self, obj, own, file):
        if own:
            self.named[obj._tx_position] = obj
        else:
            self.elsewhere[id(obj)] = file

    def _walk(self, p, prefix, own, file):
        path = prefix + p.name
        self.processors[path] = p
        self.path[id(p)] = path
        self._note(p, own, file)
        for m in p.members:
            if _kind(m) == "Processor":
                self._walk(m, path + ".", own, file)
            elif _kind(m) == "Interface":
                self._note(m, own, file)

    def here(self, obj):
        """The object, when it is written in this text; what an imported file says is not changed."""
        file = self.elsewhere.get(id(obj))
        if file is not None:
            raise EditError(f"'{obj.name}' comes from '{file}'; change it there")
        return obj

    def statements(self, kind):
        """Statements of a kind, of this text and of the files it imports."""
        if isinstance(self.model, _Empty):
            return []
        return [s for m in imported(self.model)[0] for s in m.statements if _kind(s) == kind]

    # -- lookups ----------------------------------------------------------------

    def all(self, kind):
        return [] if isinstance(self.model, _Empty) else get_children_of_type(kind, self.model)

    def node(self, name):
        """The object behind a node of the graph: a processor, an instance or a population."""
        if name in self.processors:
            return self.processors[name]
        last = name.split(".")[-1]
        if last in self.sized:
            return self.sized[last]
        raise EditError(f"'{name}' is not in the text; build the model and try again")

    def owner(self, name):
        """The processor that declares the interfaces of a node (its archetype, when sized)."""
        obj = self.node(name)
        return obj if _kind(obj) == "Processor" else obj.archetype

    def interfaces(self, processor):
        return [m for m in processor.members if _kind(m) == "Interface"]

    def interface(self, processor, name):
        for i in self.interfaces(processor):
            if i.name == name:
                return i
        raise EditError(f"'{processor.name}' has no interface '{name}'")

    def segments(self, obj):
        """Full name of a named object, as a list."""
        if _kind(obj) == "Interface":
            return self.path[id(obj.parent)].split(".") + [obj.name]
        if _kind(obj) == "Processor":
            return self.path[id(obj)].split(".")
        return [obj.name]

    def reference_text(self, node, interface):
        obj = self.node(node)
        if _kind(obj) == "Processor":
            return f"{self.path[id(obj)]}.{interface}"
        return f"{obj.name}::{interface}"

    def exchange_at(self, line, file=""):
        if file:
            raise EditError(f"This exchange comes from '{file}'; change it there")
        for s in self.model.statements:
            if _kind(s) == "Exchange" and self.line(s._tx_position) == line:
                return s
        raise EditError("No exchange on that line; build the model and try again")

    def enclosing_processor(self, obj):
        while obj is not None and _kind(obj) != "Processor":
            obj = getattr(obj, "parent", None)
        return obj

    def expression_target(self, reference):
        """What a name inside an expression stands for: an interface, or None (a parameter)."""
        parts = reference.name.split(".")
        processor = self.enclosing_processor(reference)
        if len(parts) == 1 and processor is not None:
            for i in self.interfaces(processor):
                if i.name == parts[0]:
                    return i
        owner = self.processors.get(".".join(parts[:-1]))
        if owner is not None:
            for i in self.interfaces(owner):
                if i.name == parts[-1]:
                    return i
        return None

    def references(self):
        """Every place that names a processor, an interface or a sized node: (start, text, target)."""
        found = []
        for r in self.model._pos_crossref_list:
            # A position means something only in its own file
            target = self.named.get(r.def_pos_start) if r.def_file_name == self.file else None
            if target is not None and self.text.startswith(r.name, r.ref_pos_start):
                found.append((r.ref_pos_start, r.name, target))
        for n in self.all("NameReference"):
            target = self.expression_target(n)
            if target is not None and self.text.startswith(n.name, n._tx_position):
                found.append((n._tx_position, n.name, target))
        return found

    # -- text ---------------------------------------------------------------------

    def line(self, position):
        return self.text.count("\n", 0, position) + 1

    def line_start(self, position):
        return self.text.rfind("\n", 0, position) + 1

    def line_end(self, position):
        """Position just after the newline that ends the line of `position`."""
        end = self.text.find("\n", position)
        return len(self.text) if end < 0 else end + 1

    def indent(self, position):
        start = self.line_start(position)
        return re.match(r"[ \t]*", self.text[start:]).group(0)

    def whole_lines(self, start, end):
        """A span widened to whole lines, when nothing else is written on them."""
        a, b = self.line_start(start), self.line_end(end)
        if self.text[a:start].strip() or self.text[end:b].strip():
            return start, end
        return a, b


def _apply(text, edits):
    """Replace (start, end, new) spans, which must not overlap."""
    edits = sorted(set(edits), reverse=True)
    last = len(text) + 1
    for start, end, new in edits:
        if end > last:
            raise EditError("The edits overlap; build the model and try again")
        text = text[:start] + new + text[end:]
        last = start
    return re.sub(r"\n[ \t]*\n([ \t]*\n)+", "\n\n", text)


def _check_name(name):
    if not NAME.match(name or ""):
        raise EditError(f"'{name}' is not a name: letters, digits and '_', not starting with a digit")
    return name


def _one_line(text):
    text = (text or "").strip()
    if "\n" in text:
        raise EditError("One line only")
    return text


def _append(doc, kind, line):
    """A new top-level statement after the last one of its kind, or at the end of the text."""
    same = [s for s in doc.model.statements if _kind(s) == kind]
    if same:
        at = doc.line_end(same[-1]._tx_position_end)
        lead = "" if doc.text[:at].endswith("\n") else "\n"
        gap = "\n" if kind == "Processor" else ""
        return [(at, at, f"{lead}{gap}{line}\n")]
    text = doc.text
    lead = "" if not text or text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n"
    return [(len(text), len(text), f"{lead}{line}\n")]


def _into_body(doc, processor, lines, after=None):
    """Lines into the braces of a processor: after member `after`, or before the closing brace."""
    inner = doc.indent(processor._tx_position) + INDENT
    block = "".join(f"{inner}{line}\n" if line else "\n" for line in lines)
    if after is not None:
        at = doc.line_end(after._tx_position_end)
        lead = "" if doc.text[:at].endswith("\n") else "\n"
        return [(at, at, lead + block)]
    brace = processor._tx_position_end - 1
    start = doc.line_start(brace)
    if not doc.text[start:brace].strip():
        return [(start, start, block)]
    # "processor X { }" on one line: open it
    before = doc.text[:brace].rstrip(" \t")
    return [(len(before), brace, "\n" + block + doc.indent(processor._tx_position))]


# -- operations ---------------------------------------------------------------------

def add_processor(doc, name, parent=None, boundary=False, **_):
    _check_name(name)
    path = f"{parent}.{name}" if parent else name
    if path in doc.processors or (not parent and name in doc.sized):
        raise EditError(f"'{path}' exists already")
    head = f"{'boundary ' if boundary else ''}processor {name} {{"
    if not parent:
        return _append(doc, "Processor", head + "\n}")
    whole = doc.here(doc.node(parent))
    if _kind(whole) != "Processor":
        raise EditError(f"'{parent}' is made from an archetype; parts are added to the archetype")
    members = whole.members
    return _into_body(doc, whole, ([""] if members else []) + [head, "}"])


def add_carrier(doc, name, unit="", broader="", **_):
    _check_name(name)
    if any(s.name == name for s in doc.statements("Carrier")):
        raise EditError(f"Carrier '{name}' exists already")
    if broader:
        _carrier(doc, broader)
    unit = _one_line(unit).strip("[]")
    return _append(doc, "Carrier", f"carrier {name}" + (f" in {broader}" if broader else "")
                   + (f" [{unit}]" if unit else ""))


def _carrier(doc, name):
    found = [s for s in doc.statements("Carrier") if s.name == name]
    if not found:
        raise EditError(f"There is no carrier '{name}'")
    return found[0]


def _own_carrier(doc, name):
    """A carrier written in the text at hand: only there can it be changed."""
    carrier = _carrier(doc, name)
    if get_model(carrier) is not doc.model:
        raise EditError(f"Carrier '{name}' comes from an imported file; change it there")
    return carrier


def _carrier_uses(doc, carrier):
    """Where the text at hand names a carrier: (start, name) of each reference."""
    return [(r.ref_pos_start, r.name) for r in doc.model._pos_crossref_list
            if r.def_file_name == doc.file and r.def_pos_start == carrier._tx_position
            and doc.text.startswith(r.name, r.ref_pos_start)]


def set_broader(doc, carrier, broader="", **_):
    """Makes a carrier a kind of another ("carrier Soy in Feed"), or of none."""
    obj = _own_carrier(doc, carrier)
    if broader:
        above = _carrier(doc, broader)
        while above is not None:
            if above is obj:
                raise EditError(f"'{broader}' is '{carrier}' or a kind of it; a carrier is not a kind of itself")
            above = above.broader
    head = re.compile(rf"carrier\s+{re.escape(obj.name)}\b(\s+in\s+[A-Za-z_]\w*)?").match(doc.text, obj._tx_position)
    if not head:
        raise EditError("Carrier not found in the text")
    return [(head.start(), head.end(), f"carrier {obj.name}" + (f" in {broader}" if broader else ""))]


def rename_carrier(doc, carrier, name, **_):
    _check_name(name)
    obj = _own_carrier(doc, carrier)
    if obj.name == name:
        return []
    if any(s.name == name for s in doc.statements("Carrier")):
        raise EditError(f"Carrier '{name}' exists already")
    head = re.compile(rf"carrier\s+({re.escape(obj.name)})\b").match(doc.text, obj._tx_position)
    if not head:
        raise EditError("Carrier not found in the text")
    return [(head.start(1), head.end(1), name)] + [(at, at + len(old), name) for at, old in _carrier_uses(doc, obj)]


def delete_carrier(doc, carrier, **_):
    """A carrier nothing names goes; one that is used stays, and the text says where."""
    obj = _own_carrier(doc, carrier)
    uses = _carrier_uses(doc, obj)
    if uses:
        lines = sorted({doc.line(at) for at, _ in uses})
        raise EditError(f"Carrier '{carrier}' is used in line{'s' if len(lines) > 1 else ''} "
                        f"{', '.join(map(str, lines[:8]))}{'…' if len(lines) > 8 else ''}; take it out of there first")
    return [(*doc.whole_lines(obj._tx_position, obj._tx_position_end), "")]


def add_interface(doc, node, role, name, carrier, direction="", unit="", **_):
    _check_name(name)
    _check_name(carrier)
    if role not in ("flow", "fund", "stock") or direction not in ("in", "out", ""):
        raise EditError("An interface is a flow in or out, a fund or a stock")
    if role == "flow" and not direction:
        raise EditError("A flow goes in or out")
    processor = doc.here(doc.owner(node))
    existing = doc.interfaces(processor)
    if any(i.name == name for i in existing):
        raise EditError(f"'{processor.name}' has an interface '{name}' already")
    unit = _one_line(unit).strip("[]")
    how = f"{role} {direction}".strip()
    line = f"{how} {name} : {carrier}" + (f" [{unit}]" if unit else "")
    if existing:
        return _into_body(doc, processor, [line], after=existing[-1])
    if processor.members:
        first = processor.members[0]
        start = doc.line_start(first._tx_position)
        if not doc.text[start:first._tx_position].strip():
            return [(start, start, f"{doc.indent(first._tx_position)}{line}\n")]
    return _into_body(doc, processor, [line])


def _clause(kind, weight):
    weight = _one_line(weight)
    if kind not in ("share", "origin"):
        raise EditError("The weight of an exchange is a share or an origin")
    return f" {kind} {weight}" if weight else ""


def add_exchange(doc, provider, receiver, kind="share", weight="", **_):
    doc.interface(doc.owner(provider["node"]), provider["interface"])
    doc.interface(doc.owner(receiver["node"]), receiver["interface"])
    a = doc.reference_text(provider["node"], provider["interface"])
    b = doc.reference_text(receiver["node"], receiver["interface"])
    return _append(doc, "Exchange", f"exchange {a} -> {b}{_clause(kind, weight)}")


def set_exchange(doc, line, kind="share", weight="", file="", **_):
    exchange = doc.exchange_at(line, file)
    edits = []
    for word, expression in (("share", exchange.share), ("origin", exchange.origin_share)):
        if expression is not None:
            start = doc.text.rfind(word, exchange._tx_position, expression._tx_position)
            if start < 0:
                raise EditError("Weight of the exchange not found in the text")
            # The blank before the word goes with it
            while start > 0 and doc.text[start - 1] in " \t":
                start -= 1
            edits.append((start, expression._tx_position_end, ""))
    at = exchange.receiver._tx_position_end
    edits.append((at, at, _clause(kind, weight)))
    return edits


def _segment(start, text, index, new):
    """Edit that replaces one segment of a dotted name written at `start`."""
    parts = text.split(".")
    offset = start + sum(len(p) + 1 for p in parts[:index])
    return offset, offset + len(parts[index]), new


def _retarget(doc, renamed, depth, new):
    """Edits for every reference that goes through the object at `depth` of its full name."""
    full = doc.segments(renamed)
    edits = []
    for start, text, target in doc.references():
        t = doc.segments(target)
        if t[:len(full)] != full:
            continue
        written = text.split(".")
        index = depth - (len(t) - len(written))
        # A reference is written as the end of the full name; shorter ones may not reach the part
        if index >= 0 and written == t[len(t) - len(written):]:
            edits.append(_segment(start, text, index, new))
    return edits


def rename(doc, node, name, **_):
    _check_name(name)
    obj = doc.here(doc.node(node))
    if obj.name == name:
        return []
    if _kind(obj) == "Processor":
        parent = ".".join(doc.segments(obj)[:-1])
        taken = (parent + "." if parent else "") + name in doc.processors
    else:
        taken = name in doc.sized
    if taken or (len(doc.segments(obj)) == 1 and (name in doc.sized or name in doc.processors)):
        raise EditError(f"'{name}' exists already")
    word = {"Processor": "processor", "Instance": "instance", "Population": "population"}[_kind(obj)]
    found = re.compile(rf"\b{word}\s+({re.escape(obj.name)})\b").search(doc.text, obj._tx_position)
    if not found:
        raise EditError("Name not found in the text")
    edits = [(found.start(1), found.end(1), name)]
    return edits + _retarget(doc, obj, len(doc.segments(obj)) - 1, name)


def _sized_uses(doc, processor, interface):
    """Places that name an interface of an archetype through an instance or a population:
    (start, end) of the interface name in "Name::interface" and in the lines of a feed."""
    spans = []
    for ref in doc.all("InterfaceRef"):
        if ref.instance is not None and ref.instance.archetype is processor and ref.interface == interface:
            at = doc.text.index("::", ref._tx_position) + 2
            at += len(doc.text[at:]) - len(doc.text[at:].lstrip())
            spans.append((at, at + len(interface), ref))
    for feed in doc.all("Feed"):
        if feed.target.archetype is processor:
            for b in feed.bindings:
                if b.interface == interface:
                    spans.append((b._tx_position, b._tx_position + len(interface), b))
    return spans


def rename_interface(doc, node, interface, name, **_):
    _check_name(name)
    processor = doc.here(doc.owner(node))
    obj = doc.interface(processor, interface)
    if interface == name:
        return []
    if any(i.name == name for i in doc.interfaces(processor)):
        raise EditError(f"'{processor.name}' has an interface '{name}' already")
    found = re.compile(rf"\b({re.escape(interface)})\s*:").search(doc.text, obj._tx_position)
    if not found or found.start() > obj._tx_position_end:
        raise EditError("Name not found in the text")
    edits = [(found.start(1), found.end(1), name)]
    edits += _retarget(doc, obj, len(doc.segments(obj)) - 1, name)
    edits += [(a, b, name) for a, b, _ in _sized_uses(doc, processor, interface)]
    return edits


def delete(doc, items, **_):
    dead, spans = set(), []

    def remove(obj):
        spans.append(doc.whole_lines(obj._tx_position, obj._tx_position_end))

    def kill(obj):
        dead.add(id(obj))
        if _kind(obj) == "Processor":
            for m in obj.members:
                if _kind(m) in ("Processor", "Interface"):
                    kill(m)

    sized_names = []     # (archetype, interface) pairs gone from every node made of the archetype
    for item in items:
        if "exchange" in item:
            remove(doc.exchange_at(item["exchange"], item.get("file", "")))
        elif item.get("interface"):
            processor = doc.here(doc.owner(item["node"]))
            obj = doc.interface(processor, item["interface"])
            kill(obj)
            remove(obj)
            sized_names.append((processor, obj.name))
        else:
            obj = doc.here(doc.node(item["node"]))
            kill(obj)
            remove(obj)

    def inside(position):
        return any(a <= position < b for a, b in spans)

    # What goes with them: relations with an end that is gone, quantities of a gone interface,
    # feeds of a gone population
    gone_at = {start for start, _, target in doc.references() if id(target) in dead}
    gone_at |= {ref._tx_position for processor, name in sized_names
                for _, _, ref in _sized_uses(doc, processor, name) if _kind(ref) == "InterfaceRef"}
    for s in doc.model.statements:
        if inside(s._tx_position):
            continue
        if _kind(s) in RELATIONS and any(s._tx_position <= p < s._tx_position_end for p in gone_at):
            remove(s)
        elif _kind(s) == "Feed" and id(s.target) in dead:
            remove(s)
        elif _kind(s) in ("Instance", "Population") and (
                id(s.archetype) in dead or (s.container is not None and id(s.container) in dead)):
            raise EditError(f"'{s.name}' is made from or sits in what is being deleted; delete it first")
    for q in doc.all("Quantity"):
        if id(q.interface) in dead and not inside(q._tx_position):
            remove(q)
    for processor, name in sized_names:
        for a, b, binding in _sized_uses(doc, processor, name):
            if _kind(binding) == "FeedBinding" and not inside(a):
                remove(binding)
    # Spans inside other spans are dropped
    spans = sorted(set(spans))
    kept = [s for s in spans if not any(o != s and o[0] <= s[0] and s[1] <= o[1] for o in spans)]
    return [(a, b, "") for a, b in kept]


def _text(value, what):
    """A value written between quotes."""
    value = str(value).strip()
    if '"' in value or "\n" in value or "\\" in value:
        raise EditError(f"{what} cannot hold quotes, new lines or backslashes")
    return f'"{value}"'


def _column(name):
    name = str(name).strip()
    return name if NAME.match(name) else _text(name, "A column name")


def _table(doc, name):
    """A source or a query of the model, its own or imported, by name."""
    if not any(s.name == name for kind in ("Source", "Query") for s in doc.statements(kind)):
        raise EditError(f"No source or query '{name}'")
    return name


def add_source(doc, name, location, kind="dataset", attributes=None, **_):
    _check_name(name)
    if kind not in ("table", "dataset"):
        raise EditError("A source added here is a table or a dataset")
    lines = []
    for key, value in (attributes or {}).items():
        if not re.match(r"[A-Za-z_]\w*\Z", key):
            raise EditError(f"'{key}' is not the name of an attribute")
        values = value if isinstance(value, (list, tuple)) else [value]
        values = [str(v).strip() for v in values if str(v).strip()]
        if any("," in v for v in values):
            raise EditError("A code cannot hold a comma")
        if values:
            lines.append(f"{INDENT}@{key} = {_text(','.join(values), 'A code')}")
    body = " {\n" + "\n".join(lines) + "\n}" if lines else ""
    return _append(doc, "Source", f"source {name} {kind} {_text(location, 'A location')}{body}")


def add_query(doc, name, source, where="", columns=(), **_):
    _check_name(name)
    text = f"query {name} from {_table(doc, source)}"
    if _one_line(where):
        text += f" where {_one_line(where)}"
    chosen = []
    for c in columns or ():
        alias = str(c.get("alias") or "").strip()
        chosen.append(_column(c["column"]) + (f" as {_column(alias)}" if alias and alias != c["column"] else ""))
    if chosen:
        text += f" columns {', '.join(chosen)}"
    return _append(doc, "Query", text)


def put_query(doc, name, source, where="", classify=(), sums=(), columns=(), order=(), description="",
              aggregates=(), joins=(), **_):
    """A query written, or written again when the text has one of that name: the rows of a
    source that pass a filter, some columns coded along a classification and added up, the
    columns kept, and the order of the rows."""
    _check_name(name)
    text = f"query {name} from {_table(doc, source)}"
    if source == name:
        raise EditError("A query is not asked of itself")
    for j in joins or ():
        if j.get("kind") not in (None, "", "inner", "left", "right", "full"):
            raise EditError("Tables are joined: inner, left, right or full")
        if j.get("source") == name:
            raise EditError("A query is not joined with itself")
        kind = "" if j.get("kind") in (None, "", "inner") else j["kind"] + " "
        right = str(j.get("right") or "").strip()
        text += f" {kind}join {_table(doc, j['source'])} on {_column(j['left'])}" \
            + (f" = {_column(right)}" if right and right != j["left"] else "")
    if _one_line(where):
        text += f" where {_one_line(where)}"
    grouped = []
    for g in classify or ():
        if not any(s.name == g.get("classification") for kind in ("Taxonomy", "Reclassification") for s in doc.statements(kind)):
            raise EditError(f"No code list or mapping '{g.get('classification')}'")
        level = int(g.get("level") or 0)
        grouped.append(f"{_column(g['column'])} by {g['classification']}" + (f" level {level}" if level else ""))
    if grouped:
        text += f" classify {', '.join(grouped)}"
    if sums:
        text += f" sum {', '.join(_column(c) for c in sums)}"
    together = []
    for a in aggregates or ():
        if a.get("function") not in ("sum", "count", "available", "mean", "min", "max"):
            raise EditError("A column is put together by: sum, count, available, mean, min or max")
        alias = str(a.get("alias") or "").strip()
        together.append(f"{a['function']}({_column(a['column'])})" + (f" as {_column(alias)}" if alias else ""))
    if together:
        text += f" aggregate {', '.join(together)}"
    chosen = []
    for c in columns or ():
        alias = str(c.get("alias") or "").strip()
        chosen.append(_column(c["column"]) + (f" as {_column(alias)}" if alias and alias != c["column"] else ""))
    if chosen:
        text += f" columns {', '.join(chosen)}"
    if order:
        text += " order " + ", ".join(_column(o["column"]) + (" desc" if o.get("descending") else "") for o in order)
    if str(description or "").strip():
        text += " " + _text(description, "A description")
    own = [q for q in getattr(doc.model, "statements", ()) if _kind(q) == "Query" and q.name == name]
    if own:
        return [(own[0]._tx_position, own[0]._tx_position_end, text)]
    if any(s.name == name for kind in ("Source", "Query") for s in doc.statements(kind)):
        raise EditError(f"'{name}' names a source or a query of an imported file")
    return _append(doc, "Query", text)


def delete_query(doc, name, **_):
    """A query nothing takes its rows from goes; one that is used stays, and the text says where."""
    own = [q for q in getattr(doc.model, "statements", ()) if _kind(q) == "Query" and q.name == name]
    if not own:
        raise EditError(f"No query '{name}' in this text")
    uses = sorted({doc.line(r.ref_pos_start) for r in doc.model._pos_crossref_list
                   if r.def_file_name == doc.file and r.def_pos_start == own[0]._tx_position})
    if uses:
        raise EditError(f"'{name}' is used in line{'s' if len(uses) > 1 else ''} {', '.join(map(str, uses[:8]))}; "
                        f"take it out of there first")
    return [(*doc.whole_lines(own[0]._tx_position, own[0]._tx_position_end), "")]


def add_population(doc, name, archetype, source, key, container=None, **_):
    _check_name(name)
    if archetype not in doc.processors:
        raise EditError(f"No archetype '{archetype}'")
    text = f"population {name} of {archetype} from {_table(doc, source)} key {_text(key, 'A column name')}"
    return _append(doc, "Population", text + (f" in {container}" if container else ""))


def add_feed(doc, population, source, key, bindings, at="", **_):
    if not any(s.name == population for s in doc.statements("Population")):
        raise EditError(f"No population '{population}'")
    lines = []
    for b in bindings or ():
        _check_name(b["interface"])
        unit = str(b.get("unit") or "").strip().strip("[]")
        lines.append(f"{INDENT}{b['interface']} = column {_text(b['column'], 'A column name')}"
                     + (f" [{unit}]" if unit else ""))
    if not lines:
        raise EditError("A feed gives at least one interface")
    at = _one_line(at)
    if at and not re.match(r"[\w.\-]+\Z", at):
        raise EditError("Not a period")
    head = f"feed {population} from {_table(doc, source)} key {_text(key, 'A column name')}" + (f" at {at}" if at else "")
    return _append(doc, "Feed", head + " {\n" + "\n".join(lines) + "\n}")


OPERATIONS = {f.__name__: f for f in (put_query, delete_query, set_broader, rename_carrier, delete_carrier, add_source, add_query, add_population, add_feed, add_processor, add_carrier, add_interface, add_exchange,
                                      set_exchange, rename, rename_interface, delete)}


def apply(text, operations, path=None):
    """Apply operations in order. The result is text that parses, or EditError says why not.

    "path" is the file the text belongs to; a text with imports needs it.
    """
    for operation in operations:
        operation = dict(operation)
        function = OPERATIONS.get(operation.pop("op", None))
        if function is None:
            raise EditError("Unknown operation")
        doc = Document(text, path)
        try:
            text = _apply(text, function(doc, **operation))
        except (TypeError, KeyError) as e:
            raise EditError(f"Operation not complete: {e}")
        try:
            _parse(text, path)
        except TextXError as e:
            raise EditError(f"Not applied, the text would not parse: {getattr(e, 'message', e)}")
    return text
