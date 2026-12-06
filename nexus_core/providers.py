"""Sources outside this machine: a provider turns a request into a table.

A source names its provider and what it wants in its location, and narrows
it down with attributes, which the provider applies on its side:

    source Milk dataset "eurostat:apro_mk_farm" { @geo = "ES,PT"  @time = "2020,2021" }

A provider is called only when the user asks for data to be fetched
(gather.py); a build never calls one.

Whatever the provider, what comes is one kind of table, a cube laid flat as the old NIS had
it: one row per observation, with

    dimensions   one column each, holding codes as text
    time         the dimension of time, always called "time": 2021, 2021-Q4, 2021-12
    measures     what is observed, numbers; "value" where the provider has one measure
    attributes   what is said about an observation or a code: "flag" (its status), "unit",
                 and "<dimension>_label", the name of a code, where the provider sends names

The role of each column travels with the table (and so with its snapshot), in the metadata of
the column; a table that does not say, such as a file made by hand, has its roles guessed
from the types. Every provider is narrowed the same way: an attribute named as a dimension
with the codes wanted, "time" with the periods wanted, or "startPeriod" and "endPeriod".

The providers: eurostat and comext (the same interface at two addresses), oecd (SDMX),
faostat (one file per dataset, downloaded whole once and then read from this machine) and
fadn (files the user exported by hand, in a folder of this machine).
"""
import io
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np
import pyarrow as pa

TIMEOUT = 120
AGENT = "nexus_core"


class FetchError(Exception):
    pass


def split(location):
    """("eurostat", "apro_mk_farm") for "eurostat:apro_mk_farm"; None when no provider is named."""
    provider, colon, code = (location or "").partition(":")
    if colon and provider.lower() in PROVIDERS and code.strip():
        return provider.lower(), code.strip()
    return None


def filters_of(attributes):
    """Attributes of a source as filters: name -> list of values, written "a,b" for several."""
    found = {}
    for key, value in attributes:
        values = [v.strip() for v in str(value).split(",") if v.strip()]
        if values:
            found[key] = values
    return found


def request(location, attributes):
    """What a source asks, as one line that is the same however the attributes are ordered.

    Empty when the source names no provider. This line is what a snapshot answers.
    """
    named = split(location)
    if named is None:
        return ""
    filters = filters_of(attributes)
    asked = "&".join(f"{k}={','.join(sorted(v))}" for k, v in sorted(filters.items()))
    return f"{named[0]}:{named[1]}" + (f"?{asked}" if asked else "")


def fetch(location, attributes):
    """Ask the provider. Returns (table, address asked); the table is a cube laid flat."""
    named = split(location)
    if named is None:
        raise FetchError(f"'{location}' names no provider; there are: {', '.join(sorted(PROVIDERS))}")
    filters = filters_of(attributes)
    table, url = PROVIDERS[named[0]](named[1], dict(filters))[:2]
    return between(cube(table), filters), url


# -- the cube ---------------------------------------------------------------------

ROLES = ("dimension", "time", "measure", "attribute")
PERIODS = ("startPeriod", "endPeriod")
TIMES = {"time", "time_period", "year", "period", "date", "ano", "anyo", "ejercicio", "fecha", "periodo"}


def _role(field):
    return (field.metadata or {}).get(b"role", b"").decode()


def guessed(field):
    """The role of a column that does not say it: numbers are measured, the rest are dimensions."""
    name = identifier(field.name)
    if name in TIMES:
        return "time"
    numeric = pa.types.is_integer(field.type) or pa.types.is_floating(field.type) or pa.types.is_decimal(field.type)
    if numeric and not re.search(r"(^|_)(id|code|codigo|cod)(_|$)", name):
        return "measure"
    if name in ("flag", "unit", "note", "notes") or name.endswith("_label") or pa.types.is_boolean(field.type):
        return "attribute"
    return "dimension"


def roles(schema):
    """column -> role, said by the table or guessed. Only the first column of time is the time."""
    found, timed = {}, False
    for field in schema:
        role = _role(field) if _role(field) in ROLES else guessed(field)
        if role == "time":
            role, timed = ("dimension" if timed else "time"), True
        found[field.name] = role
    return found


