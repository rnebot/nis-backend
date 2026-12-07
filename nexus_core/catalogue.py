"""What the providers offer: their datasets, and the dimensions and codes of each.

This is for browsing, before a model asks for anything: the user looks for a dataset,
sees its dimensions, picks the codes wanted, and that becomes a `source` statement of the
model, whose data is then fetched and pinned (gather.py).

What a provider says of itself is kept in the cache of the machine, <cache>/catalogue,
and asked again only when the user says so. A build reads none of this.

A provider offers two functions: datasets() gives rows (code, title, kind, folder,
updated, start, end, values) and structure(code) gives the dimensions with their codes.

The providers are those of the old NIS: Eurostat, COMEXT (the trade and production part of
Eurostat, served apart), FAOSTAT, OECD and FADN; and, added since, INE, ISTAC, data.europa.eu,
UN Comtrade (world trade in goods by product), ILOSTAT (labour), IMF (trade by partner, among
others) and UN data, the last three through one reader of SDMX. Each is asked where it answers today, which
is nowhere the old addresses.
"""
import csv
import io
import json
import re
import time
from pathlib import Path
import xml.etree.ElementTree as ET

import pyarrow as pa
import pyarrow.parquet as pq

from . import providers, store
from .providers import FetchError

TITLES = {"eurostat": "Eurostat", "comext": "COMEXT (Eurostat, trade and production)", "faostat": "FAOSTAT",
          "oecd": "OECD", "fadn": "FADN (files exported by hand)", "ine": "INE (Spain)", "istac": "ISTAC (Canary Islands)",
          "europa": "data.europa.eu (ministries, European institutions, national portals)",
          "comtrade": "UN Comtrade (world trade in goods by product and partner)",
          "ilostat": "ILOSTAT (labour, International Labour Organization)",
          "imf": "IMF (trade in goods by partner, balance of payments, prices)",
          "undata": "UN data (energy balances, national accounts, SEEA)"}


EMPTY = pa.schema([(n, pa.string()) for n in ("code", "title", "kind", "folder", "updated", "start", "end")]
                  + [("values", pa.int64())])


def folder():
    return store.cache_root() / "catalogue"


# -- Eurostat -----------------------------------------------------------------------

EUROSTAT_LIST = "https://ec.europa.eu/eurostat/api/dissemination/catalogue/toc/txt?lang=en"
EUROSTAT_STRUCTURE = ("https://ec.europa.eu/eurostat/api/{part}dissemination/sdmx/2.1/dataflow/ESTAT/{code}/latest"
                      "?references=descendants&detail=referencepartial")
COMEXT_LIST = "https://ec.europa.eu/eurostat/api/comext/dissemination/sdmx/2.1/dataflow/ESTAT/all?detail=allstubs"
SDMX = {"s": "http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure",
        "c": "http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common"}
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def eurostat_datasets(text=None):
    """The table of contents of Eurostat: its datasets, each once, with the folders it is in."""
    text = text if text is not None else providers.get_text(EUROSTAT_LIST)
    rows, seen, path = [], set(), []
    lines = csv.reader(io.StringIO(text), delimiter="\t")
    next(lines, None)
    for line in lines:
        if len(line) < 8:
            continue
        title, code, kind = line[0], line[1].strip(), line[2].strip()
        depth = (len(title) - len(title.lstrip(" "))) // 4
        if kind == "folder":
            path[depth:] = [title.strip()]
            continue
        if kind not in ("dataset", "table") or code in seen:
            continue
        seen.add(code)
        rows.append({"code": code, "title": title.strip(), "kind": kind, "folder": " / ".join(path[1:depth]),
                     "updated": line[3].strip(), "start": line[5].strip(), "end": line[6].strip(),
                     "values": int(line[7]) if line[7].strip().isdigit() else None})
    if not rows:
        raise FetchError("The list of datasets of the provider is not understood")
    return rows


def _name(element):
    names = element.findall("c:Name", SDMX)
    english = [n for n in names if n.get(XML_LANG) == "en"]
    return ((english or names)[0].text or "").strip() if names else ""


def _parsed(text):
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        raise FetchError(f"The answer of the provider is not understood: {e}")


