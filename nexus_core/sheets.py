"""The parts of a model that are lists, as sheets.

Parameters, scenarios, indicators, benchmarks and matrices are lists of alike things, and a
list is at home in a sheet: a row for each, a column for each thing said of it, as the
workbooks of the old NIS had them. The text stays the model. A sheet is read from the text,
checked cell by cell while it is filled in, and written back into the text: only the
statements whose rows changed are written again, so what was laid out by hand stays as it is.

    read(text, path)                 kind -> rows, each a dictionary column -> text
    check(text, path, kind, rows)    what is wrong, cell by cell: {row, column, message, severity};
                                     an error keeps the sheet from being written, a warning does not
    write(text, path, kind, rows)    the text with the sheet in it
"""
import re

from textx.exceptions import TextXError

from . import units
from .edit import Document, EditError, NAME, _append, _apply, _kind, _parse
from .solve import RULES

NUMBER = r"[-+]?(\d+(\.\d+)?([eE][-+]?\d+)?|inf)"
INTERVAL = re.compile(rf"[\[\(]\s*{NUMBER}\s*,\s*{NUMBER}\s*[\]\)]\Z")
SELECTOR = re.compile(r"(\.\.)?[A-Za-z_*][\w*]*(\.{1,2}[A-Za-z_*][\w*]*)*(\.\.)?\Z")
WORD = re.compile(r"[A-Za-z_]\w*")
SOLVING = ("solving.observers", "solving.rules", "solving.aggregation", "solving.missing")