def cube(table, dimensions=None, time=None, measures=("value",), attributes=None):
    """A table as a cube laid flat: dimensions, time, measures, attributes, each column saying its role.

    Without "dimensions" the table is left as it is and says the roles it has or that are
    guessed. With them, the columns are put in that order, codes and periods as text; what
    is not named is an attribute.
    """
    if dimensions is None:
        said = roles(table.schema)
        return pa.table(table.columns, schema=pa.schema(
            [f.with_metadata({**(f.metadata or {}), b"role": said[f.name].encode()}) for f in table.schema]))
    names = table.column_names
    dimensions = [d for d in dimensions if d in names and d != time]
    measures = [m for m in measures if m in names]
    placed = dimensions + ([time] if time in names else []) + measures
    rest = [n for n in names if n not in placed and (attributes is None or n in attributes)]
    said = {**{d: "dimension" for d in dimensions}, **({time: "time"} if time in names else {}),
            **{m: "measure" for m in measures}, **{a: "attribute" for a in rest}}
    columns, fields = [], []
    for name in placed + rest:
        column = table[name]
        if said[name] in ("dimension", "time") and not pa.types.is_string(column.type):
            column = column.cast(pa.string())
        columns.append(column)
        fields.append(pa.field("time" if said[name] == "time" else name, column.type, metadata={b"role": said[name].encode()}))
    return pa.table(columns, schema=pa.schema(fields))


def between(table, filters):
    """The rows of a cube from "startPeriod" to "endPeriod", both kept: 2021 ends with 2021-12."""
    import pyarrow.compute as pc
    asked = {k.lower(): v[0] for k, v in filters.items() if k.lower() in ("startperiod", "endperiod")}
    timed = [n for n, r in roles(table.schema).items() if r == "time"]
    if not asked or not timed or not pa.types.is_string(table[timed[0]].type):
        return table
    column = table[timed[0]]
    if "startperiod" in asked:
        table = table.filter(pc.greater_equal(column, asked["startperiod"]))
        column = table[timed[0]]
    if "endperiod" in asked:
        end = asked["endperiod"]
        table = table.filter(pc.less_equal(pc.utf8_slice_codeunits(column, 0, len(end)), end))
    return table


