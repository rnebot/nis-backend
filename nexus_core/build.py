"""Build: a parsed model to the columnar store.

What the build does not do is as important as what it does:

* Members of a population are not written out. A population is one row
  (archetype, size, first variable) plus its member names; the quantities
  of the archetype are stored once per population, to be applied to all
  members at once by a solver.
* Expressions are kept as trees with their names resolved, not as numbers,
  so a scenario changes parameters without a new build.
"""
import hashlib
import itertools
import re
import json
import shutil
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from . import __version__, expressions as ex, gather, providers, store, tables, units
from .language import ERROR, INFO, WARNING, Issue, imported, kind, parse, position, shown, text_of
from textx import get_children, get_model
from .store import CONSTANT, EXPLICIT

# What a global indicator may ask of an interface over many processors
SET_FUNCTIONS = ("total", "average", "least", "greatest", "count")

# Statements that parse but that this build does not yet turn into anything.
MAX_CASES = 10_000
NOT_BUILT = ("Reference", "Facet", "Frame",
             "Hierarchy", "Remainder", "Reading", "Allocation", "Request")


# How each kind of definition gets its value: (origin, rule). An observed value is given;
# a computed one follows a rule, which a solver may rank when two of them disagree.
RULES = {"quantity": ("observed", ""), "observation": ("observed", ""),
         "sizing": ("computed", "scale"), "scale": ("computed", "scale"),
         "exchange": ("computed", "exchange"), "aggregation": ("computed", "part_sum"),
         "carrier": ("computed", "carrier_sum"), "back": ("computed", "back"),
         "reverse": ("computed", "reverse")}


def _times(a, b):
    """The product of two coefficients kept as trees in JSON; None is one."""
    if a is None or b is None:
        return a if b is None else b
    return json.dumps(["bin", "*", json.loads(a), json.loads(b)])


def _over(a, b):
    """The quotient of two coefficients kept as trees in JSON; None is one."""
    if b is None:
        return a
    return json.dumps(["bin", "/", json.loads(a) if a is not None else ["num", 1.0], json.loads(b)])


YEAR, MONTH = re.compile(r"\d{4}\Z"), re.compile(r"(\d{4})-(\d{1,2})\Z")


def periods_of(label):
    """A time label to (periods, "year" or "month"); ([""], "") for a label that means every period.

    "2020", "2020-03", and ranges of either: "2019..2021", "2020-11..2021-02".
    """
    text = label.strip()
    if text.lower() in ("year", "month"):
        return [""], ""
    ends = text.split("..")
    if len(ends) <= 2 and all(YEAR.match(e) for e in ends):
        first, last = int(ends[0]), int(ends[-1])
        if first <= last:
            return [str(y) for y in range(first, last + 1)], "year"
    if len(ends) <= 2 and all(MONTH.match(e) for e in ends):
        (y0, m0), (y1, m1) = [tuple(int(g) for g in MONTH.match(e).groups()) for e in (ends[0], ends[-1])]
        if 1 <= m0 <= 12 and 1 <= m1 <= 12 and (y0, m0) <= (y1, m1):
            return [f"{n // 12:04d}-{n % 12 + 1:02d}" for n in range(y0 * 12 + m0 - 1, y1 * 12 + m1)], "month"
    raise ValueError(f"'{label}' is not a period: a year (2020), a month (2020-03) or a range (2019..2021)")