SHEETS = [
    {"kind": "parameters", "title": "Parameters", "statement": "Parameter",
     "description": "Numbers named once and used in many places. A scenario gives some of them other values.",
     "columns": [
         {"name": "name", "title": "Parameter", "help": "Its name: letters, digits and _"},
         {"name": "type", "title": "Type", "choices": ["", "number", "code", "boolean", "string"],
          "help": "What kind of value it takes; empty for a number"},
         {"name": "domain", "title": "Domain", "help": "The values it may take: an interval as [0, 1], or the name of a code list"},
         {"name": "value", "title": "Value", "help": "A number, or an expression of other parameters"},
         {"name": "group", "title": "Group", "help": "A name to list alike parameters together"},
         {"name": "description", "title": "Description", "help": "What it stands for"}]},
    {"kind": "scenarios", "title": "Scenarios", "statement": "Scenario",
     "description": "The problem statements: each scenario gives parameters other values, and may tell the solver how "
                    "to choose. A row is one parameter of one scenario. A row with no scenario is for the whole model, "
                    "and takes only what is told to the solver.",
     "columns": [
         {"name": "scenario", "title": "Scenario", "help": "Its name; empty for what holds in every scenario"},
         {"name": "description", "title": "Description", "help": "What the scenario is about; written once, in any of its rows"},
         {"name": "parameter", "title": "Parameter", "help": "A parameter of the model, or what is told to the solver",
          "choices": list(SOLVING)},
         {"name": "value", "title": "Value",
          "help": "The value of the parameter here. For solving.observers, sources with commas, the most trusted first; "
                  "for solving.rules, rules with commas; solving.aggregation: upper or lower; solving.missing: zero or invalidate"}]},
    {"kind": "indicators", "title": "Indicators", "statement": "Indicator",
     "description": "What is read of the results. A local one is worked out in every processor that has what its "
                    "formula names; the others are one number each.",
     "columns": [
         {"name": "name", "title": "Indicator", "help": "Its name: letters, digits and _"},
         {"name": "local", "title": "Local", "choices": ["", "yes"],
          "help": "yes: one value for each processor; the formula then names interfaces as a processor has them, "
                  "or a carrier with _in or _out"},
         {"name": "formula", "title": "Formula", "help": "An expression of interfaces and parameters"},
         {"name": "unit", "title": "Unit", "help": "The unit of what the formula gives"},
         {"name": "benchmarks", "title": "Benchmarks", "help": "The benchmarks that judge it, with commas"},
         {"name": "description", "title": "Description", "help": "What it tells"}]},
    {"kind": "matrices", "title": "Matrices", "statement": "Matrix",
     "description": "Tables of the results: a row for each processor, a column for each thing named of it: a local indicator, "
                    "something said of the processor (@key = value), or an interface.",
     "columns": [
         {"name": "name", "title": "Matrix", "help": "Its name: letters, digits and _"},
         {"name": "description", "title": "Description", "help": "What the table shows"},
         {"name": "of", "title": "Processors", "help": "Which processors are its rows: a path, with * for any name, as Region.*; empty for all"},
         {"name": "scope", "title": "Scope", "choices": ["", "total", "internal", "external"],
          "help": "Which part of each amount is told; empty for all of it"},
         {"name": "columns", "title": "Columns", "help": "Local indicators, things said of the processors (the key of @key = value) and interfaces, with commas; "
                  "empty for every interface"}]},
    {"kind": "benchmarks", "title": "Benchmarks", "statement": "Benchmark",
     "description": "Scales that judge an indicator into categories, each from a point of view. A row is one range "
                    "of one benchmark.",
     "columns": [
         {"name": "benchmark", "title": "Benchmark", "help": "Its name; the rows with the same name are its ranges"},
         {"name": "group", "title": "Point of view", "choices": ["", "feasibility", "viability", "desirability"],
          "help": "What the benchmark judges; written once, in any of its rows"},
         {"name": "stakeholders", "title": "Stakeholders",
          "help": "Whose judgement it is, with commas between them; written once, in any of its rows"},
         {"name": "range", "title": "Range", "help": "From where to where: [0, 0.5] with the ends in, (0.5, 1] without the first"},
         {"name": "unit", "title": "Unit", "help": "The unit the range is in"},
         {"name": "category", "title": "Category", "help": "The name of the category: letters, digits and _"},
         {"name": "label", "title": "Label", "help": "How the category is told to a reader"},
         {"name": "color", "title": "Colour", "choices": ["", "green", "amber", "red"],
          "help": "The colour the category is shown in: green, amber, red as a traffic light, another name, or a code as #2e7d32"},
         {"name": "because", "title": "Because", "help": "Written once, in any of its rows. Why it is so: the reason behind the thresholds or the claim, in a few words"},
         {"name": "origin", "title": "Said in", "help": "Where that was said: a meeting, a document, an interview"}]},
]
SHEETS += [
    {"kind": "stakeholders", "title": "Stakeholders", "statement": "Stakeholder",
     "description": "Who judges. A benchmark says which of them its judgement is of.",
     "columns": [
         {"name": "name", "title": "Stakeholder", "help": "A name: letters, digits and _"},
         {"name": "description", "title": "Description", "help": "Who they are, what they look after"},
         {"name": "absent", "title": "Not heard", "choices": ["", "yes"],
          "help": "yes when they have a stake and took no part: the results show their empty place"},
         {"name": "why", "title": "Why not", "help": "Why they were not heard, when it is known"}]},
    {"kind": "objections", "title": "Objections", "statement": "Objection",
     "description": "What a stakeholder says against, in words: of the model as a whole or of something in it. "
                    "No number is needed. Who objects to a way does not accept it.",
     "columns": [
         {"name": "name", "title": "Objection", "help": "A short name: letters, digits and _"},
         {"name": "stakeholders", "title": "Who objects", "help": "Stakeholders of the model, with commas"},
         {"name": "subject", "title": "To what", "help": "An indicator, a measure, a claim, a benchmark or a processor; empty for the model as a whole"},
         {"name": "words", "title": "In their words", "help": "The objection as it is said"},
         {"name": "origin", "title": "Said in", "help": "Where it was said: a meeting, a document, an interview"}]},
    {"kind": "framing", "title": "Framing", "statement": "Framing",
     "description": "How this model was framed: the question it answers, who made it, for whom, and what was left "
                    "out on purpose. One row.",
     "columns": [
         {"name": "question", "title": "The question", "help": "What the model was made to answer"},
         {"name": "author", "title": "Framed by", "help": "Who made the model"},
         {"name": "stakeholders", "title": "For whom", "help": "Stakeholders of the model, with commas"},
         {"name": "left_out", "title": "Left out", "help": "What was left out on purpose, with ; between them; each may say why in brackets: Tourism (no data); Leaks"},
         {"name": "after", "title": "Comes after", "help": "The model this one was written from: its file, as wells.nxm"},
         {"name": "after_why", "title": "Why written again", "help": "What the earlier model lacked or got wrong"}]},
    {"kind": "commitments", "title": "Commitments", "statement": "Commitment",
     "description": "What the two ends of an exchange can count on: a floor, a ceiling, the scenarios it is cut in. "
                    "Nothing is held back: the results tell what is asked beyond it.",
     "columns": [
         {"name": "provider", "title": "From", "help": "The interface that gives, as the exchange writes it: Grid.energy"},
         {"name": "receiver", "title": "To", "help": "The interface that takes: Plant.energy"},
         {"name": "least", "title": "At least", "help": "What is taken or paid for all the same: a number or an expression of parameters"},
         {"name": "most", "title": "At most", "help": "What the provider can be asked for. The same as At least is a fixed delivery; both empty, it follows demand"},
         {"name": "unit", "title": "Unit", "help": "Of both numbers, when not that of the receiver"},
         {"name": "cuts", "title": "Cut in", "help": "Scenarios in which the exchange is cut, with commas"},
         {"name": "note", "title": "Note", "help": "What the commitment is: a contract, a quota, a treaty"}]},
    {"kind": "sources", "title": "Sources", "statement": "Source",
     "description": "Where the numbers come from: a table of the case study, a dataset of a statistical office, a database.",
     "columns": [
         {"name": "name", "title": "Source", "help": "Its name: letters, digits and _"},
         {"name": "kind", "title": "Kind", "choices": ["", "table", "dataset", "database", "statistic"],
          "help": "table: a file of the case study; dataset: one of a provider, as provider:code"},
         {"name": "location", "title": "Location", "help": "The file, from the folder of the model, or provider:code, or an address"},
         {"name": "cite", "title": "Cites", "help": "A reference of the model that says where it is published"},
         {"name": "attributes", "title": "Attributes",
          "help": 'What else is said of it, as name = value with ; between them: sheet = "2020"; geo = "ES,PT"'}]},
    {"kind": "codes", "title": "Code lists", "statement": "Taxonomy",
     "description": "Hierarchical code lists. A row is one code of one list; a code is under its parent.",
     "columns": [
         {"name": "list", "title": "List", "help": "The name of the code list; the rows with the same name are its codes"},
         {"name": "description", "title": "Description", "help": "What the list classifies; written once, in any of its rows"},
         {"name": "source", "title": "From", "help": "The source the list is taken from, when it has one; written once"},
         {"name": "code", "title": "Code", "help": "The code: letters, digits, _ and -"},
         {"name": "parent", "title": "Under", "help": "The code of the same list it is a part of; empty at the top"},
         {"name": "label", "title": "Label", "help": "What the code stands for"},
         {"name": "weight", "title": "Weight", "help": "What it adds to the code it is under, when not all of itself"}]},
    {"kind": "mappings", "title": "Code mappings", "statement": "Reclassification",
     "description": "From the codes of one list to those of another, each with a weight. A row is one pair of codes.",
     "columns": [
         {"name": "mapping", "title": "Mapping", "help": "Its name; the rows with the same name are its pairs"},
         {"name": "from", "title": "From list", "help": "The list of the codes mapped; written once"},
         {"name": "to", "title": "To list", "help": "The list of the codes they become; written once"},
         {"name": "source", "title": "Source", "help": "The source it is taken from, when it has one; written once"},
         {"name": "origin", "title": "Code", "help": "A code of the first list"},
         {"name": "destination", "title": "Becomes", "help": "The code of the second list it counts as"},
         {"name": "weight", "title": "Weight", "help": "How much of it counts there; empty for all"}]},
    {"kind": "limits", "title": "Limits", "statement": "LimitOn",
     "description": "What there is of a fund or a flow, or what is asked of it at least. Going beyond one is an alarm: "
                    "this is where a model says what is not sustainable.",
     "columns": [
         {"name": "interface", "title": "Interface", "help": "The interface limited, with its processor: Region.Fields.land"},
         {"name": "op", "title": "Is", "choices": ["<=", ">="], "help": "<= at most; >= at least"},
         {"name": "value", "title": "Limit", "help": "A number, or an expression of parameters"},
         {"name": "unit", "title": "Unit", "help": "The unit of the limit, when not that of the interface"},
         {"name": "at", "title": "At", "help": "The period it holds in; empty for all"},
         {"name": "description", "title": "Description", "help": "What the limit is"}]},
    {"kind": "exchanges", "title": "Exchanges", "statement": "Exchange",
     "description": "What goes from an output of a processor to an input of another, and how much of it.",
     "columns": [
         {"name": "provider", "title": "From", "help": "The interface that gives, with its processor: Farm.milk"},
         {"name": "receiver", "title": "To", "help": "The interface that takes, with its processor: Plant.milk"},
         {"name": "how", "title": "How much", "choices": ["", "share", "origin", "amount", "rest"],
          "help": "share: a part of what the provider gives; origin: a part of what the receiver takes; amount: so much; "
                  "rest: what the other exchanges of the provider leave; empty: all of it"},
         {"name": "weight", "title": "Weight", "help": "The share, or the amount: a number or an expression of parameters"},
         {"name": "unit", "title": "Unit", "help": "Of an amount, when not that of the receiver"},
         {"name": "by", "title": "By", "help": "What arrives for each unit that leaves, when the carrier changes"},
         {"name": "back", "title": "Back", "help": "The interface of the provider that accounts what was delivered"},
         {"name": "at", "title": "At", "help": "The period it holds in; empty for all"}]},
]
SHEETS += [
    {"kind": "selections", "title": "Selections", "statement": "Selection",
     "description": "Named parts of the model: the processors some paths name, of them those of which a condition "
                    "holds. An indicator can add an interface up over one, and an engine can be asked about one.",
     "columns": [
         {"name": "name", "title": "Selection", "help": "Its name: letters, digits and _"},
         {"name": "description", "title": "Description", "help": "What part of the model it is"},
         {"name": "elements", "title": "Made of", "choices": ["", "interfaces", "exchanges"],
          "help": "Empty for processors; or the interfaces of the processors named, or the exchanges that touch them"},
         {"name": "of", "title": "Processors", "help": "Paths, with commas: Region.* for the parts of Region, Region..* for all inside it, ..Farm for any Farm"},
         {"name": "where", "title": "Of which",
          "help": 'A condition on each: of processors level == "n-1", holds("Land"), takes("Water"), within("Region"), attr("soil") != "poor"; '
                  'of interfaces direction == "in", role == "fund", of("Water"); of exchanges inside, crossing, entering, leaving, '
                  'of("Food"), leaves("Region"), enters("Region"); joined by and, or, not'},
         {"name": "carrier", "title": "Seen as", "help": "Only what is of this carrier; empty for all"}]},
    {"kind": "measures", "title": "Measures", "statement": "Measure",
     "description": "Performance numbers with a name agreed on, so that models of different make can be compared. "
                    "Where they are shared, a row says what the number is; in each model, the formula says how that "
                    "model gets it.",
     "columns": [
         {"name": "name", "title": "Measure", "help": "Its name: letters, digits and _"},
         {"name": "formula", "title": "How this model gets it",
          "help": 'An expression of interfaces: Plant.energy, or total("energy", "Plant.*"). Empty where the measure is only named, to be given by each model'},
         {"name": "unit", "title": "Unit", "help": "The unit of the number"},
         {"name": "description", "title": "Description", "help": "What the number is"}]},
    {"kind": "claims", "title": "Claims", "statement": "Claim",
     "description": "What someone says will hold: a narrative, a right, a law, the goal of a policy. Each is said of "
                    "a measure or an indicator, and every run tells whether it holds.",
     "columns": [
         {"name": "name", "title": "Claim", "help": "A short name: letters, digits and _"},
         {"name": "words", "title": "In its own words", "help": "The claim as it is said"},
         {"name": "stakeholders", "title": "Who says it", "help": "Stakeholders of the model, with commas"},
         {"name": "subject", "title": "Is about", "help": "The measure or indicator of the whole model it is about"},
         {"name": "op", "title": "Is", "choices": [">=", "<=", "=="], "help": ">= at least; <= at most; == exactly"},
         {"name": "value", "title": "Value", "help": "A number, or an expression of parameters"},
         {"name": "unit", "title": "Unit", "help": "The unit of the value, when not that of what it is about"},
         {"name": "at", "title": "By", "help": "The period it is claimed for; empty for all"},
         {"name": "because", "title": "Because", "help": "Why it is so: the reason behind the thresholds or the claim, in a few words"},
         {"name": "origin", "title": "Said in", "help": "Where that was said: a meeting, a document, an interview"}]},
    {"kind": "scale_changes", "title": "Scale changes", "statement": "Reprojector",
     "description": "What one unit of a carrier is in another, said once: food to its protein, a good to its price. "
                    "An exchange between the two carriers that says no 'by' takes the factor.",
     "columns": [
         {"name": "name", "title": "Scale change", "help": "Its name: letters, digits and _"},
         {"name": "kind", "title": "Kind", "choices": ["intrinsic", "embodied", "valuation", "reclassification"],
          "help": "intrinsic: what the carrier is made of; embodied: what it took to make; valuation: what it is worth"},
         {"name": "from", "title": "From carrier", "help": "The carrier that leaves"},
         {"name": "from_unit", "title": "In", "help": "The unit the factor takes; empty for that of the carrier"},
         {"name": "to", "title": "To carrier", "help": "The carrier that arrives"},
         {"name": "to_unit", "title": "In", "help": "The unit the factor gives; empty for that of the carrier"},
         {"name": "factor", "title": "Factor", "help": "What arrives for each unit that leaves: a number or an expression of parameters"},
         {"name": "provider", "title": "Only from", "help": "A processor (and all inside it) that provides; empty for any"},
         {"name": "receiver", "title": "Only to", "help": "A processor (and all inside it) that receives; empty for any"},
         {"name": "description", "title": "Description", "help": "What the factor is, where it comes from"}]},
    {"kind": "geolayers", "title": "Maps", "statement": "Geolayer",
     "description": "The results on the shapes of a geographic source (GeoJSON, GeoPackage): a shape for each "
                    "processor its key names. Every run keeps each map as a GeoJSON file.",
     "columns": [
         {"name": "name", "title": "Map", "help": "Its name: letters, digits and _"},
         {"name": "description", "title": "Description", "help": "What the map shows"},
         {"name": "source", "title": "Shapes", "help": "The source that has the shapes: a table of a .geojson or .gpkg file"},
         {"name": "key", "title": "Key", "help": "The column of the shapes that names the processor each is of"},
         {"name": "of", "title": "Processors", "help": "Which processors: a path, with * for any name, as Region.*; empty for all"},
         {"name": "columns", "title": "Interfaces", "help": "The interfaces told on each shape, with commas; empty for all"}]},
]
BY_KIND = {s["kind"]: s for s in SHEETS}
CODE = re.compile(r"[A-Za-z0-9_]+(-[A-Za-z0-9_]+)*\Z")
PERIOD = re.compile(r"(\d{4}(-\d{1,2})?(\.\.\d{4}(-\d{1,2})?)?|[A-Za-z_]\w*)\Z")
ATTRIBUTE = re.compile(r"([A-Za-z_]\w*)\s*=\s*(.+)\Z")
REFERENCE = re.compile(r"([A-Za-z_]\w*(\.[A-Za-z_]\w*)+|[A-Za-z_][\w.]*::[A-Za-z_]\w*|any\s+\S+\s*:\s*[A-Za-z_]\w*)\Z")