def get_json(url):
    call = urllib.request.Request(url, headers={"User-Agent": AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(call, timeout=TIMEOUT) as answer:
            return json.loads(answer.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read().decode("utf-8"))["error"][0]["label"]
        except Exception:
            pass
        raise FetchError(detail or f"The provider answered {e.code} {e.reason}")
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise FetchError(f"The provider could not be reached: {getattr(e, 'reason', e)}")


def get_file(url, path, limit=None):
    """Download to a file, through a temporary one beside it. Only from the web; "limit" is the most bytes taken."""
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise FetchError("The address of the file is not one of the web")
    call = urllib.request.Request(url, headers={"User-Agent": AGENT})
    temporary = path.with_name(path.name + f".tmp{time.time_ns()}")
    try:
        with urllib.request.urlopen(call, timeout=TIMEOUT) as answer, open(temporary, "wb") as out:
            taken = 0
            while block := answer.read(1 << 20):
                taken += len(block)
                if limit and taken > limit:
                    raise FetchError(f"The file is larger than {limit // 1_000_000} MB, the most that is taken")
                out.write(block)
        temporary.replace(path)
    except urllib.error.HTTPError as e:
        raise FetchError(f"The provider answered {e.code} {e.reason}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FetchError(f"The provider could not be reached: {getattr(e, 'reason', e)}")
    finally:
        temporary.unlink(missing_ok=True)


def get_text(url, accept=None, tries=1):
    """The text at an address. "tries" is for a provider that refuses now and then for no reason
    of the request (one of its servers does, another does not): it is asked again, a moment later."""
    call = urllib.request.Request(url, headers={"User-Agent": AGENT, **({"Accept": accept} if accept else {})})
    try:
        for left in range(tries - 1, -1, -1):
            try:
                with urllib.request.urlopen(call, timeout=TIMEOUT) as answer:
                    return answer.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                if not left or e.code not in (403, 429, 502, 503, 504):
                    raise
                time.sleep(1.5)
    except urllib.error.HTTPError as e:
        raise FetchError(f"The provider answered {e.code} {e.reason}")
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise FetchError(f"The provider could not be reached: {getattr(e, 'reason', e)}")


# -- Eurostat ---------------------------------------------------------------------

EUROSTAT = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/"
COMEXT = "https://ec.europa.eu/eurostat/api/comext/dissemination/statistics/1.0/data/"


def eurostat(code, filters, address=EUROSTAT):
    """A table of Eurostat. The attributes are its dimensions (geo, time, unit, ...) with the
    codes wanted, or the words of its interface (sinceTimePeriod, untilTimePeriod, lastTimePeriod).
    """
    asked = [("format", "JSON"), ("lang", "EN")]
    own = {"startperiod": "sinceTimePeriod", "endperiod": "untilTimePeriod"}
    for name, values in sorted(filters.items()):
        asked += [(own.get(name.lower(), name), v) for v in values]
    url = address + urllib.parse.quote(code) + "?" + urllib.parse.urlencode(asked)
    return long_table(get_json(url)), url


def comext(code, filters):
    """A table of COMEXT: trade and sold production, of Eurostat, asked as Eurostat is. Its tables
    are large: the provider refuses a request that is not narrowed down enough."""
    return eurostat(code, filters, COMEXT)


def long_table(answer):
    """A JSON-stat answer as a table: one column per dimension, with its codes, then "value"
    and "flag" (the status Eurostat gives a number: p provisional, e estimated, ...).
    Cells without a number are left out.
    """
    if answer.get("error"):
        raise FetchError(str(answer["error"][0].get("label", answer["error"])))
    try:
        names, sizes = answer["id"], [int(n) for n in answer["size"]]
        values = answer.get("value") or {}
        if isinstance(values, list):
            values = {i: v for i, v in enumerate(values) if v is not None}
        cells = np.array(sorted(int(k) for k in values), dtype=np.int64)
        numbers = np.array([values.get(str(c), values.get(int(c))) for c in cells], dtype=np.float64)
        status = answer.get("status") or {}
        if isinstance(status, list):
            status = {i: s for i, s in enumerate(status) if s}
        flags = [status.get(str(c), status.get(int(c))) for c in cells]
        places = np.unravel_index(cells, sizes) if len(cells) else [np.array([], np.int64)] * len(sizes)
        columns = {}
        for name, at in zip(names, places):
            index = answer["dimension"][name]["category"]["index"]
            codes = index if isinstance(index, list) else sorted(index, key=index.get)
            columns[name] = pa.array(np.array(codes, dtype=object)[at], pa.string())
        columns["value"] = pa.array(numbers)
        columns["flag"] = pa.array(flags, pa.string())
        return cube(pa.table(columns), [n for n in names if n != "time"], "time")
    except (KeyError, TypeError, ValueError) as e:
        raise FetchError(f"The answer of the provider is not understood: {e}")


# -- OECD -------------------------------------------------------------------------

OECD = "https://sdmx.oecd.org/public/rest/data/{agency},{flow},/{key}"
SDMX_CSV = "application/vnd.sdmx.data+csv; charset=utf-8"


def _same(filters, names, what):
    """Filters under the names the provider uses, whatever the case they were written in.
    The first and the last period are not among them: they are asked of any table (between)."""
    filters = {k: v for k, v in filters.items() if k.lower() not in ("startperiod", "endperiod")}
    known = {n.lower(): n for n in names}
    unknown = sorted(k for k in filters if k.lower() not in known)
    if unknown:
        raise FetchError(f"{', '.join(unknown)}: not of {what}, which has {', '.join(names)}")
    return {known[k.lower()]: v for k, v in filters.items()}


def oecd(code, filters):
    """A dataflow of OECD, named "agency,dataflow". The attributes are its dimensions with the codes
    wanted; TIME_PERIOD takes the periods wanted, or startPeriod and endPeriod the first and the last.
    """
    from . import catalogue
    agency, _, flow = code.partition(",")
    names = [d["name"] for d in catalogue.structure("oecd", code)["dimensions"] if not d.get("free")]
    asked = {p: v[0] for k, v in filters.items() for p in PERIODS if k.lower() == p.lower()}
    filters = _same(filters, names + ["time", "TIME_PERIOD"], "this dataflow")
    periods = filters.pop("time", None) or filters.pop("TIME_PERIOD", None)
    filters.pop("TIME_PERIOD", None)
    if periods:
        asked.setdefault("startPeriod", min(periods))
        asked.setdefault("endPeriod", max(periods))
    key = ".".join("+".join(filters.get(n, [])) for n in names)
    url = (OECD.format(agency=agency, flow=urllib.parse.quote(flow, safe="@"), key=urllib.parse.quote(key, safe="+."))
           + "?" + urllib.parse.urlencode(sorted(asked.items()) + [("dimensionAtObservation", "AllDimensions")]))
    table = sdmx_csv(get_text(url, accept=SDMX_CSV), names)
    if periods:
        import pyarrow.compute as pc
        table = table.filter(pc.is_in(table["time"], pa.array(periods, pa.string())))
    return table, url


# -- Others that speak SDMX the same way: ILOSTAT, IMF, UN data ------------------------------

SDMX_CSV_1 = "application/vnd.sdmx.data+csv;version=1.0.0"
# rest: where it answers. agency: who keeps its dataflows when it is one; with several, a dataset
# is named "agency,dataflow". flat: it is asked for one row per value. keep: of the many columns it
# sends with every value, those kept beside the dimensions.
SDMX_REST = {
    "ilostat": {"title": "ILOSTAT", "rest": "https://sdmx.ilo.org/rest", "agency": "ILO", "accept": SDMX_CSV, "flat": True, "tries": 6,
                "keep": ("UNIT_MEASURE", "UNIT_MULT", "SOURCE", "NOTE_INDICATOR", "NOTE_CLASSIF", "NOTE_SOURCE")},
    "imf": {"title": "IMF", "rest": "https://api.imf.org/external/sdmx/2.1", "agency": None, "accept": SDMX_CSV_1,
            "flat": False, "keep": ("UNIT", "SCALE", "STATUS", "TRADE_FLOW", "VALUATION")},
    "undata": {"title": "UN data", "rest": "https://data.un.org/ws/rest", "agency": None, "accept": SDMX_CSV, "flat": True,
               "keep": ("UNIT_MEASURE", "UNIT_MULT")},
}


def sdmx_flow(name, code):
    """Who keeps a dataflow of such a provider, and its name."""
    fixed = SDMX_REST[name]["agency"]
    agency, _, flow = (fixed, ",", code) if fixed else code.partition(",")
    if not flow or not re.fullmatch(r"[A-Za-z0-9_.\-]+", agency or "") or not re.fullmatch(r"[A-Za-z0-9_.@\-]+", flow):
        raise FetchError("A dataset here is written as its name" if fixed
                         else "A dataset here is written as who keeps it, a comma and its name")
    return agency, flow


def sdmx_rest(name, code, filters):
    """A dataflow of a provider that speaks SDMX. The attributes are its dimensions with the codes
    wanted; TIME_PERIOD takes the periods wanted, or startPeriod and endPeriod the first and the last."""
    from . import catalogue
    said = SDMX_REST[name]
    agency, flow = sdmx_flow(name, code)
    names = [d["name"] for d in catalogue.structure(name, code)["dimensions"] if not d.get("free")]
    asked = {p: v[0] for k, v in filters.items() for p in PERIODS if k.lower() == p.lower()}
    filters = _same(filters, names + ["time", "TIME_PERIOD"], "this dataflow")
    periods = filters.pop("time", None) or filters.pop("TIME_PERIOD", None)
    filters.pop("TIME_PERIOD", None)
    if periods:
        asked.setdefault("startPeriod", min(periods))
        asked.setdefault("endPeriod", max(periods))
    key = ".".join("+".join(filters.get(n, [])) for n in names)
    url = (f"{said['rest']}/data/{agency},{urllib.parse.quote(flow, safe='@')}{',' if said['flat'] else ''}/"
           + urllib.parse.quote(key, safe="+.") + "?"
           + urllib.parse.urlencode(sorted(asked.items()) + ([("dimensionAtObservation", "AllDimensions")] if said["flat"] else [])))
    text = get_text(url, accept=said["accept"], tries=said.get("tries", 1))
    if text.lstrip().startswith("<"):
        raise FetchError("The provider did not answer with a table; it may have nothing for what was asked")
    table = sdmx_csv(text, names, keep=said["keep"])
    if periods:
        import pyarrow.compute as pc
        table = table.filter(pc.is_in(table["time"], pa.array(periods, pa.string())))
    return table, url


def sdmx_csv(text, dimensions, keep=None):
    """An answer in SDMX-CSV as a cube: the dimensions, "time" (its TIME_PERIOD), "value" (its
    OBS_VALUE), and as attributes "flag" (its OBS_STATUS) and the others of the provider.
    UNIT_MULT, when there, is the power of ten the values are in.
    """
    import pyarrow.csv as pacsv
    header = text.split("\n", 1)[0].strip().lstrip("\ufeff")
    names = [n.strip().strip('"') for n in header.split(",")]
    if "OBS_VALUE" not in names:
        raise FetchError("The answer of the provider is not understood: no OBS_VALUE")
    try:
        table = pacsv.read_csv(io.BytesIO(text.encode("utf-8")), convert_options=pacsv.ConvertOptions(
            column_types={n: pa.string() for n in names}, strings_can_be_null=True))
        # A value that is not a number (":" for none, at some providers) is no value
        import pyarrow.compute as pc
        said = table["OBS_VALUE"]
        number = pc.match_substring_regex(said, r"^\s*[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?\s*$")
        values = pc.cast(pc.utf8_trim_whitespace(pc.if_else(pc.fill_null(number, False), said, pa.scalar(None, pa.string()))),
                         pa.float64())
        table = table.set_column(table.column_names.index("OBS_VALUE"), "OBS_VALUE", values)
    except (pa.ArrowInvalid, pa.ArrowTypeError) as e:
        raise FetchError(f"The answer of the provider is not understood: {e}")
    renamed = {"OBS_VALUE": "value", "OBS_STATUS": "flag", "TIME_PERIOD": "time"}
    kept = [n for n in table.column_names if n not in ("DATAFLOW", "STRUCTURE", "STRUCTURE_ID", "ACTION")]
    if keep is not None:
        kept = [n for n in kept if n in dimensions or n in renamed or n in keep]
    return cube(pa.table({renamed.get(n, n): table[n] for n in kept}), dimensions, "time")


# -- FAOSTAT ----------------------------------------------------------------------

def identifier(name):
    """A name of a provider as a name of column: plain letters, digits and underscores."""
    import unicodedata
    plain = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", plain.lower()).strip("_") or "column"


_identifier = identifier


def _quoted(text):
    return "'" + str(text).replace("'", "''") + "'"


def faostat_file(code):
    """The file of this machine with a whole dataset of FAOSTAT, downloaded when not there.

    It is kept by the date FAOSTAT says the dataset was updated: after the list of datasets
    is asked again and says a later date, the dataset is downloaded again.
    """
    from . import catalogue, store
    if not re.fullmatch(r"[A-Za-z0-9_]+", code):
        raise FetchError("Not the code of a dataset")
    updated = catalogue.said("faostat", code, "updated") or "undated"
    folder = store.cache_root() / "catalogue" / "faostat"
    path = folder / f"{code}.{updated}.parquet"
    if path.exists():
        return path
    import duckdb
    import zipfile
    folder.mkdir(parents=True, exist_ok=True)
    packed, plain = folder / f"{code}.zip", folder / f"{code}.csv"
    try:
        get_file(catalogue.said("faostat", code, "address"), packed)
        try:
            with zipfile.ZipFile(packed) as archive:
                members = [m for m in archive.infolist() if m.filename.lower().endswith(".csv")]
                if not members:
                    raise FetchError("The file of the provider has no table")
                with archive.open(max(members, key=lambda m: m.file_size)) as inside, open(plain, "wb") as out:
                    shutil.copyfileobj(inside, out, 1 << 20)
        except zipfile.BadZipFile:
            raise FetchError("The file of the provider is not understood")
        temporary = path.with_name(path.name + f".tmp{time.time_ns()}")
        error = None
        for encoding in ("utf-8", "latin-1"):
            read = f"read_csv({_quoted(plain)}, header=true, all_varchar=true, encoding='{encoding}')"
            con = duckdb.connect()
            try:
                names = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {read}").fetchall()]
                columns = []
                for name in names:
                    column = '"' + name.replace('"', '""') + '"'
                    if name == "Value":
                        column = f"TRY_CAST({column} AS DOUBLE)"
                    elif "Code" in name:
                        # Codes come with an apostrophe before them, so that a sheet keeps their zeros
                        column = f"ltrim({column}, {_quoted(chr(39))})"
                    columns.append(f'{column} AS "{_identifier(name)}"')
                con.execute(f"COPY (SELECT {', '.join(columns)} FROM {read}) TO {_quoted(temporary)} (FORMAT parquet)")
                error = None
                break
            except duckdb.Error as e:
                error = e
            finally:
                con.close()
        if error is not None:
            temporary.unlink(missing_ok=True)
            raise FetchError(f"The file of the provider is not understood: {str(error).splitlines()[0]}")
        temporary.replace(path)
    finally:
        packed.unlink(missing_ok=True)
        plain.unlink(missing_ok=True)
    for other in folder.glob(f"{code}.*.parquet"):
        if other != path:
            other.unlink(missing_ok=True)
    return path


def faostat_dimensions(names):
    """The dimensions of a file of FAOSTAT: (name in the cube, its column of codes, its column of names or None).
    Each column "x_code" is one; the year is the time."""
    found = []
    for name in names:
        if name.endswith("_code") and not re.search(r"_code_|_m49|_cpc", name):
            base = name[:-5]
            found.append(("time" if base == "year" else base, name, base if base in names and base != "year" else None))
    return found


def faostat(code, filters):
    """A dataset of FAOSTAT. The attributes are its dimensions (area, item, element, ...) with the
    codes wanted, and "time" with the years."""
    import duckdb
    from . import catalogue
    path = faostat_file(code)
    con = duckdb.connect()
    names = [r[0] for r in con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(path)]).fetchall()]
    dimensions = faostat_dimensions(names)
    column = {cube_name: codes for cube_name, codes, _ in dimensions}
    where, arguments = ["TRUE"], [str(path)]
    for name, values in sorted(_same(filters, list(column), "this dataset").items()):
        where.append(f'"{column[name]}" IN ({", ".join("?" * len(values))})')
        arguments += values
    selected = [f'"{codes}" AS "{name}"' for name, codes, _ in dimensions]
    selected += [f'"{label}" AS "{name}_label"' for name, _, label in dimensions if label]
    used = {c for _, c, _ in dimensions} | {l for _, _, l in dimensions if l} | {"year"}
    selected += [f'"{n}"' for n in names if n not in used]
    table = con.sql(f"SELECT {', '.join(selected)} FROM read_parquet(?) WHERE {' AND '.join(where)}",
                    params=arguments).to_arrow_table()
    return cube(table, [n for n, _, _ in dimensions], "time"), catalogue.said("faostat", code, "address")


# -- FADN -------------------------------------------------------------------------

def fadn_folder():
    from . import store
    named = os.environ.get("NIS_FADN")
    return Path(named).expanduser() if named else store.cache_root() / "fadn"


def fadn_files():
    folder = fadn_folder()
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in (".csv", ".tsv", ".xlsx", ".parquet")) \
        if folder.is_dir() else []