def sdmx_structure(code, text, time="time", used=False):
    """The dimensions of a dataset said in SDMX, each with its codes.

    "used" keeps of each list the codes the provider says the dataset has (its constraint
    of what there is), for a provider that sends the lists whole.
    """
    root = _parsed(text)
    def coded(k):
        above = k.find("s:Parent/Ref", SDMX)        # a code list may be a hierarchy: the code this one is under
        return {"code": k.get("id"), "title": _name(k), **({"parent": above.get("id")} if above is not None else {})}
    lists = {c.get("id"): [coded(k) for k in c.findall("s:Code", SDMX)]
             for c in root.iter(f"{{{SDMX['s']}}}Codelist")}
    concepts = {c.get("id"): c for c in root.iter(f"{{{SDMX['s']}}}Concept")}
    flow = next(root.iter(f"{{{SDMX['s']}}}Dataflow"), None)
    there, values = {}, None
    if used:
        for constraint in root.iter(f"{{{SDMX['s']}}}ContentConstraint"):
            if constraint.get("type") != "Actual":
                continue
            for key in constraint.iter(f"{{{SDMX['c']}}}KeyValue"):
                found = {v.text for v in key.findall("c:Value", SDMX)}
                if found:
                    there[key.get("id")] = found
            count = constraint.find("c:Annotations/c:Annotation[@id='obs_count']/c:AnnotationTitle", SDMX)
            if count is not None and (count.text or "").isdigit():
                values = int(count.text)
    dimensions = []
    listed_in = [d for l in root.iter(f"{{{SDMX['s']}}}DimensionList") for d in l.findall("s:Dimension", SDMX)]
    for d in sorted(listed_in, key=lambda d: int(d.get("position") or 0)):
        concept = d.find("s:ConceptIdentity/Ref", SDMX)
        concept = concepts.get(concept.get("id")) if concept is not None else None
        listed = d.find("s:LocalRepresentation/s:Enumeration/Ref", SDMX)
        if listed is None and concept is not None:
            listed = concept.find("s:CoreRepresentation/s:Enumeration/Ref", SDMX)
        codes = lists.get(listed.get("id"), []) if listed is not None else []
        if d.get("id") in there:
            codes = [c for c in codes if c["code"] in there[d.get("id")]]
        dimensions.append({"name": d.get("id"), "title": _name(concept) if concept is not None else "",
                           "codes": codes})
    if not dimensions:
        raise FetchError(f"'{code}' is not a dataset of the provider")
    # Time is a dimension of the data too, under this name, with periods instead of listed codes
    dimensions.append({"name": time, "title": "Time", "codes": [], "free": True})
    found = {"code": code, "title": _name(flow) if flow is not None else "", "dimensions": dimensions}
    # What each row carries beside its dimensions: the number (the measure), and what comes with
    # it and is not picked (the attributes), under the names the fetched table gives them
    renamed = {"OBS_STATUS": "flag", "OBS_FLAG": "flag"}

    def told(component):
        ref = component.find("s:ConceptIdentity/Ref", SDMX)
        concept = concepts.get(ref.get("id")) if ref is not None else None
        return _name(concept) if concept is not None else ""
    measure = next(root.iter(f"{{{SDMX['s']}}}PrimaryMeasure"), None)
    found["measures"] = [{"name": "value", "title": (told(measure) if measure is not None else "") or "Observation value"}]
    found["attributes"] = [{"name": renamed.get(a.get("id"), a.get("id")), "title": told(a)}
                           for l in root.iter(f"{{{SDMX['s']}}}AttributeList") for a in l.findall("s:Attribute", SDMX)]
    if values is not None:
        found["values"] = values
    return found


def eurostat_structure(code, text=None, part=""):
    """The dimensions of a dataset of Eurostat, each with the codes the dataset uses."""
    if not re.fullmatch(r"[A-Za-z0-9_$.\-]+", code):
        raise FetchError("Not the code of a dataset")
    text = text if text is not None else providers.get_text(EUROSTAT_STRUCTURE.format(code=code, part=part))
    return sdmx_structure(code, text)


# -- COMEXT: Eurostat, served apart ----------------------------------------------------

def comext_datasets(text=None):
    root = _parsed(text if text is not None else providers.get_text(COMEXT_LIST))
    rows = [{"code": f.get("id"), "title": _name(f), "kind": "dataset", "folder": "", "updated": "",
             "start": "", "end": "", "values": None} for f in root.iter(f"{{{SDMX['s']}}}Dataflow")]
    if not rows:
        raise FetchError("The list of datasets of the provider is not understood")
    return rows


def comext_structure(code, text=None):
    return eurostat_structure(code, text, part="comext/")


# -- OECD ----------------------------------------------------------------------------

OECD_LIST = "https://sdmx.oecd.org/public/rest/dataflow/all"
OECD_STRUCTURE = "https://sdmx.oecd.org/public/rest/dataflow/{agency}/{flow}/latest?references=all&detail=referencepartial"