def definitions():
    return [{k: v for k, v in sheet.items() if k != "statement"} for sheet in SHEETS]


def _own(doc, kind):
    return [s for s in getattr(doc.model, "statements", ()) if _kind(s) == kind]


def _all(doc, kind):
    return doc.statements(kind)


def _slice(doc, obj):
    return doc.text[obj._tx_position:obj._tx_position_end].strip() if obj is not None else ""


def _unit(value):
    return (value or "").strip().strip("[]").strip()


def _list(value):
    return [v.strip() for v in (value or "").split(",") if v.strip()]


# -- reading ------------------------------------------------------------------------------

def _rows(doc, kind):
    """The rows of one sheet as the text has them, each with the statement it comes from."""
    rows = []
    if kind == "parameters":
        for p in _own(doc, "Parameter"):
            domain = ""
            if p.domain is not None:
                domain = p.domain.taxonomy.name if p.domain.taxonomy is not None else _slice(doc, p.domain)
            value = _slice(doc, p.value) + (" " + _slice(doc, p.spread) if p.spread is not None else "")
            rows.append((p, {"name": p.name, "type": p.type or "", "domain": domain, "value": value.strip(),
                             "group": p.group or "", "description": p.description or ""}))
    elif kind == "scenarios":
        for s in _own(doc, "Solving"):
            rows += [(s, {"scenario": "", "description": "", "parameter": k, "value": v})
                     for k, v in _solving(s.options)]
        for s in _own(doc, "Scenario"):
            lines = [{"parameter": x.parameter.name, "value": _slice(doc, x.value)} for x in s.settings]
            lines += [{"parameter": k, "value": v} for k, v in _solving(s.options)]
            for at, line in enumerate(lines or [{"parameter": "", "value": ""}]):
                rows.append((s, {"scenario": s.name, "description": (s.description or "") if at == 0 else "", **line}))
    elif kind == "indicators":
        for i in _own(doc, "Indicator"):
            rows.append((i, {"name": i.name, "local": "yes" if i.local else "", "formula": _slice(doc, i.formula),
                             "unit": _unit(i.unit), "benchmarks": ", ".join(b.name for b in i.benchmarks),
                             "description": i.description or ""}))
    elif kind == "benchmarks":
        for b in _own(doc, "Benchmark"):
            for at, r in enumerate(b.ranges):
                rows.append((b, {"benchmark": b.name, "group": (b.group or "") if at == 0 else "",
                                 "stakeholders": ", ".join(b.stakeholders) if at == 0 else "",
                                 "color": (r.color or ""),
                                 "range": _slice(doc, r.range), "unit": _unit(r.unit), "category": r.category,
                                 "label": r.label or "", "because": (b.because or "") if at == 0 else "",
                                 "origin": (b.origin or "") if at == 0 else ""}))
    elif kind == "matrices":
        for m in _own(doc, "Matrix"):
            rows.append((m, {"name": m.name, "description": m.description or "", "of": m.processors or "",
                             "scope": m.scope or "", "columns": ", ".join(m.columns)}))
    elif kind == "stakeholders":
        for s in _own(doc, "Stakeholder"):
            rows.append((s, {"name": s.name, "description": s.description or "", "absent": "yes" if s.absent else "",
                             "why": s.why or ""}))
    elif kind == "objections":
        for o in _own(doc, "Objection"):
            rows.append((o, {"name": o.name, "stakeholders": ", ".join(s.name for s in o.stakeholders),
                             "subject": o.subject or "", "words": o.words, "origin": o.origin or ""}))
    elif kind == "framing":
        for f in _own(doc, "Framing"):
            rows.append((f, {"question": f.question, "author": f.author or "",
                             "stakeholders": ", ".join(s.name for s in f.stakeholders),
                             "left_out": "; ".join(x.what + (f" ({x.why})" if x.why else "") for x in f.left_out),
                             "after": f.after or "", "after_why": f.after_why or ""}))
    elif kind == "commitments":
        for c in _own(doc, "Commitment"):
            rows.append((c, {"provider": _slice(doc, c.provider), "receiver": _slice(doc, c.receiver),
                             "least": _slice(doc, c.least), "most": _slice(doc, c.most), "unit": _unit(c.unit),
                             "cuts": ", ".join(s.name for s in c.cuts), "note": c.note or ""}))
    elif kind == "selections":
        for s in _own(doc, "Selection"):
            rows.append((s, {"name": s.name, "description": s.description or "",
                             "elements": s.elements if s.elements in ("interfaces", "exchanges") else "",
                             "of": ", ".join(s.selectors),
                             "where": _slice(doc, s.condition), "carrier": s.carrier.name if s.carrier is not None else ""}))
    elif kind == "measures":
        for m in _own(doc, "Measure"):
            rows.append((m, {"name": m.name, "formula": _slice(doc, m.formula), "unit": _unit(m.unit),
                             "description": m.description or ""}))
    elif kind == "claims":
        for c in _own(doc, "Claim"):
            rows.append((c, {"name": c.name, "words": c.words or "", "stakeholders": ", ".join(s.name for s in c.stakeholders),
                             "subject": c.subject, "op": c.op, "value": _slice(doc, c.value), "unit": _unit(c.unit),
                             "at": str(c.time or ""), "because": c.because or "", "origin": c.origin or ""}))
    elif kind == "scale_changes":
        for r in _own(doc, "Reprojector"):
            if not _simple(r):
                continue          # between facets or frames, or read from a table: left to the text
            who = lambda sel: "" if sel is None else (f"any {sel.selector}" if sel.selector else _slice(doc, sel))
            rows.append((r, {"name": r.name, "kind": r.kind, "from": r.origin.carrier.name, "from_unit": _unit(r.origin.unit),
                             "to": r.destination.carrier.name, "to_unit": _unit(r.destination.unit),
                             "factor": _slice(doc, r.factor), "provider": who(r.provider), "receiver": who(r.receiver),
                             "description": r.description or ""}))
    elif kind == "geolayers":
        for g in _own(doc, "Geolayer"):
            rows.append((g, {"name": g.name, "description": g.description or "", "source": g.source.name, "key": g.key,
                             "of": g.processors or "", "columns": ", ".join(g.columns)}))
    elif kind == "sources":
        for s in _own(doc, "Source"):
            told = "; ".join(f"{a.key} = {_slice_value(doc, s, a)}" for a in s.attributes)
            rows.append((s, {"name": s.name, "kind": s.kind or "", "location": s.location or "",
                             "cite": s.cite.name if s.cite is not None else "", "attributes": told}))
    elif kind == "codes":
        def under(taxonomy, codes, parent, first):
            for c in codes:
                rows.append((taxonomy, {
                    "list": taxonomy.name, "description": (taxonomy.description or "") if first[0] else "",
                    "source": (taxonomy.source.name if taxonomy.source is not None else "") if first[0] else "",
                    "code": c.name, "parent": parent, "label": c.label or "",
                    "weight": str(c.weight) if c.weight is not None else ""}))
                first[0] = False
                under(taxonomy, c.children, c.name, first)
        for x in _own(doc, "Taxonomy"):
            first = [True]
            under(x, x.codes, "", first)
            if first[0]:
                rows.append((x, {"list": x.name, "description": x.description or "",
                                 "source": x.source.name if x.source is not None else "", "code": "", "parent": "",
                                 "label": "", "weight": ""}))
    elif kind == "mappings":
        for m in _own(doc, "Reclassification"):
            for at, pair in enumerate(m.maps):
                rows.append((m, {"mapping": m.name, "from": m.origin if at == 0 else "", "to": m.destination if at == 0 else "",
                                 "source": (m.source.name if m.source is not None else "") if at == 0 else "",
                                 "origin": pair.origin, "destination": pair.destination, "weight": _slice(doc, pair.weight)}))
    elif kind == "limits":
        for x in _own(doc, "LimitOn"):
            rows.append((x, {"interface": _slice(doc, x.interface), "op": x.op, "value": _slice(doc, x.value),
                             "unit": _unit(x.unit), "at": str(x.time or ""), "description": x.description or ""}))
    elif kind == "exchanges":
        for e in _own(doc, "Exchange"):
            how, weight = ("share", e.share) if e.share is not None else ("origin", e.origin_share) \
                if e.origin_share is not None else ("amount", e.amount) if e.amount is not None else \
                ("rest", None) if e.rest else ("", None)
            rows.append((e, {"provider": _slice(doc, e.provider), "receiver": _slice(doc, e.receiver), "how": how,
                             "weight": _slice(doc, weight), "unit": _unit(e.amount_unit), "by": _slice(doc, e.scale),
                             "back": _slice(doc, e.back), "at": str(e.time or "")}))
    else:
        raise EditError(f"There is no sheet '{kind}'")
    return rows