def fadn_table(code):
    from . import tables
    found = [p for p in fadn_files() if p.name == code]
    if not found:
        raise FetchError(f"No file '{code}' in the folder of FADN, {fadn_folder()}")
    try:
        return tables.read(found[0])
    except tables.TableError as e:
        raise FetchError(f"'{code}' is not read: {e}")


def narrowed(table, filters, what):
    """The rows of a table that have, in the columns named, one of the values wanted."""
    import pyarrow.compute as pc
    for name, values in _same(filters, table.column_names, what).items():
        table = table.filter(pc.is_in(pc.cast(table[name], pa.string()), pa.array(values, pa.string())))
    return table


def fadn(code, filters):
    """A table of FADN exported by hand. The attributes are its columns with the values wanted."""
    return narrowed(fadn_table(code), filters, "this file"), (fadn_folder() / code).as_uri()


# -- INE --------------------------------------------------------------------------

INE = "https://servicios.ine.es/wstempus/js/ES/DATOS_TABLA/"


def ine(code, filters):
    """A table of INE, named by its number. The attributes are its groups, with the identifiers of
    the values wanted, and "time" with the years wanted."""
    from . import catalogue
    dimensions = [d for d in catalogue.structure("ine", code)["dimensions"] if not d.get("free")]
    first = [v[0][:4] for k, v in filters.items() if k.lower() == "startperiod"]
    last = [v[0][:4] for k, v in filters.items() if k.lower() == "endperiod"]
    filters = _same(filters, [d["name"] for d in dimensions] + ["time"], "this table")
    years = [y[:4] for y in filters.pop("time", None) or []]
    asked = [("tip", "AM")]
    if years or (first and last):
        asked.append(("date", f"{min(years + first)}0101:{max(years + last)}1231"))
    group = {}                                      # identifier of a value -> the dimension it is of
    for d in dimensions:
        variables = {c["code"]: c.get("variable") for c in d["codes"]}
        for c in d["codes"]:
            group[c["code"]] = d["name"]
        for value in filters.get(d["name"], []):
            if value not in variables:
                raise FetchError(f"{value} is not a value of {d['name']}; they are named by their identifier")
            asked.append(("tv", f"{variables[value]}:{value}"))
    url = INE + urllib.parse.quote(code) + "?" + urllib.parse.urlencode(asked)
    series = get_json(url)
    if not isinstance(series, list):
        raise FetchError("The answer of the provider is not understood")
    names, rows = [], []
    for s in series:
        said = {}
        for m in s.get("MetaData") or []:
            name = group.get(str(m.get("Id")), identifier(m.get("T3_Variable") or "variable"))
            said[name], said[name + "_label"] = str(m.get("Id")), m.get("Nombre")
        names += [n for n in said if n not in names and not n.endswith("_label")]
        for point in s.get("Data") or []:
            if years and str(point.get("Anyo")) not in years:
                continue
            rows.append((said, ine_period(point.get("Anyo"), point.get("T3_Periodo")),
                         point.get("Valor"), point.get("T3_TipoDato"), s.get("T3_Unidad")))
    columns = {n: pa.array([r[0].get(n) for r in rows], pa.string()) for n in names}
    for at, (name, kind) in enumerate([("time", pa.string()), ("value", pa.float64()), ("flag", pa.string()),
                                       ("unit", pa.string())], 1):
        columns[name] = pa.array([r[at] for r in rows], kind)
    columns.update({n + "_label": pa.array([r[0].get(n + "_label") for r in rows], pa.string()) for n in names})
    return cube(pa.table(columns), names, "time"), url


