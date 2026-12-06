"""Workbooks of the old NIS to the text of a model.

    python -m nexus_core convert WORKBOOK.xlsx [-o MODEL.nxm]
    python -m nexus_core coverage DIRECTORY OUT_DIRECTORY

A workbook of the old NIS is a list of commands, one per sheet, run in order: each changes
what the ones before made. The text of a model is a set of statements in no order. So the
workbook is first run here, as the old NIS ran it, into a small model of processors,
interfaces and relations; that model is then written out.

What the old NIS did by itself is written out in full, so that the text says all there is:

* a processor cloned by ProcessorScalings is a processor of its own, with what it copied;
* a whole has an interface for every interface of its parts, to add them up;
* a processor with an interface of a kind of carrier has one of the carrier, to add up its kinds.

Only the commands of version 2 are read. A workbook with a sheet of a version 1 command is
not converted.
"""
import csv
import hashlib
import json
import re
import shutil
import sys
import warnings
from collections import defaultdict
from pathlib import Path

from . import units

# Sheet name to command, as the old NIS matched them: the longer names first
COMMANDS = [
    ("mapping", r"(Code)?HierarchiesMapping"), ("hierarchies", r"(Code)?Hierarchies"),
    ("parameters", r"(Parameters|Params)"), ("datasetdef", r"DatasetDef"),
    ("interface_types", r"InterfaceTypes"), ("processors", r"BareProcessors"),
    ("interfaces", r"Interfaces"), ("relationships", r"(Relationships|Relationship|Flows)"),
    ("scalings", r"ProcessorScalings?"), ("scale_map", r"ScaleChangeMaps?"),
    ("problem", r"ProblemStatement"), ("benchmarks", r"ScalarBenchmarks"),
    ("scalar_indicators", r"ScalarIndicators"), ("matrix_indicators", r"MatrixIndicators"),
    ("lcia", r"LCIAMethods"), ("datasetdata", r"DatasetData"), ("datasetqry", r"DatasetQry"),
    ("pedigree_matrices", r"PedigreeMatrices"), ("ref_provenance", r"RefProvenance"),
    ("ref_geographic", r"RefGeograph(ic|y)"), ("ref_bibliographic", r"RefBibliograph(ic|y)"),
    ("list_of_commands", r"ListOfCommands"), ("import_commands", r"ImportCommands"),
    ("metadata", r"Metadata"),
]
SOLVER = {"nissolverobserverspriority": "observers",
          "nissolvermissingvalueresolutionpolicy": "missing",
          "nissolverconflictingdataresolutionpolicy": "aggregation",
          "nissolveraggregationconflictresolutionpolicy": "aggregation",
          "nissolvercomputationsourcespriority": "rules"}
CHOICES = {"usezero": "zero", "invalidate": "invalidate", "takeupper": "upper", "takeloweraggregation": "lower",
           "takeloweraggregation": "lower"}
SOURCES = {"flow": "exchange", "scale": "scale", "scalechange": "back", "partofaggregation": "part_sum",
           "interfacetypeaggregation": "carrier_sum"}
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


class NotConverted(Exception):
    """The workbook is not one this converter reads."""


def command_of(sheet):
    for name, pattern in COMMANDS:
        if re.match(pattern + r"([ _].*)?$", sheet.strip(), re.I):
            return name
    return None