def _simple(r):
    """Is a reprojector a change of scale from a carrier to another with a factor, and no more?"""
    return (r.origin is not None and r.destination is not None and r.factor is not None
            and r.origin.carrier is not None and r.destination.carrier is not None
            and r.origin.carrier_facet is None and r.destination.carrier_facet is None
            and r.table is None and r.mapping is None and not r.time)


def _slice_value(doc, source, attribute):
    """The value of an attribute as it is written."""
    found = re.compile(rf"@{re.escape(attribute.key)}\s*=\s*(\"[^\"]*\"|[^\s}}]+)").search(
        doc.text, source._tx_position, source._tx_position_end)
    return found.group(1) if found else str(attribute.value)


def _solving(options):
    if options is None:
        return []
    found = []
    if options.observers:
        found.append(("solving.observers", ", ".join(o.name for o in options.observers)))
    if options.rules:
        found.append(("solving.rules", ", ".join(options.rules)))
    if options.aggregation:
        found.append(("solving.aggregation", options.aggregation))
    if options.missing:
        found.append(("solving.missing", options.missing))
    return found


def read(text, path=None):
    doc = Document(text, path)
    return {sheet["kind"]: [row for _, row in _rows(doc, sheet["kind"])] for sheet in SHEETS}


# -- checking -----------------------------------------------------------------------------

def _clean(kind, rows):
    """Rows as texts, the empty ones left out; each keeps its place in the sheet."""
    columns = [c["name"] for c in BY_KIND[kind]["columns"]]
    found = []
    for at, row in enumerate(rows):
        row = {c: str(row.get(c) or "").strip() for c in columns}
        if any(row.values()):
            found.append((at, row))
    return found


def _expression(value):
    """Is it written as an expression? The names in it are looked at apart."""
    try:
        _parse(f"parameter probe_ = {value}\n")
    except TextXError:
        ends = value.rstrip()[-1:] in "+-*/%^(,<>=" if value.strip() else True
        return "The expression is not finished" if ends else \
            "Not written as an expression: look at its operators, brackets and names"
    except EditError as e:
        return str(e)
    return ""


def _names(value):
    """Names an expression uses, functions and words of the language apart."""
    from .expressions import FUNCTIONS
    text = re.sub(r'"[^"]*"', "", value)
    return [w for w in WORD.findall(text) if w not in FUNCTIONS and w not in ("and", "or", "not", "true", "false", "inf")
            and not re.match(r"[eE]\d*\Z", w)]


def _quote(value):
    return '"' + value.replace("\\", "\\\\").replace('"', "'") + '"'


