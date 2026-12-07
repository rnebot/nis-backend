"""Accounting solver: values by propagation over the store.

Run as its own process:

    python -m nexus_core.solve BUILD_DIR [--scenario NAME ...]
        [--observers A,B] [--rules local,scale,part_sum,carrier_sum,back,exchange]
        [--aggregation upper|lower] [--missing zero|invalidate] [--chunk VARIABLES]
        (the model states its own with "solving"; these say otherwise for one run)
        [--samples N] [--seed N] [--variation NAME ...]

It reads the store memory-mapped and writes, per scenario, results/<scenario>.arrow (one
row per variable and period), results/<scenario>.exchanges.arrow (what each exchange
carries) and results/<scenario>.json; with samples, results/<scenario>.spread.arrow too.

Method. Every definition gives one variable as a function of others. A definition is
ready when all the variables it reads are known; ready ones are computed and that repeats
until nothing new is ready. The number of rounds is the length of the longest chain of
dependencies, not the size of the model.

Size. The members of a population are never written out one by one. A definition over a
population is worked member by arithmetic on indices, a chunk of members at a time, so
what is held at once is one chunk, whatever the size of the population. The state (one
value, one status and one definition per variable) lives in arrays that are files mapped
into memory when the model is large. Definitions between explicit interfaces are the rows
of one sparse matrix.

Policy. When several definitions give the same variable, the best ranked one that can be
computed is taken: the others wait for it, and are let go only when it cannot be computed.
The values that disagree with the one taken are kept as dismissed. The rank:

    observed values, by the order of their observers when one is given
    then computed ones, by the order of their rules
    "aggregation lower" puts the sum of the parts before everything else

"missing zero" lets a sum of parts be made of the parts that are known, once nothing else
can be computed; "missing invalidate" leaves such a sum undetermined.

Each variable ends with a status:

    0 undetermined          nothing gives it a value, or it sits in a loop
    1 determined            exactly one definition gave it
    2 multiply determined   several definitions, all agreeing
    3 conflict              several definitions that disagree

Samples. A value may be written with a spread: how far the true one may be from it. With
"--samples N" the model is solved N times more, each with every such value drawn from its
spread, and what comes out is told as a range: for every variable written one by one and
every indicator, the mean, the deviation and the 5th and 95th percentiles; for every limit,
the share of the samples that went beyond it. The values of the result are still those of
the model as written. The same seed gives the same draws, in every scenario, so two
scenarios are compared under the same luck.

Variations. A variation of the model is a list of cases, each giving some parameters other
values. With "--variation NAME" every case is solved, on top of each scenario asked, and
results/<scenario>@<variation>.json tells each case: its parameters, its indicators with the
categories they fall in, and the limits it goes beyond; results/<scenario>@<variation>.arrow
gives the value of every variable written one by one, per case and period. Nothing of the
other result files changes.

Loops. A variable may depend on itself through others: treated water goes to the fields and
part of it comes back to the works. Propagation cannot enter such a loop, because nothing in
it is ready first. When nothing else moves, the variables that depend on one another are
found (as sets each of which is reached from itself), and each set whose other needs are all
known is solved at once, as linear equations: one equation per variable, the best ranked
definition it has. A set whose equations do not give one solution (they say the same thing
twice, or contradict) is left undetermined and counted. This comes before sums are made of the
parts known, so that a whole and its part that depend on each other are settled together and
not by taking the part as missing. Loops among the members of a population, and loops through
a definition that is not linear, are not solved and stay undetermined.
"""
import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
import warnings
from collections import defaultdict
from pathlib import Path

import numpy as np
import pyarrow as pa
import scipy.sparse as sp

from . import expressions as ex, store, units
from .store import CONSTANT, EXPLICIT

UNDETERMINED, DETERMINED, MULTIPLE, CONFLICT = 0, 1, 2, 3
STATUS = {0: "undetermined", 1: "determined", 2: "multiply determined", 3: "conflict"}
# Of two values for one variable, one is taken and the other dismissed; "none" when there is one
RESOLUTION = ["none", "taken", "dismissed"]
TOLERANCE = 1e-6
MAX_CONFLICTS_LISTED = 200
RULES = ("local", "scale", "part_sum", "carrier_sum", "back", "exchange", "reverse")
SUMS = ("part_sum", "carrier_sum")          # a whole from its parts, a carrier from its kinds
# Variables worked at once, and the size from which the state is kept in mapped files
CHUNK = int(os.environ.get("NIS_CHUNK", 4_000_000))
MAP_FROM = int(os.environ.get("NIS_MAP_FROM", 20_000_000))
WORST = np.iinfo(np.int32).max


class Policy:
    """Which of several values for one variable is taken. The solver's, set per run."""

    def __init__(self, observers=(), rules=RULES, aggregation="upper", missing="zero"):
        self.observers = tuple(observers)
        self.rules = tuple(rules) + tuple(r for r in RULES if r not in rules)
        if aggregation not in ("upper", "lower"):
            raise ValueError("aggregation is 'upper' or 'lower'")
        if missing not in ("zero", "invalidate"):
            raise ValueError("missing is 'zero' or 'invalidate'")
        self.aggregation, self.missing = aggregation, missing

    def rank(self, origin, rule, observer):
        """Smaller is better."""
        if rule in SUMS and self.aggregation == "lower":
            return 0
        if observer in self.observers:
            # What a ranked observer says is that observer's, a number or a formula alike
            return 1 + self.observers.index(observer)
        if origin == "observed":
            return 1 + len(self.observers)
        return 2 + len(self.observers) + (self.rules.index(rule) if rule in self.rules else len(self.rules))

    def as_dict(self):
        return {"observers": list(self.observers), "rules": list(self.rules),
                "aggregation": self.aggregation, "missing": self.missing}


def stated(directory, scenario, said=None):
    """The policy of a run: what the model states for all of it, then for the scenario, then
    what the run itself says (the options given, by name)."""
    solving = store.read_meta(directory).get("solving") or {}
    options = {**solving.get("", {}), **solving.get(scenario, {}),
               **{k: v for k, v in (said or {}).items() if v}}
    return Policy(options.get("observers", ()), options.get("rules") or RULES,
                  options.get("aggregation", "upper"), options.get("missing", "zero"))


def selected(selector, paths):
    """The processors a selector names: "." goes one level down, ".." any number, "*" is any text
    within a name. All of them with no selector."""
    if not selector:
        return list(paths)
    parts = [p for p in re.split(r"(\.\.|\.)", selector) if p]
    pattern = ""
    for at, part in enumerate(parts):
        if part == "..":
            pattern += r"(.*\.)?" if at == 0 else r"(\..*)?" if at == len(parts) - 1 else r"(\.|\..*\.)"
        elif part == ".":
            pattern += r"\."
        else:
            pattern += "[^.]*".join(re.escape(x) for x in part.split("*"))
    matcher = re.compile(pattern)
    return [p for p in paths if matcher.fullmatch(p)]


def tables_of(directory, period, x, known, parameters, benchmarks, internal, external):
    """What the analysis statements of the model ask of a solved period: the local indicators,
    one value for each processor that has what they read, and the matrices."""
    processors = [p for p in store.rows(store.read_table(directory, "processors")) if not p["archetype"]]
    own = defaultdict(dict)
    for i in store.rows(store.read_table(directory, "interfaces")):
        if i["var"] >= 0:
            own[i["processor_id"]][i["name"]] = i
    local = [r for r in store.rows(store.read_table(directory, "indicators")) if r.get("local")]
    said = defaultdict(dict)            # what is said of each processor with @key = value
    stated = store.read_table(directory, "attributes")
    for a in store.rows(stated) if stated is not None else []:
        said[a["processor_id"]][a["key"]] = a["value"]
    values, rows = {}, []
    for p in processors:
        mine = own[p["id"]]

        def leaf(kind, name):
            if kind == "param":
                return parameters[name]
            if name in mine:
                var = mine[name]["var"]
                return x[var] if known[var] else np.nan
            # Another local indicator of the same processor, worked out before this one
            if (p["id"], name) in values:
                return values[(p["id"], name)]
            # Something said of the processor, when it is a number
            if name in said[p["id"]]:
                try:
                    return float(said[p["id"]][name])
                except ValueError:
                    return np.nan
            base, _, direction = name.rpartition("_")
            found = [i["var"] for i in mine.values() if i["carrier"] == base and i["direction"] == direction]
            if not found:
                raise KeyError(name)
            return sum(x[v] if known[v] else np.nan for v in found)
        # A local indicator may read another one: those that cannot be worked out yet are tried
        # again, until a round brings nothing new
        pending, done = list(local), []
        while pending:
            waiting = []
            for r in pending:
                try:
                    done.append((r, indicator_value(r, leaf)))
                    if np.isfinite(done[-1][1]):
                        values[(p["id"], r["name"])] = done[-1][1]
                except KeyError:
                    waiting.append(r)     # the processor has not what the indicator reads, or not yet
            if len(waiting) == len(pending):
                break
            pending = waiting
        order = {r["name"]: at for at, r in enumerate(local)}
        for r, value in sorted(done, key=lambda d: order[d[0]["name"]]):
            if np.isfinite(value):
                verdicts = judged(value, r["unit"], r.get("benchmarks") or "", benchmarks)
                category = "; ".join(j["category"] or j["label"] for j in verdicts)
                rows.append({"period": period, "processor": p["path"], "indicator": r["name"], "value": value,
                             "unit": r["unit"], "category": category,
                             "color": next((j["color"] for j in verdicts if j["color"]), ""),
                             "stakeholders": "; ".join(dict.fromkeys(j["stakeholders"] for j in verdicts if j["stakeholders"]))})
    matrices = []
    by_path = {p["path"]: p for p in processors}
    arrays = {"total": None, "internal": internal, "external": external}
    stated_ = store.read_table(directory, "matrices")
    for m in store.rows(stated_) if stated_ is not None else []:
        chosen = [by_path[path] for path in selected(m["selector"], list(by_path))]
        columns = [c for c in m["columns"].split(", ") if c] or \
            list(dict.fromkeys(name for p in chosen for name in own[p["id"]]))
        scoped, lines = arrays[m["scope"]], []
        for p in chosen:
            cells = []
            for c in columns:
                value, interface = values.get((p["id"], c)), own[p["id"]].get(c)
                if value is None and interface is not None and known[interface["var"]]:
                    value = float(x[interface["var"]] if scoped is None else scoped[interface["var"]])
                if value is None and interface is None and c in said[p["id"]]:
                    # Something said of the processor: a number when it is one, its words otherwise
                    try:
                        value = float(said[p["id"]][c])
                    except ValueError:
                        cells.append(said[p["id"]][c])
                        continue
                cells.append(value if value is not None and np.isfinite(value) else None)
            if any(c is not None for c in cells):
                lines.append({"processor": p["path"], "values": cells})
        matrices.append({"name": m["name"], "description": m["description"], "scope": m["scope"],
                         "period": period, "columns": columns, "rows": lines})
    return rows, matrices