def ine_period(year, period):
    """A period as INE says it (2023 and M12, T4, A) written as the others are: 2023-12, 2023-Q4, 2023."""
    period = str(period or "").strip().upper()
    if re.fullmatch(r"M\d\d", period):
        return f"{year}-{period[1:]}"
    if re.fullmatch(r"[TQ]\d", period):
        return f"{year}-Q{period[1]}"
    return str(year) if period in ("", "A") else f"{year}-{period}"


# -- ISTAC ------------------------------------------------------------------------

ISTAC = "https://datos.canarias.es/api/estadisticas/statistical-resources/v1.0/datasets/ISTAC/"


def istac(code, filters):
    """A dataset of ISTAC. The attributes are its dimensions with the codes wanted."""
    from . import catalogue
    described = catalogue.structure("istac", code)["dimensions"]
    own = {d["name"]: d.get("id", d["name"]) for d in described}        # "time" is its dimension of time
    filters = _same(filters, list(own), "this dataset")
    url = ISTAC + urllib.parse.quote(code) + "/~latest"
    if filters:
        url += "?dim=" + urllib.parse.quote(":".join(f"{own[n]}:{'|'.join(v)}" for n, v in sorted(filters.items())), safe=":|")
    answer = get_json(url)
    try:
        data = answer["data"]
        dimensions = data["dimensions"]["dimension"]
        codes = [[r["code"] for r in sorted(d["representations"]["representation"], key=lambda r: r["index"])]
                 for d in dimensions]
        cells = [c.strip() for c in str(data.get("observations") or "").split("|")]
        sizes = [len(c) for c in codes]
        if int(np.prod(sizes)) != len(cells):
            raise ValueError("the observations are not as many as the dimensions say")
        places = np.unravel_index(np.arange(len(cells)), sizes) if cells else []
        columns = {d["dimensionId"]: pa.array(np.array(c, dtype=object)[at], pa.string())
                   for d, c, at in zip(dimensions, codes, places)}
    except (KeyError, TypeError, ValueError) as e:
        raise FetchError(f"The answer of the provider is not understood: {e}")

    def number(cell):
        try:
            return float(cell)
        except ValueError:
            return None
    columns["value"] = pa.array([number(c) for c in cells], pa.float64())
    timed = own.get("time")
    table = pa.table({("time" if n == timed else n): c for n, c in columns.items()})
    import pyarrow.compute as pc
    return cube(table.filter(pc.is_valid(table["value"])), [n for n in table.column_names if n != "value"], "time"), url