def oecd_datasets(text=None):
    """The dataflows of OECD. One is named by who keeps it and its own name: "OECD.TAD.ARP,DSD_AGRI_ENV@DF_AGLAND"."""
    root = _parsed(text if text is not None else providers.get_text(OECD_LIST))
    rows, seen = [], set()
    for f in root.iter(f"{{{SDMX['s']}}}Dataflow"):
        code = f"{f.get('agencyID')},{f.get('id')}"
        if not (f.get("agencyID") or "").startswith("OECD") or code in seen:
            continue
        seen.add(code)
        said = " ".join(a.text or "" for a in f.iter(f"{{{SDMX['c']}}}AnnotationTitle"))
        start = re.search(r"TIME_PERIOD_START=(\d{4})", said)
        rows.append({"code": code, "title": _name(f), "kind": "dataflow", "folder": f.get("agencyID"), "updated": "",
                     "start": start.group(1) if start else "", "end": "", "values": None})
    if not rows:
        raise FetchError("The list of datasets of the provider is not understood")
    return rows


def oecd_structure(code, text=None):
    agency, _, flow = code.partition(",")
    if not re.fullmatch(r"[A-Za-z0-9_.]+,[A-Za-z0-9_.@\-]+", code):
        raise FetchError("A dataset of OECD is written as who keeps it, a comma and its name")
    text = text if text is not None else providers.get_text(OECD_STRUCTURE.format(agency=agency, flow=flow))
    return sdmx_structure(code, text, used=True)


# -- Others that speak SDMX the same way: ILOSTAT, IMF, UN data ------------------------------

def sdmx_datasets(name, text=None):
    """The dataflows of a provider that speaks SDMX."""
    said = providers.SDMX_REST[name]
    root = _parsed(text if text is not None else providers.get_text(
        f"{said['rest']}/dataflow" + (f"/{said['agency']}" if said["agency"] else ""), tries=said.get("tries", 1)))
    rows, seen = [], set()
    for f in root.iter(f"{{{SDMX['s']}}}Dataflow"):
        code = f.get("id") if said["agency"] else f"{f.get('agencyID')},{f.get('id')}"
        # A copy of a dataset as it was on a day (a "vintage") is not another dataset
        if code in seen or re.search(r"_\d{4}_[A-Z]{3}_VINTAGE$", f.get("id") or ""):
            continue
        seen.add(code)
        rows.append({"code": code, "title": _name(f), "kind": "dataflow", "folder": f.get("agencyID") or "", "updated": "",
                     "start": "", "end": "", "values": None})
    if not rows:
        raise FetchError("The list of datasets of the provider is not understood")
    return rows


def sdmx_flow_structure(name, code, text=None):
    agency, flow = providers.sdmx_flow(name, code)
    said = providers.SDMX_REST[name]
    text = text if text is not None else providers.get_text(
        f"{said['rest']}/dataflow/{agency}/{flow}/latest?references=all&detail=referencepartial",
        tries=said.get("tries", 1))
    return sdmx_structure(code, text, used=True)


# -- UN Comtrade ---------------------------------------------------------------------

COMTRADE_LISTS = "https://comtradeapi.un.org/files/v1/app/reference/"


def comtrade_datasets():
    return [{"code": code, "title": title, "kind": "dataset", "folder": "Goods", "updated": "", "start": "1962", "end": "",
             "values": None} for code, title in providers.COMTRADE_DATASETS.items()]


def comtrade_structure(code):
    if code not in providers.COMTRADE_DATASETS:
        raise FetchError(f"A dataset of Comtrade is one of: {', '.join(providers.COMTRADE_DATASETS)}")
    reporters, partners, products = _together([
        lambda: providers.get_json(COMTRADE_LISTS + "Reporters.json"),
        lambda: providers.get_json(COMTRADE_LISTS + "partnerAreas.json"),
        lambda: providers.get_json(COMTRADE_LISTS + "HS.json")])
    def areas(found, key):
        return [{"code": str(r[key]), "title": r.get("text") or ""} for r in found.get("results", []) if r.get(key) is not None]
    goods = [{"code": str(r["id"]), "title": re.sub(r"^\S+ - ", "", r.get("text") or ""),
              **({"parent": str(r["parent"])} if r.get("parent") not in (None, "#") else {})}
             for r in products.get("results", []) if r.get("id") not in (None, "ALL", "AG2", "AG4", "AG6")]
    if not goods or not areas(reporters, "reporterCode"):
        raise FetchError("The lists of Comtrade are not understood")
    return {"code": code, "title": providers.COMTRADE_DATASETS[code], "dimensions": [
        {"name": "reporterCode", "title": "Who reports", "codes": areas(reporters, "reporterCode")},
        {"name": "partnerCode", "title": "Partner (0 is the world)", "codes": areas(partners, "PartnerCode")},
        {"name": "cmdCode", "title": "Product (Harmonized System)", "codes": goods},
        {"name": "flowCode", "title": "Flow", "codes": [{"code": "X", "title": "Exports"}, {"code": "M", "title": "Imports"},
                                                       {"code": "RX", "title": "Re-exports"}, {"code": "RM", "title": "Re-imports"}]},
        {"name": "measure", "title": "Measure", "codes": [{"code": "USD", "title": "Trade value, US dollars"},
                                                          {"code": "KG", "title": "Net weight, kilograms"}]},
        {"name": "time", "title": "Time", "codes": [], "free": True}]}