class Space:
    """Arrays of the state: in memory, or files mapped into it when they are large."""

    def __init__(self, directory, n_vars):
        self.mapped = n_vars >= MAP_FROM
        self.directory = Path(tempfile.mkdtemp(prefix="work", dir=directory)) if self.mapped else None
        self.count = 0

    def array(self, n, dtype, fill=0):
        if not self.mapped or n == 0:
            return np.full(n, fill, dtype=dtype)
        self.count += 1
        a = np.memmap(self.directory / f"{self.count}.bin", dtype=dtype, mode="w+", shape=(n,))
        if fill:
            for lo in range(0, n, CHUNK):
                a[lo:lo + CHUNK] = fill
        return a

    def close(self):
        if self.directory:
            shutil.rmtree(self.directory, ignore_errors=True)


class Column:
    """Fed values of one interface, one per member, read from the store a slice at a time."""

    def __init__(self, column, factor):
        self.column, self.factor = column, factor

    def part(self, lo, hi):
        values = self.column.slice(lo, hi - lo).to_numpy(zero_copy_only=False)
        return np.asarray(values, dtype=float) * self.factor


def part(value, lo, hi):
    return value.part(lo, hi) if isinstance(value, Column) else value


class Row:
    """One definition over a population (a value per member), or one that sums a population.

    Linear: const + sum of coef * variable. Else "tree", an expression computed by value.
    """
    __slots__ = ("id", "target", "const", "terms", "rank", "partial", "tree", "factor", "needs",
                 "done", "left")

    def __init__(self, id_, target, rank, const=0.0, terms=(), partial=False, tree=None, factor=1.0, needs=()):
        self.id, self.target, self.rank, self.partial = id_, target, rank, partial
        self.const, self.terms, self.tree, self.factor, self.needs = const, list(terms), tree, factor, needs
        self.done, self.left = None, 1

    def reads(self):
        return self.needs if self.tree is not None else [ref for ref, _ in self.terms]