# -- data.europa.eu -----------------------------------------------------------------

EUROPA = "https://data.europa.eu/api/hub/search/datasets/"
EUROPA_FORMATS = {"CSV": ".csv", "TSV": ".tsv", "XLSX": ".xlsx", "PARQUET": ".parquet"}
EUROPA_LIMIT = int(os.environ.get("NIS_FILE_LIMIT", 500_000_000))


def europa_dataset(code):
    if not re.fullmatch(r"[A-Za-z0-9_.~\-]+", code):
        raise FetchError("Not the code of a dataset")
    found = get_json(EUROPA + urllib.parse.quote(code)).get("result")
    if not isinstance(found, dict):
        raise FetchError(f"'{code}' is not a dataset of the provider")
    return found


def europa_files(dataset):
    """The files of a dataset a table can be read from: id, format, title, address."""
    files = []
    for f in dataset.get("distributions") or []:
        kind = str((f.get("format") or {}).get("id") or "").upper()
        addresses = (f.get("download_url") or []) + (f.get("access_url") or [])
        title = f.get("title")
        if isinstance(title, dict):
            title = title.get("en") or title.get("es") or next(iter(title.values()), "")
        if kind in EUROPA_FORMATS and addresses:
            files.append({"id": f["id"], "format": kind, "title": str(title or ""), "address": addresses[0]})
    return files