# -- FAOSTAT -------------------------------------------------------------------------

FAOSTAT_LIST = "https://bulks-faostat.fao.org/production/datasets_E.json"


def faostat_datasets(text=None):
    """The datasets of FAOSTAT. Each is one file with all of it, which is where its data comes from."""
    text = text if text is not None else providers.get_text(FAOSTAT_LIST)
    try:
        found = json.loads(text.lstrip("\ufeff"))["Datasets"]["Dataset"]
        rows = []
        for d in found:
            group, colon, title = d["DatasetName"].partition(": ")
            rows.append({"code": d["DatasetCode"], "title": title if colon else group, "kind": "file",
                         "folder": group if colon else "", "updated": str(d.get("DateUpdate") or "")[:10],
                         "start": "", "end": "", "values": int(d["FileRows"]) if d.get("FileRows") else None,
                         "size": str(d.get("FileSize") or ""), "address": d["FileLocation"]})
    except (KeyError, TypeError, ValueError) as e:
        raise FetchError(f"The list of datasets of the provider is not understood: {e}")
    return rows


def faostat_structure(code):
    """Each column of codes of a dataset of FAOSTAT is a dimension. The dataset is downloaded to know them."""
    import duckdb
    path = providers.faostat_file(code)
    con = duckdb.connect()
    names = [r[0] for r in con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(path)]).fetchall()]
    dimensions = []
    for name, codes, label in providers.faostat_dimensions(names):
        rows = con.execute(f'SELECT DISTINCT "{codes}", "{label or codes}" FROM read_parquet(?) '
                           f'WHERE "{codes}" IS NOT NULL ORDER BY 2, 1', [str(path)]).fetchall()
        dimensions.append({"name": name, "title": codes[:-5].replace("_", " ").capitalize(),
                           "codes": [{"code": str(c), "title": str(t) if label else ""} for c, t in rows]})
    return {"code": code, "title": "", "dimensions": dimensions}


# -- FADN ----------------------------------------------------------------------------

FADN_ANSWER = ("The answer is the table of the file, with the rows that have the values picked: its columns of "
               "text are taken as dimensions and its columns of numbers as measures.")


def fadn_datasets():
    """The files of the folder of FADN. The Commission serves FADN no longer as files, only
    through a page from which tables are exported by hand: those exports are put in that folder."""
    return [{"code": p.name, "title": p.stem.replace("_", " "), "kind": "file", "folder": str(p.parent),
             "updated": time.strftime("%Y-%m-%d", time.gmtime(p.stat().st_mtime)), "start": "", "end": "",
             "values": None} for p in providers.fadn_files()]


def fadn_structure(code):
    """The columns of text of a file, and its year, are its dimensions; the others are what it measures."""
    table = providers.fadn_table(code)
    dimensions = []
    for name, role in providers.roles(table.schema).items():
        column = table[name]
        if role in ("dimension", "time"):
            codes = sorted({str(v) for v in column.to_pylist() if v is not None})
            dimensions.append({"name": name, "title": "", "codes": [{"code": c, "title": ""} for c in codes]})
    return {"code": code, "title": Path(code).stem.replace("_", " "), "dimensions": dimensions,
            "values": len(table), "answer": FADN_ANSWER}


# -- INE -----------------------------------------------------------------------------

INE = "https://servicios.ine.es/wstempus/js/ES/"