def text(value):
    """A cell as text: no typographic quotes or dashes, whole numbers without a point."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float) and value == int(value) and abs(value) < 1e15:
        return str(int(value))
    if isinstance(value, (int, float)):
        return repr(value)
    out = str(value).strip()
    for a, b in (("“", ""), ("”", ""), ("‘", "'"), ("’", "'"), ("–", "-"), ("—", "-"), ("\xa0", " ")):
        out = out.replace(a, b)
    return out.strip()


def quoted(value):
    return '"' + " ".join(str(value).replace("\\", "/").replace('"', "'").split()) + '"'


def truth(value, default=None):
    v = text(value).lower()
    return True if v in ("yes", "true", "y", "1") else False if v in ("no", "false", "n", "0") else default


class Carrier:
    def __init__(self, name):
        self.name, self.parent, self.sphere, self.role, self.unit = name, None, "", "flow", ""
        self.description, self.attributes = "", {}


class Interface:
    def __init__(self, name, carrier, processor):
        self.name, self.carrier, self.processor = name, carrier, processor
        self.direction, self.role, self.made, self.description = "", "", "", ""
        self.quantities = []          # dicts: value, unit, per, time, source, assessment, note


class Processor:
    def __init__(self, name):
        self.name, self.parents, self.children = name, [], []     # parents: (processor, weight)
        self.counts_as = {}                                        # id of a parent -> name of the processor it counts as there
        self.interfaces = {}          # lower name -> Interface
        self.side, self.system, self.kind, self.archetype = "", "", "", False
        self.level, self.group, self.description, self.attributes = "", "", "", {}
        self.accounted, self.cloned = True, ""

    @property
    def parent(self):
        return self.parents[0][0] if self.parents else None

    @property
    def path(self):
        return f"{self.parent.path}.{self.name}" if self.parent else self.name


class Converter:
    def __init__(self, path):
        self.path = Path(path)
        self.issues = []              # (severity, message)
        self.name = re.sub(r"\W", "_", self.path.stem)
        self.metadata, self.references, self.observers = {}, [], {}
        self.parameters, self.scenarios, self.solving = {}, defaultdict(dict), defaultdict(dict)
        self.hierarchies, self.mappings = {}, defaultdict(list)
        self.carriers, self.processors = {}, []
        self.flows, self.scales, self.scale_map = [], [], []
        self.benchmarks, self.indicators, self.matrices = defaultdict(list), [], []
        self.datasets = {}            # lower name -> {"name", "columns", "rows"}
        self.idents = {}

    # -- helpers -----------------------------------------------------------------

    def issue(self, message, severity="warning"):
        self.issues.append((severity, message))

    def ident(self, name):
        """A name as the language writes names: letters, digits and underscores."""
        out = re.sub(r"\W", "_", text(name))
        return "_" + out if out[:1].isdigit() else out or "_"

    def find(self, name):
        """A processor by its full name, or by its own name when only one has it."""
        key = text(name).lower()
        if not key:
            return None
        full = [p for p in self.processors if p.path.lower() == key]
        if full:
            return full[0]
        simple = [p for p in self.processors if p.name.lower() == key]
        if len(simple) > 1:
            self.issue(f"'{name}' names {len(simple)} processors; the first is taken")
        return simple[0] if simple else None

    def interface(self, processor, name):
        return processor.interfaces.get(text(name).lower()) if processor is not None else None

    def expression(self, value, processor=None):
        """An expression of the old NIS in the casing the model declares its names with."""
        value = text(value)
        try:
            return repr(float(value)) if "." in value or "e" in value.lower() else str(int(value))
        except ValueError:
            pass
        own = {i.name.lower(): i.name for i in processor.interfaces.values()} if processor is not None else {}
        parameters = {p.lower(): self.ident(p) for p in self.parameters}

        def named(match):
            word = match.group(0)
            return own.get(word.lower()) or parameters.get(word.lower()) or word
        return WORD.sub(named, value)

    # -- reading -----------------------------------------------------------------

    def sheets(self):
        import openpyxl
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            book = openpyxl.load_workbook(self.path, read_only=True, data_only=True)
        found = []
        for sheet in book.worksheets:
            rows = [list(r) for r in sheet.iter_rows(values_only=True) if any(c is not None for c in r)]
            found.append((sheet.title, command_of(sheet.title), rows))
        return found

    @staticmethod
    def records(rows):
        """Rows as dicts by the header, lower case; a column with no header is left out."""
        if not rows:
            return [], []
        header = [text(h).lower().replace(" ", "") for h in rows[0]]
        return header, [{h: r[i] for i, h in enumerate(header) if h and i < len(r) and r[i] is not None}
                        for r in rows[1:]]

    def run(self):
        sheets = self.sheets()
        old = [title for title, command, _ in sheets if command is None]
        if old:
            raise NotConverted(f"sheets of commands of version 1, or not commands: {', '.join(old)}")
        self.importing = {self.path.resolve()}
        self.run_sheets(sheets)
        self.complete()
        return self.write()

    def run_sheets(self, sheets):
        for title, command, rows in sheets:
            if command is None:
                self.issue(f"Sheet '{title}' is not of commands of version 2: left out", "error")
                continue
            if command == "metadata":
                for r in rows:
                    values = [text(c) for c in r[1:] if c is not None and text(c)]
                    if text(r[0]) and values:
                        self.metadata[text(r[0])] = ", ".join(values)
                continue
            if command == "datasetdata":
                self.dataset_data(title, rows)
                continue
            header, records = self.records(rows)
            handler = getattr(self, "read_" + command, None)
            if handler is None:
                if records:
                    self.issue(f"Sheet '{title}': command not converted yet ({len(records)} rows)", "error")
                continue
            for at, record in enumerate(records, start=2):
                if any("{" in text(v) and "}" in text(v) for v in record.values()):
                    expanded = self.expanded(record, title, at)
                else:
                    expanded = [record]
                for one in expanded:
                    try:
                        handler(one, header)
                    except NotConverted as e:
                        self.issue(f"Sheet '{title}', row {at}: {e}", "error")

    # -- datasets and rows written once for every row of a dataset ---------------------

    def dataset_data(self, title, rows):
        header, records = self.records(rows)
        named = title.strip()[len("DatasetData"):].strip(" _")
        if "datasetname" in header:
            for r in records:
                name = text(r.pop("datasetname", ""))
                data = self.datasets.setdefault(name.lower(), {"name": name, "columns": [], "rows": []})
                data["columns"] = [h for h in header if h and h != "datasetname"]
                data["rows"].append(r)
        else:
            self.datasets.setdefault("#" + title.strip().lower(), {"name": named or title, "columns": [h for h in header if h],
                                                                   "rows": records})

    def read_datasetdef(self, r, header):
        name = text(r.get("dataset") or r.get("datasetname"))
        location = text(r.get("datasetdatalocation"))
        if location.startswith("data://#"):
            sheet = "#" + location[len("data://#"):].strip().lower()
            if sheet in self.datasets:
                self.datasets[name.lower()] = {**self.datasets.pop(sheet), "name": name}
            else:
                self.datasets[name.lower()] = {"name": name, "columns": [], "rows": [], "sheet": sheet}
        elif location:
            self.issue(f"Dataset '{name}' is at '{location}': it is not read; write a source for it")

    def expanded(self, record, title, at):
        """A row with {dataset.column} in it: one row for each row of the dataset."""
        names = {m.split(".")[0].lower() for v in record.values()
                 for m in re.findall(r"([A-Za-z_]\w*\.[A-Za-z_]\w*)", text(v))}
        for data in self.datasets.values():           # data sheets that came after their definition
            if "sheet" in data and data["sheet"] in self.datasets:
                data.update({k: v for k, v in self.datasets[data["sheet"]].items() if k != "name"})
        found = [self.datasets[n] for n in names if n in self.datasets and self.datasets[n]["rows"]]
        if len(found) != 1:
            self.issue(f"Sheet '{title}', row {at}: its values are read from a dataset that is not in the "
                       f"workbook; the row is not converted", "error")
            return []
        data, out = found[0], []
        carriers_by = defaultdict(dict)
        for c in self.carriers.values():
            for k, v in c.attributes.items():
                carriers_by[k.lower()][text(v).lower()] = c.name
        for row in data["rows"]:
            def cell(match):
                inner = match.group(1).strip()
                call = re.match(r"InterfaceType\(\s*[\"'](\w+)[\"']\s*,\s*\w+\.(\w+)\s*\)", inner)
                if call:
                    return carriers_by[call.group(1).lower()].get(text(row.get(call.group(2).lower())).lower(), "")
                column = inner.split(".")[-1].lower()
                return text(row.get(column))
            out.append({k: (re.sub(r"\{([^{}]*)\}", cell, text(v)) if "{" in text(v) else v)
                        for k, v in record.items()})
        return out

    # -- commands ----------------------------------------------------------------

    def read_parameters(self, r, header):
        name = text(r.get("parameter"))
        if name:
            self.parameters[name] = {"value": text(r.get("value")), "type": text(r.get("type")).lower(),
                                     "domain": text(r.get("domain")), "group": text(r.get("group")),
                                     "description": text(r.get("description"))}

    def read_problem(self, r, header):
        scenario, name, value = text(r.get("scenario")), text(r.get("parameter")), text(r.get("value"))
        if not scenario or not name:
            return
        option = SOLVER.get(name.lower())
        if option is None:
            self.scenarios[scenario][name] = value
            if name.lower() not in {p.lower() for p in self.parameters}:
                self.parameters[name] = {"value": "", "type": "number", "domain": "", "group": "", "description": ""}
        elif option == "observers":
            self.scenarios[scenario]
            self.solving[scenario][option] = [x.strip() for x in value.split(",") if x.strip()]
        elif option == "rules":
            wanted = [SOURCES.get(x.strip().lower().replace("_", "")) for x in value.split(",")]
            self.solving[scenario][option] = [x for x in wanted if x]
        else:
            choice = CHOICES.get(value.lower().replace("_", ""))
            if choice in ("zero", "invalidate") and option == "aggregation" or choice is None:
                self.issue(f"Scenario '{scenario}': '{value}' is not a value of {name}")
            else:
                self.scenarios[scenario]      # the scenario exists, even with no parameter of its own
                self.solving[scenario][option] = choice

    def read_hierarchies(self, r, header):
        name = text(r.get("hierarchyname") or r.get("hierarchy"))
        code = text(r.get("code"))
        if name and code:
            codes = self.hierarchies.setdefault(name, {})
            codes[code.lower()] = {"code": code, "parent": text(r.get("parentcode")), "label": text(r.get("label")),
                                   "description": text(r.get("description"))}

    def read_mapping(self, r, header):
        origin = text(r.get("originhierarchy")) or text(r.get("origindataset"))
        destination = text(r.get("destinationhierarchy"))
        if origin and destination and text(r.get("origincode")) and text(r.get("destinationcode")):
            self.mappings[(text(r.get("origindataset")), text(r.get("originhierarchy")), destination)].append(
                (text(r.get("origincode")), text(r.get("destinationcode")), text(r.get("weight"))))

    def read_ref_provenance(self, r, header):
        self.reference(r, "provenance")

    def read_ref_bibliographic(self, r, header):
        self.reference(r, "bibliographic")

    def read_ref_geographic(self, r, header):
        self.reference(r, "geographic")

    def reference(self, r, kind):
        name = text(r.get("refid"))
        if name:
            self.references.append((name, kind, {k: text(v) for k, v in r.items() if k != "refid" and text(v)}))
            if kind == "provenance":
                self.observers[name.lower()] = name

    def read_interface_types(self, r, header):
        name = text(r.get("interfacetype"))
        if not name:
            return
        c = self.carriers.setdefault(name.lower(), Carrier(name))
        parent = text(r.get("parentinterfacetype"))
        if parent:
            c.parent = self.carriers.setdefault(parent.lower(), Carrier(parent))
        c.sphere = text(r.get("sphere")).lower() or c.sphere
        c.role = text(r.get("roegentype")).lower() or c.role
        c.unit = text(r.get("unit")) or c.unit
        c.description = text(r.get("description")) or c.description
        c.attributes.update({k[1:]: text(v) for k, v in r.items() if k.startswith("@")})

    def read_processors(self, r, header):
        name, parent_name = text(r.get("processor")), text(r.get("parentprocessor"))
        if not name:
            return
        parent = self.find(parent_name) if parent_name else None
        if parent_name and parent is None:
            raise NotConverted(f"parent processor '{parent_name}' is not declared before")
        if "." in name:
            p = self.find(name)
            if p is None:
                above = self.find(name.rsplit(".", 1)[0])
                if above is None:
                    raise NotConverted(f"'{name}': no processor '{name.rsplit('.', 1)[0]}' to be under")
                p = self.new_processor(name.rsplit(".", 1)[1], above)
        elif parent is not None:
            p = next((c for c in parent.children if c.name.lower() == name.lower()), None)
        else:
            p = next((x for x in self.processors if not x.parents and x.name.lower() == name.lower()), None)
        weight = text(r.get("parentprocessorweight"))
        if p is None:
            p = self.new_processor(name, parent, weight)
        elif parent is not None and all(x is not parent for x, _ in p.parents):
            p.parents.append((parent, weight))
            parent.children.append(p)
        p.side = text(r.get("subsystemtype") or r.get("processortype")).lower() or p.side
        p.system = text(r.get("system")) or p.system
        p.kind = text(r.get("functionalorstructural")).lower() or p.kind
        if text(r.get("instanceorarchetype")):
            p.archetype = text(r.get("instanceorarchetype")).lower() == "archetype"
        p.accounted = truth(r.get("accounted"), p.accounted)
        p.level = text(r.get("level") or r.get("@level")) or p.level
        p.group = text(r.get("processorgroup")) or p.group
        p.description = text(r.get("description")) or p.description
        for key in ("stock", "behaveas", "geolocationref", "geolocationcode", "geolocationlatlong", "alias"):
            if text(r.get(key)):
                p.attributes[key] = text(r.get(key))
        p.attributes.update({k[1:]: text(v) for k, v in r.items() if k.startswith("@") and k != "@level"})
        for pair in re.split(r"[,;]", text(r.get("attributes"))):
            if "=" in pair:
                key, value = pair.split("=", 1)
                p.attributes[key.strip()] = value.strip().strip('"')
        if text(r.get("behaveas")) and parent is not None:
            p.counts_as[id(parent)] = text(r.get("behaveas"))
        clone = text(r.get("cloneprocessor"))
        if clone:
            original = self.find(clone)
            if original is None:
                raise NotConverted(f"processor to clone '{clone}' is not declared before")
            self.copy_into(original, p, {})

    def new_processor(self, name, parent=None, weight=""):
        p = Processor(name)
        if parent is not None:
            p.parents.append((parent, weight))
            parent.children.append(p)
        self.processors.append(p)
        return p

    def read_interfaces(self, r, header):
        processor_name = text(r.get("processor"))
        if not processor_name:
            return
        p = self.find(processor_name)
        if p is None:
            raise NotConverted(f"processor '{processor_name}' is not declared")
        carrier_name = text(r.get("interfacetype"))
        name = text(r.get("interface")) or carrier_name
        if not name:
            return
        i = self.interface(p, name)
        if i is None:
            carrier = self.carriers.get(carrier_name.lower() or name.lower())
            if carrier is None:
                raise NotConverted(f"interface type '{carrier_name or name}' is not declared")
            i = p.interfaces[name.lower()] = Interface(name, carrier, p)
        orientation = text(r.get("orientation")).lower()
        i.direction = {"input": "in", "output": "out"}.get(orientation, i.direction)
        i.role = text(r.get("roegentype")).lower() or i.role
        value = text(r.get("value"))
        if value:
            per, per_unit = text(r.get("relativeto")), ""
            match = re.match(r"(\S+)\s*\[?\s*([^\]\s]*)\s*\]?$", per)
            if per and match:
                per, per_unit = match.group(1), match.group(2)
            source = text(r.get("source")).strip("[]")
            if source and source.lower() not in self.observers:
                self.observers[source.lower()] = source
            i.quantities.append({
                "value": value, "unit": text(r.get("unit")), "per": per, "per_unit": per_unit,
                "time": text(r.get("time")), "source": source, "assessment": text(r.get("assessment")),
                "uncertainty": text(r.get("uncertainty")), "pedigree": text(r.get("pedigree")),
                "note": text(r.get("comments"))})

    def read_scale_map(self, r, header):
        self.scale_map.append({k: text(r.get(k)) for k in (
            "origininterfacetype", "destinationinterfacetype", "origincontext", "destinationcontext", "scale",
            "originunit", "destinationunit")})

    def selection(self, name):
        """The processors a cell names: one, or those a selector with ".." matches."""
        name = text(name)
        if ".." not in name:
            p = self.find(name)
            return [p] if p is not None else []
        pattern = re.compile(re.sub(r"\\\.\\\.", ".*", re.escape(name)).replace(r"\*", "[^.]*"), re.I)
        return [p for p in self.processors if pattern.fullmatch(p.path)]

    def read_relationships(self, r, header):
        origins = text(r.get("originprocessors") or r.get("originprocessor"))
        destinations = text(r.get("destinationprocessors") or r.get("destinationprocessor"))
        kind = text(r.get("relationtype")).lower().replace(" ", "").replace("-", "").replace("_", "")
        if not origins or not destinations:
            return
        sources, targets = self.selection(origins), self.selection(destinations)
        if not sources or not targets:
            raise NotConverted(f"processor '{origins if not sources else destinations}' is not declared")
        for a in sources:
            for b in targets:
                self.relate(a, b, kind, r)

    def relate(self, a, b, kind, r):
        if kind in ("|", "partof"):
            if all(x is not a for x, _ in b.parents):
                b.parents.append((a, text(r.get("weight"))))
                a.children.append(b)
            return
        first = text(r.get("origininterface")) or text(r.get("destinationinterface"))
        second = text(r.get("destinationinterface")) or text(r.get("origininterface"))
        origin, destination = self.interface(a, first), self.interface(b, second)
        if kind in (">", "<", "flow"):
            # A flow that names a type of interface one of its ends does not have: the end gets
            # it, since the relation says it is there. The old NIS dropped the relation instead.
            def given(processor, name, out):
                carrier = self.carriers.get(name.lower())
                if carrier is None:
                    return None
                new = processor.interfaces[name.lower()] = Interface(carrier.name, carrier, processor)
                new.direction, new.role, new.made = "out" if out else "in", carrier.role or "flow", "by the flow that names it"
                self.issue(f"{processor.name} has no interface '{name}', which a flow "
                           f"{'from' if out else 'into'} it names: it is given one")
                return new
            if origin is None:
                origin = given(a, first, kind != "<")
            if destination is None:
                destination = given(b, second, kind == "<")
        if origin is None or destination is None:
            missing = f"{a.name}:{first}" if origin is None else f"{b.name}:{second}"
            self.issue(f"Relation {a.name}:{first} {kind} {b.name}:{second} left out: the interface "
                       f"'{missing}' does not exist (the old NIS left it out too)")
            return
        weight = text(r.get("weight"))
        if kind in (">", "<", "flow"):
            if kind == "<":
                a, b, origin, destination = b, a, destination, origin
            back = self.interface(origin.processor, r.get("backinterface")) if text(r.get("backinterface")) else None
            by = ""
            if origin.carrier is not destination.carrier:
                by = text(r.get("changeoftypescale")) or self.change(origin, destination)
                if not by:
                    self.issue(f"Flow {a.name}:{origin.name} > {b.name}:{destination.name} changes the type of "
                               f"interface and no ScaleChangeMap gives the scale: one unit for one is taken")
            self.flows.append({"origin": origin, "destination": destination, "weight": weight, "back": back,
                               "by": by})
        elif kind == "scale":
            self.scales.append({"origin": origin, "destination": destination, "factor": weight or "1"})
        elif kind == "scalechange":
            self.scales.append({"origin": origin, "destination": destination,
                                "factor": self.change(origin, destination) or weight or "1"})
        else:
            raise NotConverted(f"relation of type '{text(r.get('relationtype'))}' is not converted")

    def change(self, origin, destination):
        """The scale between two types of interface, by the ScaleChangeMap entry whose contexts
        hold the two processors; the most specific one. As text, in the units of the interfaces."""
        def above(processor, context):
            if not context:
                return 1000
            depth, seen, level = 0, set(), [processor]
            while level:
                if any(p.name.lower() == context.lower() or p.path.lower() == context.lower() for p in level):
                    return depth
                seen.update(id(p) for p in level)
                level = [x for p in level for x, _ in p.parents if id(x) not in seen]
                depth += 1
            return None
        best = None
        for entry in self.scale_map:
            if entry["origininterfacetype"].lower() != origin.carrier.name.lower() or \
                    entry["destinationinterfacetype"].lower() != destination.carrier.name.lower():
                continue
            near = above(origin.processor, entry["origincontext"]), above(destination.processor, entry["destinationcontext"])
            if None in near:
                continue
            if best is None or sum(near) < best[0]:
                best = (sum(near), entry)
        if best is None:
            return ""
        entry = best[1]
        scale = self.expression(entry["scale"])
        # The scale is said from one unit to another: brought to those of the two interfaces
        a = units.factor(origin.carrier.unit, entry["originunit"]) if entry["originunit"] else 1.0
        b = units.factor(entry["destinationunit"], destination.carrier.unit) if entry["destinationunit"] else 1.0
        factor = (a or 1.0) * (b or 1.0)
        return scale if abs(factor - 1.0) < 1e-12 else f"({scale}) * {factor!r}"

    def read_scalings(self, r, header):
        invoking, requested = self.find(r.get("invokingprocessor")), self.find(r.get("requestedprocessor"))
        kind = text(r.get("scalingtype")).lower()
        if invoking is None or requested is None:
            raise NotConverted(f"processor '{text(r.get('invokingprocessor') if invoking is None else r.get('requestedprocessor'))}' "
                               f"is not declared")
        if kind in ("cloneandscale", "clone", "clonescaled"):
            above = self.find(r.get("newparentprocessor")) or invoking
            name = text(r.get("newprocessorname")) if kind != "clonescaled" else ""
            target = self.clone(requested, above, name or requested.name)
            if text(r.get("newsubsystemtype")):
                target.side = text(r.get("newsubsystemtype")).lower()
        else:
            target = requested
        first, second = text(r.get("invokinginterface")), text(r.get("requestedinterface"))
        scale = text(r.get("scale")) or "1"
        if kind in ("cloneandscale", "scale"):
            origin, destination = self.interface(invoking, first), self.interface(target, second)
            if origin is None or destination is None:
                raise NotConverted(f"interface '{first if origin is None else second}' not found for the scaling "
                                   f"of '{requested.name}' by '{invoking.name}'")
            if origin.carrier is not destination.carrier:
                change = self.change(origin, destination)
                scale = f"({scale}) * ({change})" if change else scale
            self.scales.append({"origin": origin, "destination": destination, "factor": scale})
        elif kind == "clonescaled":
            # What the clone has for each unit of the interface is multiplied here, once and for all
            for i in target.interfaces.values():
                for q in i.quantities:
                    if q["per"].lower() == second.lower():
                        q["value"], q["per"] = f"({q['value']}) * ({scale})", ""
        elif kind != "clone":
            raise NotConverted(f"scaling of type '{text(r.get('scalingtype'))}' is not converted")

    def clone(self, original, above, name):
        """A copy of a processor and of all it holds, as a part of another: as the old NIS did it,
        with the relations of what is copied, an end outside staying where it was."""
        copies = {}
        top = Processor(name)
        top.parents.append((above, ""))
        above.children.append(top)
        self.processors.append(top)
        self.copy_into(original, top, copies, above)
        for relation in list(self.flows):
            if any(id(relation[k]) in copies for k in ("origin", "destination", "back") if relation[k] is not None):
                self.flows.append({**relation, **{k: copies.get(id(relation[k]), relation[k])
                                                  for k in ("origin", "destination", "back") if relation[k] is not None}})
        for relation in list(self.scales):
            if id(relation["origin"]) in copies or id(relation["destination"]) in copies:
                self.scales.append({**relation, **{k: copies.get(id(relation[k]), relation[k])
                                                   for k in ("origin", "destination")}})
        return top

    def copy_into(self, original, copy, copies, above=None):
        for key in ("side", "system", "kind", "level", "group", "description", "accounted"):
            setattr(copy, key, getattr(original, key))
        copy.attributes, copy.cloned = dict(original.attributes), original.path
        copy.archetype = original.archetype
        if above is not None:
            # Where it sits, and whether it is counted, are those of who asked for it
            copy.side, copy.system, copy.archetype = above.side, above.system, above.archetype
        for key, i in original.interfaces.items():
            new = copy.interfaces[key] = Interface(i.name, i.carrier, copy)
            new.direction, new.role, new.description = i.direction, i.role, i.description
            new.quantities = [dict(q) for q in i.quantities]
            copies[id(i)] = new
        for child in list(original.children):
            if child.parent is not original or child is copy:
                continue
            inner = Processor(child.name)
            inner.parents.append((copy, next(w for x, w in child.parents if x is original)))
            copy.children.append(inner)
            self.processors.append(inner)
            self.copy_into(child, inner, copies, copy if above is not None else None)

    def read_benchmarks(self, r, header):
        name = text(r.get("benchmark"))
        if name and text(r.get("range")):
            self.benchmarks[name].append({k: text(r.get(k)) for k in ("benchmarkgroup", "stakeholders", "range", "unit",
                                                                       "category", "label", "description")})

    def read_scalar_indicators(self, r, header):
        if text(r.get("indicator")) and text(r.get("formula")):
            self.indicators.append({"name": text(r.get("indicator")), "local": bool(truth(r.get("local"), False)),
                                    "formula": text(r.get("formula")), "benchmark": text(r.get("benchmark")),
                                    "description": text(r.get("description")), "unit": text(r.get("unit"))})

    def read_matrix_indicators(self, r, header):
        if text(r.get("indicator")):
            columns = [x.strip() for key in ("interfaces", "indicators") for x in text(r.get(key)).split(",") if x.strip()]
            self.matrices.append({"name": text(r.get("indicator")), "scope": text(r.get("scope")).lower() or "total",
                                  "processors": text(r.get("processors")), "columns": columns,
                                  "description": text(r.get("description"))})

    def read_import_commands(self, r, header):
        """The commands of another workbook, all or those of the worksheets named, run here as if
        they were written in this one: that is what the old NIS did. The workbook is looked for
        by its file name beside this one, since the address written is often of another machine."""
        where = text(r.get("workbook"))
        if not where:
            return
        name = re.split(r"[/\\]", where.split("#")[0])[-1]
        found = self.path.parent / name
        if not found.is_file():
            self.issue(f"ImportCommands: '{where}' is not beside this workbook as '{name}'; its commands are "
                       f"not brought in", "error")
            return
        if found.resolve() in self.importing:
            self.issue(f"ImportCommands: '{name}' imports itself, directly or through others", "error")
            return
        only = {s.strip().lower() for s in re.split(r"[,;]", text(r.get("worksheets"))) if s.strip()}
        mine, self.path = self.path, found
        self.importing.add(found.resolve())
        try:
            sheets = [s for s in self.sheets() if not only or s[0].strip().lower() in only]
            self.issue(f"ImportCommands: {len(sheets)} sheet(s) of '{name}' are brought in"
                       + (f" ({', '.join(sorted(only))})" if only else ""), "info")
            self.run_sheets([s for s in sheets if s[1] != "metadata"])
        finally:
            self.path = mine
            self.importing.discard(found.resolve())

    def read_list_of_commands(self, r, header):
        pass

    def read_pedigree_matrices(self, r, header):
        pass

    def read_datasetqry(self, r, header):
        if not getattr(self, "_query_told", False):
            self._query_told = True
            self.issue("DatasetQry: a query of an outside dataset is not converted; write a source and a "
                       "query for it in the model", "error")

    def read_lcia(self, r, header):
        raise NotConverted("LCIAMethods are not converted yet")

    # -- what the old NIS made by itself ---------------------------------------------

    def complete(self):
        """Interfaces the old solver made on its own: of a whole, one for each of its parts'; of a
        processor, one for the carrier of which it has kinds."""
        done = set()

        def up(whole):
            if id(whole) in done:
                return
            done.add(id(whole))
            for part in whole.children:
                up(part)
                if part.archetype != whole.archetype:
                    continue
                for key, i in list(part.interfaces.items()):
                    if key not in whole.interfaces and i.made != "kinds":
                        new = whole.interfaces[key] = Interface(i.name, i.carrier, whole)
                        new.direction, new.role, new.made = i.direction, i.role, "parts"
        for p in list(self.processors):
            up(p)
        for p in self.processors:
            for i in list(p.interfaces.values()):
                carrier = i.carrier
                while carrier.parent is not None:
                    carrier = carrier.parent
                    same = [o for o in p.interfaces.values() if o.carrier is carrier and o.direction == i.direction]
                    if not same:
                        name = carrier.name
                        if name.lower() in p.interfaces:
                            name = f"{name}_{i.direction or 'held'}"
                        if name.lower() in p.interfaces:
                            break
                        new = p.interfaces[name.lower()] = Interface(name, carrier, p)
                        new.direction, new.role, new.made = i.direction, i.role, "kinds"

    # -- writing -----------------------------------------------------------------

    def unit(self, value):
        value = text(value)
        return f" [{value}]" if value else ""

    def write(self):
        out = []
        w = out.append
        title = self.metadata.get("Title") or self.metadata.get("Case study name") or self.metadata.get("Case Study Name") or ""
        w(f"// Converted from the workbook '{self.path.name}' of the old NIS.")
        w(f"model {self.ident(self.name)}" + (f" {quoted(title)}" if title else ""))
        for key, value in self.metadata.items():
            w(f"    @{self.ident(key.split(',')[0].lower().replace(' ', '_'))} = {quoted(value)}")
        w("")
        observers = dict(self.observers)
        for name, kind, attributes in self.references:
            if kind == "provenance":
                continue
            w(f"reference {self.ident(name)} {kind}" + (" {" if attributes else ""))
            for key, value in attributes.items():
                w(f"    @{self.ident(key)} = {quoted(value)}")
            if attributes:
                w("}")
        provenance = {name.lower(): attributes for name, kind, attributes in self.references if kind == "provenance"}
        for key, name in observers.items():
            attributes = provenance.get(key, {})
            w(f"source {self.ident(name)}" + (" {" if attributes else ""))
            for k, value in attributes.items():
                w(f"    @{self.ident(k)} = {quoted(value)}")
            if attributes:
                w("}")
        if observers or self.references:
            w("")
        for name, data in self.datasets.items():
            if name.startswith("#") or not data["rows"]:
                continue
            file = f"{self.ident(self.name)}_{self.ident(data['name'])}.csv"
            self.tables[file] = data
            w(f"source {self.ident(data['name'])} table {quoted(file)}")
        for name, p in self.parameters.items():
            kinds = {"number": "number", "code": "code", "boolean": "boolean", "string": "string"}
            line = f"parameter {self.ident(name)}"
            if p["type"] in kinds:
                line += f" : {kinds[p['type']]}"
            if p["value"]:
                line += f" = {self.expression(p['value'])}"
            if p["group"]:
                line += f" group {self.ident(p['group'])}"
            if p["description"]:
                line += f" {quoted(p['description'])}"
            w(line)
        if self.parameters:
            w("")
        for name, codes in self.hierarchies.items():
            w(f"taxonomy {self.ident(name)} {{")

            def code_lines(parent, depth):
                for c in codes.values():
                    if c["parent"].lower() != parent:
                        continue
                    below = any(x["parent"].lower() == c["code"].lower() for x in codes.values())
                    label = f" {quoted(c['label'])}" if c["label"] else ""
                    w("    " * depth + f"{self.code(c['code'])}{label}" + (" {" if below else ""))
                    if below:
                        code_lines(c["code"].lower(), depth + 1)
                        w("    " * depth + "}")
            code_lines("", 1)
            for c in codes.values():
                if c["parent"] and c["parent"].lower() not in codes:
                    w(f"    {self.code(c['code'])}")
            w("}")
        for at, ((dataset, origin, destination), maps) in enumerate(self.mappings.items()):
            name = self.ident(f"{dataset or origin}_{origin}_to_{destination}" if dataset else f"{origin}_to_{destination}")
            w(f"reclassify {name} from {self.ident(origin or dataset)} to {self.ident(destination)} {{")
            for a, b, weight in maps:
                w(f"    {self.code(a)} -> {self.code(b)}" + (f" weight {self.expression(weight)}" if weight else ""))
            w("}")
        if self.hierarchies or self.mappings:
            w("")
        written = set()

        def carrier_line(c):
            if c.name.lower() in written:
                return
            if c.parent is not None:
                carrier_line(c.parent)
            written.add(c.name.lower())
            line = f"carrier {self.ident(c.name)}"
            if c.parent is not None:
                line += f" in {self.ident(c.parent.name)}"
            line += self.unit(c.unit)
            if c.sphere in ("biosphere", "technosphere"):
                line += f" {c.sphere}"
            if c.description:
                line += f" {quoted(c.description)}"
            if c.attributes:
                line += " { " + " ".join(f"@{self.ident(k)} = {quoted(v)}" for k, v in c.attributes.items()) + " }"
            w(line)
        for c in self.carriers.values():
            carrier_line(c)
        w("")
        for p in self.processors:
            if not p.parents:
                self.processor_lines(p, 0, w)
                w("")
        # A part of more than one whole, or one that adds to its whole less than all of itself
        parts = [(p, whole, weight) for p in self.processors for at, (whole, weight) in enumerate(p.parents)
                 if at or weight or id(whole) in p.counts_as]
        for p, whole, weight in parts:
            line = f"part {self.ref(p)} of {self.ref(whole)}" + (f" weight {self.expression(weight)}" if weight else "")
            like = self.find(p.counts_as[id(whole)]) if id(whole) in p.counts_as else None
            if id(whole) in p.counts_as and like is None:
                self.issue(f"'{p.name}' behaves as '{p.counts_as[id(whole)]}', which is not declared", "error")
            w(line + (f" as {self.ref(like)}" if like is not None else ""))
        if parts:
            w("")
        self.relation_lines(w)
        for name, ranges in self.benchmarks.items():
            group = ranges[0]["benchmarkgroup"].lower()
            whose = [s.strip() for r in ranges for s in re.split(r"[,;]", r.get("stakeholders") or "") if s.strip()]
            w(f"benchmark {self.ident(name)}" + (f" {group}" if group in ("feasibility", "viability", "desirability") else "")
              + (" stakeholders " + ", ".join(quoted(s) for s in dict.fromkeys(whose)) if whose else "") + " {")
            for r in ranges:
                w(f"    {r['range']}{self.unit(r['unit'])} {self.ident(r['category'] or r['label'] or 'range')}"
                  + (f" {quoted(r['label'])}" if r["label"] else ""))
            w("}")
        for i in self.indicators:
            formula = self.formula(i["formula"], i["local"])
            line = f"indicator {self.ident(i['name'])}" + (" local" if i["local"] else "") + f" = {formula}{self.unit(i['unit'])}"
            if i["benchmark"]:
                line += " benchmarks " + ", ".join(self.ident(b.strip()) for b in i["benchmark"].split(",") if b.strip())
            if i["description"]:
                line += f" {quoted(i['description'])}"
            w(line)
        for m in self.matrices:
            line = f"matrix {self.ident(m['name'])}" + (f" {quoted(m['description'])}" if m["description"] else "")
            selector = m["processors"].replace("//", "..").replace("/", ".")
            if selector and selector not in ("..*", "*", ".."):
                line += f" of {selector}"
            if m["scope"] in ("internal", "external"):
                line += f" scope {m['scope']}"
            if m["columns"]:
                line += " { " + ", ".join(self.ident(c) for c in m["columns"]) + " }"
            w(line)
        if self.benchmarks or self.indicators or self.matrices:
            w("")
        shared = None
        if self.solving and len(self.solving) == len(self.scenarios) and \
                len({json.dumps(v, sort_keys=True) for v in self.solving.values()}) == 1:
            shared = next(iter(self.solving.values()))
            w("solving { " + self.options(shared) + " }")
        for name, settings in self.scenarios.items():
            w(f"scenario {self.ident(name)} {{")
            for parameter, value in settings.items():
                w(f"    {self.ident(self.declared(parameter))} = {self.expression(value)}")
            if shared is None and self.solving.get(name):
                w("    solving { " + self.options(self.solving[name]) + " }")
            w("}")
        return "\n".join(out).rstrip() + "\n"

    tables = {}

    def declared(self, parameter):
        return next((p for p in self.parameters if p.lower() == parameter.lower()), parameter)

    def options(self, o):
        parts = []
        if o.get("observers"):
            parts.append("observers " + ", ".join(self.ident(self.observers.get(x.lower(), x)) for x in o["observers"]))
        if o.get("rules"):
            parts.append("rules " + ", ".join(o["rules"]))
        for key in ("aggregation", "missing"):
            if o.get(key):
                parts.append(f"{key} {o[key]}")
        return "  ".join(parts)

    @staticmethod
    def code(value):
        return re.sub(r"[^A-Za-z0-9_-]", "_", text(value)).strip("-") or "_"

    def ref(self, p):
        return ".".join(self.ident(x) for x in p.path.split("."))

    def iref(self, i):
        return f"{self.ref(i.processor)}.{self.ident(i.name)}"

    def formula(self, formula, local):
        """Names of an indicator: X_Input and X_Output of the old NIS are X_in and X_out here."""
        formula = self.expression(formula)

        def named(match):
            word = match.group(0)
            for old, new in (("_Input", "_in"), ("_Output", "_out"), ("_input", "_in"), ("_output", "_out")):
                if word.endswith(old):
                    base = word[:-len(old)]
                    carrier = self.carriers.get(base.lower())
                    return (carrier.name if carrier else base) + new
            return word
        return WORD.sub(named, formula) if local else formula

    def processor_lines(self, p, depth, w):
        pad = "    " * depth
        above = p.parent
        outside = p.side == "external" and (above is None or above.side != "external")
        head = pad + ("archetype " if p.archetype and (above is None or not above.archetype) else "") + f"processor {self.ident(p.name)}"
        if p.description:
            head += f" {quoted(p.description)}"
        w(head + " {")
        inner = pad + "    "
        if p.cloned:
            w(inner + f"// a copy of {p.cloned}")
        if p.side in ("local", "environment", "externalenvironment", "external") and \
                p.side != (above.side if above is not None and above.side else "local"):
            w(inner + f"scope {p.side}")
        del outside
        if p.system and p.system != (above.system if above is not None else ""):
            w(inner + f"system {self.ident(p.system)}")
        if p.kind in ("functional", "structural", "notional") and p.kind != (above.kind if above is not None else ""):
            w(inner + f"kind {p.kind}")
        if re.fullmatch(r"[A-Za-z_]\w*([+-]\d+)?", p.level or "") and p.level != (above.level if above is not None else ""):
            w(inner + f"level {p.level}")
        if p.group:
            w(inner + f"group {self.ident(p.group)}")
        if not p.accounted:
            w(inner + "@accounted = false")
        for key, value in p.attributes.items():
            w(inner + f"@{self.ident(key)} = {quoted(value)}")
        for i in p.interfaces.values():
            role = i.role or i.carrier.role or "flow"
            role = role if role in ("flow", "fund", "stock") else "flow"
            direction = i.direction
            if role == "flow" and not direction:
                direction = "in"
                self.issue(f"Interface {p.path}:{i.name} is a flow with no orientation; 'in' is taken")
            line = f"{role}{' ' + direction if direction else ''} {self.ident(i.name)} : {self.ident(i.carrier.name)}"
            if i.made:
                line += f"    // made to add up its {i.made}" if i.made in ("kinds", "parts") else f"    // made {i.made}"
            w(inner + line)
        for i in p.interfaces.values():
            for q in i.quantities:
                w(inner + self.quantity_line(p, i, q))
        for child in p.children:
            if child.parent is p:
                self.processor_lines(child, depth + 1, w)
        w(pad + "}")

    def quantity_line(self, p, i, q):
        value = self.expression(q["value"], p)
        line = f"{self.ident(i.name)} = {value}"
        if q["per"]:
            other = self.interface(p, q["per"])
            if other is None:
                self.issue(f"{p.path}:{i.name} is relative to '{q['per']}', which is not an interface of the "
                           f"processor; the value is written as it is", "error")
            else:
                # Said for each unit of the other interface: in the unit that one is kept in
                factor = units.factor(other.carrier.unit, q["per_unit"]) if q["per_unit"] else 1.0
                if factor is not None and abs(factor - 1.0) > 1e-12:
                    line = f"{self.ident(i.name)} = ({value}) * {factor!r}"
                line += self.unit(q["unit"]) + f" per {self.ident(other.name)}"
        if not q["per"] or self.interface(p, q["per"]) is None:
            line += self.unit(q["unit"])
        time = q["time"]
        if time and time.lower() not in ("year", "month"):
            line += f" at {time.replace(' ', '')}" if re.fullmatch(r"[\d\-. ]+", time) else f" at {quoted(time)}"
        if q["source"]:
            line += f" from {self.ident(self.observers.get(q['source'].lower(), q['source']))}"
        if q["assessment"]:
            line += f" assessment {quoted(q['assessment'])}"
        if q["pedigree"]:
            line += f" pedigree {quoted(q['pedigree'])}"
        note = "; ".join(x for x in (q["note"], f"uncertainty {q['uncertainty']}" if q["uncertainty"] else "") if x)
        if note:
            line += f" note {quoted(note)}"
        return line

    def relation_lines(self, w):
        live = lambda i: not i.processor.archetype
        flows = [f for f in self.flows if live(f["origin"]) and live(f["destination"])
                 and (f["back"] is None or live(f["back"]))]
        dropped = len(self.flows) - len(flows)
        seen, unique = set(), []
        for f in flows:
            key = (id(f["origin"]), id(f["destination"]))
            if key not in seen:
                seen.add(key)
                unique.append(f)
        outgoing = defaultdict(list)
        for f in unique:
            outgoing[id(f["origin"])].append(f)
        for f in unique:
            line = f"exchange {self.iref(f['origin'])} -> {self.iref(f['destination'])}"
            others = outgoing[id(f["origin"])]
            unweighted = [o for o in others if not o["weight"]]
            if f["weight"]:
                line += f" share {self.expression(f['weight'])}"
            elif len(others) > 1 and len(unweighted) == 1:
                line += " rest"                   # what the other exchanges of the provider leave
            elif len(unweighted) > 1:
                line += " origin 1"               # each receiver takes what it needs: the provider gives the sum
            if f["by"]:
                line += f" by {f['by']}"
            if f["back"] is not None:
                line += f" back {self.iref(f['back'])}"
            w(line)
        if unique:
            w("")
        scales = [s for s in self.scales if live(s["origin"]) and live(s["destination"])]
        dropped += len(self.scales) - len(scales)
        seen = set()
        for s in scales:
            key = (id(s["origin"]), id(s["destination"]))
            if key in seen:
                continue
            seen.add(key)
            w(f"scale {self.iref(s['origin'])} -> {self.iref(s['destination'])} by {self.expression(s['factor'])}")
        if scales:
            w("")
        if dropped:
            self.issue(f"{dropped} relation(s) with an end in an archetype are not written: an archetype is "
                       f"not counted, its copies are", "info")


def convert(path, out=None):
    """A workbook to the text of a model. Returns (text, issues); writes it when "out" is given,
    with the tables it reads beside it."""
    converter = Converter(path)
    converter.tables = {}
    model = converter.run()
    if out is not None:
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(model)
        for file, data in converter.tables.items():
            with open(out.parent / file, "w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(data["columns"])
                for row in data["rows"]:
                    writer.writerow([text(row.get(c)) for c in data["columns"]])
    return model, converter.issues


def coverage(directory, out):
    """Every workbook under a directory: converted, built, solved. One row each."""
    from . import store
    from .build import build
    from .solve import solve
    directory, out = Path(directory), Path(out)
    rows = []
    for path in sorted(directory.rglob("*.xlsx")):
        row = {"workbook": str(path.relative_to(directory)), "status": "", "converted": False, "built": False,
               "solved": False, "issues": [], "determined": 0, "undetermined": 0, "conflicts": 0}
        rows.append(row)
        target = out / path.relative_to(directory).with_suffix(".nxm")
        try:
            _, issues = convert(path, target)
        except NotConverted as e:
            row["status"], row["issues"] = "version 1", [str(e)]
            continue
        except Exception as e:  # a workbook this converter cannot follow: told, and on to the next
            row["status"], row["issues"] = "conversion failed", [f"{type(e).__name__}: {e}"]
            continue
        row["issues"] = [f"{severity}: {message}" for severity, message in issues if severity != "info"]
        row["converted"] = not any(severity == "error" for severity, _ in issues)
        result = build(target)
        errors = [i for i in result["issues"] if i["severity"] == "error"]
        row["issues"] += [f"build line {i['line']}: {i['message']}" for i in errors[:5]]
        if result["build_id"] is None:
            row["status"] = "does not build"
            continue
        row["built"] = True
        folder = store.build_dir(result["build_id"])
        try:
            for scenario in result["meta"]["scenarios"]:
                summary = solve(folder, scenario["name"])
                for key, name in (("determined", "determined"), ("determined", "multiply determined"),
                                  ("undetermined", "undetermined"), ("conflicts", "conflict")):
                    row[key] += summary["status"][name]
            row["solved"] = True
            row["status"] = "complete" if row["converted"] else "partly converted"
        except Exception as e:
            row["status"] = "does not solve"
            row["issues"].append(f"solve: {type(e).__name__}: {e}")
    out.mkdir(parents=True, exist_ok=True)
    (out / "coverage.json").write_text(json.dumps(rows, indent=1))
    return rows


def as_cases(directory, workspace, reference=None):
    """Every workbook under a directory that converts becomes a case study of a workspace:
    the model converted from it, what the old NIS gave for it (when "reference" has a folder of
    its outputs for that workbook) kept as a run, and a run of this solver beside it, with the
    comparison of the two. Returns one row per workbook."""
    from . import cases, saved
    directory, workspace = Path(directory), Path(workspace)
    reference = Path(reference) if reference else None
    report = []
    for path in sorted(directory.rglob("*.xlsx")):
        row = {"workbook": str(path.relative_to(directory)), "case": "", "status": "", "old": "", "new": ""}
        report.append(row)
        case_id = cases.slug(path.stem)
        folder = workspace / case_id
        # A text changed by hand since it was converted is the user's: it is left as it is
        mark, model_file = folder / ".converted", folder / "model.nxm"
        was = model_file.read_text() if model_file.is_file() else None
        own = was is not None and mark.is_file() and mark.read_text() != hashlib.sha256(was.encode()).hexdigest()
        try:
            _, issues = convert(path, folder / ("model.converted.nxm" if own else "model.nxm"))
            if not own:
                mark.write_text(hashlib.sha256(model_file.read_text().encode()).hexdigest())
        except NotConverted as e:
            row["status"] = f"not read: {e}"
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
            continue
        except Exception as e:  # a workbook this converter cannot follow: told, and on to the next
            row["status"] = f"conversion failed: {type(e).__name__}: {e}"
            continue
        told = [f"{severity}: {message}" for severity, message in issues]
        if own:
            told.insert(0, "note: model.nxm was changed by hand and is kept; this conversion is in model.converted.nxm")
        (folder / "conversion.txt").write_text(
            f"Converted from {path}\n\n" + ("\n".join(told) if told else "Nothing to tell.") + "\n")
        partly = any(severity == "error" for severity, _ in issues)
        cases.write(folder, {"name": path.stem.replace("_", " "), "main": "model.nxm",
                             "description": f"From the workbook {path.name} of the old NIS"
                                            + (", converted in part: see conversion.txt" if partly else "")})
        row["case"], row["status"] = case_id, ("partly converted" if partly else "converted") + (
            "; model.nxm changed by hand, kept" if own else "")
        ran = reference / path.relative_to(directory).with_suffix("") if reference else None
        if ran is not None and ran.is_dir():
            status = (ran / "status.txt").read_text().strip() if (ran / "status.txt").is_file() else ""
            kept = saved.keep_old(workspace, case_id, ran, note=f"The old NIS ended with: {status or 'unknown'}")
            row["old"] = f"{status}, {', '.join(kept) if kept else 'no results'}"
        new = workspace / case_id / saved.RESULTS / "nexus_core"
        if new.exists():
            shutil.rmtree(new)
        try:
            run = saved.save(workspace, case_id, "nexus_core")
            compared = run.get("comparison")
            row["new"] = ", ".join(f"{n} {k}" for k, n in run["status"].items() if n) + (
                f"; against the old: {compared.get('same', 0)} of {compared['values']} the same" if compared else "")
        except saved.SavedError as e:
            row["new"] = f"not solved: {e}"
        except Exception as e:  # the solver gave up on this one: told, and on to the next
            row["new"] = f"not solved: {type(e).__name__}: {e}"
    return report


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) >= 3 and argv[0] == "cases":
        for row in as_cases(argv[1], argv[2], argv[3] if len(argv) > 3 else None):
            print(f"{row['workbook']}\n    {row['status']}" + (f"\n    old NIS: {row['old']}" if row["old"] else "")
                  + (f"\n    nexus_core: {row['new']}" if row["new"] else ""))
        return 0
    if len(argv) >= 3 and argv[0] == "coverage":
        rows = coverage(argv[1], argv[2])
        for row in rows:
            print(f"{row['status']:18} {row['workbook']}")
            for issue in row["issues"][:4]:
                print(f"{'':18}   {issue[:200]}")
        return 0
    if not argv:
        print(__doc__)
        return 2
    out = argv[argv.index("-o") + 1] if "-o" in argv else str(Path(argv[0]).with_suffix(".nxm"))
    try:
        _, issues = convert(argv[0], out)
    except NotConverted as e:
        print(f"not converted: {e}")
        return 1
    for severity, message in issues:
        print(f"{severity:8} {message}")
    print(f"written {out}")
    return 1 if any(severity == "error" for severity, _ in issues) else 0


if __name__ == "__main__":
    sys.exit(main())


def against(reference, built):
    """The results of the old NIS for a workbook (its flow_graph_solution.csv) against those of
    the model converted from it (a folder of builds, solved). One row per value of the old NIS:
    scenario, period, scope, conflict, processor, interface, old value, new value, verdict."""
    import pyarrow.ipc as ipc
    from . import store
    built = Path(built)
    processors = {p["id"]: p for p in store.rows(store.read_table(built, "processors"))}
    by_name, by_carrier = {}, defaultdict(list)
    for i in store.rows(store.read_table(built, "interfaces")):
        if i["var"] < 0:
            continue
        path = processors[i["processor_id"]]["path"].lower()
        by_name[(path, i["name"].lower())] = i["var"]
        by_carrier[(path, i["carrier"].lower(), i["direction"])].append(i["var"])
    scenarios = [s["name"] for s in store.read_meta(built)["scenarios"]]
    values = {}
    for scenario in scenarios:
        file = built / "results" / f"{scenario}.arrow"
        if not file.exists():
            continue
        table = ipc.open_file(str(file)).read_all().to_pydict()
        for period, scope, resolution, var, value in zip(table["period"], table["scope"], table["resolution"],
                                                         table["var"], table["value"]):
            values.setdefault((scenario.lower(), period, scope, resolution, var), value)
    rows = []
    with open(reference, newline="") as f:
        for r in csv.DictReader(f):
            scenario = r["Scenario"].lower()
            if scenario == "default" and "default" not in [s.lower() for s in scenarios]:
                scenario = "base"
            path = ".".join(re.sub(r"\W", "_", x) for x in r["Processor"].lower().split("."))
            name = re.sub(r"\W", "_", (r["Interface"] or "").lower())
            var = by_name.get((path, name)) if name else None
            if var is None:
                direction = {"input": "in", "output": "out"}.get(r["Orientation"].lower(), "")
                found = by_carrier.get((path, re.sub(r"\W", "_", r["InterfaceType"].lower()), direction), [])
                var = found[0] if len(found) == 1 else None
            old = float(r["Value"]) if r["Value"] not in ("", "nan") else float("nan")
            row = {"scenario": r["Scenario"], "period": r["Period"], "scope": r["Scope"], "conflict": r["Conflict"],
                   "processor": r["Processor"], "interface": r["Interface"] or r["InterfaceType"], "old": old,
                   "new": None, "verdict": "no such interface"}
            rows.append(row)
            if var is None:
                continue
            wanted = {"No": ("none", "taken"), "Taken": ("taken", "none"), "Dismissed": ("dismissed",)}[r["Conflict"]]
            period = r["Period"] if any(k[1] == r["Period"] for k in values) else ""
            new = next((values[k] for k in ((scenario, period, r["Scope"].lower(), w, var) for w in wanted)
                        if k in values), None)
            if new is None or new != new:
                row["verdict"] = "no value"
            else:
                row["new"] = new
                row["verdict"] = "same" if abs(new - old) <= 1e-6 * max(1.0, abs(old)) else "differs"
    return rows