def europa(code, filters):
    """A file of a dataset of the European data portal, picked with the attribute "file". The other
    attributes are columns of its table with the values wanted. A file is data: it is read, never run."""
    import duckdb
    from . import store, tables
    filters = dict(filters)
    picked = filters.pop("file", None)
    files = europa_files(europa_dataset(code))
    if picked:
        files = [f for f in files if f["id"] in picked]
    if len(files) != 1:
        raise FetchError("Pick one file of the dataset" if files else "The dataset has no such file that a table is read from")
    file = files[0]
    folder = store.cache_root() / "catalogue" / "europa"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"file{time.time_ns()}{EUROPA_FORMATS[file['format']]}"
    try:
        get_file(file["address"], path, EUROPA_LIMIT)
        if file["format"] in ("CSV", "TSV"):
            # As it says it is; then forgiving of rows that are not as the others; then in the old encoding
            table, error = None, None
            for options in ("", ", strict_mode=false, null_padding=true",
                            ", encoding='latin-1', strict_mode=false, null_padding=true"):
                try:
                    table = duckdb.connect().sql(f"SELECT * FROM read_csv({_quoted(path)}{options})").to_arrow_table()
                    break
                except duckdb.Error as e:
                    error = error or e
            if table is None:
                raise FetchError(f"The file is not read as a table: {str(error).splitlines()[0]}")
        else:
            try:
                table = tables.read(path)
            except tables.TableError as e:
                raise FetchError(f"The file is not read as a table: {e}")
    finally:
        path.unlink(missing_ok=True)
    return narrowed(table, filters, "this file"), file["address"]


# -- UN Comtrade ---------------------------------------------------------------------

COMTRADE = "https://comtradeapi.un.org/public/v1/preview/"
COMTRADE_DATASETS = {"C/A/HS": "Trade in goods by product (Harmonized System), yearly",
                     "C/M/HS": "Trade in goods by product (Harmonized System), monthly"}