def _together(calls, workers=6):
    """Several questions to a provider at a time, answers in the order asked."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(lambda call: call(), calls))


def _json(text):
    try:
        return json.loads(text.lstrip("\ufeff"))
    except ValueError as e:
        raise FetchError(f"The answer of the provider is not understood: {e}")


def _day(said):
    """A date as INE writes it, "Tue Sep 08 09:00:00 CEST 2026", as 2026-09-08; empty when not understood."""
    parts = str(said or "").split()
    try:
        return time.strftime("%Y-%m-%d", time.strptime(f"{parts[1]} {parts[2]} {parts[-1]}", "%b %d %Y"))
    except (IndexError, ValueError):
        return ""


def ine_datasets():
    """The tables of INE, operation by operation (an operation is a statistic: the consumer price index, ...)."""
    operations = _json(providers.get_text(INE + "OPERACIONES_DISPONIBLES"))

    def tables(operation):
        try:
            return _json(providers.get_text(f"{INE}TABLAS_OPERACION/{operation['Id']}"))
        except FetchError:
            return []
    rows, seen = [], set()
    for operation, found in zip(operations, _together([lambda o=o: tables(o) for o in operations])):
        for t in found if isinstance(found, list) else []:
            if t.get("Id") in seen:
                continue
            seen.add(t.get("Id"))
            changed = _day(t.get("Ultima_Modificacion"))
            rows.append({"code": str(t["Id"]), "title": str(t.get("Nombre") or "").strip(), "kind": "table",
                         "folder": str(operation.get("Nombre") or "").strip(),
                         "updated": changed,
                         "start": str(t.get("Anyo_Periodo_ini") or ""), "end": "", "values": None})
    if not rows:
        raise FetchError("The list of datasets of the provider is not understood")
    return rows


def ine_structure(code):
    """The groups of a table of INE are its dimensions; the values of each are named by their identifier."""
    if not code.isdigit():
        raise FetchError("A table of INE is named by its number")
    groups = _json(providers.get_text(f"{INE}GRUPOS_TABLA/{code}"))
    if not isinstance(groups, list) or not groups:
        raise FetchError(f"'{code}' is not a table of the provider, or has no groups")
    values = _together([lambda g=g: _json(providers.get_text(f"{INE}VALORES_GRUPOSTABLA/{code}/{g['Id']}"))
                        for g in groups])
    dimensions, names = [], set()
    for group, found in zip(groups, values):
        name = providers.identifier(group["Nombre"])
        while name in names or name == "time":
            name += "_2"
        names.add(name)
        dimensions.append({"name": name, "title": group["Nombre"],
                           "codes": [{"code": str(v["Id"]), "title": v["Nombre"], "variable": v["FK_Variable"],
                                      **({"parent": str(v["FK_JerarquiaPadres"][0])} if v.get("FK_JerarquiaPadres") else {})}
                                     for v in found]})
    dimensions.append({"name": "time", "title": "Years", "codes": [], "free": True})
    return {"code": code, "title": "", "dimensions": dimensions}


# -- ISTAC ---------------------------------------------------------------------------

ISTAC = "https://datos.canarias.es/api/estadisticas/"


def _spanish(named):
    texts = ((named or {}).get("text") or [])
    best = [t for t in texts if t.get("lang") == "es"] or texts
    return str(best[0].get("value") or "").strip() if best else ""


def istac_datasets():
    """The datasets of ISTAC, each under the statistical operation its code starts with."""
    address = ISTAC + "statistical-resources/v1.0/datasets?limit=1000&offset={offset}"
    first = _json(providers.get_text(address.format(offset=0), accept="application/json"))
    pages = [first] + _together([lambda o=o: _json(providers.get_text(address.format(offset=o), accept="application/json"))
                                 for o in range(1000, int(first.get("total") or 0), 1000)], workers=4)
    try:
        found = _json(providers.get_text(ISTAC + "operations/v1.0/operations?limit=1000", accept="application/json"))
        operations = {o["id"]: _spanish(o.get("name")) for o in found.get("operation", [])}
    except FetchError:
        operations = {}
    rows, seen = [], set()
    for page in pages:
        for d in page.get("dataset", []):
            if d["id"] in seen:
                continue
            seen.add(d["id"])
            rows.append({"code": d["id"], "title": _spanish(d.get("name")), "kind": "dataset",
                         "folder": operations.get(d["id"].split("_")[0], ""), "updated": "", "start": "", "end": "",
                         "values": None})
    if not rows:
        raise FetchError("The list of datasets of the provider is not understood")
    return rows


def istac_structure(code):
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+", code):
        raise FetchError("Not the code of a dataset")
    found = _json(providers.get_text(f"{ISTAC}statistical-resources/v1.0/datasets/ISTAC/{code}/~latest"
                                     "?fields=-observations", accept="application/json"))
    try:
        dimensions = [{"name": "time" if d.get("type") == "TIME_DIMENSION" else d["id"], "id": d["id"],
                       "title": _spanish(d.get("name")),
                       "codes": [{"code": v["id"], "title": _spanish(v.get("name"))}
                                 for v in (d.get("dimensionValues") or {}).get("value", [])]}
                      for d in found["metadata"]["dimensions"]["dimension"]]
    except (KeyError, TypeError) as e:
        raise FetchError(f"The answer of the provider is not understood: {e}")
    return {"code": code, "title": _spanish(found.get("name")), "dimensions": dimensions}


# -- data.europa.eu: a catalogue of catalogues ---------------------------------------------

EUROPA = "https://data.europa.eu/api/hub/search/"
EUROPA_ANSWER = ("This is a catalogue of files, not of statistics: pick one file. The answer is its table, as it "
                 "is: its columns of text are taken as dimensions and its columns of numbers as measures. Other "
                 "attributes of the source keep the rows with those values in a column.")
FACETS = {"catalog": "Catalogue", "publisher": "Publisher", "categories": "Theme", "country": "Country"}


def _english(text):
    if isinstance(text, dict):
        return str(text.get("en") or text.get("es") or next(iter(text.values()), "") or "").strip()
    return str(text or "").strip()


def europa_search(search, offset, limit, facets):
    """Datasets of the European data portal that have a file a table can be read from.

    The portal gathers the catalogues of the European institutions and agencies and of the
    national portals (datos.gob.es with the ministries of Spain among them). Its list is too
    long to keep: it is searched there, narrowed by catalogue, publisher, theme and country.
    """
    import urllib.parse
    wanted = {k: [str(v) for v in values] for k, values in (facets or {}).items() if k in FACETS and values}
    wanted["format"] = list(providers.EUROPA_FORMATS)
    asked = {"q": search.strip(), "filter": "dataset", "limit": limit, "page": offset // max(1, limit),
             "facets": json.dumps(wanted)}
    result = _json(providers.get_text(EUROPA + "search?" + urllib.parse.urlencode(asked))).get("result") or {}
    rows = []
    for d in result.get("results", []):
        formats = sorted({(x.get("format") or {}).get("id") or "" for x in d.get("distributions") or []}
                         & set(providers.EUROPA_FORMATS))
        rows.append({"code": d["id"], "title": _english(d.get("title")), "kind": ", ".join(formats),
                     "folder": " / ".join(n for n in (_english((d.get("catalog") or {}).get("title")),
                                                       _english((d.get("publisher") or {}).get("name"))) if n),
                     "updated": str(d.get("modified") or "")[:10], "start": "", "end": "", "values": None})
    filters = []
    for facet in result.get("facets", []):
        if facet.get("id") in FACETS:
            items = sorted(facet.get("items") or [], key=lambda i: -int(i.get("count") or 0))[:300]
            filters.append({"name": facet["id"], "title": FACETS[facet["id"]],
                            "options": [{"code": str(i["id"]), "title": _english(i.get("title")) or str(i["id"]),
                                         "count": i.get("count")} for i in items]})
    filters.sort(key=lambda f: list(FACETS).index(f["name"]))
    return {"total": int(result.get("count") or 0), "rows": rows, "filters": filters}


def europa_structure(code):
    """The files of a dataset of the portal that can be read as a table: its one "dimension"."""
    found = providers.europa_dataset(code)
    files = [{"code": f["id"], "title": f"{f['format']} · {f['title'] or f['address'].rsplit('/', 1)[-1]}"}
             for f in providers.europa_files(found)]
    if not files:
        raise FetchError("This dataset has no file a table can be read from (CSV, XLSX, Parquet)")
    return {"code": code, "title": _english(found.get("title")), "description": _english(found.get("description"))[:600],
            "folder": _english((found.get("publisher") or {}).get("name")), "updated": str(found.get("modified") or "")[:10],
            "dimensions": [{"name": "file", "title": "File", "codes": files, "one": True}], "answer": EUROPA_ANSWER}


CATALOGUES = {"eurostat": (eurostat_datasets, eurostat_structure), "comext": (comext_datasets, comext_structure),
              "faostat": (faostat_datasets, faostat_structure), "oecd": (oecd_datasets, oecd_structure),
              "fadn": (fadn_datasets, fadn_structure), "ine": (ine_datasets, ine_structure),
              "istac": (istac_datasets, istac_structure), "europa": (None, europa_structure),
              "comtrade": (comtrade_datasets, comtrade_structure),
              **{name: ((lambda name=name: sdmx_datasets(name)), (lambda code, name=name: sdmx_flow_structure(name, code)))
                 for name in providers.SDMX_REST}}
# Too long to keep: searched at the provider
SEARCHED = {"europa": europa_search}
# Read from this machine each time: nothing of them is kept
LOCAL = {"fadn"}
NOTES = {"comtrade": "Asked through the door that needs no key, which gives 500 rows to a question: ask few products, "
                     "partners and periods at a time. Values in US dollars and net weight in kilograms.",
         "ilostat": "The server of ILOSTAT refuses now and then for no reason; it is asked again by itself, so a list may take a while.",
         "imf": "For trade, look for IMTS (trade in goods by partner country). A dataset is named by who keeps it and its name.",
         "undata": "Few datasets, of several bodies: energy balances and energy statistics (UNSD), environmental accounts.",
         "faostat": "FAOSTAT gives each dataset as one file. Opening a dataset downloads it whole the first time "
                    "(its size is in the list); after that it is read from this machine.",
         "ine": "Titles are in Spanish. The first time, the list takes a minute: INE is asked operation by operation.",
         "istac": "Titles are in Spanish. The first time, the list takes a minute.",
         "europa": "A catalogue of catalogues: European institutions and agencies, and the national portals, with the "
                   "ministries of Spain under datos.gob.es. Only datasets with a CSV, XLSX or Parquet file are shown. "
                   "What comes is a file as its publisher made it, which may not be a clean table.",
         "fadn": "FADN is no longer served as files. Export tables from its public database by hand and put them "
                 "(CSV, XLSX or Parquet) in the folder of FADN; they are listed here."}


# -- kept in the cache ----------------------------------------------------------------

# What comes with each value at the providers that do not say it in the record of a dataset
ATTRIBUTES = {
    "faostat": [{"name": "flag", "title": "How the value was got"}, {"name": "unit", "title": "Unit of the value"}],
    "comtrade": [{"name": "flag", "title": "Whether the weight is an estimate"}],
    "ine": [{"name": "flag", "title": "Kind of datum"}],
    "istac": [{"name": "flag", "title": "Status of the observation"}],
}


def provider(name):
    if name not in CATALOGUES:
        raise FetchError(f"No provider '{name}'; there are: {', '.join(sorted(CATALOGUES))}")
    return CATALOGUES[name]


def listed(name):
    return [{"name": n, "title": TITLES.get(n, n), "datasets": _count(n), "asked": _asked(folder() / f"{n}.parquet"),
             "note": NOTES.get(n, "") + (f" The folder is {providers.fadn_folder()}." if n == "fadn" else "")}
            for n in CATALOGUES if name in (None, n)]


def _asked(path):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(path.stat().st_mtime)) if path.exists() else ""


def _count(name):
    if name in SEARCHED:
        return None
    path = folder() / f"{name}.parquet"
    return pq.read_metadata(path).num_rows if path.exists() else None


ALL = "all"


def everywhere(search="", offset=0, limit=50):
    """A page of the datasets of every provider whose code, title or folder has every word asked,
    whatever the case of the letters. A provider is looked into as its list is kept on this
    machine; one whose list was never asked is named in "not_listed" and not asked now, since
    some lists take minutes. A provider that is searched at its place is asked only when there
    are words to look for."""
    import duckdb
    con = duckdb.connect()
    words = search.split()
    where, arguments = ["TRUE"], []
    for word in words:
        where.append("(code ILIKE ? OR strip_accents(title) ILIKE strip_accents(?) "
                     "OR strip_accents(folder) ILIKE strip_accents(?))")
        arguments += [f"%{word}%"] * 3
    rows, counts, missing, failed = [], {}, [], []
    for name in CATALOGUES:
        found, total = [], 0
        try:
            if name in SEARCHED:
                if not words:
                    continue
                page = SEARCHED[name](search, 0, min(limit, 20), None)
                found, total = page.get("rows", []), page.get("total", 0)
            elif name in LOCAL or name == "comtrade":      # read here each time, or a short list written here
                plain = lambda text: str(text or "").lower()
                found = [r for r in CATALOGUES[name][0]()
                         if all(w.lower() in plain(r["code"]) + " " + plain(r["title"]) + " " + plain(r["folder"]) for w in words)]
                total = len(found)
            else:
                path = folder() / f"{name}.parquet"
                if not path.exists():
                    missing.append(TITLES.get(name, name))
                    continue
                body = f"FROM read_parquet(?) WHERE {' AND '.join(where)}"
                total = con.execute(f"SELECT count(*) {body}", [str(path)] + arguments).fetchone()[0]
                cursor = con.execute(f"SELECT * {body} ORDER BY (code ILIKE ?) DESC, title LIMIT ?",
                                     [str(path)] + arguments + [f"{search.strip()}%", offset + limit])
                names = [d[0] for d in cursor.description]
                found = [dict(zip(names, row)) for row in cursor.fetchall()]
        except FetchError as e:
            failed.append(f"{TITLES.get(name, name)}: {e}")
            continue
        counts[name] = total
        rows += [{**r, "provider": name, "provider_title": TITLES.get(name, name).split(" (")[0]} for r in found]
    first = search.strip().lower()
    # Statistical offices first; a catalogue of files that is searched at its place matches loosely
    # and by the thousand, so what it finds comes after
    rows.sort(key=lambda r: (r["provider"] in SEARCHED, not (first and str(r["code"]).lower().startswith(first)),
                             str(r["title"] or "").lower()))
    return {"provider": ALL, "total": sum(counts.values()), "asked": "", "rows": rows[offset:offset + limit],
            "counts": counts, "not_listed": missing, "failed": failed}


def datasets(name, search="", offset=0, limit=50, refresh=False, facets=None):
    """A page of the datasets of a provider whose code, title or folder has every word asked."""
    if name == ALL:
        return everywhere(search, offset, limit)
    lister, _ = provider(name)
    if name in SEARCHED:
        found = SEARCHED[name](search, offset, limit, facets)
        found.update(provider=name, asked=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        return found
    path = folder() / f"{name}.parquet"
    if refresh or name in LOCAL or not path.exists():
        rows = lister()
        path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(rows, schema=None if rows else EMPTY), path)
    import duckdb
    con = duckdb.connect()
    where, arguments = ["TRUE"], []
    for word in search.split():
        # Without accents on either side: titles in Spanish are looked for as they are typed
        where.append("(code ILIKE ? OR strip_accents(title) ILIKE strip_accents(?) "
                     "OR strip_accents(folder) ILIKE strip_accents(?))")
        arguments += [f"%{word}%"] * 3
    body = f"FROM read_parquet(?) WHERE {' AND '.join(where)}"
    total = con.execute(f"SELECT count(*) {body}", [str(path)] + arguments).fetchone()[0]
    cursor = con.execute(f"SELECT * {body} ORDER BY (code ILIKE ?) DESC, title LIMIT ? OFFSET ?",
                         [str(path)] + arguments + [f"{search.strip()}%", limit, offset])
    names = [d[0] for d in cursor.description]
    return {"provider": name, "total": total, "asked": _asked(path),
            "rows": [dict(zip(names, row)) for row in cursor.fetchall()]}


def structure(name, code, refresh=False):
    """The dimensions and codes of one dataset, with what the list of datasets says of it."""
    _, describe = provider(name)
    path = folder() / name / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', code)}.json"
    kept = json.loads(path.read_text()) if path.exists() else None
    # A record kept before measures and attributes were told is asked again, once
    if refresh or name in LOCAL or kept is None or "measures" not in kept:
        found = describe(code)
        # A provider that does not say: every row carries one number, called value in the table
        found.setdefault("measures", [{"name": "value", "title": "The number each row carries"}])
        found.setdefault("attributes", ATTRIBUTES.get(name, []))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(found))
    found = json.loads(path.read_text())
    found["provider"], found["asked"] = name, _asked(path)
    index = folder() / f"{name}.parquet"
    if index.exists() and name not in SEARCHED:
        import duckdb
        row = duckdb.connect().execute(
            "SELECT title, folder, updated, start, \"end\", \"values\" FROM read_parquet(?) WHERE code ILIKE ?",
            [str(index), code]).fetchone()
        if row:
            found.update(title=found["title"] or row[0], folder=row[1], updated=row[2], start=row[3],
                         end=row[4], values=found.get("values") or row[5])
    return found


def said(name, code, column):
    """What the list of a provider says of a dataset in one of its columns; the list is asked when not kept."""
    path = folder() / f"{name}.parquet"
    if not path.exists():
        datasets(name, limit=1)
    import duckdb
    row = duckdb.connect().execute(f'SELECT "{column}" FROM read_parquet(?) WHERE code = ?', [str(path), code]).fetchone()
    if row is None:
        raise FetchError(f"'{code}' is not a dataset of the provider")
    return row[0]