class Problem:
    """One scenario in one period: its definitions, and the state while they are worked."""

    def __init__(self, directory, parameters, scenario="base", period="", policy=None, space=None,
                 chunk=CHUNK, draws=None):
        self.directory = directory
        self.draws = draws            # one sample: how far each value with a spread is drawn
        self.parameters = parameters
        self.scenario, self.period = scenario, period
        self.policy = policy or Policy()
        meta = store.read_meta(directory)
        self.populations = store.rows(store.read_table(directory, "populations"))
        self.n_explicit = meta["counts"]["explicit_variables"]
        self.n_vars = meta["counts"]["variables"]
        self.space = space or Space(directory, 0)
        self.chunk = max(1, chunk)
        n = self.n_vars
        self.x = self.space.array(n, np.float64)
        self.known = self.space.array(n, bool)
        self.status = self.space.array(n, np.int8)
        self.setter = self.space.array(n, np.int32, -1)   # the definition that set the value
        self.partial = self.space.array(n, bool)          # a sum made of the parts known
        self.rank_of = []                                 # by definition
        # Definitions between explicit interfaces: rows of one sparse matrix
        self.e_rows, self.e_cols, self.e_coefs = [], [], []
        self.e_b, self.e_tgt, self.e_def, self.e_rank, self.e_partial = [], [], [], [], []
        self.e_quiet = []             # a definition used only when nothing else gave its variable
        self.pairs = {}               # such a definition -> the one that would give its source back
        self.sums = []                                               # explicit ones that are not
        self.member = defaultdict(lambda: defaultdict(list))        # population, interface: rows
        self.conflicts, self.dismissed = [], []
        self.late = self.released = self.n_partial = self.rounds = 0
        self.loops, self.loop_vars, self.loops_open = 0, 0, 0      # sets solved at once, their variables, sets left
        self.tried = set()                                          # sets that gave no single solution

    # -- reading the store -------------------------------------------------------

    def index(self, ref):
        """Variable numbers of a reference: one number, or one per member."""
        pop, idx = ref
        if pop == EXPLICIT:
            return idx
        p = self.populations[pop]
        return p["var_base"] + np.arange(p["size"], dtype=np.int64) * p["n_interfaces"] + idx

    def param(self, name):
        return self.parameters[name]

    def number(self, tree_text):
        """A coefficient that may only name parameters; 1 when absent."""
        if tree_text is None:
            return 1.0
        return float(ex.evaluate(json.loads(tree_text), lambda k, v: self.param(v)))

    def add_linear(self, def_id, target, affine, rank, partial=False, quiet=False):
        pop = target[0]
        if pop != EXPLICIT:
            if all(isinstance(c, Column) or np.isfinite(c) for c in [affine.const, *affine.terms.values()]):
                self.member[pop][target[1]].append(Row(def_id, target, rank, affine.const, affine.terms.items()))
            return
        const = float(np.sum(affine.const))
        if not np.isfinite(const):
            return
        terms = [(ref, float(c)) for ref, c in affine.terms.items() if np.isfinite(c)]
        if any(ref[0] != EXPLICIT for ref, _ in terms):
            self.sums.append(Row(def_id, target, rank, const, terms, partial))
            return
        row = len(self.e_tgt)
        self.e_rows += [row] * len(terms)
        self.e_cols += [ref[1] for ref, _ in terms]
        self.e_coefs += [c for _, c in terms]
        self.e_b.append(const)
        self.e_tgt.append(target[1])
        self.e_def.append(def_id)
        self.e_rank.append(rank)
        self.e_partial.append(partial)
        self.e_quiet.append(quiet)

    def add_expression(self, definition, rank):
        target = (definition["tgt_pop"], definition["tgt_idx"])
        tree = json.loads(definition["expr"])
        if self.draws is not None:
            tree = ex.drawn(tree, self.draws)
        pop = target[0]

        def leaf(k, v):
            if k == "param":
                return self.param(v)
            return ex.Affine({(EXPLICIT, v) if k == "var" else (pop, v): 1.0})
        try:
            affine = ex.Affine.of(ex.evaluate(tree, leaf)) * definition["factor"]
        except ex.NotAffine:
            needs = sorted({(EXPLICIT, v) if k == "var" else (pop, v)
                            for k, v in ex.leaves(tree) if k in ("var", "local")})
            row = Row(definition["id"], target, rank, tree=tree, factor=definition["factor"], needs=needs)
            (self.sums if pop == EXPLICIT else self.member[pop][target[1]]).append(row)
            return
        self.add_linear(definition["id"], target, affine, rank)

    def assemble(self):
        d = self.directory
        definitions = store.rows(store.read_table(d, "definitions"))
        feeds = store.rows(store.read_table(d, "feeds"))
        terms = defaultdict(list)
        for t in store.rows(store.read_table(d, "terms")):
            terms[t["def_id"]].append(t)
        self.n_definitions = len(definitions)
        self.rank_of = np.array(
            [self.policy.rank(r["origin"], r["rule"], r["observer"]) for r in definitions]
            + [self.policy.rank("observed", "", f["observer"]) for f in feeds], dtype=np.int32)
        for definition in definitions:
            if definition["period"] not in ("", self.period):
                continue          # it holds in another period
            rank = int(self.rank_of[definition["id"]])
            if definition["expr"] is not None:
                self.add_expression(definition, rank)
                continue
            affine, quiet = ex.Affine(), definition["rule"] == "reverse"
            try:
                for t in terms[definition["id"]]:
                    amount = self.number(t["coef"]) * t["factor"]
                    if quiet and not np.isfinite(amount):
                        raise ZeroDivisionError
                    affine = affine + (amount if t["src_pop"] == CONSTANT
                                       else ex.Affine({(t["src_pop"], t["src_idx"]): amount}))
            except ZeroDivisionError:
                if quiet:
                    continue      # nothing is carried: what arrives does not tell what leaves
                raise
            if quiet and definition.get("pair", -1) >= 0:
                self.pairs[definition["id"]] = definition["pair"]
            self.add_linear(definition["id"], (definition["tgt_pop"], definition["tgt_idx"]),
                            affine * definition["factor"], rank, definition["rule"] in SUMS, quiet)
        # Fed values: a column of numbers per interface, read from the store as it is worked
        fed_tables = {}
        for i, feed in enumerate(feeds):
            if feed["period"] not in ("", self.period):
                continue
            pop = feed["population_id"]
            if pop not in fed_tables:
                # Data asked with a parameter in its filter comes in one table per scenario
                fed_tables[pop] = store.read_table(d, f"fed_{pop}@{self.scenario}") \
                    or store.read_table(d, f"fed_{pop}")
            values = Column(fed_tables[pop].column(feed["column"]), feed["factor"])
            row = Row(self.n_definitions + i, (pop, feed["local"]), int(self.rank_of[self.n_definitions + i]))
            if feed["rel_local"] >= 0:
                row.terms = [((pop, feed["rel_local"]), values)]
            else:
                row.const = values
            self.member[pop][feed["local"]].append(row)
        self.finish()

    def finish(self):
        n_rows, shape = len(self.e_tgt), (len(self.e_tgt), self.n_explicit)
        entries = (np.asarray(self.e_coefs, dtype=float), (np.asarray(self.e_rows, dtype=np.int64),
                                                           np.asarray(self.e_cols, dtype=np.int64)))
        self.a = sp.csr_matrix(entries, shape=shape)
        self.reads = sp.csr_matrix((np.ones(len(self.e_rows), dtype=np.float32), entries[1]), shape=shape)
        self.e_b = np.asarray(self.e_b, dtype=float)
        self.e_tgt = np.asarray(self.e_tgt, dtype=np.int64)
        self.e_def = np.asarray(self.e_def, dtype=np.int32)
        self.e_rank = np.asarray(self.e_rank, dtype=np.int32)
        self.e_partial = np.asarray(self.e_partial, dtype=bool)
        self.e_quiet = np.asarray(self.e_quiet, dtype=bool)
        self.e_done = np.zeros(n_rows, dtype=bool)
        self.row_of = {int(d): i for i, d in enumerate(self.e_def)}
        for row in self.sums:
            row.done = False
        for pop, groups in self.member.items():
            size = self.populations[pop]["size"]
            for idx in groups:
                groups[idx].sort(key=lambda r: r.rank)       # stable: as written, within a rank
                for row in groups[idx]:
                    self.begin(row, size)
        over = [row for g in self.member.values() for rows in g.values() for row in rows]
        self.n_rows = n_rows + len(self.sums) + len(over)
        self.n_general = sum(row.tree is not None for row in [*self.sums, *over])

    def begin(self, row, size):
        """Which members a definition is still to give: all, but those with no fed value."""
        row.done = self.space.array(size, bool)
        row.left = size
        columns = [v for v in [row.const] + [c for _, c in row.terms] if isinstance(v, Column)]
        if columns:
            for lo, hi in self.chunks(size, 1):
                for c in columns:
                    row.done[lo:hi] |= ~np.isfinite(c.part(lo, hi))
                row.left -= int(row.done[lo:hi].sum())

    def chunks(self, size, n_interfaces):
        step = max(1, self.chunk // max(1, n_interfaces))
        return [(lo, min(size, lo + step)) for lo in range(0, size, step)]

    # -- working -----------------------------------------------------------------

    def apply(self, tgt, values, defs):
        """Values for variables, each from a definition. The first for a variable is taken."""
        fine = np.isfinite(values)
        if not fine.all():
            tgt, values, defs = tgt[fine], values[fine], defs[fine]
        if not len(tgt):
            return
        x, known, status = self.x, self.known, self.status
        compare = np.ones(len(tgt), dtype=bool)
        fresh = np.flatnonzero(~known[tgt])
        if len(fresh):
            first_tgt, first = np.unique(tgt[fresh], return_index=True)
            taken = fresh[first]
            x[first_tgt] = values[taken]
            self.setter[first_tgt] = defs[taken]
            known[first_tgt] = True
            status[first_tgt] = DETERMINED
            compare[taken] = False
        if not compare.any():
            return
        t, v, d = tgt[compare], values[compare], defs[compare]
        kept = x[t]
        differs = np.abs(v - kept) > TOLERANCE * np.maximum(1.0, np.abs(kept))
        same = t[~differs]
        status[same] = np.maximum(status[same], MULTIPLE)
        if differs.any():
            t, v, d, kept = t[differs], v[differs], d[differs], kept[differs]
            status[t] = CONFLICT
            self.dismissed.append((t.copy(), v.copy(), d.copy()))
            # A better one that came after its variable was let go with a worse one
            self.late += int((self.rank_of[d] < self.rank_of[self.setter[t]]).sum())
            for var, value, k, definition in zip(t, v, kept, d):
                if len(self.conflicts) >= MAX_CONFLICTS_LISTED:
                    break
                self.conflicts.append({"var": int(var), "definition": int(definition), "value": float(value),
                                       "kept": float(k), "kept_definition": int(self.setter[var])})

    def view(self, array, pop, idx, lo, hi):
        """One interface of the members lo..hi of a population: a stride over the state, no copy."""
        p = self.populations[pop]
        n, base = p["n_interfaces"], p["var_base"]
        return array[base + lo * n + idx: base + hi * n: n]

    def total(self, ref, coef=1.0):
        """(sum of the known values of a reference, how many are known, how many there are)."""
        pop, idx = ref
        if pop == EXPLICIT:
            return (coef * self.x[idx] if self.known[idx] else 0.0), int(self.known[idx]), 1
        p = self.populations[pop]
        total, found = 0.0, 0
        for lo, hi in self.chunks(p["size"], p["n_interfaces"]):
            known = self.view(self.known, pop, idx, lo, hi)
            total += float(np.sum(self.view(self.x, pop, idx, lo, hi), where=known))
            found += int(known.sum())
        return coef * total, found, p["size"]

    def sum_value(self, row):
        """An explicit definition that is not in the matrix: (value, parts known, parts)."""
        if row.tree is not None:
            if not all(self.known[v] for _, v in row.needs):
                return np.nan, 0, 1
            with np.errstate(all="ignore"):
                try:
                    value = float(ex.evaluate(row.tree, lambda k, v: self.param(v) if k == "param" else self.x[v]))
                except (ValueError, TypeError, ZeroDivisionError):
                    value = np.nan
            return value * row.factor, 1, 1
        value, found, parts = row.const, 0, 0
        for ref, coef in row.terms:
            if ref[0] == EXPLICIT and not self.known[ref[1]]:
                parts += 1
                continue          # no need to add up a population when this is missing
            amount, n_found, n = self.total(ref, coef)
            value, found, parts = value + amount, found + n_found, parts + n
        return value, found, parts

    def explicit_pass(self, release):
        """The explicit variables, all at once. "release": the best of what is ready, no waiting."""
        ne = self.n_explicit
        known = self.known[:ne]
        # A quiet definition is for a variable nothing else gave: once it has a value, it is let go
        self.e_done |= self.e_quiet & np.asarray(known)[self.e_tgt]
        ready = ~self.e_done & ((self.reads @ (~known).astype(np.float32)) == 0)
        valued = []
        for row in self.sums:
            if not row.done:
                value, found, parts = self.sum_value(row)
                if found == parts:
                    valued.append((row, value))
        # The best rank still to come for each variable: a worse one waits for it
        best = np.full(ne, WORST, dtype=np.int32)
        pending = ready if release else ~self.e_done
        np.minimum.at(best, self.e_tgt[pending], self.e_rank[pending])
        for row in (r for r, _ in valued) if release else (r for r in self.sums if not r.done):
            best[row.target[1]] = min(best[row.target[1]], row.rank)
        if release and self.policy.missing == "zero":
            # A sum that will be made of the parts known is still to come, too
            some = ~self.e_done & self.e_partial & ((self.reads @ np.asarray(known, dtype=np.float32)) > 0)
            np.minimum.at(best, self.e_tgt[some], self.e_rank[some])
            for row in self.sums:
                if not row.done and row.partial and self.sum_value(row)[1]:
                    best[row.target[1]] = min(best[row.target[1]], row.rank)
        fire = ready & ((self.e_rank <= best[self.e_tgt]) | known[self.e_tgt])
        progressed = False
        if fire.any():
            at = np.flatnonzero(fire)
            self.apply(self.e_tgt[at], self.a[at] @ np.asarray(self.x[:ne]) + self.e_b[at], self.e_def[at])
            self.e_done[at] = True
            progressed = True
            for i in at[self.e_quiet[at]]:
                # What it was read from is not then worked out again from what it gave
                back = self.row_of.get(self.pairs.get(int(self.e_def[i]), -1))
                if back is not None:
                    self.e_done[back] = True
        for row, value in valued:
            target = row.target[1]
            if row.rank <= best[target] or self.known[target]:
                self.apply(np.array([target]), np.array([value]), np.array([row.id], dtype=np.int32))
                row.done = True
                progressed = True
        return progressed

    def member_ready(self, row, pop, lo, hi):
        ready = ~row.done[lo:hi]
        for ref in row.reads():
            if ref[0] == EXPLICIT:
                if not self.known[ref[1]]:
                    return np.zeros(hi - lo, dtype=bool)
            else:
                ready &= self.view(self.known, pop, ref[1], lo, hi)
        return ready

    def member_values(self, row, pop, lo, hi):
        def of(ref):
            return self.x[ref[1]] if ref[0] == EXPLICIT else self.view(self.x, pop, ref[1], lo, hi)
        with np.errstate(all="ignore"):
            if row.tree is not None:
                def leaf(k, v):
                    return self.param(v) if k == "param" else of((EXPLICIT, v) if k == "var" else (pop, v))
                values = np.asarray(ex.evaluate(row.tree, leaf), dtype=float) * row.factor
            else:
                values = np.zeros(hi - lo) + part(row.const, lo, hi)
                for ref, coef in row.terms:
                    values = values + part(coef, lo, hi) * of(ref)
        return np.broadcast_to(values, (hi - lo,))

    def member_pass(self, pop, lo, hi, release):
        """The members lo..hi of a population, until nothing more is ready among them."""
        p = self.populations[pop]
        n, base = p["n_interfaces"], p["var_base"]
        progressed = False
        while True:
            moved = False
            for idx, rows in self.member[pop].items():
                known = self.view(self.known, pop, idx, lo, hi)
                blocked = np.zeros(hi - lo, dtype=bool)     # by a better rank still to come
                level, rank = np.zeros(hi - lo, dtype=bool), None
                for row in rows:
                    if not row.left:
                        continue
                    if row.rank != rank:
                        blocked, level, rank = blocked | level, np.zeros(hi - lo, dtype=bool), row.rank
                    ready = self.member_ready(row, pop, lo, hi)
                    fire = ready & (known | ~blocked)
                    level |= ready if release else ~row.done[lo:hi]
                    if fire.any():
                        m = np.flatnonzero(fire)
                        self.apply(base + (lo + m) * n + idx, self.member_values(row, pop, lo, hi)[m],
                                   np.full(len(m), row.id, dtype=np.int32))
                        row.done[lo:hi] |= fire
                        row.left -= len(m)
                        moved = True
            progressed = progressed or moved
            if release or not moved:
                return progressed

    def sweep(self, release=False):
        progressed = self.explicit_pass(release)
        for pop, groups in self.member.items():
            if not any(row.left for rows in groups.values() for row in rows):
                continue
            p = self.populations[pop]
            for lo, hi in self.chunks(p["size"], p["n_interfaces"]):
                progressed = self.member_pass(pop, lo, hi, release) or progressed
        return progressed

    def partial_sums(self):
        """Sums of parts with some part unknown, made of those known. Lower ones first."""
        ne = self.n_explicit
        known = np.asarray(self.known[:ne])
        some = ~self.e_done & self.e_partial & ((self.reads @ known.astype(np.float32)) > 0)
        sums = []
        for row in self.sums:
            if not row.done and row.partial:
                value, found, _ = self.sum_value(row)
                if found:
                    sums.append((row, value))
        if not some.any() and not sums:
            return False
        # A sum that reads the target of another such sum waits for it
        waiting = np.zeros(ne, dtype=bool)
        waiting[self.e_tgt[some]] = True
        for row, _ in sums:
            waiting[row.target[1]] = True
        waiting &= ~known
        # And one that reads a sum that will follow from those waits too, however far up: a whole is
        # not made of the parts known while one of its parts is still to come from its own parts
        later = ~self.e_done & self.e_partial & ~known[self.e_tgt]
        while True:
            reached = later & ((self.reads @ waiting.astype(np.float32)) > 0)
            more = np.zeros(ne, dtype=bool)
            more[self.e_tgt[reached]] = True
            more &= ~waiting & ~known
            if not more.any():
                break
            waiting |= more
        first = some & ((self.reads @ waiting.astype(np.float32)) == 0)
        first_sums = [(row, value) for row, value in sums
                      if not any(ref[0] == EXPLICIT and waiting[ref[1]] for ref, _ in row.terms)]
        if not first.any() and not first_sums:
            first, first_sums = some, sums
        at = np.flatnonzero(first)
        targets = np.concatenate([self.e_tgt[at], [row.target[1] for row, _ in first_sums]]).astype(np.int64)
        values = np.concatenate([self.a[at] @ np.asarray(self.x[:ne]) + self.e_b[at],
                                 [value for _, value in first_sums]])
        new = targets[~self.known[targets]]
        self.apply(targets, values, np.concatenate([self.e_def[at], [row.id for row, _ in first_sums]]).astype(np.int32))
        self.partial[new] = True
        self.n_partial += len(np.unique(new))
        self.e_done[at] = True
        for row, _ in first_sums:
            row.done = True
        return True

    def solve_loops(self):
        """Variables that depend on one another, solved at once. Returns whether any set was solved."""
        ne = self.n_explicit
        known = np.asarray(self.known[:ne])
        # One equation for each unknown variable: the best ranked definition still to be used. A quiet
        # one (what arrives, told back to who gave it) repeats another backwards and is not an equation
        pending = np.flatnonzero(~self.e_done & ~self.e_quiet & ~known[self.e_tgt])
        if not len(pending):
            return False
        order = pending[np.lexsort((pending, self.e_rank[pending]))]
        targets, first = np.unique(self.e_tgt[order], return_index=True)
        rows = order[first]
        row_of = dict(zip(targets.tolist(), rows.tolist()))
        # Which unknown variables each of them reads
        a = self.a[rows].tocsr()
        at = {int(t): i for i, t in enumerate(targets)}
        heads, tails, outside = [], [], np.zeros(len(targets), dtype=bool)
        for i in range(len(targets)):
            for col in a.indices[a.indptr[i]:a.indptr[i + 1]]:
                if known[col]:
                    continue
                if int(col) in at:
                    heads.append(i)
                    tails.append(at[int(col)])
                else:
                    outside[i] = True        # it needs a variable nothing here gives
        if not heads:
            return False
        graph = sp.csr_matrix((np.ones(len(heads), dtype=np.int8), (heads, tails)), shape=(len(targets),) * 2)
        n_sets, label = sp.csgraph.connected_components(graph, directed=True, connection="strong")
        size = np.bincount(label, minlength=n_sets)
        looped = set((np.asarray(heads)[np.asarray(heads) == np.asarray(tails)]).tolist())   # one that reads itself
        solved = False
        for one in range(n_sets):
            members = np.flatnonzero(label == one)
            if size[one] < 2 and not (set(members.tolist()) & looped):
                continue
            inside = set(members.tolist())
            # Closed: all it needs is known, or within it
            reads_out = outside[members].any() or any(
                tails[k] not in inside for k in range(len(heads)) if heads[k] in inside)
            key = tuple(int(targets[m]) for m in members)
            if reads_out or key in self.tried:
                continue
            block = a[members].toarray()
            cols = np.array([int(targets[m]) for m in members])
            left = np.eye(len(members)) - block[:, cols]
            rest = block.copy()
            rest[:, cols] = 0.0
            x = np.where(known, np.asarray(self.x[:ne]), 0.0)
            right = rest @ x + self.e_b[rows[members]]
            with np.errstate(all="ignore"):
                try:
                    if np.linalg.matrix_rank(left) < len(members):
                        raise np.linalg.LinAlgError
                    values = np.linalg.solve(left, right)
                except np.linalg.LinAlgError:
                    values = None
            if values is None or not np.isfinite(values).all():
                self.tried.add(key)
                self.loops_open += 1
                continue
            self.apply(cols.astype(np.int64), values, self.e_def[rows[members]])
            self.e_done[rows[members]] = True
            self.loops += 1
            self.loop_vars += len(members)
            solved = True
        return solved

    def run(self):
        while True:
            if self.sweep():
                pass
            elif self.sweep(release=True):
                self.released += 1
            elif self.solve_loops():
                pass
            elif not (self.policy.missing == "zero" and self.partial_sums()):
                break
            self.rounds += 1

    def where(self):
        """Where what the system needs sits: inside it, or in processors outside it.

        A processor is outside when its scope is external (a boundary processor is). An amount
        stated or computed at a processor sits where that processor does; an amount that is the
        sum of parts sits where its parts do, part by part. So a society that buys what it
        eats shows the land and the water of its food as external: needed all the same.

        Inside and outside are said from a system. A model may hold several systems, and each
        sees the others as outside: what sits in the processors of another system is external
        to this one, as what sits in its own external processors is. So the table is told once
        for each system when there are several ("system"), and once for all when there is one.

        Returns (internal and external of every explicit variable, the same added up by
        carrier, role, direction and unit over the processors that are not sums of others).
        What sits at sources and sinks is added up apart ("at"): it is what is taken from
        nature and given to it, here and elsewhere.
        """
        d = self.directory
        processors = {p["id"]: p for p in store.rows(store.read_table(d, "processors"))}
        interfaces = store.rows(store.read_table(d, "interfaces"))
        definitions = {r["id"]: r for r in store.rows(store.read_table(d, "definitions"))}
        terms = defaultdict(list)
        for t in store.rows(store.read_table(d, "terms")):
            terms[t["def_id"]].append(t)
        by_var = {i["var"]: i for i in interfaces if i["var"] >= 0}

        def outside(side):
            return side in ("external", "externalenvironment")

        def scope(row):
            return row.get("system", ""), outside(row.get("side", "local"))

        def end(interface):
            """Whether an interface is where the account ends: taken from nature, or given to it."""
            p = processors[interface["processor_id"]]
            if not p.get("nature"):
                return ""
            return "sink" if interface["direction"] == "in" else "source"

        def taken(var):
            definition = definitions.get(int(self.setter[var]))
            return definition["rule"] if definition is not None else ""
        memo = {}

        def split(var, open_=()):
            if var in memo:
                return memo[var]
            if not self.known[var]:
                return 0.0, 0.0
            value = float(self.x[var])
            # What a processor states or computes of its own is internal to it. Of a sum of parts,
            # a part of the same scope adds what is internal and external to it; a part of another
            # scope (another system, or the external scope of this one) is external whole.
            found = (value, 0.0)
            if taken(var) == "part_sum" and var not in open_:
                definition = definitions[int(self.setter[var])]
                whole = scope(processors[by_var[var]["processor_id"]])
                inside, out = 0.0, 0.0
                for t in terms[definition["id"]]:
                    amount = self.number(t["coef"]) * t["factor"] * definition["factor"]
                    if t["src_pop"] == EXPLICIT:
                        part = t["src_idx"]
                        if scope(processors[by_var[part]["processor_id"]]) == whole:
                            a, b = split(part, open_ + (var,))
                        else:
                            a, b = 0.0, (float(self.x[part]) if self.known[part] else 0.0)
                    else:
                        total = self.total((t["src_pop"], t["src_idx"]))[0]
                        a, b = (total, 0.0) if scope(self.populations[t["src_pop"]]) == whole else (0.0, total)
                    inside, out = inside + amount * a, out + amount * b
                found = (inside, out)
            memo[var] = found
            return found
        internal, external = np.full(self.n_explicit, np.nan), np.full(self.n_explicit, np.nan)
        added = defaultdict(lambda: [0.0, 0.0])
        systems = sorted({p.get("system") or "" for p in processors.values() if not p.get("archetype")}
                         | {p.get("system") or "" for p in self.populations})
        systems = systems if len(systems) > 1 else [None]         # one system, or none named: one account

        def add(key, of, side, amount):
            for system in systems:
                beyond = outside(side) or (system is not None and (of or "") != system)
                added[(system or "", *key)][1 if beyond else 0] += amount
        for var, interface in by_var.items():
            if not self.known[var]:
                continue
            internal[var], external[var] = split(var)
            if taken(var) not in SUMS:            # not a sum of others: counted once
                key = (interface["carrier"], interface["role"], interface["direction"], interface["unit"],
                       end(interface))
                # By where the processor is, seen from each system of the model
                owner = processors[interface["processor_id"]]
                add(key, owner.get("system"), owner["side"], float(self.x[var]))
        summed = {(r["tgt_pop"], r["tgt_idx"]) for r in definitions.values() if r["rule"] in SUMS}
        by_processor = defaultdict(list)
        for i in interfaces:
            by_processor[i["processor_id"]].append(i)
        for p in self.populations:
            for interface in by_processor[p["archetype_id"]]:
                if (p["id"], interface["local"]) in summed:
                    continue
                total, known, _ = self.total((p["id"], interface["local"]))
                if known:
                    key = (interface["carrier"], interface["role"], interface["direction"], interface["unit"],
                           end(interface))
                    add(key, p.get("system"), p.get("side", "local"), total)
        table = [{"system": s, "carrier": c, "role": r, "direction": dr, "unit": u, "at": at, "internal": float(a),
                  "external": float(b), "share": float(b / (a + b)) if a + b else None}
                 for (s, c, r, dr, u, at), (a, b) in sorted(added.items())]
        return internal, external, table

    def alarms(self, limits, leaf):
        """The limits a value went beyond. Limits are soft: they are looked at when all is solved,
        and change nothing of it. Returns (alarms, the limits that could be checked)."""
        found, checked = [], []
        for r in limits:
            if r["period"] not in ("", self.period):
                continue
            with np.errstate(all="ignore"):
                try:
                    limit = float(ex.evaluate(json.loads(r["expr"]), leaf)) * r["factor"]
                except (ValueError, TypeError, ZeroDivisionError):
                    limit = np.nan
            if not np.isfinite(limit):
                continue
            beyond = {"<=": lambda v: v > limit, "<": lambda v: v >= limit,
                      ">": lambda v: v <= limit}.get(r["op"], lambda v: v < limit)
            pop, idx = r["tgt_pop"], r["tgt_idx"]
            if pop == EXPLICIT:
                if not self.known[idx]:
                    continue
                checked.append(r["id"])
                worst, members = float(self.x[idx]), int(beyond(self.x[idx]))
            else:
                p = self.populations[pop]
                members, worst, known_any = 0, None, False
                for lo, hi in self.chunks(p["size"], p["n_interfaces"]):
                    known = self.view(self.known, pop, idx, lo, hi)
                    values = self.view(self.x, pop, idx, lo, hi)[known]
                    known_any = known_any or bool(known.any())
                    over = values[beyond(values)]
                    members += len(over)
                    if len(over):
                        extreme = float(over.max() if r["op"][0] == "<" else over.min())
                        worst = extreme if worst is None else (max if r["op"][0] == "<" else min)(worst, extreme)
                if known_any:
                    checked.append(r["id"])
            if members:
                found.append({"id": r["id"], "period": self.period, "interface": r["interface"], "op": r["op"], "limit": limit,
                              "value": worst, "unit": r["unit"], "ratio": worst / limit if limit else None,
                              "members": members if pop != EXPLICIT else None, "text": r["text"],
                              "description": r["description"], "line": r["line"], "file": r["file"]})
        return found, checked

    def outside(self, validity):
        """What falls outside where the model says it holds: a size out of its range, a period out of
        its years. Nothing was held back for it. Returns (what is outside, how many could be checked)."""
        sizes = [r for r in validity if r["kind"] == "size"]
        raised, looked = self.alarms(sizes, lambda k, v: np.nan)
        of = {r["id"]: r for r in sizes}
        found = [{"period": self.period, "kind": "size", "where": of[a["id"]]["where"], "interface": a["interface"],
                  "value": a["value"], "holds": f"{a['op']} {a['limit']:g}", "unit": a["unit"], "members": a["members"],
                  "text": a["text"], "description": a["description"], "line": a["line"], "file": a["file"]}
                 for a in raised]
        checked = len(looked)
        for r in validity:
            if r["kind"] != "years" or not self.period or not r["periods"]:
                continue
            checked += 1
            if self.period not in r["periods"].split(", "):
                found.append({"period": self.period, "kind": "years", "where": r["where"], "interface": "",
                              "value": None, "holds": r["text"].split('"')[0].replace("valid at", "").strip(), "unit": "",
                              "members": None, "text": r["text"], "description": r["description"],
                              "line": r["line"], "file": r["file"]})
        return found, checked

    def exchanges(self, rows):
        """What each exchange carries in this period, and the share that is of each end."""
        found, carried = [], defaultdict(float)
        for e in rows:
            if e["period"] and self.period not in e["period"].split(", "):
                continue
            provider, receiver = (e["provider_pop"], e["provider_idx"]), (e["receiver_pop"], e["receiver_idx"])
            gives, takes = [v if n else np.nan for v, n, _ in (self.total(provider), self.total(receiver))]
            weight = self.number(e["coef"])
            e = {**e, "factor": e["factor"] * self.number(e.get("scale"))}      # across units and carriers
            # In the unit of the provider
            amount = {"share": weight * gives, "origin": weight * takes / e["factor"],
                      "amount": weight * e["amount_factor"] / e["factor"], "rest": None}[e["kind"]]
            if amount is not None:
                carried[provider] += amount
            found.append([e, provider, gives, takes, amount])
        out = defaultdict(list)
        for e, provider, gives, takes, amount in found:
            if amount is None:          # the rest: what the other exchanges of the provider leave
                amount = gives - carried[provider]
            with np.errstate(all="ignore"):
                values = {"exchange": e["id"], "amount": amount * e["factor"], "provider_value": gives,
                          "receiver_value": takes, "share": np.float64(amount) / gives,
                          "origin": np.float64(amount * e["factor"]) / takes}
            for key, value in values.items():
                out[key].append(value)
        return out


def _json_value(value):
    if isinstance(value, (str, bool)):
        return value
    return float(value) if np.isfinite(value) else None


RESULT = pa.schema([
    ("period", pa.dictionary(pa.int32(), pa.string())), ("scope", pa.dictionary(pa.int8(), pa.string())),
    ("resolution", pa.dictionary(pa.int8(), pa.string())), ("var", pa.int64()), ("value", pa.float64()),
    ("status", pa.int8()), ("definition", pa.int32()), ("partial", pa.bool_())])


SCOPES = ["total", "internal", "external"]


def unmet(commitments, scenario, period, asked, leaf):
    """What is asked of an exchange against what its ends can count on. "asked" is what each exchange
    carries as solved, by its id, in the unit of the receiver. Nothing is held back: this tells what is
    asked beyond the ceiling, under the floor, or of an exchange that is cut in this scenario."""
    found = []
    for c in commitments:
        amounts = [asked[int(i)] for i in c["exchanges"].split(", ") if i and int(i) in asked]
        amounts = [a for a in amounts if a == a]
        if not amounts:
            continue
        amount = float(sum(amounts))
        ends = {}
        for end in ("least", "most"):
            with np.errstate(all="ignore"):
                try:
                    ends[end] = float(ex.evaluate(json.loads(c[end]), leaf)) * c["factor"] if c[end] else None
                except (ValueError, TypeError, ZeroDivisionError):
                    ends[end] = None
            if ends[end] is not None and not np.isfinite(ends[end]):
                ends[end] = None
        cut = scenario in c["cuts"].split(", ")
        most = 0.0 if cut else ends["most"]
        short = amount - most if most is not None and amount > most + TOLERANCE * max(1.0, abs(most)) else 0.0
        idle = ends["least"] - amount if not cut and ends["least"] is not None and \
            amount < ends["least"] - TOLERANCE * max(1.0, abs(ends["least"])) else 0.0
        if short or idle:
            found.append({"period": period, "exchange": c["exchange"], "asked": amount, "least": None if cut else ends["least"],
                          "most": most, "unit": c["unit"], "short": short, "idle": idle, "cut": cut,
                          "share": short / amount if amount else None, "note": c["note"], "text": c["text"],
                          "line": c["line"], "file": c["file"]})
    return found


def _in_words(directory):
    """What the model says that no number carries: its framing, the stakeholders not heard, the objections."""
    def rows(name):
        table = store.read_table(directory, name)
        return store.rows(table) if table is not None else []
    return {"framing": [{"question": f["question"], "by": f["author"], "for": f["stakeholders"],
                         "left_out": json.loads(f["left_out"] or "[]"), "after": f.get("after") or "",
                         "after_why": f.get("after_why") or "", "file": f["file"], "line": f["line"]}
                        for f in rows("framing")],
            "absent": [{"stakeholder": s["name"], "description": s["description"], "why": s.get("why") or ""}
                       for s in rows("stakeholders") if s.get("absent")],
            "objections": [{"name": o["name"], "stakeholders": o["stakeholders"], "to": o["subject"], "words": o["words"],
                            "from": o["origin"], "file": o["file"], "line": o["line"]} for o in rows("objections")]}


def _edge(v, fell, ranges):
    """What a judgement rests on: the nearest threshold of its benchmark, how far the value is from it
    (as a share of the value: -0.04 is 4% lower), and the category on the other side. None when the
    range it fell in has no end that can be reached."""
    best = None
    for end, side in ((fell["low"], "low"), (fell["high"], "high")):
        if not np.isfinite(end) or not v:
            continue
        # A value that sits on the threshold is in the range: it leaves it by going on past that end
        change = (end - v) / abs(v) or (1e-12 if side == "high" else -1e-12)
        if best is None or abs(change) < abs(best["change"]):
            other = next((r for r in ranges if r is not fell and r["high" if side == "low" else "low"] == end), None)
            best = {"threshold": end, "unit": fell["unit"], "change": change,
                    "turns": (other["category"] if other else "outside every range"),
                    "color": (other.get("color") or "") if other else ""}
    return best


def judged(value, unit, names, benchmarks):
    """The category an indicator falls in, in each of the benchmarks it is judged against."""
    found = []
    for name in [n for n in names.split(", ") if n]:
        for r in benchmarks.get(name, []):
            factor = units.factor(unit, r["unit"]) if unit and r["unit"] else 1.0
            v = value * (factor if factor is not None else 1.0)
            if (v > r["low"] or (v == r["low"] and r["left"] == "[")) and \
                    (v < r["high"] or (v == r["high"] and r["right"] == "]")):
                found.append({"benchmark": name, "group": r["group"], "category": r["category"], "label": r["label"],
                              "color": r.get("color") or "", "stakeholders": r.get("stakeholders") or "",
                              "because": r.get("because") or "", "origin": r.get("origin") or "",
                              "edge": _edge(v, r, benchmarks[name])})
                break
        else:
            found.append({"benchmark": name, "group": benchmarks[name][0]["group"] if benchmarks.get(name) else "",
                          "category": "", "label": "outside every range", "color": "",
                          "stakeholders": benchmarks[name][0].get("stakeholders") or "" if benchmarks.get(name) else ""})
    return found


def _batch(periods, at, resolution, var, value, status, definition, partial, scope=0):
    n = len(var)
    return pa.record_batch([
        pa.DictionaryArray.from_arrays(pa.array(np.full(n, at, dtype=np.int32)), pa.array(periods, pa.string())),
        pa.DictionaryArray.from_arrays(pa.array(np.full(n, scope, dtype=np.int8)), pa.array(SCOPES)),
        pa.DictionaryArray.from_arrays(pa.array(np.asarray(resolution, dtype=np.int8)), pa.array(RESOLUTION)),
        pa.array(var, pa.int64()), pa.array(value, pa.float64()), pa.array(status, pa.int8()),
        pa.array(definition, pa.int32()), pa.array(partial, pa.bool_())], schema=RESULT)


SHAPES = {"normal": lambda rng, n: rng.standard_normal(n),
          "uniform": lambda rng, n: rng.uniform(-1.0, 1.0, n),
          "triangular": lambda rng, n: rng.triangular(-1.0, 0.0, 1.0, n)}
LOW, HIGH = 5, 95                    # the percentiles a range is told by


def indicator_value(row, leaf):
    with np.errstate(all="ignore"):
        try:
            return float(ex.evaluate(json.loads(row["expr"]), leaf))
        except (ValueError, TypeError, ZeroDivisionError):
            return np.nan


def told(values):
    """Samples (one row each) to what is told of them: count, mean, deviation, low, median, high."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        low, median, high = np.nanpercentile(values, [LOW, 50, HIGH], axis=0)
        return (np.isfinite(values).sum(axis=0), np.nanmean(values, axis=0), np.nanstd(values, axis=0),
                low, median, high)


def sample(directory, scenario, overrides, periods, policy, chunk, samples, seed, indicator_rows,
           limit_rows, benchmarks):
    """Solve again with every value that has a spread drawn from it, as many times as asked.

    Returns None when the model writes no spread; else what the samples say of the explicit
    variables (a table), of the indicators and of the limits.
    """
    spreads = store.rows(store.read_table(directory, "spreads"))
    if not spreads or samples < 1:
        return None
    rng = np.random.default_rng(seed)
    draws = np.column_stack([SHAPES[s["shape"]](rng, samples) for s in spreads])
    meta = store.read_meta(directory)
    ne, n_vars = meta["counts"]["explicit_variables"], meta["counts"]["variables"]
    parameter_rows = store.rows(store.read_table(directory, "parameters"))
    values = np.full((len(periods), samples, ne), np.nan)
    indicated = np.full((len(periods), samples, len(indicator_rows)), np.nan)
    beyond, checked = defaultdict(int), defaultdict(int)
    for k in range(samples):
        parameters = ex.parameter_values(parameter_rows, overrides, draws[k])
        for at, period in enumerate(periods):
            space = Space(directory / "results", n_vars)
            try:
                problem = Problem(directory, parameters, scenario, period, policy, space, chunk, draws[k])
                problem.assemble()
                problem.run()
                x, known = problem.x, problem.known
                values[at, k] = np.where(known[:ne], x[:ne], np.nan)

                def leaf(kind, v):
                    return parameters[v] if kind == "param" else (x[v] if known[v] else np.nan)
                indicated[at, k] = [indicator_value(row, leaf) for row in indicator_rows]
                raised, looked = problem.alarms(limit_rows, leaf)
                for id_ in looked:
                    checked[period, id_] += 1
                for alarm in raised:
                    beyond[period, alarm["id"]] += 1
                del problem, x, known
            finally:
                space.close()
    columns = defaultdict(list)
    indicators, by_limit = {}, {}
    for at, period in enumerate(periods):
        n, mean, sd, low, median, high = told(values[at])
        some = n > 0
        columns["period"].append(np.full(int(some.sum()), at, dtype=np.int32))
        columns["var"].append(np.flatnonzero(some).astype(np.int64))
        for name, column in (("samples", n), ("mean", mean), ("sd", sd), ("low", low), ("median", median),
                             ("high", high)):
            columns[name].append(column[some])
        n, mean, sd, low, median, high = told(indicated[at])
        for i, row in enumerate(indicator_rows):
            if not n[i]:
                continue
            # The share of the samples that falls in each category of each benchmark
            fell = defaultdict(int)
            for v in indicated[at, :, i][np.isfinite(indicated[at, :, i])]:
                for j in judged(float(v), row["unit"], row.get("benchmarks") or "", benchmarks):
                    fell[j["benchmark"], j["category"], j["label"]] += 1
            indicators[period, row["name"]] = {
                "samples": int(n[i]), "mean": float(mean[i]), "sd": float(sd[i]), "low": float(low[i]),
                "median": float(median[i]), "high": float(high[i]),
                "categories": [{"benchmark": b, "category": c, "label": label, "share": count / int(n[i])}
                               for (b, c, label), count in sorted(fell.items())]}
    for key, count in checked.items():
        by_limit[key] = beyond[key] / count
    table = {"period": pa.DictionaryArray.from_arrays(pa.array(np.concatenate(columns["period"]), pa.int32()),
                                                      pa.array(periods, pa.string())),
             "var": pa.array(np.concatenate(columns["var"]), pa.int64()),
             "samples": pa.array(np.concatenate(columns["samples"]), pa.int32()),
             **{k: pa.array(np.concatenate(columns[k]), pa.float64()) for k in ("mean", "sd", "low", "median", "high")}}
    return {"table": table, "indicators": indicators, "limits": by_limit, "spreads": len(spreads)}


def vary(directory, variation, scenario="base", policy=None, chunk=CHUNK):
    """Solve every case of a variation, on top of a scenario; write what each case gives."""
    directory = Path(directory)
    policy = policy or stated(directory, scenario)
    started = time.time()
    meta = store.read_meta(directory)
    declared = {v["name"]: v for v in meta.get("variations", [])}
    if variation not in declared:
        raise ValueError(f"The model has no variation '{variation}'")
    periods = meta.get("periods") or [""]
    ne, n_vars = meta["counts"]["explicit_variables"], meta["counts"]["variables"]
    overrides = {s["parameter"]: s["expr"] for s in store.rows(store.read_table(directory, "scenarios"))
                 if s["scenario"] == scenario}
    parameter_rows = store.rows(store.read_table(directory, "parameters"))
    indicator_rows = [r for r in store.rows(store.read_table(directory, "indicators")) if not r.get("local")]
    limit_rows = store.rows(store.read_table(directory, "limits"))
    benchmarks = defaultdict(list)
    for r in store.rows(store.read_table(directory, "benchmarks")):
        benchmarks[r["benchmark"]].append(r)
    settings, names = defaultdict(dict), {}
    for r in store.rows(store.read_table(directory, "cases")):
        if r["variation"] == variation:
            settings[r["at"]][r["parameter"]] = r["expr"]
            names[r["at"]] = r["case"]
    results = directory / "results"
    results.mkdir(exist_ok=True)
    cases, columns = [], defaultdict(list)
    for at in sorted(names):
        parameters = ex.parameter_values(parameter_rows, {**overrides, **settings[at]})
        case = {"case": names[at], "parameters": {p: _json_value(parameters[p]) for p in declared[variation]["parameters"]},
                "indicators": [], "alarms": [], "undetermined": 0}
        for n, period in enumerate(periods):
            space = Space(results, n_vars)
            try:
                problem = Problem(directory, parameters, scenario, period, policy, space, chunk)
                problem.assemble()
                problem.run()
                x, known = problem.x, problem.known

                def leaf(kind, v):
                    return parameters[v] if kind == "param" else (x[v] if known[v] else np.nan)
                for row in indicator_rows:
                    value = indicator_value(row, leaf)
                    fine = bool(np.isfinite(value))
                    case["indicators"].append({
                        "name": row["name"], "period": period, "value": value if fine else None, "unit": row["unit"],
                        "benchmarks": judged(value, row["unit"], row.get("benchmarks") or "", benchmarks) if fine else []})
                case["alarms"] += problem.alarms(limit_rows, leaf)[0]
                case["undetermined"] += int((np.asarray(problem.status) == UNDETERMINED).sum())
                columns["case"].append(np.full(ne, at, dtype=np.int32))
                columns["period"].append(np.full(ne, n, dtype=np.int32))
                columns["var"].append(np.arange(ne, dtype=np.int64))
                columns["value"].append(np.where(known[:ne], x[:ne], np.nan))
                del problem, x, known
            finally:
                space.close()
        cases.append(case)
    ordered = [names[at] for at in sorted(names)]
    joined = {k: np.concatenate(v) if v else np.array([]) for k, v in columns.items()}
    store.write_table(results, f"{scenario}@{variation}", {
        "case": pa.DictionaryArray.from_arrays(pa.array(joined.get("case", []), pa.int32()), pa.array(ordered, pa.string())),
        "period": pa.DictionaryArray.from_arrays(pa.array(joined.get("period", []), pa.int32()),
                                                 pa.array(periods, pa.string())),
        "var": pa.array(joined.get("var", []), pa.int64()), "value": pa.array(joined.get("value", []), pa.float64())})
    summary = {"variation": variation, "scenario": scenario, "periods": periods, "policy": policy.as_dict(),
               "parameters": declared[variation]["parameters"], "cases": cases,
               "beyond": sum(1 for c in cases if c["alarms"]), "seconds": round(time.time() - started, 3)}
    store.write_json(results / f"{scenario}@{variation}.json", summary)
    return summary


def solve(directory, scenario="base", policy=None, chunk=CHUNK, samples=0, seed=1):
    """Solve one scenario of a build; write its result files; return the summary."""
    directory = Path(directory)
    policy = policy or stated(directory, scenario)
    started = time.time()
    overrides = {s["parameter"]: s["expr"] for s in store.rows(store.read_table(directory, "scenarios"))
                 if s["scenario"] == scenario}
    parameters = ex.parameter_values(store.rows(store.read_table(directory, "parameters")), overrides)
    periods = store.read_meta(directory).get("periods") or [""]
    indicator_rows = [r for r in store.rows(store.read_table(directory, "indicators")) if not r.get("local")]
    exchange_rows = store.rows(store.read_table(directory, "exchanges"))
    benchmarks = defaultdict(list)
    for r in store.rows(store.read_table(directory, "benchmarks")):
        benchmarks[r["benchmark"]].append(r)
    limit_rows = store.rows(store.read_table(directory, "limits"))
    stated_commitments = store.read_table(directory, "commitments")
    commitment_rows = store.rows(stated_commitments) if stated_commitments is not None else []
    not_met = []
    stated_validity = store.read_table(directory, "validity")
    validity_rows = store.rows(stated_validity) if stated_validity is not None else []
    outside, in_scope = [], 0
    indicators, conflicts, carried, where, alarms, checked = [], [], defaultdict(list), [], [], 0
    stated_claims = store.read_table(directory, "claims")
    claim_rows, claims = (store.rows(stated_claims) if stated_claims is not None else []), []
    local_rows, matrices = [], []
    counts = np.zeros(4, dtype=np.int64)
    rounds = n_rows = n_general = n_dismissed = late = released = partial = 0
    loops = loop_vars = loops_open = 0
    results = directory / "results"
    results.mkdir(exist_ok=True)
    # The keys are those of any solver of this store: period, scope, resolution, variable
    with pa.OSFile(str(results / f"{scenario}.arrow.tmp"), "wb") as sink, pa.ipc.new_file(sink, RESULT) as writer:
        # Each period is a problem of its own: the definitions that hold always, with those of the period
        for at, period in enumerate(periods):
            space = Space(results, store.read_meta(directory)["counts"]["variables"])
            try:
                problem = Problem(directory, parameters, scenario, period, policy, space, chunk)
                problem.assemble()
                problem.run()
                x, known, status = problem.x, problem.known, problem.status

                def indicator_leaf(k, v):
                    return parameters[v] if k == "param" else (x[v] if known[v] else np.nan)
                raised, looked = problem.alarms(limit_rows, indicator_leaf)
                alarms += raised[:MAX_CONFLICTS_LISTED - len(alarms)]
                checked += len(looked)
                beyond_scope, looked = problem.outside(validity_rows)
                outside += beyond_scope[:MAX_CONFLICTS_LISTED - len(outside)]
                in_scope += looked
                told = {}
                for row in indicator_rows:
                    value = indicator_value(row, indicator_leaf)
                    told[row["name"]] = value
                    indicators.append({"name": row["name"], "period": period,
                                       "measure": bool(row.get("measure")),
                                       "value": value if np.isfinite(value) else None, "unit": row["unit"],
                                       "benchmarks": judged(value, row["unit"], row.get("benchmarks") or "", benchmarks)
                                       if np.isfinite(value) else [],
                                       "text": row["text"], "description": row["description"]})
                # What is claimed, against what came out: it holds, it does not, or it cannot be told
                for c in claim_rows:
                    if c["period"] not in ("", period):
                        continue
                    value = told.get(c["subject"], np.nan)
                    with np.errstate(all="ignore"):
                        try:
                            target = float(ex.evaluate(json.loads(c["expr"]), indicator_leaf)) * c["factor"]
                        except (ValueError, TypeError, ZeroDivisionError):
                            target = np.nan
                    if not (np.isfinite(value) and np.isfinite(target)):
                        verdict = "cannot be told"
                    else:
                        near = abs(value - target) <= TOLERANCE * max(1.0, abs(target))
                        verdict = "holds" if near or (c["op"] == "<=" and value < target) or (
                            c["op"] == ">=" and value > target) else "does not hold"
                    claims.append({"name": c["name"], "period": period, "words": c["words"],
                                   "stakeholders": c["stakeholders"], "subject": c["subject"], "op": c["op"],
                                   "because": c.get("because") or "", "origin": c.get("origin") or "",
                                   "value": value if np.isfinite(value) else None,
                                   "target": target / c["factor"] if np.isfinite(target) and c["factor"] else None,
                                   "unit": c["unit"], "verdict": verdict, "text": c["text"],
                                   # How far the value is from where the claim turns, as a share of the value
                                   "change": (target - value) / abs(value)
                                   if np.isfinite(value) and np.isfinite(target) and value else None})
                told = problem.exchanges(exchange_rows)
                for key, values in told.items():
                    carried[key] += values
                if commitment_rows:
                    not_met += unmet(commitment_rows, scenario, period,
                                     dict(zip(told.get("exchange", []), told.get("amount", []))), indicator_leaf)
                carried["period"] += [at] * (len(carried["exchange"]) - len(carried["period"]))
                # One row per variable, a chunk at a time, then one per value that was dismissed
                for lo in range(0, problem.n_vars, problem.chunk):
                    hi = min(problem.n_vars, lo + problem.chunk)
                    state = np.asarray(status[lo:hi])
                    writer.write_batch(_batch(
                        periods, at, np.where(state == CONFLICT, 1, 0), np.arange(lo, hi, dtype=np.int64),
                        np.where(known[lo:hi], x[lo:hi], np.nan), state, problem.setter[lo:hi],
                        problem.partial[lo:hi]))
                    counts += np.bincount(state, minlength=4)
                # Where each amount sits, for the variables written one by one
                internal, external, table = problem.where()
                where += [{"period": period, **row} for row in table]
                found = tables_of(directory, period, x, known, parameters, benchmarks, internal, external)
                local_rows += found[0]
                matrices += found[1]
                ne = len(internal)
                for scope, values in ((1, internal), (2, external)):
                    writer.write_batch(_batch(periods, at, np.zeros(ne), np.arange(ne, dtype=np.int64), values,
                                              np.asarray(status[:ne]), problem.setter[:ne], problem.partial[:ne], scope))
                for var, value, definition in problem.dismissed:
                    m = len(var)
                    writer.write_batch(_batch(periods, at, np.full(m, 2), var, value, np.full(m, CONFLICT),
                                              definition, np.zeros(m, dtype=bool)))
                    n_dismissed += m
                conflicts += [{**c, "period": period}
                              for c in problem.conflicts][:MAX_CONFLICTS_LISTED - len(conflicts)]
                rounds, n_rows = max(rounds, problem.rounds), max(n_rows, problem.n_rows)
                late, released = late + problem.late, released + problem.released
                partial += problem.n_partial
                loops, loop_vars, loops_open = loops + problem.loops, loop_vars + problem.loop_vars, loops_open + problem.loops_open
                n_general = max(n_general, problem.n_general)
                n_vars, mapped = problem.n_vars, space.mapped
                del problem, x, known, status
            finally:
                space.close()
    os.replace(results / f"{scenario}.arrow.tmp", results / f"{scenario}.arrow")
    store.write_table(results, f"{scenario}.exchanges", {
        "period": pa.DictionaryArray.from_arrays(pa.array(carried["period"], pa.int32()), pa.array(periods, pa.string())),
        "exchange": pa.array(carried["exchange"], pa.int32()),
        **{k: pa.array(carried[k], pa.float64()) for k in ("amount", "provider_value", "receiver_value",
                                                           "share", "origin")}})
    # What the analysis statements ask for: local indicators, processor by processor, and matrices
    store.write_table(results, f"{scenario}.local", {
        **{k: pa.array([r[k] for r in local_rows], pa.string()) for k in ("period", "processor", "indicator")},
        "value": pa.array([r["value"] for r in local_rows], pa.float64()),
        **{k: pa.array([r[k] for r in local_rows], pa.string()) for k in ("unit", "category", "color", "stakeholders")}})
    store.write_json(results / f"{scenario}.matrices.json", matrices)
    # The same again with the values drawn from their spreads: what is told gains a range
    spread_file = results / f"{scenario}.spread.arrow"
    drawn = sample(directory, scenario, overrides, periods, policy, chunk, samples, seed, indicator_rows,
                   limit_rows, benchmarks) if samples else None
    risks = []
    if drawn is None:
        spread_file.unlink(missing_ok=True)
    else:
        store.write_table(results, f"{scenario}.spread", drawn["table"])
        for indicator in indicators:
            indicator["spread"] = drawn["indicators"].get((indicator["period"], indicator["name"]))
        raised = {(a["period"], a["id"]): a for a in alarms}
        for alarm in alarms:
            alarm["chance"] = drawn["limits"].get((alarm["period"], alarm["id"]))
        # A limit kept by the model as written, and gone beyond in some of the samples
        for r in limit_rows:
            for period in periods:
                chance = drawn["limits"].get((period, r["id"]), 0.0)
                if chance and (period, r["id"]) not in raised:
                    risks.append({"id": r["id"], "period": period, "interface": r["interface"], "op": r["op"],
                                  "unit": r["unit"], "chance": chance, "text": r["text"],
                                  "description": r["description"], "line": r["line"], "file": r["file"]})
    summary = {
        "scenario": scenario, "solver": "accounting by propagation", "periods": periods,
        "policy": policy.as_dict(), "variables": int(n_vars), "rows": int(n_rows),
        "general_definitions": int(n_general), "rounds": rounds,
        "status": {STATUS[i]: int(counts[i]) for i in range(4)},
        "parameters": {k: _json_value(v) for k, v in parameters.items()},
        "indicators": indicators, "claims": claims, "conflicts": conflicts, "dismissed": int(n_dismissed),
        # What is said in words, as the model writes it: how it was framed, who was not heard, who objects
        **_in_words(directory),
        "local_indicators": len(local_rows), "matrices": sorted({m["name"] for m in matrices}),
        # What the system needs, by carrier: how much sits inside it and how much outside
        "where": where,
        # Limits are soft: a value beyond one is told here, and nothing was held back for it
        "limits": {"stated": len(limit_rows), "checked": int(checked), "beyond": len(alarms)},
        "alarms": alarms,
        # Where the model says it holds, and what of this run falls outside: what a verdict rests on
        "scope": {"stated": len(validity_rows), "checked": int(in_scope), "outside": len(outside),
                  "places": sorted({(r["where"], r["place"]) for r in validity_rows if r["kind"] == "place"})},
        "outside_scope": outside,
        # What the ends of exchanges can count on, and what this run asks beyond it
        "commitments": {"stated": len(commitment_rows), "not_met": len(not_met),
                        "cut": sorted(c["exchange"] for c in commitment_rows if scenario in c["cuts"].split(", "))},
        "unmet": not_met,
        # What the samples say: none asked, or the model writes no spread, when "taken" is 0
        "samples": {"asked": int(samples), "taken": int(samples) if drawn else 0, "seed": int(seed),
                    "spreads": drawn["spreads"] if drawn else len(store.rows(store.read_table(directory, "spreads"))),
                    "low": LOW, "high": HIGH},
        "risks": risks,
        # Variables let go with a worse value because a better one could not be computed; better
        # ones that came all the same, after; and sums made of the parts known
        "released": int(released), "late": int(late), "partial": int(partial),
        # Sets of variables that depend on one another, solved at once; and those that gave no single solution
        "loops": {"solved": int(loops), "variables": int(loop_vars), "open": int(loops_open)},
        "chunk": int(chunk), "mapped": bool(mapped),
        "seconds": round(time.time() - started, 3),
    }
    store.write_json(results / f"{scenario}.json", summary)
    return summary


def names(text):
    return tuple(n.strip() for n in (text or "").split(",") if n.strip())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("build_dir")
    parser.add_argument("--scenario", action="append",
                        help="scenario to solve (repeatable); default: all, 'base' included")
    parser.add_argument("--observers", default="", help="observers, the most trusted first, with commas")
    parser.add_argument("--rules", default="", help=f"rules, the first wins; default {','.join(RULES)}")
    parser.add_argument("--aggregation", choices=["upper", "lower"],
                        help="a value of the whole against the sum of its parts: which is taken")
    parser.add_argument("--missing", choices=["zero", "invalidate"],
                        help="a sum with parts unknown: made of the known ones, or left undetermined")
    parser.add_argument("--chunk", type=int, default=CHUNK, help="variables worked at once")
    parser.add_argument("--samples", type=int, default=0,
                        help="times the model is solved again with its values drawn from their spreads")
    parser.add_argument("--seed", type=int, default=1, help="of the draws; the same seed, the same draws")
    parser.add_argument("--variation", action="append", default=[],
                        help="variation whose cases are solved too, on each scenario (repeatable)")
    args = parser.parse_args(argv)
    unknown = [r for r in names(args.rules) if r not in RULES]
    if unknown:
        parser.error(f"unknown rule {unknown[0]}; the rules are {', '.join(RULES)}")
    # What the model states of the solver holds, but for what is said here
    said = {"observers": names(args.observers), "rules": names(args.rules),
            "aggregation": args.aggregation, "missing": args.missing}
    for name in args.scenario or [s["name"] for s in store.read_meta(args.build_dir)["scenarios"]]:
        policy = stated(args.build_dir, name, said)
        summary = solve(args.build_dir, name, policy, args.chunk, max(0, args.samples), args.seed)
        print(json.dumps({k: summary[k] for k in ("scenario", "variables", "rounds", "status", "seconds")}))
        for variation in args.variation:
            varied = vary(args.build_dir, variation, name, policy, args.chunk)
            print(json.dumps({"scenario": name, "variation": variation, "cases": len(varied["cases"]),
                              "beyond": varied["beyond"], "seconds": varied["seconds"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