class Builder:
    def __init__(self, model, path):
        self.model = model
        self.path = Path(path).resolve()
        # The files the model is made of: imported ones first, the model itself last
        self.models, self.circle = imported(model)
        self.files = {id(m): Path(m._tx_filename).resolve() for m in self.models}
        self.issues = []
        self.parameters = {}          # name -> row
        self.sources = {}             # name -> row
        self.queries = []             # rows, index = id
        self.tables = {}              # (name of a source or a query, scenario) -> table, or None
        self.answering = set()        # queries being answered now
        self.by_scenario = {}         # name -> does what it gives change with the scenario?
        self.lock = gather.read_lock(self.path)   # what was fetched for the sources outside
        self.unfetched = []           # sources outside that the lock does not answer
        self.settings = {"base": {}}  # scenario -> parameter -> value
        self.fed_scenario = defaultdict(lambda: defaultdict(dict))  # scenario -> population -> column -> array
        self.processors = []          # rows, index = id
        self.proc_obj = {}            # processor id -> its textX object
        self.proc_id = {}             # id(textX object) -> processor id
        self.children = defaultdict(list)   # processor id -> child processor ids
        self.interfaces = []          # rows, index = interface id
        self.proc_interfaces = defaultdict(dict)  # processor id -> name -> interface row
        self.var_by_path = {}         # "A.B.iface" -> var
        self.populations = []         # rows, index = id
        self.pop_id = {}              # id(textX object) -> population id
        self.members = {"population_id": [], "idx": [], "name": []}
        self.member_keys = {}         # population id -> arrow string array
        self.definitions = []
        self.spreads = []             # rows, index = the number of its draw
        self.spread_id = {}           # id(textX object) -> index
        self.terms = []
        self.feeds = []
        self.fed = defaultdict(dict)  # population id -> column name -> numpy array
        self.fed_locals = defaultdict(set)  # population id -> locals given by feed or sizing
        self.sized_locals = defaultdict(set)  # population id -> locals given by sizing
        self.fed_once = set()         # (population, local, period, observer) already fed
        self.exchanges = []
        self.indicators = []
        self.n_explicit = 0
        self.data_files = set()

    # -- helpers -------------------------------------------------------------

    def issue(self, severity, message, obj=None):
        line, col = position(obj) if obj is not None else (0, 0)
        file = shown(self.file_of(obj), self.path) if obj is not None else self.path.name
        self.issues.append(Issue(severity, message, line, col, file))

    def line(self, obj):
        return position(obj)[0]

    def file_of(self, obj):
        return self.files[id(get_model(obj))]

    def file(self, obj):
        """The imported file an object is written in; empty for the model itself."""
        if obj is None or get_model(obj) is self.model:
            return ""
        return shown(self.file_of(obj), self.path)

    def source_text(self, obj):
        return text_of(obj)

    def statements(self, *kinds):
        return [s for m in self.models for s in m.statements if kind(s) in kinds]

    def tree(self, expression, resolver, obj):
        """An expression to its resolved tree, as JSON text."""
        def named(name):
            leaf = resolver(name)
            if leaf is None:
                self.issue(ERROR, f"'{name}' is not a parameter or an interface in scope", obj)
                return ["num", float("nan")]
            return leaf
        return json.dumps(ex.resolve(ex.convert(expression), named))

    def named(self, name, obj):
        leaf = self.global_scope(name)
        if leaf is None and name in self.shared_trees():
            # A measure or another indicator, read by its name: what it is worked out from
            return self.shared_tree(name, obj)
        if leaf is None:
            self.issue(ERROR, f"'{name}' is not a parameter or an interface in scope", obj)
            return ["num", float("nan")]
        return leaf

    def shared_trees(self):
        """name -> the statement that gives a measure or an indicator of the whole model."""
        if getattr(self, "_shared", None) is None:
            self._shared, self._resolving, self._resolved = {}, [], {}
            for s in self.statements("Measure"):
                given = self._shared.get(s.name)
                if s.formula is not None and given is not None and given.formula is not None:
                    self.issue(ERROR, f"Measure '{s.name}' is given twice; a model says once how it gets it", s)
                elif given is None or s.formula is not None:
                    self._shared[s.name] = s
            for s in self.statements("Indicator"):
                if not s.local:
                    if s.name in self._shared:
                        self.issue(ERROR, f"'{s.name}' names a measure and an indicator", s)
                    else:
                        self._shared[s.name] = s
        return self._shared

    def shared_tree(self, name, obj):
        if name in self._resolved:
            return self._resolved[name]
        s = self._shared[name]
        if name in self._resolving:
            self.issue(ERROR, f"'{name}' is worked out from itself: {' -> '.join(self._resolving + [name])}", obj)
            return ["num", float("nan")]
        if s.formula is None:
            self.issue(WARNING, f"Measure '{name}' is not given by this model: what reads it has no value. "
                                f"Say how it is got: measure {name} = ...", obj)
            tree = ["num", float("nan")]
        else:
            self._resolving.append(name)
            tree = ex.resolve(self.over_sets(ex.convert(s.formula), s), lambda n, s=s: self.named(n, s))
            self._resolving.pop()
        self._resolved[name] = tree
        return tree

    # -- named parts of the model -----------------------------------------------------------

    def facts_of(self, processor):
        """What is stated of a processor, for the condition of a selection to read."""
        obj = self.proc_obj.get(processor["id"])
        stated = {kind(m): m for m in obj.members if kind(m).endswith("Property")} if obj is not None else {}
        attributes = {m.key: m.value for m in obj.members if kind(m) == "Attribute"} if obj is not None else {}
        get = lambda name, field: str(getattr(stated[name], field)) if name in stated else ""
        return {"level": processor["level"], "system": processor["system"], "scope": processor["side"],
                "kind": get("KindProperty", "kind"), "group": get("GroupProperty", "group"),
                "name": processor["name"], "path": processor["path"], "depth": processor["path"].count("."),
                "boundary": bool(processor["boundary"]), "attributes": attributes}

    def holds_of(self, tree, processor, facts, obj, more=None):
        """The value of the condition of a selection for one processor; or, with "more", for one
        interface or one exchange: its own functions, beside or in place of those of a processor."""
        k = tree[0]
        say = lambda t: self.holds_of(t, processor, facts, obj, more)
        if k in ("num", "bool", "str", "code"):
            return tree[1]
        if k == "name":
            if tree[1] not in facts or tree[1] == "attributes":
                raise ValueError(f"'{tree[1]}' is not something stated here; there are: "
                                 + ", ".join(sorted(k for k in facts if k != "attributes")))
            return facts[tree[1]]
        if k == "not":
            return not say(tree[1])
        if k == "neg":
            return -say(tree[1])
        if k == "and":
            return all(say(t) for t in tree[1])
        if k == "or":
            return any(say(t) for t in tree[1])
        if k == "cmp":
            a, b = say(tree[2]), say(tree[3])
            if isinstance(a, str) != isinstance(b, str):
                a, b = str(a), str(b)
            return {"==": a == b, "!=": a != b, "<>": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[tree[1]]
        if k == "bin":
            a, b = say(tree[2]), say(tree[3])
            return {"+": lambda: a + b, "-": lambda: a - b, "*": lambda: a * b, "/": lambda: a / b}[tree[1]]()
        if k == "call":
            arguments = [say(t) for t in tree[2]]
            calls = {
                "startswith": lambda text, start: str(text).startswith(str(start)),
                "contains": lambda text, part: str(part) in str(text),
            }
            if processor is not None:
                own = self.proc_interfaces[processor["id"]]
                of = lambda carrier, test: any(test(i) and self.narrower(i["carrier"], carrier) for i in own.values())
                calls.update({
                    "has": lambda name: name in own,
                    "takes": lambda c: of(c, lambda i: i["role"] == "flow" and i["direction"] == "in"),
                    "gives": lambda c: of(c, lambda i: i["role"] == "flow" and i["direction"] == "out"),
                    "holds": lambda c: of(c, lambda i: i["role"] != "flow"),
                    "within": lambda path: processor["path"].startswith(str(path) + "."),
                    "attr": lambda key: str(facts["attributes"].get(key, "")),
                })
            calls.update(more or {})
            if tree[1] not in calls:
                raise ValueError(f"'{tree[1]}' is not known here; there are: {', '.join(calls)}")
            return calls[tree[1]](*arguments)
        raise ValueError("The condition of a selection is made of comparisons, and, or, not and its own functions")

    def build_selections(self):
        """The named parts of the model: for each, what it names. A selection is of processors
        when nothing else is said; it may be of interfaces (those of the processors named, of which
        the condition holds) or of exchanges (those that touch the processors named)."""
        from .solve import selected
        self.selections, self.selection_sets, self.selection_vars = [], {}, {}
        inside_of = lambda path, whole: path == str(whole) or path.startswith(str(whole) + ".")
        live = {p["path"]: p for p in self.processors if not p["archetype"]}
        for s in self.statements("Selection"):
            paths = set()
            for selector in s.selectors:
                paths |= set(selected(selector, list(live)))
            elements = s.elements or "processors"
            tree = ex.convert(s.condition) if s.condition is not None else None
            only = s.carrier.name if s.carrier is not None else ""
            names = []                  # of interfaces or exchanges, when it is of those
            try:
                if elements == "processors":
                    if tree is not None:
                        paths = {p for p in paths if self.holds_of(tree, live[p], self.facts_of(live[p]), s)}
                elif elements == "interfaces":
                    owners, variables = set(), []
                    for p in sorted(paths):
                        facts = self.facts_of(live[p])
                        for i in self.proc_interfaces[live[p]["id"]].values():
                            mine = {**facts, "interface": i["name"], "carrier": i["carrier"], "role": i["role"],
                                    "direction": i["direction"], "unit": i["unit"]}
                            more = {"of": lambda c, i=i: self.narrower(i["carrier"], str(c))}
                            if only and not self.narrower(i["carrier"], only):
                                continue
                            if tree is None or self.holds_of(tree, live[p], mine, s, more):
                                names.append(f"{p}.{i['name']}")
                                owners.add(p)
                                if i["var"] >= 0:
                                    variables.append(i["var"])
                    paths = owners
                    self.selection_vars[s.name] = variables
                else:
                    owners = set()
                    for e in self.exchanges:
                        a, b = e["provider_node"] in paths, e["receiver_node"] in paths
                        if not (a or b) or (only and not self.narrower(e["carrier"], only)):
                            continue
                        mine = {"carrier": e["carrier"], "provider": e["provider_node"], "receiver": e["receiver_node"],
                                "provider_interface": e["provider_interface"], "receiver_interface": e["receiver_interface"],
                                "kind": e["kind"], "inside": a and b, "crossing": a != b,
                                "entering": b and not a, "leaving": a and not b}
                        more = {"of": lambda c, e=e: self.narrower(e["carrier"], str(c)),
                                "leaves": lambda whole, e=e: inside_of(e["provider_node"], whole),
                                "enters": lambda whole, e=e: inside_of(e["receiver_node"], whole)}
                        if tree is None or self.holds_of(tree, None, mine, s, more):
                            names.append(f"{e['provider_node']}.{e['provider_interface']} -> "
                                         f"{e['receiver_node']}.{e['receiver_interface']}")
                            owners |= {e["provider_node"], e["receiver_node"]} & set(live)
                    paths = owners
            except (ValueError, TypeError, KeyError, ZeroDivisionError) as e:
                self.issue(ERROR, f"Selection '{s.name}': {e}", s)
                paths, names = set(), []
            if not paths:
                self.issue(WARNING, f"Selection '{s.name}' names " + ("no processor" if elements == "processors"
                                                                       else f"no {elements[:-1]}"), s)
            self.selection_sets[s.name] = sorted(paths)
            self.selections.append({
                "name": s.name, "description": s.description or "", "selectors": ", ".join(s.selectors),
                "condition": self.source_text(s.condition) if s.condition is not None else "",
                "carrier": only, "members": ", ".join(sorted(paths)),
                "elements": elements, "names": "; ".join(names),
                "size": len(paths) if elements == "processors" else len(names), "line": self.line(s), "file": self.file(s)})

    def over_sets(self, tree, obj):
        """An expression with what it asks of many processors written out: total("land",
        "Region.*") becomes the sum of the land of each processor the selector names. The
        processors are those written one by one; the members of a population are not among them."""
        from .solve import selected
        if not isinstance(tree, list):
            return tree
        if tree and tree[0] == "call" and tree[1] in SET_FUNCTIONS and len(tree[2]) == 1 \
                and tree[2][0][0] == "name" and tree[2][0][1] in getattr(self, "selection_vars", {}):
            # total(Thirst): over the interfaces a selection of interfaces names
            found = [["var", v] for v in self.selection_vars[tree[2][0][1]]]
            if not found:
                return ["num", 0.0 if tree[1] in ("total", "count") else float("nan")]
            if tree[1] == "count":
                return ["num", float(len(found))]
            if tree[1] in ("least", "greatest"):
                return found[0] if len(found) == 1 else ["call", "min" if tree[1] == "least" else "max", found, {}]
            added = found[0]
            for one in found[1:]:
                added = ["bin", "+", added, one]
            return added if tree[1] == "total" else ["bin", "/", added, ["num", float(len(found))]]
        if tree and tree[0] == "call" and tree[1] in SET_FUNCTIONS:
            arguments = tree[2]
            part = arguments[1] if len(arguments) > 1 else None
            named = part is not None and part[0] == "name" and part[1] in self.selection_sets
            if not 1 <= len(arguments) <= 2 or arguments[0][0] != "str" or (part is not None and part[0] != "str" and not named):
                self.issue(ERROR, f"{tree[1]}() takes the name of an interface between quotes and, when not all "
                                  f"processors are meant, a selector between quotes or the name of a selection", obj)
                return ["num", float("nan")]
            name, selector = arguments[0][1], part[1] if part is not None else ""
            paths = {p["path"]: p for p in self.processors if not p["archetype"]}
            found = []
            for path in (self.selection_sets[selector] if named else selected(selector, list(paths))):
                own = self.proc_interfaces[paths[path]["id"]]
                if name in own:
                    found.append(["var", own[name]["var"]])
                else:
                    base, _, direction = name.rpartition("_")
                    found += [["var", i["var"]] for i in own.values() if i["carrier"] == base and i["direction"] == direction]
            if not found:
                self.issue(WARNING, f"{tree[1]}(\"{name}\"{', \"' + selector + '\"' if selector else ''}): no processor "
                                    f"named has such an interface; it is taken as nothing", obj)
                return ["num", 0.0 if tree[1] in ("total", "count") else float("nan")]
            if tree[1] == "count":
                return ["num", float(len(found))]
            if tree[1] in ("least", "greatest"):
                return found[0] if len(found) == 1 else ["call", "min" if tree[1] == "least" else "max", found, {}]
            added = found[0]
            for one in found[1:]:
                added = ["bin", "+", added, one]
            return added if tree[1] == "total" else ["bin", "/", added, ["num", float(len(found))]]
        return [self.over_sets(part, obj) if isinstance(part, list) else part for part in tree]

    def scale_changes(self):
        """The changes of scale the model declares: a `reprojector` from a carrier to another with
        a factor, maybe only where the provider or the receiver is among some processors."""
        if getattr(self, "_changes", None) is None:
            self._changes = []
            for r in self.statements("Reprojector"):
                if r.origin is None or r.destination is None or r.factor is None:
                    continue
                if r.origin.carrier is None or r.destination.carrier is None or r.origin.carrier_facet is not None \
                        or r.destination.carrier_facet is not None:
                    continue          # between facets or frames: kept for later
                def named(selection):
                    if selection is None:
                        return None
                    return selection.selector if selection.selector else self.processors[self.proc_id[id(selection.ref)]]["path"] + "..*|" \
                        + self.processors[self.proc_id[id(selection.ref)]]["path"]
                self._changes.append({
                    "name": r.name, "from": r.origin.carrier.name, "to": r.destination.carrier.name,
                    "from_unit": units.clean(r.origin.unit), "to_unit": units.clean(r.destination.unit),
                    "factor": self.tree(r.factor, self.parameter_scope, r),
                    "provider": named(r.provider), "receiver": named(r.receiver)})
        return self._changes

    def scale_change(self, p_row, r_row, obj):
        """(factor, unit it takes, unit it gives) of the declared change of scale that suits an
        exchange between two interfaces, or None. One said for the processors at hand wins over
        one said for all."""
        from .solve import selected
        paths = [p["path"] for p in self.processors]

        def within(selection, processor_id):
            if selection is None:
                return True
            path = self.processors[processor_id]["path"]
            return any(path in selected(part, paths) for part in selection.split("|"))
        suits = [c for c in self.scale_changes()
                 if (c["from"] == p_row["carrier"] or self.narrower(p_row["carrier"], c["from"]))
                 and (c["to"] == r_row["carrier"] or self.narrower(r_row["carrier"], c["to"]))
                 and within(c["provider"], p_row["processor_id"]) and within(c["receiver"], r_row["processor_id"])]
        if not suits:
            return None
        suits.sort(key=lambda c: (c["provider"] is None) + (c["receiver"] is None))
        if len(suits) > 1 and (suits[0]["provider"] is None) + (suits[0]["receiver"] is None) == \
                (suits[1]["provider"] is None) + (suits[1]["receiver"] is None):
            self.issue(WARNING, f"Changes of scale '{suits[0]['name']}' and '{suits[1]['name']}' both suit this exchange; "
                                f"'{suits[0]['name']}' is taken", obj)
        self.issue(INFO, f"Change of scale '{suits[0]['name']}' is used: from {suits[0]['from']} to {suits[0]['to']}", obj)
        return suits[0]["factor"], suits[0]["from_unit"], suits[0]["to_unit"]

    def parameter_scope(self, name):
        return ["param", name] if name in self.parameters else None

    def global_scope(self, name):
        if name in self.var_by_path:
            return ["var", self.var_by_path[name]]
        return self.parameter_scope(name)

    def processor_scope(self, proc_id, population_id=None):
        own = self.proc_interfaces[proc_id]

        def scope(name):
            if name in own:
                row = own[name]
                return ["local", row["local"]] if population_id is not None else ["var", row["var"]]
            return self.global_scope(name)
        return scope

    def ref_label(self, ref):
        pop, idx = ref
        if pop == EXPLICIT:
            row = self.interfaces[self.explicit_interface[idx]]
            return f"{self.processors[row['processor_id']]['path']}.{row['name']}"
        population = self.populations[pop]
        return f"{population['name']}::{self.archetype_interfaces(pop)[idx]['name']}"

    def archetype_interfaces(self, population_id):
        archetype = self.populations[population_id]["archetype_id"]
        return sorted(self.proc_interfaces[archetype].values(), key=lambda r: r["local"])

    def ref_row(self, ref):
        pop, idx = ref
        if pop == EXPLICIT:
            return self.interfaces[self.explicit_interface[idx]]
        return self.archetype_interfaces(pop)[idx]

    def interface_ref(self, ref, obj):
        """An InterfaceRef of the grammar to a (pop, idx) pair, or None."""
        if ref.ref is not None:
            row = self.interfaces[self.interface_id[id(ref.ref)]]
            if row["var"] < 0:
                self.issue(ERROR, f"'{row['name']}' belongs to an archetype; name an instance or a "
                                  f"population with 'Name::{row['name']}'", obj)
                return None
            return EXPLICIT, row["var"]
        if ref.instance is not None:
            population_id = self.pop_id.get(id(ref.instance))
            if population_id is None:
                return None
            for row in self.archetype_interfaces(population_id):
                if row["name"] == ref.interface:
                    return population_id, row["local"]
            self.issue(ERROR, f"'{ref.instance.name}' has no interface '{ref.interface}'", obj)
            return None
        self.issue(WARNING, "'any' selectors are not built yet; statement skipped", obj)
        return None

    def observer(self, source):
        """Who says a value: the source it is taken from, behind any queries. Empty when not said."""
        seen = set()
        while source is not None and kind(source) == "Query" and id(source) not in seen:
            seen.add(id(source))
            source = source.source
        return source.name if source is not None and kind(source) == "Source" else ""

    def unit_factor(self, origin, destination, obj):
        f = units.factor(origin, destination)
        if f is None:
            self.issue(WARNING, f"Cannot convert {origin} to {destination}; values taken as given", obj)
            return 1.0
        return f

    def with_spread(self, tree, spread, obj, label, unit=None):
        """The tree of a value with the spread written after it; the tree as it is when none.

        One statement is one draw, wherever its value goes: in every period, in every member of
        a population, in every scenario. Two statements are drawn apart; what must move
        together is written once, as a parameter.
        """
        if spread is None:
            return tree
        relative = units.clean(spread.unit) == "%"
        factor = 1.0
        if not relative and spread.unit and unit:
            factor = self.unit_factor(spread.unit, unit, spread)
        index = self.spread_id.get(id(spread))
        if index is None:
            index = self.spread_id[id(spread)] = len(self.spreads)
            self.spreads.append({
                "id": index, "of": label, "shape": spread.shape or "normal", "relative": relative,
                "unit": "%" if relative else units.clean(spread.unit or unit),
                "text": self.source_text(spread), "line": self.line(spread), "file": self.file(spread)})
        amount = ex.resolve(ex.convert(spread.amount), lambda n: self.parameter_scope(n) or self.unresolved(n, obj))
        if relative:
            amount = ["bin", "/", amount, ["num", 100.0]]
        elif factor != 1.0:
            amount = ["bin", "*", amount, ["num", factor]]
        return ex.spread(tree, amount, relative, index)

    def define(self, kind_, target, obj, text, expr=None, factor=1.0, terms=(), periods=None, pair=-1):
        """One way a variable gets its value: an expression, or a sum of terms.

        It holds in the periods the statement names ("at 2020"), one definition for each,
        or in every period when it names none.
        """
        origin, rule = RULES[kind_]
        if kind_ == "quantity" and any(k in ("var", "local") for k, _ in ex.leaves(json.loads(expr))):
            # A value written from other interfaces of the processor is worked out, not observed
            origin, rule = "computed", "local"
        for period in (self.times(obj) if periods is None else periods):
            def_id = len(self.definitions)
            self.definitions.append({
                "id": def_id, "kind": kind_, "origin": origin, "rule": rule,
                "observer": self.observer(getattr(obj, "source", None)), "period": period,
                "tgt_pop": target[0], "tgt_idx": target[1],
                "expr": expr, "factor": factor, "assessment": getattr(obj, "assessment", None) or "",
                "pair": pair,
                "line": self.line(obj) if obj is not None else 0,
                "file": self.file(obj), "text": text + (f" at {period}" if period else "")})
            for source, coef, term_factor in terms:
                if target[0] != EXPLICIT and source[0] not in (EXPLICIT, CONSTANT, target[0]):
                    self.issue(ERROR, "A relation between two different populations is not built yet", obj)
                    continue
                self.terms.append({"def_id": def_id, "src_pop": source[0], "src_idx": source[1],
                                   "coef": coef, "factor": term_factor})

    # -- time ------------------------------------------------------------------

    def times(self, obj):
        """The periods a statement holds in: [""] for all of them, when it names none."""
        label = getattr(obj, "time", None) if obj is not None else None
        return self.labels.get(str(label), [""]) if label else [""]

    def build_periods(self):
        """The periods of the model: every year, or every month, that some statement names.

        "at Year" or "at Month" is the same as no label: it holds in every period.
        """
        self.labels, kinds, found = {}, {}, set()
        for m in self.models:
            for obj in get_children(lambda o: getattr(o, "time", None), m):
                label = str(obj.time)
                if label in self.labels:
                    continue
                try:
                    self.labels[label], kind_ = periods_of(label)
                except ValueError as e:
                    self.labels[label] = [""]
                    self.issue(ERROR, str(e), obj)
                    continue
                if kind_:
                    kinds.setdefault(kind_, obj)
                    found.update(self.labels[label])
        if len(kinds) > 1:
            self.issue(ERROR, "The model names years and months; periods are all years or all months",
                       kinds["month"])
        self.periods = sorted(found)

    # -- stages --------------------------------------------------------------

    def run(self):
        if self.circle is not None:
            self.issue(ERROR, f"Imports go in a circle through '{shown(self.files[id(self.circle)], self.path)}'",
                       self.model.imports[0] if self.model.imports else None)
            return
        self.check_names()
        skipped = Counter(kind(s) for s in self.statements(*NOT_BUILT))
        for name, n in sorted(skipped.items()):
            self.issue(INFO, f"{n} '{name}' statement(s) parsed and checked, not used by the build yet")
        self.build_periods()
        self.build_sources()
        self.build_parameters()
        self.build_classifications()
        self.build_queries()
        self.build_variations()
        self.build_processors()
        self.build_populations()
        self.build_feeds()
        self.build_quantities()
        self.build_relations()
        self.build_aggregations()
        self.build_commitments()
        self.connect_nature()
        self.build_limits()
        self.build_validity()
        self.build_selections()
        self.build_indicators()
        self.build_claims()
        self.build_solving()

    def check_names(self):
        """Imported statements join the model under their own names: no name twice."""
        seen = {}
        for m in self.models:
            for s in m.statements:
                name = getattr(s, "name", None)
                if not name:
                    continue
                first = seen.setdefault(name, s)
                if kind(s) == "Measure" and kind(first) == "Measure":
                    continue      # said where it is shared, given where it is got: the same measure
                if first is not s and get_model(first) is not m:
                    self.issue(ERROR, f"'{name}' is declared here and in "
                                      f"'{shown(self.file_of(first), self.path)}'", s)

    def build_sources(self):
        for s in self.statements("Source"):
            location = s.location or ""
            path = ""
            if (s.kind or "table") == "table" and location:
                # A table is found from the file that names it, so a library carries its own
                path = str((self.file_of(s).parent / location).resolve())
            sheet = next((str(a.value) for a in s.attributes if a.key in ("sheet", "layer")), "")
            # A source outside this machine is answered by the snapshot its lock names
            request = providers.request(location, [(a.key, a.value) for a in s.attributes])
            entry = self.lock.get(s.name, {}) if request else {}
            if request:
                there, _ = gather.locked(self.lock, s.name, request)
                path = str(there) if there is not None else ""
            self.sources[s.name] = {"name": s.name, "kind": s.kind or "", "location": location,
                                    "path": path, "sheet": sheet, "request": request,
                                    "snapshot": str(entry.get("snapshot", "")) if path else "",
                                    "fetched": str(entry.get("fetched", "")) if path else "",
                                    "line": self.line(s), "file": self.file(s)}
            if request and not path:
                self.unfetched.append(s.name)

    def build_classifications(self):
        """Hierarchical code lists (taxonomies) and mappings between lists (reclassifications).

        A taxonomy is written as codes inside codes, or read from a table with the columns
        code and, when it has them, label, parent and weight. A reclassification is written
        as "a -> b weight w", or read from a table with origin, destination and weight.
        """
        self.codes, self.code_maps, self.taxonomies, self.mappings = [], [], {}, {}
        for t in self.statements("Taxonomy"):
            rows = []

            def walk(code, parent, level):
                rows.append({"code": code.name, "label": code.label or "", "parent": parent, "level": level,
                             "weight": float(code.weight) if code.weight is not None else 1.0})
                for child in code.children:
                    walk(child, code.name, level + 1)
            for code in t.codes:
                walk(code, "", 1)
            if t.source is not None and self.tabular(t.source):
                table = self.read_source(t.source, t)
                if table is not None and "code" not in table.column_names:
                    self.issue(ERROR, f"A taxonomy is read from a table with a column 'code'; "
                                      f"'{t.source.name}' has: {', '.join(table.column_names)}", t)
                elif table is not None:
                    have = table.column_names
                    for r in table.to_pylist():
                        if r["code"] is None:
                            continue
                        weight = r.get("weight") if "weight" in have else None
                        rows.append({"code": str(r["code"]), "label": str(r.get("label") or "") if "label" in have else "",
                                     "parent": str(r["parent"]) if "parent" in have and r["parent"] not in (None, "") else "",
                                     "level": 0, "weight": float(weight) if weight is not None else 1.0})
            by_code = {}
            for r in rows:
                if r["code"] in by_code:
                    self.issue(ERROR, f"Code '{r['code']}' is twice in taxonomy '{t.name}'", t)
                by_code[r["code"]] = r
            for r in rows:                       # levels of the codes read from a table, and loops
                seen, at = set(), r
                while at["parent"] and at["code"] not in seen:
                    seen.add(at["code"])
                    if at["parent"] not in by_code:
                        self.issue(ERROR, f"Code '{at['code']}' of taxonomy '{t.name}' is under '{at['parent']}', "
                                          f"which is not one of its codes", t)
                        at["parent"] = ""
                        break
                    at = by_code[at["parent"]]
                if at["parent"]:
                    self.issue(ERROR, f"The codes of taxonomy '{t.name}' go in a circle at '{at['code']}'", t)
                    at["parent"] = ""
                r["level"] = len(seen) + 1
            self.taxonomies[t.name] = by_code
            self.codes += [{"taxonomy": t.name, "at": i, **r, "line": self.line(t), "file": self.file(t)}
                           for i, r in enumerate(rows)]
        for m in self.statements("Reclassification"):
            maps = [(c.origin, c.destination, c.weight, self.source_text(c.weight) if c.weight is not None else "")
                    for c in m.maps]
            if m.source is not None and self.tabular(m.source):
                table = self.read_source(m.source, m)
                if table is not None and not {"origin", "destination"} <= set(table.column_names):
                    self.issue(ERROR, f"A reclassification is read from a table with the columns 'origin' and "
                                      f"'destination'; '{m.source.name}' has: {', '.join(table.column_names)}", m)
                elif table is not None:
                    maps += [(str(r["origin"]), str(r["destination"]), r.get("weight"), "")
                             for r in table.to_pylist() if r["origin"] is not None and r["destination"] is not None]
            for side, name in (("origin", m.origin), ("destination", m.destination)):
                known = self.taxonomies.get(name)
                at = 0 if side == "origin" else 1
                strange = sorted({x[at] for x in maps if x[at] not in known}) if known is not None else []
                if strange:
                    self.issue(WARNING, f"Reclassification '{m.name}' names codes that taxonomy '{name}' does not "
                                        f"have: {', '.join(strange[:5])}{' ...' if len(strange) > 5 else ''}", m)
            self.mappings[m.name] = maps
            self.code_maps += [{"reclassification": m.name, "from_list": m.origin, "to_list": m.destination,
                                "origin": o, "destination": d, "weight": text or ("" if w is None else str(w)),
                                "line": self.line(m), "file": self.file(m)} for o, d, w, text in maps]

    def tabular(self, source):
        """Whether a source is a table to read, and not only a reference to where something comes from."""
        row = self.sources.get(source.name, {})
        return bool(row.get("path") or row.get("request"))

    def grouping(self, g, scenario, used, query):
        """A "classify" of a query as (column, pairs, tree), see tables.classified."""
        name = g.classification.name
        if kind(g.classification) == "Taxonomy":
            codes, level = self.taxonomies.get(name, {}), g.level or 1
            pairs, tree = [], []
            for code, row in codes.items():
                if row["level"] < level:
                    continue                      # a total above the level asked
                weight, at = 1.0, row
                while at["level"] > level:
                    tree.append((code, at["parent"]))
                    weight *= at["weight"]
                    at = codes[at["parent"]]
                pairs.append((code, at["code"], weight))
            return g.column, pairs, tree
        if g.level:
            self.issue(WARNING, "'level' is of a taxonomy; a reclassification has none", query)
        pairs = []
        for origin, destination, weight, _ in self.mappings.get(name, []):
            if weight is not None and not isinstance(weight, (int, float)):
                tree = tables.with_parameters(ex.convert(weight), (), self.settings.get(scenario, {}), used)
                try:
                    weight = float(ex.evaluate(tree, lambda k, v: float("nan")))
                except (TypeError, ValueError):
                    weight = float("nan")
                if weight != weight:
                    raise tables.TableError(f"the weight of '{origin} -> {destination}' in '{name}' has no value")
            pairs.append((origin, destination, 1.0 if weight is None else float(weight)))
        return g.column, pairs, None

    def build_queries(self):
        """Data gathering: every query is answered here, used or not, so its rows can be seen."""
        for q in self.statements("Query"):
            if q.name in self.sources or any(q.name == other["name"] for other in self.queries):
                self.issue(ERROR, f"'{q.name}' names a source or a query already", q)
                continue
            table = self.read_source(q, q)
            changing = bool(self.by_scenario.get(q.name)) and table is not None
            if changing:
                for scenario in self.settings:
                    self.read_source(q, q, scenario)
            self.queries.append({
                "id": len(self.queries), "name": q.name, "source": q.source.name,
                "joins": ", ".join(f"{j.kind or 'inner'} {j.source.name} on {j.left}" + (f" = {j.right}" if j.right else "")
                                   for j in q.joins),
                "by_scenario": changing,
                "filter": self.source_text(q.filter) if q.filter is not None else "",
                "classify": ", ".join(f"{g.column} by {g.classification.name}" + (f" level {g.level}" if g.level else "")
                                      for g in q.groupings),
                "sums": ", ".join(q.sums),
                "aggregates": ", ".join(f"{a.function}({a.column})" + (f" as {a.alias}" if a.alias else "")
                                        for a in q.aggregates),
                "columns": ", ".join(c.column + (f" as {c.alias}" if c.alias else "") for c in q.columns),
                "order": ", ".join(o.column + (" desc" if o.direction == "desc" else "") for o in q.orders),
                "rows": len(table) if table is not None else -1,
                "description": q.description or "", "line": self.line(q), "file": self.file(q)})

    def read_source(self, source, obj, scenario="base"):
        """The table behind a source or a query, or None with an issue. Read or answered once.

        A query whose filter reads a parameter gives one table per scenario; issues are
        raised for the parameters as declared ("base") only.
        """
        name = source.name
        if name in self.answering:
            self.issue(ERROR, f"Query '{name}' is asked of itself, directly or through others", obj)
            return None
        if self.by_scenario.get(name) is False:
            scenario = "base"
        if (name, scenario) not in self.tables:
            self.answering.add(name)
            table = self.answer(source, scenario) if kind(source) == "Query" else self.load(source)
            self.answering.discard(name)
            self.tables[(name, scenario if self.by_scenario.get(name) else "base")] = table
            return table
        table = self.tables[(name, scenario)]
        if table is None and obj is not source and scenario == "base":
            self.issue(ERROR, f"'{name}' gives no table (see its own issue)", obj)
        return table

    def load(self, source):
        self.by_scenario[source.name] = False
        row = self.sources[source.name]
        if row["request"] and not row["path"]:
            reason = gather.locked(self.lock, source.name, row["request"])[1]
            self.issue(ERROR, f"Source '{source.name}' {reason}; fetch the data of the model", source)
            return None
        if not row["path"]:
            self.issue(ERROR, f"Source '{source.name}' is not a table with a location", source)
            return None
        if not Path(row["path"]).exists():
            self.issue(ERROR, f"Table '{row['location']}' of source '{source.name}' not found", source)
            return None
        self.data_files.add(row["path"])
        try:
            return tables.read(row["path"], row["sheet"] or None)
        except tables.TableError as e:
            self.issue(ERROR, f"Table '{row['location']}' cannot be read: {e}", source)
            return None

    def answer(self, query, scenario):
        table = self.read_source(query.source, query, scenario)
        changing = bool(self.by_scenario.get(query.source.name))
        if table is None:
            self.by_scenario.setdefault(query.name, changing)
            return None
        try:
            for join in query.joins:
                other = self.read_source(join.source, query, scenario)
                changing = changing or bool(self.by_scenario.get(join.source.name))
                if other is None:
                    self.by_scenario.setdefault(query.name, changing)
                    return None
                table = tables.joined(table, other, join.kind or "inner", join.left, join.right or join.left,
                                      join.source.name)
            where, used = None, set()
            if query.filter is not None:
                where = tables.with_parameters(ex.convert(query.filter), table.column_names,
                                               self.settings.get(scenario, {}), used)
                changing = changing or bool(used)
            columns = [(c.column, c.alias or None) for c in query.columns]
            if query.aggregates:
                if query.groupings or query.sums:
                    raise tables.TableError("'aggregate' and 'classify' or 'sum' are not used together; "
                                            "take the one from a query that does the other")
                # Filter, then the rows alike in the columns kept made one, then the names
                table = tables.aggregated(tables.select(table, where),
                                          [(a.function, a.column, a.alias or "") for a in query.aggregates],
                                          [c for c, _ in columns] or None)
                self.by_scenario[query.name] = changing
                made = [a.alias or f"{a.function}_{a.column}" for a in query.aggregates]
                renamed = [(c, alias) for c, alias in columns] + [(m, None) for m in made] if columns else []
                return tables.ordered(tables.select(table, None, renamed),
                                      [(o.column, o.direction == "desc") for o in query.orders])
            if query.groupings or query.sums:
                # Filter, then the codes along their classifications and the rows added up, then the names
                table = tables.select(table, where)
                groupings = [self.grouping(g, scenario, used, query) for g in query.groupings]
                changing = changing or bool(used)
                table, out = tables.classified(table, groupings, list(query.sums), [c for c, _ in columns] or None)
                if out and scenario == "base":
                    self.issue(WARNING, f"Query '{query.name}': {out} row(s) left out, their code is not "
                                        f"in the classification, or is above the level asked", query)
                where = None
            self.by_scenario[query.name] = changing
            return tables.ordered(tables.select(table, where, columns),
                                  [(o.column, o.direction == "desc") for o in query.orders])
        except tables.TableError as e:
            self.by_scenario.setdefault(query.name, changing)
            if scenario == "base":
                self.issue(ERROR, f"Query '{query.name}': {e}", query)
            return None

    def build_variations(self):
        """Cases of the model: per case, the parameters it gives another value.

        A case is solved as a scenario is: nothing of the build changes with it, so a
        thousand cases are one build.
        """
        self.cases, self.variations = [], []
        for s in self.statements("Variation"):
            found = []                                   # (case name, {parameter: (number, text)})
            if s.source is not None:
                table = self.read_source(s.source, s)
                if table is None:
                    continue
                if s.key not in table.column_names:
                    self.issue(ERROR, f"Table of '{s.source.name}' has no column '{s.key}'", s)
                    continue
                names = [str(k) for k in table.column(s.key).to_pylist()]
                if len(set(names)) < len(names):
                    self.issue(ERROR, f"Column '{s.key}' of '{s.source.name}' names two cases alike", s)
                    continue
                columns = {}
                for b in s.bindings:
                    if b.column not in table.column_names:
                        self.issue(ERROR, f"Table of '{s.source.name}' has no column '{b.column}'", b)
                        continue
                    try:
                        columns[b.parameter.name] = table.column(b.column).cast(pa.float64()).to_pylist()
                    except pa.ArrowInvalid:
                        self.issue(ERROR, f"Column '{b.column}' of '{s.source.name}' is not numeric", b)
                for at, name in enumerate(names):
                    # A cell left empty leaves the parameter as declared in that case
                    found.append((name, {p: (v[at], f"{v[at]:g}") for p, v in columns.items()
                                         if v[at] is not None and np.isfinite(v[at])}))
                parameters = {b.parameter.name: b.parameter for b in s.bindings}
            else:
                axes, parameters = [], {}
                for a in s.axes:
                    name = a.parameter.name
                    if name in parameters:
                        self.issue(ERROR, f"'{name}' is varied twice", a)
                        continue
                    parameters[name] = a.parameter
                    try:
                        if a.values:
                            values = [self.plain_number(v, a) for v in a.values]
                        else:
                            low, high, step = (self.plain_number(v, a) for v in (a.low, a.high, a.step))
                            if not step > 0 or high < low:
                                raise ValueError("a range goes up, by a step above zero")
                            values = [low + i * step for i in range(int(np.floor((high - low) / step + 1e-9)) + 1)]
                    except (ValueError, KeyError, TypeError, ZeroDivisionError) as e:
                        self.issue(ERROR, f"The values of '{name}' cannot be worked out: {e}", a)
                        values = []
                    axes.append((name, values))
                for combination in itertools.product(*[[(n, v) for v in values] for n, values in axes]):
                    found.append((", ".join(f"{n}={v:g}" for n, v in combination),
                                  {n: (v, f"{v:g}") for n, v in combination}))
            if len(found) > MAX_CASES:
                self.issue(ERROR, f"'{s.name}' has {len(found)} cases; at most {MAX_CASES} are built", s)
                continue
            if not found:
                self.issue(WARNING, f"'{s.name}' has no cases", s)
            for at, (name, values) in enumerate(found):
                for parameter, (value, text) in values.items():
                    # The value a case gives keeps the spread the parameter was written with
                    tree = self.with_spread(["num", float(value)], parameters[parameter].spread, s,
                                            f"parameter {parameter}")
                    self.cases.append({"variation": s.name, "at": at, "case": name, "parameter": parameter,
                                       "expr": json.dumps(tree), "text": text})
            self.variations.append({"name": s.name, "description": s.description or "",
                                    "parameters": list(parameters), "cases": len(found),
                                    "source": s.source.name if s.source is not None else "",
                                    "line": self.line(s), "file": self.file(s)})

    def plain_number(self, expression, obj):
        """A number written with numbers and parameters, the parameters as declared."""
        tree = json.loads(self.tree(expression, self.parameter_scope, obj))
        return float(ex.evaluate(tree, lambda k, v: self.settings["base"][v]))

    def build_parameters(self):
        statements = self.statements("Parameter")
        for p in statements:
            self.parameters[p.name] = None
        for p in statements:
            expr = self.tree(p.value, self.parameter_scope, p) if p.value is not None else None
            if expr is not None and p.spread is not None:
                expr = json.dumps(self.with_spread(json.loads(expr), p.spread, p, f"parameter {p.name}"))
            self.parameters[p.name] = {
                "name": p.name, "expr": expr, "type": p.type or "",
                "spread": self.source_text(p.spread) if p.spread is not None else "",
                "text": self.source_text(p.value) if p.value is not None else "",
                "description": p.description or "", "line": self.line(p), "file": self.file(p)}
        self.scenarios = []
        self.scenario_names = []
        for s in self.statements("Scenario"):
            self.scenario_names.append({"name": s.name, "description": s.description or ""})
            for setting in s.settings:
                # The value a scenario gives keeps the spread the parameter was written with
                tree = self.with_spread(json.loads(self.tree(setting.value, self.parameter_scope, setting)),
                                        setting.parameter.spread, setting, f"parameter {setting.parameter.name}")
                self.scenarios.append({
                    "scenario": s.name, "parameter": setting.parameter.name,
                    "expr": json.dumps(tree),
                    "text": self.source_text(setting.value)})
        # What every parameter is worth in every scenario: filters of queries read them
        rows = [p for p in self.parameters.values() if p is not None]
        try:
            self.settings = {"base": ex.parameter_values(rows, {})}
            for name in [s["name"] for s in self.scenario_names]:
                overrides = {s["parameter"]: s["expr"] for s in self.scenarios if s["scenario"] == name}
                self.settings[name] = ex.parameter_values(rows, overrides)
        except (ValueError, KeyError) as e:
            self.issue(ERROR, f"Parameters cannot be valued: {e}")

    def build_processors(self):
        self.interface_id = {}        # id(textX interface) -> interface id
        self.explicit_interface = []  # var -> interface id
        for p in self.statements("Processor"):
            self.add_processor(p, -1, "", False)
        self.build_nature()
        self.n_explicit = len(self.explicit_interface)

    @staticmethod
    def system_of(row):
        """The scope a processor or a population is of: its system, and within it the internal
        scope or the external one. Accounts are kept by scope, as in the old NIS, where local and
        environment made the internal scope of a system and external and its environment the
        external one. Written as the name the nature of that scope has after "Nature"."""
        return row["system"] + ("External" if row["side"] in ("external", "externalenvironment") else "")

    def build_nature(self):
        """The nature of each system: one processor, always there, a source, a sink or both.

        It is the processor the model writes as "nature processor" in that system, with the
        inputs and outputs the modeller gives it; where the model writes none there is one all
        the same, called "Nature" and the name of the system. A system that is external is a
        system like the others: it has its nature the same way.
        Every carrier said to be of the biosphere has its interface there without being written.
        """
        self.nature = {}
        for p in self.processors:
            if not p["nature"] or p["archetype"]:
                continue
            above = self.processors[p["parent_id"]] if p["parent_id"] >= 0 else {}
            if above.get("nature"):
                continue                              # inside the nature of its scope: a part of it
            where = self.system_of(p)
            if where in self.nature:
                self.issue(ERROR, f"'{p['path']}' and '{self.processors[self.nature[where]]['path']}' are both the "
                                  f"nature of {'the scope ' + where if where else 'the system'}: "
                                  f"there is one, with all its inputs and outputs")
                continue
            self.nature[where] = p["id"]
        natural = set(self.nature.values())
        wanted = sorted({self.system_of(p) for p in self.processors if p["id"] not in natural}) or [""]
        taken = {p["path"] for p in self.processors}
        for where in wanted:
            if where in self.nature:
                continue
            name = "Nature" + where
            if name in taken:
                self.issue(WARNING, f"A processor is called '{name}' and is not written as nature: "
                                    f"the nature of {'the scope ' + where if where else 'the system'} is not made")
                continue
            members = [p for p in self.processors if p["id"] not in natural and self.system_of(p) == where]
            outside = bool(members) and members[0]["side"] in ("external", "externalenvironment")
            proc_id = len(self.processors)
            self.processors.append({
                "id": proc_id, "name": name, "path": name, "parent_id": -1, "archetype": False,
                "boundary": outside, "nature": True,
                "system": members[0]["system"] if members else "",
                "side": "external" if outside else "local", "side_stated": True, "level": "",
                "function": "", "description": "Nature: made by the build, the model writes none here",
                "line": 0, "col": 0, "file": ""})
            self.nature[where] = proc_id
        # What is of the biosphere is taken from nature and given to it, written there or not
        carriers = {c.name: c for c in self.statements("Carrier")}
        natural = set(self.nature.values())
        for p in list(self.processors):
            if p["id"] in natural or self.processors[p["parent_id"]]["id"] in natural if p["parent_id"] >= 0 else p["id"] in natural:
                continue
            nature_id = self.nature.get(self.system_of(p))
            if nature_id is None:
                continue
            for i in list(self.proc_interfaces[p["id"]].values()):
                carrier = carriers.get(i["carrier"])
                if carrier is None or carrier.sphere != "biosphere":
                    continue
                opposite = {"in": "out", "out": "in"}.get(i["direction"], "")
                own = self.proc_interfaces[nature_id]
                if any(o["role"] == i["role"] and o["direction"] == opposite and self.narrower(i["carrier"], o["carrier"])
                       for o in own.values()):
                    continue
                name = i["carrier"].lower() if i["carrier"].lower() not in own else f"{i['carrier'].lower()}_{opposite or i['role']}"
                var = len(self.explicit_interface)
                self.explicit_interface.append(len(self.interfaces))
                path = self.processors[nature_id]["path"]
                self.var_by_path[f"{path}.{name}"] = var
                row = {"id": len(self.interfaces), "processor_id": nature_id, "name": name, "carrier": i["carrier"],
                       "role": i["role"], "direction": opposite, "var": var, "local": len(own),
                       "unit": units.clean(carrier.anchor), "line": 0}
                self.interfaces.append(row)
                own[name] = row

    def connect_nature(self):
        """What each interface of nature gives or takes: the interfaces of its carrier, in the
        processors of its scope, that nothing else provides or takes away.

        The modeller writes no exchange for it. An interface that is one end of a written
        exchange, at nature or at a processor, is left as written; a sum of others is not
        counted beside what it adds up.
        """
        summed = {(d["tgt_pop"], d["tgt_idx"]) for d in self.definitions if d["kind"] in ("aggregation", "carrier")}
        provided = {(e["receiver_pop"], e["receiver_idx"]) for e in self.exchanges}
        taken = {(e["provider_pop"], e["provider_idx"]) for e in self.exchanges}
        natural = set(self.nature.values())

        def within(proc_id):
            while proc_id >= 0:
                if proc_id in natural:
                    return True
                proc_id = self.processors[proc_id]["parent_id"]
            return False
        for where, nature_id in self.nature.items():
            for own in self.proc_interfaces[nature_id].values():
                target = (EXPLICIT, own["var"])
                if target in provided or target in taken:
                    continue
                gives = own["direction"] != "in"              # a fund or an output: nature as a source
                opposite = {"in": "out", "out": "in"}.get(own["direction"], "")
                users = [(p["id"], None) for p in self.processors
                         if not p["archetype"] and not within(p["id"]) and self.system_of(p) == where]
                users += [(p["archetype_id"], p) for p in self.populations if self.system_of(p) == where]
                terms = []
                for proc_id, population in users:
                    for i in self.proc_interfaces[proc_id].values():
                        ref = (population["id"], i["local"]) if population else (EXPLICIT, i["var"])
                        if (i["role"], i["direction"]) != (own["role"], opposite) or ref in summed \
                                or ref in (provided if gives else taken) \
                                or not self.narrower(i["carrier"], own["carrier"]) \
                                or units.factor(i["unit"], own["unit"]) is None:
                            continue
                        terms.append((ref, None, units.factor(i["unit"], own["unit"])))
                if terms:
                    path = self.processors[nature_id]["path"]
                    self.define("exchange", target, None,
                                f"{'taken from' if gives else 'given to'} nature, {path}.{own['name']}", terms=terms)

    def add_processor(self, p, parent, prefix, inside_archetype):
        proc_id = len(self.processors)
        self.proc_id[id(p)] = proc_id
        self.proc_obj[proc_id] = p
        path = f"{prefix}.{p.name}" if prefix else p.name
        archetype = bool(p.archetype) or inside_archetype
        line, col = position(p)
        # Where the processor sits: stated in it, or as the processor it is part of
        above = self.processors[parent] if parent >= 0 else {}
        stated = {kind(m): m for m in p.members if kind(m).endswith("Property")}
        side = stated["ScopeProperty"].scope if "ScopeProperty" in stated else \
            "external" if p.boundary else above.get("side", "local")
        # The environment of the old NIS was a kind of processor of its own: it is a source and a sink
        nature = side in ("environment", "externalenvironment")
        self.processors.append({
            "id": proc_id, "name": p.name, "path": path, "parent_id": parent,
            "archetype": archetype, "boundary": bool(p.boundary),
            "nature": bool(p.nature) or nature or bool(above.get("nature")),
            "system": stated["SystemProperty"].system if "SystemProperty" in stated else above.get("system", ""),
            "side": side, "side_stated": "ScopeProperty" in stated or bool(p.boundary),
            "level": str(stated["LevelProperty"].level) if "LevelProperty" in stated else above.get("level", ""),
            "function": stated["KindProperty"].kind if "KindProperty" in stated else above.get("function", ""),
            "description": p.description or "", "line": line, "col": col, "file": self.file(p)})
        if parent >= 0:
            self.children[parent].append(proc_id)
        if inside_archetype:
            self.issue(WARNING, "Processors nested in an archetype are not instantiated yet", p)
        local = 0
        for member in p.members:
            if kind(member) == "Interface":
                iface_id = len(self.interfaces)
                var = -1
                if not archetype:
                    var = len(self.explicit_interface)
                    self.explicit_interface.append(iface_id)
                    self.var_by_path[f"{path}.{member.name}"] = var
                row = {"id": iface_id, "processor_id": proc_id, "name": member.name,
                       "carrier": member.carrier.name, "role": member.role,
                       "direction": member.direction or "", "var": var, "local": local,
                       "unit": units.clean(member.unit or member.carrier.anchor),
                       "line": self.line(member)}
                if member.name in self.proc_interfaces[proc_id]:
                    self.issue(ERROR, f"Interface '{member.name}' declared twice in '{path}'", member)
                self.interfaces.append(row)
                self.proc_interfaces[proc_id][member.name] = row
                self.interface_id[id(member)] = iface_id
                local += 1
        for member in p.members:
            if kind(member) == "Processor":
                self.add_processor(member, proc_id, path, archetype)

    def build_populations(self):
        for s in self.statements("Population", "Instance"):
            archetype = self.proc_id[id(s.archetype)]
            if not self.processors[archetype]["archetype"]:
                self.issue(ERROR, f"'{s.archetype.name}' is not an archetype", s)
                continue
            container = self.proc_id[id(s.container)] if s.container is not None else -1
            if kind(s) == "Population":
                table = self.read_source(s.source, s)
                if table is None:
                    continue
                if self.by_scenario.get(s.source.name):
                    self.issue(ERROR, f"'{s.source.name}' reads a parameter, so its rows change with the "
                                      f"scenario; the members of a population cannot change yet", s)
                    continue
                if s.key not in table.column_names:
                    self.issue(ERROR, f"Table of '{s.source.name}' has no column '{s.key}'", s)
                    continue
                keys = table.column(s.key).cast(pa.string()).combine_chunks()
                if pc.count_distinct(keys).as_py() != len(keys) or keys.null_count:
                    self.issue(ERROR, f"Column '{s.key}' of '{s.source.name}' has repeated or "
                                      f"empty values; it cannot name the members", s)
                    continue
                source = s.source.name
            else:
                keys = pa.array([s.name], pa.string())
                source = ""
            population_id = len(self.populations)
            self.pop_id[id(s)] = population_id
            self.member_keys[population_id] = keys
            n = len(self.proc_interfaces[archetype])
            base = self.n_explicit + sum(p["size"] * p["n_interfaces"] for p in self.populations)
            node = self.processors[container]["path"] + "." + s.name if container >= 0 else s.name
            made, around = self.processors[archetype], self.processors[container] if container >= 0 else {}
            self.populations.append({
                "id": population_id, "name": s.name, "kind": kind(s).lower(),
                # Members sit where their archetype says, or else where they are put
                "system": made["system"] or around.get("system", ""),
                "side": made["side"] if made["side_stated"] else around.get("side", "local"),
                "level": made["level"] or around.get("level", ""),
                "function": made["function"] or around.get("function", ""),
                "archetype_id": archetype, "container_id": container, "size": len(keys),
                "var_base": base, "n_interfaces": n, "source": source, "node": node,
                "description": s.description or "", "line": self.line(s), "file": self.file(s)})
            self.members["population_id"].append(np.full(len(keys), population_id, np.int32))
            self.members["idx"].append(np.arange(len(keys), dtype=np.int64))
            self.members["name"].append(keys)
            if kind(s) == "Instance":
                self.size_instance(s, population_id)

    def size_instance(self, s, population_id):
        target = next((r for r in self.archetype_interfaces(population_id) if r["name"] == s.requested), None)
        if target is None:
            self.issue(ERROR, f"Archetype '{s.archetype.name}' has no interface '{s.requested}'", s)
            return
        sizing = self.interface_ref(s.sizing, s)
        if sizing is None:
            return
        scale = self.tree(s.scale, self.parameter_scope, s) if s.scale is not None else None
        factor = self.unit_factor(self.ref_row(sizing)["unit"], target["unit"], s)
        self.fed_locals[population_id].add(target["local"])
        self.sized_locals[population_id].add(target["local"])
        self.define("sizing", (population_id, target["local"]), s,
                    f"instance {s.name} sized by {self.ref_label(sizing)}",
                    terms=[(sizing, scale, factor)])

    def build_feeds(self):
        for s in self.statements("Feed"):
            population_id = self.pop_id.get(id(s.target))
            if population_id is None:
                continue
            table = self.read_source(s.source, s)
            if table is None:
                continue
            if s.key not in table.column_names:
                self.issue(ERROR, f"Table of '{s.source.name}' has no column '{s.key}'", s)
                continue
            keys = self.member_keys[population_id]
            where = pc.index_in(table.column(s.key).cast(pa.string()), value_set=keys).combine_chunks()
            matched = where.is_valid().to_numpy(zero_copy_only=False)
            rows = where.to_numpy(zero_copy_only=False)[matched].astype(np.int64)
            if not matched.all():
                self.issue(WARNING, f"{int((~matched).sum())} row(s) of '{s.source.name}' match no "
                                    f"member of '{s.target.name}'", s)
            if len(rows) < len(keys):
                self.issue(WARNING, f"{len(keys) - len(set(rows.tolist()))} member(s) of "
                                    f"'{s.target.name}' get no data from '{s.source.name}'", s)
            by_name = {r["name"]: r for r in self.archetype_interfaces(population_id)}
            quantities = self.archetype_quantities(population_id)
            for b in s.bindings:
                iface = by_name.get(b.interface)
                if iface is None:
                    self.issue(ERROR, f"'{s.target.name}' has no interface '{b.interface}'", b)
                    continue
                if b.column not in table.column_names:
                    self.issue(ERROR, f"Table of '{s.source.name}' has no column '{b.column}'", b)
                    continue
                try:
                    data = table.column(b.column).cast(pa.float64()).combine_chunks()
                except pa.ArrowInvalid:
                    self.issue(ERROR, f"Column '{b.column}' of '{s.source.name}' is not numeric", b)
                    continue
                values = np.full(len(keys), np.nan)
                values[rows] = data.to_numpy(zero_copy_only=False)[matched]
                # Two sources may say the same interface (two observers); the same one twice may not
                said = [(population_id, iface["local"], period, self.observer(s.source)) for period in self.times(s)]
                if any(key in self.fed_once for key in said):
                    self.issue(ERROR, f"Interface '{b.interface}' of '{s.target.name}' is fed twice "
                                      f"from the same source for the same period", b)
                    continue
                if iface["local"] in self.sized_locals[population_id]:
                    self.issue(ERROR, f"Interface '{b.interface}' of '{s.target.name}' is fed and also "
                                      f"sized by another interface", b)
                    continue
                self.fed_once.update(said)
                relative = quantities.get(iface["local"])
                rel_local = -1
                if relative is not None and relative.relative_to is not None:
                    rel_local = self.interfaces[self.interface_id[id(relative.relative_to)]]["local"]
                column_name = f"c{iface['local']}"
                while column_name in self.fed[population_id]:
                    column_name += "x"
                self.fed[population_id][column_name] = values
                if self.by_scenario.get(s.source.name):
                    # The same column, from what the query gives in each scenario
                    for scenario in self.settings:
                        other = self.read_source(s.source, s, scenario)
                        if scenario == "base" or other is None:
                            continue
                        at = pc.index_in(other.column(s.key).cast(pa.string()), value_set=keys).combine_chunks()
                        found = at.is_valid().to_numpy(zero_copy_only=False)
                        changed = np.full(len(keys), np.nan)
                        changed[at.to_numpy(zero_copy_only=False)[found].astype(np.int64)] = \
                            other.column(b.column).cast(pa.float64()).combine_chunks() \
                                 .to_numpy(zero_copy_only=False)[found]
                        self.fed_scenario[scenario][population_id][column_name] = changed
                self.fed_locals[population_id].add(iface["local"])
                for period in self.times(s):
                    self.feeds.append({
                        "population_id": population_id, "local": iface["local"], "rel_local": rel_local,
                        "column": column_name, "factor": self.unit_factor(b.unit, iface["unit"], b),
                        "source": s.source.name, "observer": self.observer(s.source), "period": period,
                        "file": self.file(b), "line": self.line(b),
                        "text": f"feed {s.target.name}.{b.interface} from {s.source.name} column "
                                f"\"{b.column}\"" + (f" at {period}" if period else "")})

    def quantities_of(self, p):
        return [m for m in p.members if kind(m) == "Quantity"]

    def archetype_quantities(self, population_id):
        """local interface -> quantity statement of the archetype."""
        archetype_id = self.populations[population_id]["archetype_id"]
        p = next(o for o in self.all_processors() if self.proc_id[id(o)] == archetype_id)
        return {self.interfaces[self.interface_id[id(q.interface)]]["local"]: q
                for q in self.quantities_of(p)}

    def all_processors(self):
        def walk(p):
            yield p
            for m in p.members:
                if kind(m) == "Processor":
                    yield from walk(m)
        for p in self.statements("Processor"):
            yield from walk(p)

    def quantity(self, q, proc_id, population_id=None):
        iface = self.interfaces[self.interface_id[id(q.interface)]]
        if iface["processor_id"] != proc_id:
            self.issue(ERROR, f"'{iface['name']}' is not an interface of this processor", q)
            return
        scope = self.processor_scope(proc_id, population_id)
        tree = ex.resolve(ex.convert(q.value), lambda n: scope(n) or self.unresolved(n, q))
        tree = self.with_spread(tree, q.spread, q, f"{self.processors[proc_id]['path']}.{iface['name']}",
                                q.unit or (iface["unit"] if q.relative_to is None else None))
        if q.relative_to is not None:
            tree = ["bin", "*", tree, scope(q.relative_to.name)]
        if population_id is None:
            target = (EXPLICIT, iface["var"])
            label = f"quantity {self.processors[proc_id]['path']}.{iface['name']}"
        else:
            target = (population_id, iface["local"])
            label = f"quantity {self.populations[population_id]['name']}::{iface['name']} (archetype)"
        self.define("quantity", target, q, label, expr=json.dumps(tree),
                    factor=self.unit_factor(q.unit, iface["unit"], q))

    def unresolved(self, name, obj):
        self.issue(ERROR, f"'{name}' is not a parameter or an interface in scope", obj)
        return ["num", float("nan")]

    def build_quantities(self):
        archetype_objects = {}
        for p in self.all_processors():
            proc_id = self.proc_id[id(p)]
            quantities = self.quantities_of(p)
            if self.processors[proc_id]["archetype"]:
                archetype_objects[proc_id] = p
                continue
            for q in quantities:
                self.quantity(q, proc_id)
        for population in self.populations:
            p = archetype_objects[population["archetype_id"]]
            for q in self.quantities_of(p):
                local = self.interfaces[self.interface_id[id(q.interface)]]["local"]
                if local not in self.fed_locals[population["id"]]:
                    self.quantity(q, population["archetype_id"], population["id"])

    def build_relations(self):
        # Several scales into one interface add up there, as several exchanges do
        scaled = {}
        for s in self.statements("Scale"):
            origin, destination = self.interface_ref(s.origin, s), self.interface_ref(s.destination, s)
            if origin is None or destination is None:
                continue
            scaled.setdefault(destination, []).append((origin, s))
        for destination, origins in scaled.items():
            self.define("scale", destination, origins[0][1],
                        f"scale {' + '.join(self.ref_label(o) for o, _ in origins)} -> "
                        f"{self.ref_label(destination)}",
                        terms=[(o, self.tree(s.factor, self.parameter_scope, s), 1.0) for o, s in origins])

        for s in self.statements("Observation"):
            simple = (s.value is not None and not s.scope.rest and s.scope.first.coefficient in (None, 0)
                      and s.frame is None and not s.chain)
            target = self.interface_ref(s.scope.first.interface, s) if simple else None
            if target is None:
                self.issue(INFO, "Only observations of one interface with a value, in its own "
                                 "terms, are built; this one is kept for later", s)
                continue
            self.define("observation", target, s, f"observe {self.ref_label(target)}",
                        expr=self.tree(s.value, self.parameter_scope, s),
                        factor=self.unit_factor(s.unit, self.ref_row(target)["unit"], s))

        incoming, outgoing = defaultdict(list), defaultdict(list)
        for s in self.statements("Exchange"):
            provider, receiver = self.interface_ref(s.provider, s), self.interface_ref(s.receiver, s)
            if provider is None or receiver is None:
                continue
            p_row, r_row = self.ref_row(provider), self.ref_row(receiver)
            if p_row["direction"] == "in" or r_row["direction"] == "out":
                self.issue(WARNING, "An exchange goes from an output to an input; check the "
                                    "directions of the two interfaces", s)
            said = [k for k, v in (("rest", s.rest or None), ("origin", s.origin_share),
                                   ("amount", s.amount), ("share", s.share)) if v is not None]
            # Nothing said: all of the provider goes; but a source gives what is asked of it,
            # so there it is the receiver that says how much
            from_source = self.processors[p_row["processor_id"]]["nature"]
            kind_ = said[0] if said else ("origin" if from_source else "share")
            if len(said) > 1:
                self.issue(WARNING, f"{' and '.join(repr(k) for k in said)} on one exchange; "
                                    f"'{kind_}' is used", s)
            weight = {"origin": s.origin_share, "amount": s.amount, "share": s.share}.get(kind_)
            amount_factor = 1.0
            if kind_ == "amount" and s.amount_unit:
                amount_factor = self.unit_factor(units.clean(s.amount_unit), r_row["unit"], s)
            # From one end to the other: the units, and what is said with "by" when the carrier changes
            scale = self.tree(s.scale, self.parameter_scope, s) if s.scale is not None else None
            across = units.factor(p_row["unit"], r_row["unit"])
            if scale is None and p_row["carrier"] != r_row["carrier"]:
                # No 'by': a change of scale declared once for these carriers, in this context.
                # Its factor takes one unit and gives another; the ends are brought to those
                declared = self.scale_change(p_row, r_row, s)
                if declared is not None:
                    scale, takes, gives = declared
                    before = units.factor(p_row["unit"], takes) if takes else 1.0
                    after = units.factor(gives, r_row["unit"]) if gives else 1.0
                    if before is None or after is None:
                        self.issue(WARNING, f"The change of scale takes [{takes}] and gives [{gives}]; the exchange "
                                            f"goes from [{p_row['unit']}] to [{r_row['unit']}]: values taken as given", s)
                    across = (before or 1.0) * (after or 1.0)
            if across is None:
                across = 1.0
                if scale is None:
                    self.issue(WARNING, f"Cannot convert {p_row['unit']} to {r_row['unit']}; values taken as given. "
                                        f"Say with 'by' what arrives for each unit that leaves", s)
            if scale is None and p_row["carrier"] != r_row["carrier"] and not (
                    self.narrower(p_row["carrier"], r_row["carrier"]) or self.narrower(r_row["carrier"], p_row["carrier"])):
                self.issue(INFO, f"The exchange goes from {p_row['carrier']} to {r_row['carrier']} without 'by': "
                                 f"one unit that leaves is taken as one that arrives", s)
            back = self.interface_ref(s.back, s) if s.back is not None else None
            if back is not None:
                b_row = self.ref_row(back)
                if (back[0], b_row["processor_id"]) != (provider[0], p_row["processor_id"]):
                    self.issue(ERROR, "'back' names an interface of the processor that provides", s)
                    back = None
                elif b_row["carrier"] != r_row["carrier"] and not self.narrower(r_row["carrier"], b_row["carrier"]):
                    self.issue(WARNING, f"'back' accounts what is delivered as the receiver sees it, {r_row['carrier']}; "
                                        f"'{self.ref_label(back)}' is of {b_row['carrier']}", s)
            edge = {"provider": provider, "receiver": receiver, "kind": kind_, "s": s,
                    "coef": self.tree(weight, self.parameter_scope, s) if weight is not None else None,
                    "p_unit": p_row["unit"], "r_unit": r_row["unit"], "amount_factor": amount_factor,
                    "scale": scale, "across": across, "back": back}
            incoming[receiver].append(edge)
            outgoing[provider].append(edge)
            self.exchanges.append({
                "id": len(self.exchanges),
                "provider_pop": provider[0], "provider_idx": provider[1],
                "receiver_pop": receiver[0], "receiver_idx": receiver[1],
                "provider_node": self.node_of(provider), "receiver_node": self.node_of(receiver),
                "provider_interface": p_row["name"], "receiver_interface": r_row["name"],
                "carrier": p_row["carrier"], "kind": kind_,
                "weight": self.source_text(weight) if weight is not None else "",
                "coef": edge["coef"], "factor": across, "scale": scale,
                "by": self.source_text(s.scale) if s.scale is not None else "",
                "back": self.ref_label(back) if back is not None else "",
                "amount_factor": amount_factor,
                "period": ", ".join(p for p in self.times(s) if p),
                "line": self.line(s), "file": self.file(s)})

        def carried(edge, side, unit, period, sign=1.0):
            """What an exchange carries, as terms of a sum, in a unit of one of its ends.

            As it leaves ("p") it is in the terms of the provider; as it arrives ("r"), in those
            of the receiver: the same amount across the units and the scale of the exchange.
            """
            s, scale, across = edge["s"], edge["scale"], edge["across"]
            if side == "r":
                to = sign * self.unit_factor(edge["r_unit"], unit, s)
                if edge["kind"] == "share":
                    return [(edge["provider"], _times(edge["coef"], scale), across * to)]
                if edge["kind"] == "origin":
                    return [(edge["receiver"], edge["coef"], to)]
                if edge["kind"] == "amount":
                    return [((CONSTANT, 0), edge["coef"], edge["amount_factor"] * to)]
                # The rest, as it arrives: what leaves, across
                return [(source, _times(coef, scale), factor * across * to)
                        for source, coef, factor in carried(edge, "p", edge["p_unit"], period)]
            to = sign * self.unit_factor(edge["p_unit"], unit, s)
            if edge["kind"] == "share":
                return [(edge["provider"], edge["coef"], to)]
            if edge["kind"] == "origin":
                return [(edge["receiver"], _over(edge["coef"], scale), to / across)]
            if edge["kind"] == "amount":
                return [((CONSTANT, 0), _over(edge["coef"], scale), edge["amount_factor"] * to / across)]
            # The rest: all of the provider, less what its other exchanges carry
            terms = [(edge["provider"], None, to)]
            for other in outgoing[edge["provider"]]:
                if other is edge or not self.active(other, period):
                    continue
                if other["kind"] == "rest":
                    self.issue(ERROR, f"Two exchanges take the rest of "
                                      f"'{self.ref_label(edge['provider'])}'", s)
                    continue
                terms += carried(other, "p", unit, period, -sign)
            return terms

        # A receiver is the sum of what its exchanges bring it ...
        for receiver, edges in incoming.items():
            if any(e["kind"] == "origin" for e in edges):
                if any(e["kind"] != "origin" for e in edges):
                    self.issue(WARNING, f"'{self.ref_label(receiver)}' is fed by exchanges with 'origin' "
                                        f"and without; its total is not derived from them", edges[0]["s"])
                continue
            others = [o for e in edges if e["kind"] == "rest" for o in outgoing[e["provider"]]]
            for period, active in self.by_period(edges, others):
                forward = len(self.definitions)
                self.define("exchange", receiver, active[0]["s"], f"exchanges into {self.ref_label(receiver)}",
                            terms=[t for e in active for t in carried(e, "r", e["r_unit"], period)],
                            periods=[period])
                # An exchange is a relation between its two ends: when nothing else says what the
                # provider gives, it is what its receiver gets, back across the exchange. Only where
                # the receiver gets it all from this one exchange, and both ends are written one by one.
                e = active[0]
                if len(active) == 1 and e["kind"] == "share" and e["provider"][0] == EXPLICIT == receiver[0]:
                    self.define("reverse", e["provider"], e["s"],
                                f"what {self.ref_label(receiver)} gets, back to {self.ref_label(e['provider'])}",
                                terms=[(receiver, _over(None, _times(e["coef"], e["scale"])), 1.0 / e["across"])],
                                periods=[period], pair=forward)
        # ... and a provider whose exchanges all say what they carry without it is their sum.
        for provider, edges in outgoing.items():
            if not any(e["kind"] == "origin" for e in edges):
                continue
            if any(e["kind"] in ("share", "rest") for e in edges):
                continue          # a share or the rest of the provider needs its total: not derived
            for period, active in self.by_period(edges):
                self.define("exchange", provider, active[0]["s"], f"what leaves {self.ref_label(provider)}",
                            terms=[t for e in active for t in carried(e, "p", e["p_unit"], period)],
                            periods=[period])
        # What a provider delivers, accounted back in it as its receivers see it
        accounted = defaultdict(list)
        for edges in outgoing.values():
            for e in edges:
                if e["back"] is not None:
                    accounted[e["back"]].append(e)
        for back, edges in accounted.items():
            others = [o for e in edges if e["kind"] == "rest" for o in outgoing[e["provider"]]]
            unit = self.ref_row(back)["unit"]
            for period, active in self.by_period(edges, others):
                self.define("back", back, active[0]["s"], f"delivered, accounted back in {self.ref_label(back)}",
                            terms=[t for e in active for t in carried(e, "r", unit, period)], periods=[period])

    def active(self, edge, period):
        return self.times(edge["s"]) == [""] or period in self.times(edge["s"])

    def by_period(self, edges, others=()):
        """Exchanges into one sum, per period: those that hold always, with those of that period.

        One group for every period ("") when none of the exchanges, nor of the others the
        sum depends on, names a period.
        """
        if all(self.times(e["s"]) == [""] for e in [*edges, *others]):
            return [("", edges)]
        groups = []
        for period in self.periods:
            active = [e for e in edges if self.active(e, period)]
            if active:
                groups.append((period, active))
        return groups

    def node_of(self, ref):
        """The diagram node an interface belongs to."""
        if ref[0] == EXPLICIT:
            return self.processors[self.ref_row(ref)["processor_id"]]["path"]
        return self.populations[ref[0]]["node"]

    def narrower(self, carrier, broader):
        carriers = {c.name: c for c in self.statements("Carrier")}
        seen = set()
        while carrier is not None and carrier not in seen:
            if carrier == broader:
                return True
            seen.add(carrier)
            c = carriers.get(carrier)
            carrier = c.broader.name if c is not None and c.broader is not None else None
        return False

    def declared_parts(self):
        """whole -> [(part, weight as a tree or None)], from the "part ... of ..." statements.

        A processor is a part of the one it is written in; such a statement makes it a part
        of another too, with a weight on what it adds there.
        """
        declared, above = defaultdict(list), defaultdict(set)
        self.nested_weight, self.counts_as = {}, {}
        for whole, children in self.children.items():
            for child in children:
                above[child].add(whole)
        for s in self.statements("PartOf"):
            if s.hierarchy is not None:
                self.issue(INFO, "Part-of in a named hierarchy is recorded later; only the default "
                                 "hierarchy is built", s)
                continue
            part, whole = self.proc_id.get(id(s.component)), self.proc_id.get(id(s.whole))
            if part is None or whole is None:
                continue
            if self.processors[part]["archetype"] or self.processors[whole]["archetype"]:
                self.issue(WARNING, "A part or a whole that is an archetype adds up nothing", s)
                continue
            reached, open_ = set(), [whole]
            while open_:                                  # what the whole is itself a part of
                at = open_.pop()
                if at not in reached:
                    reached.add(at)
                    open_ += above[at]
            if part in reached:
                self.issue(ERROR, f"'{self.processors[part]['path']}' cannot be a part of "
                                  f"'{self.processors[whole]['path']}', which is a part of it", s)
                continue
            like = self.proc_id.get(id(s.like)) if s.like is not None else None
            if like is not None:
                # A processor of several functions counts in this whole as another one does:
                # only the interfaces that one has are added up
                missing = sorted(set(self.proc_interfaces[like]) - set(self.proc_interfaces[part]))
                if missing:
                    self.issue(ERROR, f"'{self.processors[part]['path']}' cannot count as "
                                      f"'{self.processors[like]['path']}': it has no "
                                      f"{', '.join(missing)}", s)
                    continue
            if part in self.children[whole] and (s.weight is not None or like is not None) \
                    and (whole, part) not in self.nested_weight and (whole, part) not in self.counts_as:
                # Written inside its whole, and here what it adds to it when not all of itself
                if s.weight is not None:
                    self.nested_weight[(whole, part)] = self.tree(s.weight, self.parameter_scope, s)
                if like is not None:
                    self.counts_as[(whole, part)] = like
                continue
            if part in self.children[whole] or any(p == part for p, _ in declared[whole]):
                self.issue(WARNING, f"'{self.processors[part]['path']}' is already a part of "
                                    f"'{self.processors[whole]['path']}'; it is counted once", s)
                continue
            weight = self.tree(s.weight, self.parameter_scope, s) if s.weight is not None else None
            declared[whole].append((part, weight))
            if like is not None:
                self.counts_as[(whole, part)] = like
            above[part].add(whole)
        return declared

    def build_aggregations(self):
        """An interface of a whole is the sum of that of its parts, and an interface of a carrier
        is the sum of those of the kinds of that carrier in the same processor.

        A part adds up its interface of the same name; without one, its interfaces of that
        carrier (or a kind of it) with the same role and direction, when the whole has only
        one interface they could go to.
        """
        populations_in = defaultdict(list)
        for population in self.populations:
            populations_in[population["container_id"]].append(population)
        declared = self.declared_parts()

        def alike(row):
            return row["role"], row["direction"]

        for whole in self.processors:
            if whole["archetype"]:
                continue
            own = self.proc_interfaces[whole["id"]]
            for name, row in own.items():
                terms = []
                parts = [(c, None, self.nested_weight.get((whole["id"], c))) for c in self.children[whole["id"]]
                         if not self.processors[c]["archetype"]]
                parts += [(p["archetype_id"], p, None) for p in populations_in[whole["id"]]]
                parts += [(part, None, weight) for part, weight in declared[whole["id"]]]
                # Only one interface of the whole may take what a part has under another name
                alone = sum(1 for o in own.values() if alike(o) == alike(row) and (
                    self.narrower(o["carrier"], row["carrier"]) or self.narrower(row["carrier"], o["carrier"]))) == 1
                for proc, population, weight in parts:
                    theirs = self.proc_interfaces[proc]
                    like = None if population else self.counts_as.get((whole["id"], proc))
                    part = theirs.get(name)
                    if like is not None:
                        # Counts as another: of what that one has, the interfaces that are not
                        # themselves a sum of kinds, so that nothing is added twice or left out
                        as_ = self.proc_interfaces[like]
                        plain = [k for k, i in as_.items() if not any(
                            o is not i and alike(o) == alike(i) and o["carrier"] != i["carrier"]
                            and self.narrower(o["carrier"], i["carrier"]) for o in as_.values())]
                        found = [theirs[k] for k in plain if name in as_ and k in theirs
                                 and alike(theirs[k]) == alike(row)
                                 and self.narrower(theirs[k]["carrier"], row["carrier"])
                                 and units.factor(theirs[k]["unit"], row["unit"]) is not None]
                    elif part is not None and alike(part) == alike(row):
                        if not self.narrower(part["carrier"], row["carrier"]):
                            self.issue(WARNING, f"'{whole['path']}.{name}' does not add up its parts' "
                                                f"'{name}' of carrier {part['carrier']}: not a kind of "
                                                f"{row['carrier']}")
                            continue
                        found = [part]
                    else:
                        found = [i for i in theirs.values() if alone and alike(i) == alike(row)
                                 and self.narrower(i["carrier"], row["carrier"])
                                 and units.factor(i["unit"], row["unit"]) is not None]
                    for part in found:
                        ref = (population["id"], part["local"]) if population else (EXPLICIT, part["var"])
                        terms.append((ref, weight, self.unit_factor(part["unit"], row["unit"], None)))
                if terms:
                    self.define("aggregation", (EXPLICIT, row["var"]), None,
                                f"sum of parts into {whole['path']}.{name}", terms=terms)

        # In one processor: an interface of a carrier, from those of the nearest kinds of it
        def kinds(interfaces, row):
            below = [i for i in interfaces if i is not row and alike(i) == alike(row)
                     and i["carrier"] != row["carrier"] and self.narrower(i["carrier"], row["carrier"])]
            return [i for i in below if not any(o is not i and o["carrier"] != i["carrier"]
                                                and self.narrower(i["carrier"], o["carrier"]) for o in below)]

        for processor in self.processors:
            interfaces = list(self.proc_interfaces[processor["id"]].values())
            targets = [(EXPLICIT, None)] if not processor["archetype"] else \
                [(p["id"], p) for p in self.populations if p["archetype_id"] == processor["id"]]
            for row in interfaces:
                found = [i for i in kinds(interfaces, row) if units.factor(i["unit"], row["unit"]) is not None]
                for pop, population in targets if found else []:
                    ref = (lambda i: (pop, i["local"])) if population else (lambda i: (EXPLICIT, i["var"]))
                    where = population["node"] if population else processor["path"]
                    self.define("carrier", ref(row), None,
                                f"sum of the kinds of {row['carrier']} into {where}.{row['name']}",
                                terms=[(ref(i), None, units.factor(i["unit"], row["unit"])) for i in found])

    def build_commitments(self):
        """What the ends of an exchange can count on: a floor, a ceiling, the scenarios it is cut in.
        They define nothing; the solver sets what each exchange is asked for against them."""
        self.commitments = []
        for s in self.statements("Commitment"):
            provider, receiver = self.interface_ref(s.provider, s), self.interface_ref(s.receiver, s)
            if provider is None or receiver is None:
                continue
            label = f"{self.ref_label(provider)} -> {self.ref_label(receiver)}"
            between = [e["id"] for e in self.exchanges
                       if (e["provider_pop"], e["provider_idx"]) == provider and (e["receiver_pop"], e["receiver_idx"]) == receiver]
            if not between:
                self.issue(ERROR, f"There is no exchange {label} to commit", s)
                continue
            if s.least is None and s.most is None and not s.cuts:
                self.issue(WARNING, f"The commitment of {label} says no least, no most and no scenario it is cut in", s)
            unit = self.ref_row(receiver)["unit"]
            said = lambda e: self.tree(e, self.parameter_scope, s) if e is not None else ""
            self.commitments.append({
                "id": len(self.commitments), "exchange": label, "exchanges": ", ".join(str(i) for i in between),
                "least": said(s.least), "most": said(s.most), "factor": self.unit_factor(s.unit, unit, s), "unit": unit,
                "cuts": ", ".join(c.name for c in s.cuts), "note": s.note or "",
                "text": " ".join(self.source_text(s).split()), "line": self.line(s), "file": self.file(s)})

    def build_limits(self):
        """Limits on interfaces: kept for the solver to check after it has solved. They define nothing."""
        self.limits = []

        def add(s, target, unit, where):
            tree = ex.resolve(ex.convert(s.value), lambda n: self.global_scope(n) or self.unresolved(n, s))
            if any(k == "local" for k, _ in ex.leaves(tree)):
                self.issue(ERROR, "A limit is written with numbers, parameters and interfaces named in full", s)
                return
            for period in self.times(s):
                self.limits.append({
                    "id": len(self.limits), "tgt_pop": target[0], "tgt_idx": target[1], "interface": where,
                    "op": s.op, "expr": json.dumps(tree), "factor": self.unit_factor(s.unit, unit, s),
                    "unit": unit, "period": period, "description": s.description or "",
                    "text": f"limit {where} {s.op} {self.source_text(s.value)}" + (f" [{units.clean(s.unit)}]" if s.unit else ""),
                    "line": self.line(s), "file": self.file(s)})
        for p in self.all_processors():
            proc_id = self.proc_id[id(p)]
            for s in [m for m in p.members if kind(m) == "Limit"]:
                iface = self.interfaces[self.interface_id[id(s.interface)]]
                if iface["processor_id"] != proc_id:
                    self.issue(ERROR, f"'{iface['name']}' is not an interface of this processor", s)
                elif not self.processors[proc_id]["archetype"]:
                    add(s, (EXPLICIT, iface["var"]), iface["unit"], f"{self.processors[proc_id]['path']}.{iface['name']}")
                else:
                    for population in self.populations:       # each member of each population of the archetype
                        if population["archetype_id"] == proc_id:
                            add(s, (population["id"], iface["local"]), iface["unit"], f"{population['name']}::{iface['name']}")
        for s in self.statements("LimitOn"):
            target = self.interface_ref(s.interface, s)
            if target is not None:
                add(s, target, self.ref_row(target)["unit"], self.ref_label(target))

    def build_validity(self):
        """Where what is written holds: the sizes, the years and the place. Like limits these define
        nothing; the solver looks at them when all is solved and says what falls outside."""
        self.validity = []
        of_file = defaultdict(dict)          # what a file says of all it writes
        for s in self.statements("ValidFor"):
            of_file[id(get_model(s))]["span" if s.span else "place"] = s

        def row(s, kind_, where, **more):
            said = self.source_text(s)
            self.validity.append({
                "id": len(self.validity), "kind": kind_, "where": where, "tgt_pop": EXPLICIT, "tgt_idx": -1, "interface": "",
                "op": "", "expr": "", "factor": 1.0, "unit": "", "period": "", "periods": "", "place": "",
                "description": s.description or "", "text": " ".join(said.split()), "line": self.line(s),
                "file": self.file(s), **more})

        def uses(proc_id):
            """What is made of a processor: itself, or each population and instance of an archetype."""
            p = self.processors[proc_id]
            if not p["archetype"]:
                return [(p["path"], None)]
            return [(q["node"], q) for q in self.populations if q["archetype_id"] == proc_id]

        for p in self.all_processors():
            proc_id = self.proc_id[id(p)]
            own = [m for m in p.members if kind(m) == "Valid"]
            stated = {"span" if s.span else "place" for s in own if s.interface is None}
            inherited = [s for k, s in of_file[id(get_model(p))].items() if k not in stated]
            name = self.processors[proc_id]["path"]
            for s in own + inherited:
                for where, population in uses(proc_id):
                    made = f"{where}, made from '{name}'" if population else where
                    if s.span:
                        try:
                            periods, _ = periods_of(str(s.span))
                        except ValueError as e:
                            self.issue(ERROR, str(e), s)
                            break
                        outside = [t for t in self.periods if t not in periods] if periods != [""] else []
                        if outside:
                            at = next((x for x in self.statements("Population", "Instance")
                                       if population and x.name == population["name"]), s)
                            self.issue(WARNING, f"'{name}' is said to hold at {s.span}; '{where}' uses it at "
                                                f"{', '.join(outside[:6])}{' ...' if len(outside) > 6 else ''}", at)
                        row(s, "years", made, periods=", ".join(periods))
                    elif s.place:
                        row(s, "place", made, place=s.place)
                    else:
                        iface = self.interfaces[self.interface_id[id(s.interface)]]
                        if iface["processor_id"] != proc_id:
                            self.issue(ERROR, f"'{iface['name']}' is not an interface of this processor", s)
                            break
                        low, high = float(s.range.low), float(s.range.high)
                        if low > high:
                            self.issue(ERROR, f"The range of '{iface['name']}' starts above where it ends", s)
                            break
                        target = (population["id"], iface["local"]) if population else (EXPLICIT, iface["var"])
                        label = f"{population['name']}::{iface['name']}" if population else f"{name}.{iface['name']}"
                        factor = self.unit_factor(s.unit, iface["unit"], s)
                        # An open end leaves its number out: (10, 500] holds above 10 and up to 500
                        for op, end, open_ in ((">=", low, s.range.left == "("), ("<=", high, s.range.right == ")")):
                            if np.isfinite(end):
                                row(s, "size", made, tgt_pop=target[0], tgt_idx=target[1], interface=label,
                                    op=op[0] if open_ else op, expr=json.dumps(["num", end]), factor=factor,
                                    unit=iface["unit"])

    def build_indicators(self):
        # A benchmark is a scale of ranges, each with a category: what an indicator is judged against
        self.benchmarks = []
        for b in self.statements("Benchmark"):
            for r in b.ranges:
                low, high = float(r.range.low), float(r.range.high)
                if low > high:
                    self.issue(ERROR, f"A range of benchmark '{b.name}' starts after it ends", b)
                self.benchmarks.append({
                    "benchmark": b.name, "group": b.group or "", "stakeholders": ", ".join(b.stakeholders),
                    "color": (r.color or "").strip().lower(), "low": low, "high": high,
                    "left": r.range.left, "right": r.range.right, "unit": units.clean(r.unit),
                    "category": r.category, "label": r.label or "", "because": b.because or "",
                    "origin": b.origin or "", "line": self.line(b), "file": self.file(b)})
        for s in self.statements("Indicator"):
            if s.local:
                # Names are left as written: each processor reads them as its own interfaces
                expr = json.dumps(ex.resolve(ex.convert(s.formula), lambda n: self.parameter_scope(n) or ["name", n]))
                self.indicators.append({
                    "name": s.name, "local": True, "measure": False, "expr": expr,
                    "benchmarks": ", ".join(b.name for b in s.benchmarks),
                    "text": self.source_text(s.formula), "unit": units.clean(s.unit),
                    "description": s.description or "", "line": self.line(s), "file": self.file(s)})
                continue
            else:
                self.shared_trees()
                expr = json.dumps(self.shared_tree(s.name, s))
            self.indicators.append({
                "name": s.name, "local": bool(s.local), "measure": False, "expr": expr,
                "benchmarks": ", ".join(b.name for b in s.benchmarks),
                "text": self.source_text(s.formula), "unit": units.clean(s.unit),
                "description": s.description or "", "line": self.line(s), "file": self.file(s)})

    def build_claims(self):
        """Measures, told with the indicators; and what is claimed of them and of the indicators."""
        shared = self.shared_trees()
        stated = {}
        for s in self.statements("Measure"):
            stated.setdefault(s.name, []).append(s)
        for name, group in stated.items():
            s = shared[name]
            said = lambda key: next((getattr(x, key) for x in group if getattr(x, key)), "")
            self.indicators.append({
                "name": name, "local": False, "measure": True, "expr": json.dumps(self.shared_tree(name, s)),
                "benchmarks": "", "text": self.source_text(s.formula) if s.formula is not None else "",
                "unit": units.clean(said("unit")), "description": said("description") or "",
                "line": self.line(s), "file": self.file(s)})
        by_name = {i["name"]: i for i in self.indicators if not i["local"]}
        self.claims = []
        for c in self.statements("Claim"):
            subject = by_name.get(c.subject)
            if subject is None:
                self.issue(ERROR, f"Claim '{c.name}' is about '{c.subject}', which is not a measure or an "
                                  f"indicator of the whole model", c)
                continue
            factor = units.factor(units.clean(c.unit), subject["unit"]) if c.unit and subject["unit"] else 1.0
            if factor is None:
                self.issue(WARNING, f"Claim '{c.name}' is in [{units.clean(c.unit)}] and '{c.subject}' in "
                                    f"[{subject['unit']}]: compared as they are", c)
            self.claims.append({
                "name": c.name, "words": c.words or "", "stakeholders": ", ".join(s.name for s in c.stakeholders),
                "subject": c.subject, "op": c.op, "expr": self.tree(c.value, self.parameter_scope, c),
                "factor": factor if factor is not None else 1.0, "unit": units.clean(c.unit) or subject["unit"],
                "period": str(c.time or ""), "text": f"{c.subject} {c.op} {self.source_text(c.value)}",
                "because": c.because or "", "origin": c.origin or "", "line": self.line(c), "file": self.file(c)})
        # What is said in words: objections, and how each file was framed
        known = set(by_name) | {c["name"] for c in self.claims} | {p["path"] for p in self.processors} \
            | {p["node"] for p in self.populations} | {b["benchmark"] for b in self.benchmarks}
        self.objections = []
        for o in self.statements("Objection"):
            if o.subject and o.subject not in known:
                self.issue(WARNING, f"Objection '{o.name}' is to '{o.subject}', which is not an indicator, a measure, "
                                    f"a claim, a benchmark or a processor of the model", o)
            self.objections.append({
                "name": o.name, "stakeholders": ", ".join(s.name for s in o.stakeholders), "subject": o.subject or "",
                "words": o.words, "origin": o.origin or "", "line": self.line(o), "file": self.file(o)})
        self.framing, framed = [], set()
        for f in self.statements("Framing"):
            if id(get_model(f)) in framed:
                self.issue(ERROR, "A file says how it was framed once", f)
                continue
            if f.after and not (self.file_of(f).parent / f.after).is_file():
                self.issue(WARNING, f"This model is said to come after '{f.after}', which is not beside it", f)
            framed.add(id(get_model(f)))
            self.framing.append({
                "question": f.question, "author": f.author or "", "stakeholders": ", ".join(s.name for s in f.stakeholders),
                "left_out": json.dumps([{"what": x.what, "why": x.why or ""} for x in f.left_out]),
                "after": f.after or "", "after_why": f.after_why or "",
                "line": self.line(f), "file": self.file(f)})

    def build_solving(self):
        """How the solver is to choose, as the model states it: for all, and scenario by scenario.
        And the tables of results it asks for."""
        def options(o):
            found = {}
            if o.observers:
                found["observers"] = [x.name for x in o.observers]
            if o.rules:
                found["rules"] = list(o.rules)
            if o.aggregation:
                found["aggregation"] = o.aggregation
            if o.missing:
                found["missing"] = o.missing
            return found
        self.solving = {}
        stated = self.statements("Solving")
        for s in stated[1:]:
            self.issue(ERROR, "'solving' is written once for the model; a scenario says what it does otherwise", s)
        if stated:
            self.solving[""] = options(stated[0].options)
        for s in self.statements("Scenario"):
            if s.options is not None:
                self.solving[s.name] = options(s.options)
        self.stakeholders = [{"name": s.name, "description": s.description or "", "absent": bool(s.absent),
                              "why": s.why or "", "line": self.line(s),
                              "file": self.file(s)} for s in self.statements("Stakeholder")]
        self.geolayers = []
        for g in self.statements("Geolayer"):
            self.geolayers.append({"name": g.name, "description": g.description or "", "source": g.source.name,
                                   "key": g.key, "selector": g.processors or "", "columns": ", ".join(g.columns),
                                   "line": self.line(g), "file": self.file(g)})
            source = self.sources.get(g.source.name)
            if source and source["path"] and Path(source["path"]).suffix.lower() not in tables.GEOGRAPHIC:
                self.issue(ERROR, f"Geolayer '{g.name}': '{g.source.name}' is not a geographic file "
                                  f"({', '.join(tables.GEOGRAPHIC)})", g)
        self.matrices = []
        names = {i["name"] for i in self.interfaces} | {i["name"] for i in self.indicators if i["local"]}
        for m in self.statements("Matrix"):
            for column in m.columns:
                if column not in names:
                    self.issue(WARNING, f"No processor has an interface '{column}', and no local indicator "
                                        f"is called so: the column will be empty", m)
            self.matrices.append({"name": m.name, "description": m.description or "",
                                  "selector": m.processors or "", "scope": m.scope or "total",
                                  "columns": ", ".join(m.columns), "line": self.line(m), "file": self.file(m)})

    # -- output --------------------------------------------------------------

    def n_variables(self):
        return self.n_explicit + sum(p["size"] * p["n_interfaces"] for p in self.populations)

    def write(self, directory, meta):
        w = store.write_table
        strings = lambda rows, key: pa.array([r[key] for r in rows], pa.string())
        ints = lambda rows, key, t=pa.int64(): pa.array([r[key] for r in rows], t)

        def table(name, rows, spec):
            w(directory, name, {k: (strings(rows, k) if t == "s" else
                                    pa.array([r[k] for r in rows], pa.bool_()) if t == "b" else
                                    pa.array([r[k] for r in rows], pa.float64()) if t == "f" else
                                    ints(rows, k)) for k, t in spec.items()})

        table("sources", list(self.sources.values()),
              dict(name="s", kind="s", location="s", path="s", sheet="s", request="s", snapshot="s",
                   fetched="s", line="i", file="s"))
        table("queries", self.queries,
              dict(id="i", name="s", source="s", joins="s", by_scenario="b", filter="s", classify="s", sums="s", aggregates="s",
                   columns="s", order="s", rows="i", description="s", line="i", file="s"))
        table("codes", self.codes,
              dict(taxonomy="s", at="i", code="s", label="s", parent="s", level="i", weight="f", line="i", file="s"))
        table("code_maps", self.code_maps,
              dict(reclassification="s", from_list="s", to_list="s", origin="s", destination="s", weight="s",
                   line="i", file="s"))
        for q in self.queries:
            # What each query gave is kept: the gathered data of this build
            store.write_arrow(directory, f"query_{q['id']}", self.tables[(q["name"], "base")])
            if q["by_scenario"]:
                for scenario in self.settings:
                    given = self.tables.get((q["name"], scenario))
                    if scenario != "base" and given is not None:
                        store.write_arrow(directory, f"query_{q['id']}@{scenario}", given)
        table("parameters", list(self.parameters.values()),
              dict(name="s", expr="s", type="s", spread="s", text="s", description="s", line="i", file="s"))
        table("spreads", self.spreads,
              dict(id="i", of="s", shape="s", relative="b", unit="s", text="s", line="i", file="s"))
        table("scenarios", self.scenarios, dict(scenario="s", parameter="s", expr="s", text="s"))
        table("cases", self.cases, dict(variation="s", at="i", case="s", parameter="s", expr="s", text="s"))
        # What is said of a processor with @key = value: read by local indicators and matrices
        attributes = [{"processor_id": proc_id, "key": m.key, "value": str(m.value)}
                      for proc_id, obj in sorted(self.proc_obj.items()) if obj is not None
                      for m in getattr(obj, "members", []) or [] if kind(m) == "Attribute"]
        table("attributes", attributes, dict(processor_id="i", key="s", value="s"))
        table("processors", self.processors,
              dict(id="i", name="s", path="s", parent_id="i", archetype="b", boundary="b",
                   nature="b", system="s", side="s", level="s", function="s",
                   description="s", line="i", col="i", file="s"))
        table("carriers", [{"name": c.name, "unit": units.clean(c.anchor), "sphere": c.sphere or "",
                            "broader": c.broader.name if c.broader is not None else "",
                            "description": c.description or "", "line": self.line(c), "file": self.file(c)}
                           for c in self.statements("Carrier")],
              dict(name="s", unit="s", sphere="s", broader="s", description="s", line="i", file="s"))
        table("interfaces", self.interfaces,
              dict(id="i", processor_id="i", name="s", carrier="s", role="s", direction="s",
                   var="i", local="i", unit="s", line="i"))
        table("populations", self.populations,
              dict(id="i", name="s", kind="s", system="s", side="s", level="s", function="s",
                   archetype_id="i", container_id="i", size="i",
                   var_base="i", n_interfaces="i", source="s", node="s", description="s", line="i", file="s"))
        table("definitions", self.definitions,
              dict(id="i", kind="s", origin="s", rule="s", observer="s", period="s", tgt_pop="i", tgt_idx="i",
                   expr="s", factor="f", assessment="s", pair="i", line="i", file="s", text="s"))
        table("terms", self.terms, dict(def_id="i", src_pop="i", src_idx="i", coef="s", factor="f"))
        table("feeds", self.feeds,
              dict(population_id="i", local="i", rel_local="i", column="s", factor="f", source="s",
                   observer="s", period="s", line="i", file="s", text="s"))
        table("exchanges", self.exchanges,
              dict(id="i", provider_pop="i", provider_idx="i", receiver_pop="i", receiver_idx="i",
                   provider_node="s", receiver_node="s", provider_interface="s",
                   receiver_interface="s", carrier="s", kind="s", weight="s", coef="s", factor="f",
                   scale="s", by="s", back="s", amount_factor="f", period="s", line="i", file="s"))
        table("indicators", self.indicators,
              dict(name="s", local="b", measure="b", expr="s", benchmarks="s", text="s", unit="s", description="s",
                   line="i", file="s"))
        table("claims", self.claims,
              dict(name="s", words="s", stakeholders="s", subject="s", op="s", expr="s", factor="f", unit="s",
                   period="s", text="s", because="s", origin="s", line="i", file="s"))
        table("objections", self.objections,
              dict(name="s", stakeholders="s", subject="s", words="s", origin="s", line="i", file="s"))
        table("framing", self.framing,
              dict(question="s", author="s", stakeholders="s", left_out="s", after="s", after_why="s", line="i",
                   file="s"))
        table("commitments", self.commitments,
              dict(id="i", exchange="s", exchanges="s", least="s", most="s", factor="f", unit="s", cuts="s", note="s",
                   text="s", line="i", file="s"))
        table("selections", self.selections,
              dict(name="s", description="s", selectors="s", condition="s", carrier="s", members="s", size="i",
                   elements="s", names="s", line="i", file="s"))
        table("stakeholders", self.stakeholders,
              dict(name="s", description="s", absent="b", why="s", line="i", file="s"))
        table("geolayers", self.geolayers,
              dict(name="s", description="s", source="s", key="s", selector="s", columns="s", line="i", file="s"))
        table("matrices", self.matrices,
              dict(name="s", description="s", selector="s", scope="s", columns="s", line="i", file="s"))
        table("limits", self.limits,
              dict(id="i", tgt_pop="i", tgt_idx="i", interface="s", op="s", expr="s", factor="f", unit="s",
                   period="s", description="s", text="s", line="i", file="s"))
        table("validity", self.validity,
              dict(id="i", kind="s", where="s", tgt_pop="i", tgt_idx="i", interface="s", op="s", expr="s", factor="f",
                   unit="s", period="s", periods="s", place="s", description="s", text="s", line="i", file="s"))
        table("benchmarks", self.benchmarks,
              dict(benchmark="s", group="s", stakeholders="s", color="s", low="f", high="f", left="s", right="s",
                   unit="s", category="s", because="s", origin="s",
                   label="s", line="i", file="s"))
        if self.populations:
            w(directory, "members", {
                "population_id": np.concatenate(self.members["population_id"]),
                "idx": np.concatenate(self.members["idx"]),
                "name": pa.concat_arrays(self.members["name"])})
        else:
            w(directory, "members", {"population_id": pa.array([], pa.int32()),
                                     "idx": pa.array([], pa.int64()), "name": pa.array([], pa.string())})
        for population_id, columns in self.fed.items():
            w(directory, f"fed_{population_id}", columns)
        for scenario, populations in self.fed_scenario.items():
            for population_id, columns in populations.items():
                w(directory, f"fed_{population_id}@{scenario}", {**self.fed[population_id], **columns})
        store.write_json(Path(directory) / "meta.json", meta)


def _hash(text, imports, data_files):
    h = hashlib.sha256(f"nexus_core {__version__}\n".encode())
    h.update(text.encode())
    # What a library says is part of the model: a change there is another build
    for name, content in imports:
        h.update(f"\nimport {name}\n".encode())
        h.update(content.encode())
    for path in sorted(data_files):
        h.update(path.encode())
        h.update(Path(path).read_bytes())
    return h.hexdigest()[:16]


def build(path, text=None):
    """Parse and build a model. Returns a dict: build_id (None on errors), issues, meta."""
    path = Path(path)
    if text is None:
        text = path.read_text()
    started = time.time()
    model, issues = parse(path, text)
    if model is None:
        return {"build_id": None, "issues": [i.as_dict() for i in issues], "meta": None, "unfetched": []}
    builder = Builder(model, path)
    builder.run()
    issues = [i.as_dict() for i in builder.issues]
    if any(i["severity"] == ERROR for i in issues):
        return {"build_id": None, "issues": issues, "meta": None, "unfetched": builder.unfetched}

    imports = [(shown(builder.files[id(m)], builder.path), m._tx_parser.input)
               for m in builder.models if m is not model]
    build_id = _hash(text, imports, builder.data_files)
    directory = store.build_dir(build_id)
    meta = {
        "build_id": build_id, "model": model.name or path.stem,
        "description": model.description or "", "file": path.name,
        "imports": [name for name, _ in imports],
        # The periods results are given for; one unnamed period when the model names none
        "periods": builder.periods or [""],
        "version": __version__, "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "issues": issues,
        "scenarios": [{"name": "base", "description": "Parameters as declared"}] + builder.scenario_names,
        "variations": builder.variations,
        # How the solver is to choose, as the model states it: "" for all, then by scenario
        "solving": builder.solving,
        "counts": {
            "processors": sum(1 for p in builder.processors if not p["archetype"]),
            "archetypes": sum(1 for p in builder.processors if p["archetype"]),
            "populations": len(builder.populations),
            "members": sum(p["size"] for p in builder.populations),
            "variables": builder.n_variables(), "explicit_variables": builder.n_explicit,
            "definitions": len(builder.definitions) + len(builder.feeds),
            "exchanges": len(builder.exchanges), "indicators": len(builder.indicators),
            "matrices": len(builder.matrices),
            "queries": len(builder.queries), "spreads": len(builder.spreads),
        },
    }
    if not directory.exists():
        temporary = directory.with_name(directory.name + f".tmp{int(started * 1000)}")
        temporary.mkdir(parents=True)
        builder.write(temporary, meta)
        try:
            temporary.rename(directory)
        except OSError:  # another process finished the same build first
            shutil.rmtree(temporary, ignore_errors=True)
    meta["seconds"] = round(time.time() - started, 3)
    return {"build_id": build_id, "issues": issues, "meta": meta, "unfetched": []}