def check(text, path, kind, rows):
    """What is wrong in a sheet, cell by cell, before it is written."""
    doc = Document(text, path)
    sheet = BY_KIND.get(kind)
    if sheet is None:
        raise EditError(f"There is no sheet '{kind}'")
    wrong = []

    def say(at, column, message, severity="error"):
        wrong.append({"row": at, "column": column, "message": message, "severity": severity})

    def name(at, column, value, what):
        if not value:
            say(at, column, f"{what} needs a name")
        elif not NAME.match(value):
            say(at, column, f"'{value}' is not a name: letters, digits and '_', not starting with a digit")
        return bool(value) and bool(NAME.match(value))

    def choice(at, column, value):
        allowed = next(c for c in sheet["columns"] if c["name"] == column)["choices"]
        if value not in allowed:
            say(at, column, f"One of: {', '.join(a or '(empty)' for a in allowed)}")

    def unit(at, column, value):
        if value and ("[" in value or "]" in value):
            say(at, column, "The unit alone, without brackets")
        elif value and not units.known(value):
            # A model may have units of its own; they are kept, and convert only to themselves
            say(at, column, f"'{value}' is not a unit that is known: it will not be converted to others", "warning")

    cleaned = _clean(kind, rows)
    parameters = {p.name for p in _all(doc, "Parameter")}
    if kind == "parameters":
        seen = {}
        here = {row["name"] for _, row in cleaned}
        others = {p.name for p in _all(doc, "Parameter") if p not in _own(doc, "Parameter")}
        taxonomies = {t.name for t in _all(doc, "Taxonomy")}
        for at, row in cleaned:
            if name(at, "name", row["name"], "A parameter"):
                if row["name"] in seen or row["name"] in others:
                    say(at, "name", f"There is already a parameter '{row['name']}'")
                seen[row["name"]] = at
            choice(at, "type", row["type"])
            if row["domain"] and not INTERVAL.match(row["domain"]) and row["domain"] not in taxonomies:
                say(at, "domain", "An interval as [0, 1] or (0, 10], or the name of a code list")
            if row["value"]:
                value = re.split(r"\s+spread\s+", row["value"])[0]
                problem = _expression(row["value"]) if row["type"] in ("", "number", "boolean") else ""
                if problem:
                    say(at, "value", problem)
                elif row["type"] in ("", "number"):
                    unknown = [n for n in _names(value) if n not in here and n not in others]
                    if unknown:
                        say(at, "value", f"'{unknown[0]}' is not a parameter")
            if row["group"]:
                name(at, "group", row["group"], "A group")
    elif kind == "scenarios":
        sources = {s.name for k in ("Source", "Reference") for s in _all(doc, k)}
        pairs = set()
        for at, row in cleaned:
            if row["scenario"] and not name(at, "scenario", row["scenario"], "A scenario"):
                continue
            parameter, value = row["parameter"], row["value"]
            if (row["scenario"], parameter) in pairs and parameter:
                say(at, "parameter", f"'{parameter}' is given twice" + (f" in '{row['scenario']}'" if row["scenario"] else ""))
            pairs.add((row["scenario"], parameter))
            if not parameter:
                if value:
                    say(at, "parameter", "Which parameter is this the value of?")
                elif not row["scenario"]:
                    say(at, "scenario", "A description alone needs the scenario it is of")
                continue
            if parameter in SOLVING:
                items = _list(value)
                if not items:
                    say(at, "value", "It needs a value")
                elif parameter == "solving.observers" and [i for i in items if i not in sources]:
                    say(at, "value", f"'{[i for i in items if i not in sources][0]}' is not a source of the model")
                elif parameter == "solving.rules" and [i for i in items if i not in RULES]:
                    say(at, "value", f"Rules are: {', '.join(RULES)}")
                elif parameter == "solving.aggregation" and value not in ("upper", "lower"):
                    say(at, "value", "upper (the value given for a whole) or lower (the sum of its parts)")
                elif parameter == "solving.missing" and value not in ("zero", "invalidate"):
                    say(at, "value", "zero (a sum of what is known) or invalidate (no value)")
                continue
            if not row["scenario"]:
                say(at, "scenario", "The value of a parameter needs a scenario; for every scenario, change the parameter itself")
            if parameter not in parameters:
                say(at, "parameter", f"'{parameter}' is not a parameter of the model, nor one of: {', '.join(SOLVING)}")
            if not value:
                say(at, "value", "It needs a value")
            else:
                problem = _expression(value)
                unknown = [n for n in _names(value) if n not in parameters] if not problem and not value.startswith('"') else []
                if problem or unknown:
                    say(at, "value", problem or f"'{unknown[0]}' is not a parameter")
    elif kind == "indicators":
        benchmarks = {b.name for b in _all(doc, "Benchmark")}
        seen = {i.name for i in _all(doc, "Indicator") if i not in _own(doc, "Indicator")}
        for at, row in cleaned:
            if name(at, "name", row["name"], "An indicator"):
                if row["name"] in seen:
                    say(at, "name", f"There is already an indicator '{row['name']}'")
                seen.add(row["name"])
            choice(at, "local", row["local"])
            if not row["formula"]:
                say(at, "formula", "An indicator needs a formula")
            elif _expression(row["formula"]):
                say(at, "formula", _expression(row["formula"]))
            unit(at, "unit", row["unit"])
            missing = [b for b in _list(row["benchmarks"]) if b not in benchmarks]
            if missing:
                say(at, "benchmarks", f"There is no benchmark '{missing[0]}'; write it in the sheet of benchmarks first")
    elif kind == "benchmarks":
        declared = {s.name for s in _all(doc, "Stakeholder")}
        groups, categories = {}, set()
        for at, row in cleaned:
            if not name(at, "benchmark", row["benchmark"], "A benchmark"):
                continue
            choice(at, "group", row["group"])
            if row["group"]:
                if groups.get(row["benchmark"], row["group"]) != row["group"]:
                    say(at, "group", f"'{row['benchmark']}' is said to be of {groups[row['benchmark']]} in another row")
                groups[row["benchmark"]] = row["group"]
            if not INTERVAL.match(row["range"]):
                say(at, "range", "A range as [0, 0.5], (0.5, 1] or [1, inf)")
            if '"' in row["stakeholders"]:
                say(at, "stakeholders", "Without quotes; commas between them")
            else:
                unknown = [w for w in _list(row["stakeholders"]) if declared and w not in declared]
                if unknown:
                    say(at, "stakeholders", f"'{unknown[0]}' is not in the sheet of stakeholders", "warning")
            if row["color"] and not re.match(r"([A-Za-z]+|#[0-9A-Fa-f]{6})\Z", row["color"]):
                say(at, "color", "The name of a colour, or a code as #2e7d32")
            unit(at, "unit", row["unit"])
            if name(at, "category", row["category"], "A category"):
                if (row["benchmark"], row["category"]) in categories:
                    say(at, "category", f"'{row['benchmark']}' has the category '{row['category']}' twice")
                categories.add((row["benchmark"], row["category"]))
    elif kind == "matrices":
        seen = set()
        local = {i.name for i in _all(doc, "Indicator") if i.local}
        interfaces = {m.name for p in doc.processors.values() for m in p.members if _kind(m) == "Interface"}
        for at, row in cleaned:
            if name(at, "name", row["name"], "A matrix"):
                if row["name"] in seen:
                    say(at, "name", f"There is already a matrix '{row['name']}'")
                seen.add(row["name"])
            if row["of"] and not SELECTOR.match(row["of"]):
                say(at, "of", "A path of processors, with * for any name: Region.*, or ..Farm for any Farm")
            choice(at, "scope", row["scope"])
            for column in _list(row["columns"]):
                if not NAME.match(column):
                    say(at, "columns", f"'{column}' is not a name; columns are names with commas between them")
                    break
                if column not in local and column not in interfaces:
                    say(at, "columns", f"'{column}' is not an interface of a processor nor a local indicator")
                    break
    elif kind == "selections":
        carriers = {c.name for c in _all(doc, "Carrier")}
        seen = set()
        for at, row in cleaned:
            if name(at, "name", row["name"], "A selection"):
                if row["name"] in seen:
                    say(at, "name", f"'{row['name']}' is written twice")
                seen.add(row["name"])
            parts = _list(row["of"])
            if not parts:
                say(at, "of", "Which processors: a path, as Region.* or ..Farm")
            elif [p for p in parts if not SELECTOR.match(p)]:
                say(at, "of", f"'{[p for p in parts if not SELECTOR.match(p)][0]}' is not a path of processors")
            if row["where"] and _expression(row["where"]):
                say(at, "where", _expression(row["where"]))
            if row["carrier"] and row["carrier"] not in carriers:
                say(at, "carrier", f"There is no carrier '{row['carrier']}'")
    elif kind == "measures":
        seen = set()
        for at, row in cleaned:
            if name(at, "name", row["name"], "A measure"):
                if row["name"] in seen:
                    say(at, "name", f"'{row['name']}' is written twice")
                seen.add(row["name"])
            if row["formula"] and _expression(row["formula"]):
                say(at, "formula", _expression(row["formula"]))
            unit(at, "unit", row["unit"])
    elif kind == "claims":
        about = {m.name for m in _all(doc, "Measure")} | {i.name for i in _all(doc, "Indicator") if not i.local}
        who = {s.name for s in _all(doc, "Stakeholder")}
        seen = set()
        for at, row in cleaned:
            if name(at, "name", row["name"], "A claim"):
                if row["name"] in seen:
                    say(at, "name", f"'{row['name']}' is written twice")
                seen.add(row["name"])
            if '"' in row["words"]:
                say(at, "words", "Without quotes")
            unknown = [w for w in _list(row["stakeholders"]) if w not in who]
            if unknown:
                say(at, "stakeholders", f"'{unknown[0]}' is not a stakeholder of the model; write it in the sheet of stakeholders")
            if not row["subject"]:
                say(at, "subject", "The measure or indicator the claim is about")
            elif row["subject"] not in about:
                say(at, "subject", f"'{row['subject']}' is not a measure or an indicator of the whole model"
                    + (f"; there is {', '.join(sorted(about)[:6])}" if about else ""))
            choice(at, "op", row["op"])
            if not row["value"]:
                say(at, "value", "A claim needs its value")
            else:
                problem = _expression(row["value"])
                unknown = [] if problem else [n for n in _names(row["value"]) if n not in parameters]
                if problem or unknown:
                    say(at, "value", problem or f"'{unknown[0]}' is not a parameter")
            unit(at, "unit", row["unit"])
            if row["at"] and not PERIOD.match(row["at"]):
                say(at, "at", "A period: 2035, 2030..2035, or a name")
    elif kind == "scale_changes":
        carriers = {c.name for c in _all(doc, "Carrier")}
        taken = {r.name for r in _all(doc, "Reprojector") if not _simple(r) or r not in _own(doc, "Reprojector")}
        for at, row in cleaned:
            if name(at, "name", row["name"], "A scale change"):
                if row["name"] in taken:
                    say(at, "name", f"There is already a scale change '{row['name']}'")
                taken.add(row["name"])
            choice(at, "kind", row["kind"])
            for column in ("from", "to"):
                if not row[column]:
                    say(at, column, "The carrier")
                elif row[column] not in carriers:
                    say(at, column, f"There is no carrier '{row[column]}'")
            if row["from"] and row["from"] == row["to"]:
                say(at, "to", "The same carrier: a change of unit needs no scale change")
            unit(at, "from_unit", row["from_unit"])
            unit(at, "to_unit", row["to_unit"])
            if not row["factor"]:
                say(at, "factor", "A scale change needs its factor")
            else:
                problem = _expression(row["factor"])
                unknown = [] if problem else [n for n in _names(row["factor"]) if n not in parameters]
                if problem or unknown:
                    say(at, "factor", problem or f"'{unknown[0]}' is not a parameter")
            for column in ("provider", "receiver"):
                value = row[column]
                if value and not (value in doc.processors or re.match(r"any\s+\S+\Z", value) and SELECTOR.match(value.split(None, 1)[1])):
                    say(at, column, "A processor of the model by its path, or 'any' and a selector: any Region.*")
    elif kind == "geolayers":
        sources = {s.name: (s.location or "") for s in _all(doc, "Source")}
        interfaces = {m.name for p in doc.processors.values() for m in p.members if _kind(m) == "Interface"}
        seen = set()
        for at, row in cleaned:
            if name(at, "name", row["name"], "A map"):
                if row["name"] in seen:
                    say(at, "name", f"There is already a map '{row['name']}'")
                seen.add(row["name"])
            if row["source"] not in sources:
                say(at, "source", "A source of the model that has shapes" if not row["source"]
                    else f"There is no source '{row['source']}'")
            elif not sources[row["source"]].lower().endswith((".geojson", ".json", ".gpkg")):
                say(at, "source", f"'{row['source']}' is not a geographic file (.geojson, .gpkg)")
            if not row["key"]:
                say(at, "key", "The column of the shapes that names the processor")
            elif '"' in row["key"]:
                say(at, "key", "Without quotes")
            if row["of"] and not SELECTOR.match(row["of"]):
                say(at, "of", "A path of processors, with * for any name: Region.*")
            for column in _list(row["columns"]):
                if not NAME.match(column):
                    say(at, "columns", f"'{column}' is not a name; interfaces are names with commas between them")
                    break
                if column not in interfaces:
                    say(at, "columns", f"No processor has an interface '{column}'", "warning")
                    break
    elif kind == "stakeholders":
        seen = set()
        for at, row in cleaned:
            if name(at, "name", row["name"], "A stakeholder"):
                if row["name"] in seen:
                    say(at, "name", f"'{row['name']}' is written twice")
                seen.add(row["name"])
            choice(at, "absent", row["absent"])
            if row["why"] and not row["absent"]:
                say(at, "why", "Said of one who was not heard: write yes in the column before")
    elif kind == "objections":
        who = {s.name for s in _all(doc, "Stakeholder")}
        seen = set()
        for at, row in cleaned:
            if name(at, "name", row["name"], "An objection"):
                if row["name"] in seen:
                    say(at, "name", f"'{row['name']}' is written twice")
                seen.add(row["name"])
            if not _list(row["stakeholders"]):
                say(at, "stakeholders", "Who objects: a stakeholder of the model")
            unknown = [w for w in _list(row["stakeholders"]) if w not in who]
            if unknown:
                say(at, "stakeholders", f"'{unknown[0]}' is not a stakeholder of the model; write it in the sheet of stakeholders")
            if row["subject"] and not re.fullmatch(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*", row["subject"]):
                say(at, "subject", "The name of an indicator, a claim or a processor, as it is written in the model")
            if not row["words"]:
                say(at, "words", "An objection needs its words")
    elif kind == "commitments":
        scenarios = {s.name for s in _all(doc, "Scenario")}
        between = {(_slice(doc, e.provider), _slice(doc, e.receiver)) for e in _all(doc, "Exchange")}
        seen = set()
        for at, row in cleaned:
            for column in ("provider", "receiver"):
                if not row[column]:
                    say(at, column, "The interface with its processor, as the exchange writes it")
            if row["provider"] and row["receiver"]:
                if (row["provider"], row["receiver"]) not in between:
                    say(at, "receiver", f"There is no exchange {row['provider']} -> {row['receiver']}")
                if (row["provider"], row["receiver"]) in seen:
                    say(at, "receiver", "This exchange has its commitment in another row")
                seen.add((row["provider"], row["receiver"]))
            for column in ("least", "most"):
                problem = _expression(row[column]) if row[column] else None
                if problem:
                    say(at, column, problem)
            unit(at, "unit", row["unit"])
            unknown = [w for w in _list(row["cuts"]) if w not in scenarios]
            if unknown:
                say(at, "cuts", f"'{unknown[0]}' is not a scenario of the model")
            if not (row["least"] or row["most"] or row["cuts"]):
                say(at, "most", "A commitment says at least, at most, or where it is cut", "warning")
    elif kind == "framing":
        who = {s.name for s in _all(doc, "Stakeholder")}
        for n, (at, row) in enumerate(cleaned):
            if n:
                say(at, "question", "A model says how it was framed once: one row")
            if not row["question"]:
                say(at, "question", "The question the model was made to answer")
            unknown = [w for w in _list(row["stakeholders"]) if w not in who]
            if unknown:
                say(at, "stakeholders", f"'{unknown[0]}' is not a stakeholder of the model; write it in the sheet of stakeholders")
    elif kind == "sources":
        references = {r.name for r in _all(doc, "Reference")}
        seen = {s.name for k in ("Source", "Query") for s in _all(doc, k) if s not in _own(doc, "Source")}
        for at, row in cleaned:
            if name(at, "name", row["name"], "A source"):
                if row["name"] in seen:
                    say(at, "name", f"'{row['name']}' names a source or a dataset already")
                seen.add(row["name"])
            choice(at, "kind", row["kind"])
            if '"' in row["location"]:
                say(at, "location", "Without quotes")
            elif row["kind"] == "table" and not row["location"]:
                say(at, "location", "A table needs its file")
            elif row["kind"] == "dataset" and ":" not in row["location"]:
                say(at, "location", "A dataset is told as provider:code, as eurostat:apro_mk_farm", "warning")
            if row["cite"] and row["cite"] not in references:
                say(at, "cite", f"There is no reference '{row['cite']}' in the model")
            for pair in [p.strip() for p in row["attributes"].split(";") if p.strip()]:
                if not ATTRIBUTE.match(pair):
                    say(at, "attributes", f"'{pair}' is not name = value")
                    break
    elif kind == "codes":
        sources = {s.name for s in _all(doc, "Source")}
        codes = {}
        for at, row in cleaned:
            if name(at, "list", row["list"], "A code list") and row["code"]:
                if row["code"] in codes.setdefault(row["list"], {}):
                    say(at, "code", f"'{row['list']}' has the code '{row['code']}' twice")
                codes[row["list"]][row["code"]] = row["parent"]
        for at, row in cleaned:
            if row["source"] and row["source"] not in sources:
                say(at, "source", f"There is no source '{row['source']}'")
            if not row["code"]:
                if row["parent"] or row["label"] or row["weight"]:
                    say(at, "code", "Which code is this said of?")
                continue
            if not CODE.match(row["code"]):
                say(at, "code", "A code has letters, digits, _ and -")
            own = codes.get(row["list"], {})
            if row["parent"]:
                if row["parent"] not in own:
                    say(at, "parent", f"'{row['parent']}' is not a code of '{row['list']}'")
                else:
                    above, steps = row["parent"], 0
                    while above and steps <= len(own):
                        if above == row["code"]:
                            say(at, "parent", "A code is not under itself")
                            break
                        above, steps = own.get(above, ""), steps + 1
            if row["weight"] and not re.match(NUMBER + r"\Z", row["weight"]):
                say(at, "weight", "A number")
            if '"' in row["label"]:
                say(at, "label", "Without quotes")
    elif kind == "mappings":
        lists = {x.name: None for x in _all(doc, "Taxonomy")}
        sources = {s.name for s in _all(doc, "Source")}
        ends, pairs = {}, set()
        for at, row in cleaned:
            if not name(at, "mapping", row["mapping"], "A mapping"):
                continue
            for column in ("from", "to"):
                if row[column]:
                    if not NAME.match(row[column]):
                        say(at, column, "The name of a code list")
                    elif row[column] not in lists:
                        say(at, column, f"There is no code list '{row[column]}' in the model", "warning")
                    ends.setdefault(row["mapping"], {})[column] = row[column]
            if row["source"] and row["source"] not in sources:
                say(at, "source", f"There is no source '{row['source']}'")
            for column in ("origin", "destination"):
                if not row[column]:
                    say(at, column, "A pair needs both codes")
                elif not CODE.match(row[column]):
                    say(at, column, "A code has letters, digits, _ and -")
            if (row["mapping"], row["origin"], row["destination"]) in pairs:
                say(at, "destination", "This pair is written twice")
            pairs.add((row["mapping"], row["origin"], row["destination"]))
            if row["weight"] and _expression(row["weight"]):
                say(at, "weight", _expression(row["weight"]))
        for at, row in cleaned:
            missing = [c for c in ("from", "to") if c not in ends.get(row["mapping"], {})]
            if missing and NAME.match(row["mapping"]) and row is next(r for _, r in cleaned if r["mapping"] == row["mapping"]):
                say(at, missing[0], "A mapping needs the two lists it goes between")
    elif kind in ("limits", "exchanges"):
        known = {f"{path}.{m.name}" for path, p in doc.processors.items() for m in p.members if _kind(m) == "Interface"}

        def reference(at, column, value, needed=True):
            if not value:
                if needed:
                    say(at, column, "An interface, with its processor: Region.Farm.milk")
                return
            if not REFERENCE.match(value):
                say(at, column, "An interface with its processor, as Region.Farm.milk; or Farms::milk for one of a population")
            elif "::" not in value and not value.startswith("any") and value not in known:
                close = sorted(k for k in known if k.endswith("." + value.split(".")[-1]))[:3]
                say(at, column, f"There is no interface '{value}'" + (f"; there is {', '.join(close)}" if close else ""))

        def period(at, value):
            if value and not PERIOD.match(value):
                say(at, "at", "A period: 2020, 2020-06, 2020..2022, or a name")

        seen = set()
        for at, row in cleaned:
            if kind == "limits":
                reference(at, "interface", row["interface"])
                choice(at, "op", row["op"])
                if not row["value"]:
                    say(at, "value", "A limit needs its value")
                else:
                    problem = _expression(row["value"])
                    unknown = [] if problem else [n for n in _names(row["value"]) if n not in parameters]
                    if problem or unknown:
                        say(at, "value", problem or f"'{unknown[0]}' is not a parameter")
                unit(at, "unit", row["unit"])
                period(at, row["at"])
                key = (row["interface"], row["op"], row["at"])
            else:
                reference(at, "provider", row["provider"])
                reference(at, "receiver", row["receiver"])
                choice(at, "how", row["how"])
                if row["how"] in ("share", "origin", "amount") and not row["weight"]:
                    say(at, "weight", f"'{row['how']}' needs how much")
                elif row["how"] in ("", "rest") and row["weight"]:
                    say(at, "how", "Say what the weight is: share, origin or amount")
                for column in ("weight", "by"):
                    if row[column]:
                        problem = _expression(row[column])
                        unknown = [] if problem else [n for n in _names(row[column]) if n not in parameters]
                        if problem or unknown:
                            say(at, column, problem or f"'{unknown[0]}' is not a parameter")
                if row["unit"] and row["how"] != "amount":
                    say(at, "unit", "Only an amount has a unit")
                unit(at, "unit", row["unit"])
                reference(at, "back", row["back"], False)
                period(at, row["at"])
                key = (row["provider"], row["receiver"], row["at"])
            if key in seen:
                say(at, BY_KIND[kind]["columns"][0]["name"], "This row is written twice")
            seen.add(key)
    return wrong


# -- writing ------------------------------------------------------------------------------

def _statements(kind, rows):
    """name -> the statement as it is written, from the rows of a sheet. The model-level
    "solving" of the scenarios sheet has the name ""."""
    found = {}
    if kind == "parameters":
        for row in rows:
            line = f"parameter {row['name']}"
            line += f" : {row['type']}" if row["type"] else ""
            line += f" in {row['domain']}" if row["domain"] else ""
            line += f" = {row['value']}" if row["value"] else ""
            line += f" group {row['group']}" if row["group"] else ""
            line += f" {_quote(row['description'])}" if row["description"] else ""
            found[row["name"]] = line
    elif kind == "scenarios":
        grouped = {}
        for row in rows:
            grouped.setdefault(row["scenario"], []).append(row)
        for scenario, lines in grouped.items():
            told = [f"{r['parameter'].split('.')[1]} {r['value']}" for r in lines if r["parameter"] in SOLVING]
            solving = f"solving {{ {'  '.join(told)} }}" if told else ""
            if not scenario:
                if solving:
                    found[""] = solving
                continue
            description = next((r["description"] for r in lines if r["description"]), "")
            body = [f"    {r['parameter']} = {r['value']}" for r in lines if r["parameter"] and r["parameter"] not in SOLVING]
            body += [f"    {solving}"] if solving else []
            found[scenario] = f"scenario {scenario}" + (f" {_quote(description)}" if description else "") + " {\n" \
                + "".join(line + "\n" for line in body) + "}"
    elif kind == "indicators":
        for row in rows:
            line = f"indicator {row['name']}{' local' if row['local'] else ''} = {row['formula']}"
            line += f" [{row['unit']}]" if row["unit"] else ""
            line += f" benchmarks {', '.join(_list(row['benchmarks']))}" if row["benchmarks"] else ""
            line += f" {_quote(row['description'])}" if row["description"] else ""
            found[row["name"]] = line
    elif kind == "benchmarks":
        grouped = {}
        for row in rows:
            grouped.setdefault(row["benchmark"], []).append(row)
        for benchmark, lines in grouped.items():
            group = next((r["group"] for r in lines if r["group"]), "")
            whose = _list(next((r["stakeholders"] for r in lines if r["stakeholders"]), ""))
            colour = lambda c: f" color {c if NAME.match(c) else _quote(c)}" if c else ""
            body = "".join(f"    {r['range']}" + (f" [{r['unit']}]" if r["unit"] else "") + f" {r['category']}"
                           + (f" {_quote(r['label'])}" if r["label"] else "") + colour(r["color"]) + "\n" for r in lines)
            said = lambda key: next((r[key] for r in lines if r.get(key)), "")
            found[benchmark] = f"benchmark {benchmark}" + (f" {group}" if group else "") \
                + (f" stakeholders {', '.join(_quote(w) for w in whose)}" if whose else "") \
                + (f" because {_quote(said('because'))}" if said("because") else "") \
                + (f" from {_quote(said('origin'))}" if said("origin") else "") + " {\n" + body + "}"
    elif kind == "matrices":
        for row in rows:
            line = f"matrix {row['name']}"
            line += f" {_quote(row['description'])}" if row["description"] else ""
            line += f" of {row['of']}" if row["of"] else ""
            line += f" scope {row['scope']}" if row["scope"] else ""
            line += f" {{ {', '.join(_list(row['columns']))} }}" if row["columns"] else ""
            found[row["name"]] = line
    elif kind == "selections":
        for row in rows:
            found[row["name"]] = f"selection {row['name']}" + (f" {_quote(row['description'])}" if row["description"] else "") \
                + (f" {row['elements']}" if row.get("elements") in ("interfaces", "exchanges") else "") \
                + f" of {', '.join(_list(row['of']))}" + (f" where {row['where']}" if row["where"] else "") \
                + (f" carrier {row['carrier']}" if row["carrier"] else "")
    elif kind == "measures":
        for row in rows:
            found[row["name"]] = f"measure {row['name']}" + (f" = {row['formula']}" if row["formula"] else "") \
                + (f" [{row['unit']}]" if row["unit"] else "") + (f" {_quote(row['description'])}" if row["description"] else "")
    elif kind == "claims":
        for row in rows:
            who = _list(row["stakeholders"])
            found[row["name"]] = f"claim {row['name']}" + (f" {_quote(row['words'])}" if row["words"] else "") \
                + (f" by {', '.join(who)}" if who else "") + f" : {row['subject']} {row['op']} {row['value']}" \
                + (f" [{row['unit']}]" if row["unit"] else "") + (f" at {row['at']}" if row["at"] else "") \
                + (f" because {_quote(row['because'])}" if row.get("because") else "") \
                + (f" from {_quote(row['origin'])}" if row.get("origin") else "")
    elif kind == "scale_changes":
        for row in rows:
            end = lambda carrier, u: carrier + (f" [{u}]" if u else "")
            body = f"from {end(row['from'], row['from_unit'])} to {end(row['to'], row['to_unit'])} factor {row['factor']}"
            body += f" provider {row['provider']}" if row["provider"] else ""
            body += f" receiver {row['receiver']}" if row["receiver"] else ""
            found[row["name"]] = f"reprojector {row['name']} {row['kind']}" \
                + (f" {_quote(row['description'])}" if row["description"] else "") + " { " + body + " }"
    elif kind == "geolayers":
        for row in rows:
            line = f"geolayer {row['name']}" + (f" {_quote(row['description'])}" if row["description"] else "")
            line += f" from {row['source']} key {_quote(row['key'])}"
            line += f" of {row['of']}" if row["of"] else ""
            line += f" {{ {', '.join(_list(row['columns']))} }}" if row["columns"] else ""
            found[row["name"]] = line
    elif kind == "stakeholders":
        for row in rows:
            found[row["name"]] = f"stakeholder {row['name']}" + (f" {_quote(row['description'])}" if row["description"] else "") \
                + (" absent" + (f" {_quote(row['why'])}" if row.get("why") else "") if row.get("absent") else "")
    elif kind == "objections":
        for row in rows:
            found[row["name"]] = f"objection {row['name']} by {', '.join(_list(row['stakeholders']))}" \
                + (f" to {row['subject']}" if row["subject"] else "") + f" {_quote(row['words'])}" \
                + (f" from {_quote(row['origin'])}" if row["origin"] else "")
    elif kind == "framing":
        for row in rows:
            left = []
            for part in [x.strip() for x in row["left_out"].split(";") if x.strip()]:
                m = re.fullmatch(r"(.*?)\s*\((.*)\)", part)
                left.append(f"{_quote(m.group(1))} because {_quote(m.group(2))}" if m else _quote(part))
            who = _list(row["stakeholders"])
            found[row["question"]] = f"framing {_quote(row['question'])}" + (f" by {_quote(row['author'])}" if row["author"] else "") \
                + (f" for {', '.join(who)}" if who else "") \
                + (f" after {_quote(row['after'])}" + (f" because {_quote(row['after_why'])}" if row.get("after_why") else "")
                   if row.get("after") else "") + (f" leaves out {', '.join(left)}" if left else "")
    elif kind == "commitments":
        for row in rows:
            cuts = _list(row["cuts"])
            found[(row["provider"], row["receiver"])] = f"commitment {row['provider']} -> {row['receiver']}" \
                + (f" least {row['least']}" if row["least"] else "") + (f" most {row['most']}" if row["most"] else "") \
                + (f" [{row['unit']}]" if row["unit"] else "") + (f" cut in {', '.join(cuts)}" if cuts else "") \
                + (f" {_quote(row['note'])}" if row["note"] else "")
    elif kind == "sources":
        for row in rows:
            line = f"source {row['name']}" + (f" {row['kind']}" if row["kind"] else "")
            line += f" {_quote(row['location'])}" if row["location"] else ""
            line += f" cite {row['cite']}" if row["cite"] else ""
            pairs = [ATTRIBUTE.match(p.strip()) for p in row["attributes"].split(";") if p.strip()]
            if pairs:
                line += " {\n" + "".join(f"    @{m.group(1)} = {m.group(2).strip()}\n" for m in pairs if m) + "}"
            found[row["name"]] = line
    elif kind == "codes":
        grouped = {}
        for row in rows:
            grouped.setdefault(row["list"], []).append(row)
        for taxonomy, lines in grouped.items():
            description = next((r["description"] for r in lines if r["description"]), "")
            source = next((r["source"] for r in lines if r["source"]), "")
            codes = [r for r in lines if r["code"]]

            def written(parent, depth):
                out = ""
                for r in [c for c in codes if c["parent"] == parent]:
                    head = "    " * depth + r["code"] + (f" {_quote(r['label'])}" if r["label"] else "") \
                        + (f" weight {r['weight']}" if r["weight"] else "")
                    inside = written(r["code"], depth + 1)
                    out += head + (" {\n" + inside + "    " * depth + "}\n" if inside else "\n")
                return out
            found[taxonomy] = f"taxonomy {taxonomy}" + (f" {_quote(description)}" if description else "") \
                + (f" from {source}" if source else "") + " {\n" + written("", 1) + "}"
    elif kind == "mappings":
        grouped = {}
        for row in rows:
            grouped.setdefault(row["mapping"], []).append(row)
        for mapping, lines in grouped.items():
            first = lambda column: next((r[column] for r in lines if r[column]), "")
            body = "".join(f"    {r['origin']} -> {r['destination']}" + (f" weight {r['weight']}" if r["weight"] else "") + "\n"
                           for r in lines)
            found[mapping] = f"reclassify {mapping} from {first('from')} to {first('to')}" \
                + (f" source {first('source')}" if first("source") else "") + " {\n" + body + "}"
    elif kind == "limits":
        for row in rows:
            line = f"limit {row['interface']} {row['op']} {row['value']}"
            line += f" [{row['unit']}]" if row["unit"] else ""
            line += f" at {row['at']}" if row["at"] else ""
            line += f" {_quote(row['description'])}" if row["description"] else ""
            found[(row["interface"], row["op"], row["at"])] = line
    elif kind == "exchanges":
        for row in rows:
            line = f"exchange {row['provider']} -> {row['receiver']}"
            if row["how"] == "rest":
                line += " rest"
            elif row["how"]:
                line += f" {row['how']} {row['weight']}" + (f" [{row['unit']}]" if row["unit"] else "")
            line += f" by {row['by']}" if row["by"] else ""
            line += f" back {row['back']}" if row["back"] else ""
            line += f" at {row['at']}" if row["at"] else ""
            found[(row["provider"], row["receiver"], row["at"])] = line
    return found


def write(text, path, kind, rows):
    """The text with a sheet written into it. Statements whose rows did not change are left as
    they are written; those that changed are written again; those gone from the sheet go from
    the text; new ones are added after the last of their kind."""
    wrong = [w for w in check(text, path, kind, rows) if w["severity"] == "error"]
    if wrong:
        first = wrong[0]
        raise EditError(f"Row {first['row'] + 1}, {first['column']}: {first['message']}")
    doc = Document(text, path)
    now = _rows(doc, kind)
    wanted = _statements(kind, [row for _, row in _clean(kind, rows)])
    edits, kept = [], set()
    by_statement = {}
    for statement, row in now:
        by_statement.setdefault(id(statement), (statement, []))[1].append(row)
    for statement, own in by_statement.values():
        name, as_is = next(iter(_statements(kind, own).items()), ("", None))
        kept.add(name)
        if name not in wanted:
            edits.append((*doc.whole_lines(statement._tx_position, statement._tx_position_end), ""))
        elif wanted[name] != as_is:
            # What an exchange says between braces is not in the sheet: it stays
            tail, new = "", wanted[name]
            if _kind(statement) == "Exchange" and statement.attributes:
                whole = doc.text[statement._tx_position:statement._tx_position_end]
                tail = " " + whole[whole.index("{"):]
            if _kind(statement) == "Reprojector" and statement.properties is not None:
                # Its properties are not in the sheet either
                new = new[:-1] + "properties " + _slice(doc, statement.properties) + " }"
            edits.append((statement._tx_position, statement._tx_position_end, new + tail))
    text = _apply(text, edits)
    for name, statement in wanted.items():
        if name not in kept:
            doc = Document(text, path)
            text = _apply(text, _append(doc, "Solving" if name == "" and kind == "scenarios" else BY_KIND[kind]["statement"],
                                        statement))
    try:
        _parse(text, path)
    except TextXError as e:
        raise EditError(f"Not written, the text would not parse (line {e.line}): {getattr(e, 'message', e)}")
    return text


# The order of the sheets, as they are filled in: first the lists of codes everything else may
# name, then what the model is asked with, then who judges and how. A sheet not named here
# keeps its place after these.
ORDER = ["codes", "mappings", "parameters", "scenarios", "indicators", "matrices", "framing", "stakeholders",
         "benchmarks", "claims", "objections", "exchanges", "commitments"]
SHEETS.sort(key=lambda s: ORDER.index(s["kind"]) if s["kind"] in ORDER else len(ORDER))