COMTRADE_DIMENSIONS = ("reporterCode", "partnerCode", "cmdCode", "flowCode")
COMTRADE_MOST = 500          # the most rows the open door of Comtrade gives to one question
COMTRADE_PERIODS = 12        # it takes one period in a question: the most that are asked one after another
COMTRADE_PAUSE = 1.5         # and it wants a moment between questions


def comtrade(code, filters):
    """Trade in goods as countries report it to the United Nations, through the door that needs no key.
    The attributes are reporterCode, partnerCode, cmdCode (product), flowCode (X exports, M imports) and
    measure (USD the value, KG the net weight); TIME_PERIOD the periods, or startPeriod and endPeriod.
    """
    if code not in COMTRADE_DATASETS:
        raise FetchError(f"A dataset of Comtrade is one of: {', '.join(COMTRADE_DATASETS)}")
    asked = {k.lower(): v[0] for k, v in filters.items() if k.lower() in ("startperiod", "endperiod")}
    filters = _same(filters, list(COMTRADE_DIMENSIONS) + ["measure", "time", "TIME_PERIOD"], "Comtrade")
    periods = filters.pop("time", None) or filters.pop("TIME_PERIOD", None)
    filters.pop("TIME_PERIOD", None)
    measures = filters.pop("measure", None) or ["USD", "KG"]
    if not periods:
        if not asked:
            raise FetchError("Comtrade needs the periods wanted: TIME_PERIOD, or startPeriod and endPeriod")
        first, last = asked.get("startperiod", asked.get("endperiod")), asked.get("endperiod", asked.get("startperiod"))
        if not (first[:4].isdigit() and last[:4].isdigit()):
            raise FetchError("A period of Comtrade is a year, as 2022, or a month, as 202203")
        if code == "C/A/HS":
            periods = [str(y) for y in range(int(first[:4]), int(last[:4]) + 1)]
        else:
            first, last = (first.replace("-", "") + "01")[:6], (last.replace("-", "") + "12")[:6]
            periods = [f"{y}{m:02d}" for y in range(int(first[:4]), int(last[:4]) + 1) for m in range(1, 13)
                       if first <= f"{y}{m:02d}" <= last]
    periods = [p.replace("-", "") for p in periods]
    if len(periods) > COMTRADE_PERIODS:
        raise FetchError(f"Comtrade is asked period by period, {COMTRADE_PERIODS} at most; {len(periods)} are asked")
    if not filters.get("reporterCode") or not filters.get("cmdCode"):
        raise FetchError("Comtrade needs at least who reports (reporterCode) and the products (cmdCode; TOTAL for all)")
    query = {name: ",".join(filters[name]) for name in COMTRADE_DIMENSIONS if filters.get(name)}
    query.setdefault("partnerCode", "0")          # the world, when no partner is asked
    query.setdefault("flowCode", "X,M")
    url = COMTRADE + code + "?" + urllib.parse.urlencode({**query, "period": ",".join(periods)}, safe=",")
    data = []
    for at, period in enumerate(periods):
        one = COMTRADE + code + "?" + urllib.parse.urlencode({**query, "period": period}, safe=",")
        for left in (2, 1, 0):
            if at or left < 2:
                time.sleep(COMTRADE_PAUSE * (1 if left == 2 else 3))
            try:
                answer = get_json(one)
                break
            except FetchError as e:
                if not left or "429" not in str(e):
                    raise
        found = answer.get("data") if isinstance(answer, dict) else None
        if found is None:
            raise FetchError("The answer of Comtrade is not understood")
        if len(found) >= COMTRADE_MOST:
            raise FetchError(f"Comtrade gives {COMTRADE_MOST} rows to a question asked without a key, and {period} has "
                             "more: ask fewer products or partners")
        data += found
    rows = []
    for r in data:
        for measure, value in (("USD", r.get("primaryValue")), ("KG", r.get("netWgt"))):
            if measure in measures and value is not None:
                rows.append({**{name: str(r.get(name)) for name in COMTRADE_DIMENSIONS}, "measure": measure,
                             "time": str(r.get("period")), "value": float(value),
                             "flag": "estimated" if measure == "KG" and r.get("isNetWgtEstimated") else None})
    schema = pa.schema([(n, pa.string()) for n in (*COMTRADE_DIMENSIONS, "measure", "time")]
                       + [("value", pa.float64()), ("flag", pa.string())])
    return cube(pa.Table.from_pylist(rows, schema=schema), [*COMTRADE_DIMENSIONS, "measure"], "time"), url


PROVIDERS = {"comtrade": comtrade, "eurostat": eurostat, "comext": comext, "oecd": oecd, "faostat": faostat, "fadn": fadn,
             "ine": ine, "istac": istac, "europa": europa,
             **{name: (lambda code, filters, name=name: sdmx_rest(name, code, filters)) for name in SDMX_REST}}
