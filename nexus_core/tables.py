"""Tables of data: reading local files, and the rows and columns a query asks of them.

A file is read whole into an Arrow table; a query runs over it in DuckDB.
The formats are told by the extension of the file:

    .csv .tsv .txt      text, the first line names the columns
    .parquet            Parquet
    .xlsx .xlsm         one sheet of a workbook, the first row names the columns
"""
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.csv as pacsv

TEXT = {".csv": ",", ".txt": ",", ".tsv": "\t"}
WORKBOOK = (".xlsx", ".xlsm")
GEOGRAPHIC = (".geojson", ".json", ".gpkg")
FORMATS = tuple(TEXT) + (".parquet",) + WORKBOOK + GEOGRAPHIC
# The column a geographic file gives its shapes in, each as the text of a GeoJSON geometry
GEOMETRY = "geometry"

# Functions a filter may call, with their names in SQL
FUNCTIONS = {"abs": "abs", "round": "round", "lower": "lower", "upper": "upper", "length": "length",
             "startswith": "starts_with", "contains": "contains", "oneof": None}
COMPARISONS = {"==": "=", "!=": "<>", "<>": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
OPERATORS = {"+": "+", "-": "-", "*": "*", "/": "/", "%": "%"}


class TableError(Exception):
    pass


def read(path, sheet=None):
    """A local file as an Arrow table."""
    path = Path(path)
    suffix = path.suffix.lower()
    try:
        if suffix in TEXT:
            return pacsv.read_csv(str(path), parse_options=pacsv.ParseOptions(delimiter=TEXT[suffix]))
        if suffix == ".parquet":
            import pyarrow.parquet as pq
            return pq.read_table(str(path))
        if suffix in WORKBOOK:
            names, columns = workbook(path, sheet)
            return pa.table({n: _column(c) for n, c in zip(names, columns)})
        if suffix in GEOGRAPHIC:
            return shapes(path, sheet)
    except TableError:
        raise
    except Exception as e:
        raise TableError(str(e))
    raise TableError(f"'{suffix or path.name}' is not a format of table that is read: "
                     f"{', '.join(FORMATS)}")


def shapes(path, layer=None):
    """A geographic file as a table: a row for each shape, a column for each thing said of it,
    and the shape itself, as the text of a GeoJSON geometry, in the column "geometry".
    GeoJSON is read as it is; of a GeoPackage, the layer named, or its first one."""
    import json
    path = Path(path)
    if path.suffix.lower() == ".gpkg":
        records = _geopackage(path, layer)
    else:
        said = json.loads(path.read_text())
        if not isinstance(said, dict) or said.get("type") not in ("FeatureCollection", "Feature"):
            raise TableError("Not a GeoJSON file of features")
        features = said["features"] if said["type"] == "FeatureCollection" else [said]
        records = [{**(f.get("properties") or {}), **({"id": f["id"]} if "id" in f and "id" not in (f.get("properties") or {}) else {}),
                    GEOMETRY: json.dumps(f.get("geometry")) if f.get("geometry") else None} for f in features]
    if not records:
        raise TableError("The file has no shapes")
    names = list(dict.fromkeys(k for r in records for k in r))
    plain = lambda v: v if v is None or isinstance(v, (int, float, str, bool)) else json.dumps(v)
    return pa.table({n: _column([plain(r.get(n)) for r in records]) for n in names})


def _geopackage(path, layer=None):
    import json
    import sqlite3
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        layers = con.execute("SELECT table_name, column_name FROM gpkg_geometry_columns").fetchall()
        if not layers:
            raise TableError("The GeoPackage has no layer of shapes")
        table, column = next(((t, c) for t, c in layers if t == layer), layers[0] if not layer else (None, None))
        if table is None:
            raise TableError(f"No layer '{layer}'; there are: {', '.join(t for t, _ in layers)}")
        cursor = con.execute(f'SELECT * FROM "{table}"')
        names = [d[0] for d in cursor.description]
        found = []
        for row in cursor:
            record = dict(zip(names, row))
            blob = record.pop(column)
            record[GEOMETRY] = json.dumps(_gpkg_geometry(blob)) if blob else None
            found.append(record)
        return found
    except sqlite3.Error as e:
        raise TableError(f"Not a GeoPackage that can be read: {e}")
    finally:
        con.close()


def _gpkg_geometry(blob):
    """The geometry of a GeoPackage (its header, then well-known binary) as a GeoJSON geometry."""
    import struct
    if blob[:2] != b"GP":
        raise TableError("A shape of the GeoPackage is not in its standard form")
    envelope = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}.get((blob[3] >> 1) & 7, 0)
    data, at = blob, 8 + envelope

    def read():
        nonlocal at
        order = "<" if data[at] == 1 else ">"
        kind, = struct.unpack_from(order + "I", data, at + 1)
        at += 5
        if kind & 0x20000000:                       # a reference system written inside (EWKB)
            at += 4
        dims = 2 + (1 if kind & 0x80000000 or 1000 <= kind % 10000 < 2000 or kind % 10000 >= 3000 else 0) \
            + (1 if kind & 0x40000000 or kind % 10000 >= 2000 else 0)
        base = (kind & 0xFFFF) % 1000

        def number():
            nonlocal at
            n, = struct.unpack_from(order + "I", data, at)
            at += 4
            return n

        def point():
            nonlocal at
            values = struct.unpack_from(order + "d" * dims, data, at)
            at += 8 * dims
            return [values[0], values[1]]

        line = lambda: [point() for _ in range(number())]
        rings = lambda: [line() for _ in range(number())]
        if base == 1:
            return {"type": "Point", "coordinates": point()}
        if base == 2:
            return {"type": "LineString", "coordinates": line()}
        if base == 3:
            return {"type": "Polygon", "coordinates": rings()}
        if base in (4, 5, 6):
            parts = [read() for _ in range(number())]
            return {"type": ("MultiPoint", "MultiLineString", "MultiPolygon")[base - 4],
                    "coordinates": [p["coordinates"] for p in parts]}
        if base == 7:
            return {"type": "GeometryCollection", "geometries": [read() for _ in range(number())]}
        raise TableError("A shape of the GeoPackage is of a kind that is not read")
    return read()


def joined(table, other, kind, left, right, name):
    """The rows of two tables side by side, where "left" of the first equals "right" of the other.
    "kind": inner (what is in both), left, right or full. A column both have comes from the other
    under its name and "name": herd_Survey."""
    names, theirs = table.column_names, other.column_names
    if left not in names:
        raise TableError(f"No column '{left}' to join by; there are: {', '.join(names)}")
    if right not in theirs:
        raise TableError(f"No column '{right}' in '{name}' to join by; there are: {', '.join(theirs)}")
    key = f"coalesce(a.{_name(left)}, b.{_name(right)}) AS {_name(left)}" if kind in ("right", "full") else f"a.{_name(left)}"
    chosen = [key if n == left else f"a.{_name(n)}" for n in names]
    for n in theirs:
        if n == right:
            continue
        chosen.append(f"b.{_name(n)}" + (f" AS {_name(n + '_' + name)}" if n in names else ""))
    how = {"inner": "INNER", "left": "LEFT", "right": "RIGHT", "full": "FULL"}[kind or "inner"]
    con = duckdb.connect()
    try:
        con.register("a", table)
        con.register("b", other)
        return con.sql(f"SELECT {', '.join(chosen)} FROM a {how} JOIN b ON "
                       f"CAST(a.{_name(left)} AS VARCHAR) = CAST(b.{_name(right)} AS VARCHAR)").to_arrow_table()
    except duckdb.Error as e:
        raise TableError(str(e).splitlines()[0])
    finally:
        con.close()


def workbook(path, sheet=None):
    """One sheet of a workbook as (names of columns, columns as lists). The first sheet by default.

    Rows that are empty are left out, and so are columns without a name.
    """
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise TableError("Reading a workbook needs the package 'openpyxl', which is not installed")
    book = load_workbook(str(path), read_only=True, data_only=True)
    try:
        if sheet is None:
            page = book.worksheets[0]
        elif str(sheet) in book.sheetnames:
            page = book[str(sheet)]
        else:
            raise TableError(f"No sheet '{sheet}'; there are: {', '.join(book.sheetnames)}")
        rows = page.iter_rows(values_only=True)
        header = next(rows, None)
        if header is None:
            raise TableError(f"Sheet '{page.title}' is empty")
        kept = [i for i, name in enumerate(header) if name is not None and str(name).strip()]
        names = [str(header[i]).strip() for i in kept]
        if len(set(names)) != len(names):
            raise TableError(f"Sheet '{page.title}' names a column twice")
        columns = [[] for _ in kept]
        for row in rows:
            cells = [row[i] if i < len(row) else None for i in kept]
            if all(c is None for c in cells):
                continue
            for column, cell in zip(columns, cells):
                column.append(cell)
        return names, columns
    finally:
        book.close()


def _column(values):
    """A column of a sheet: numbers when all its cells are numbers, else text."""
    try:
        return pa.array(values)
    except (pa.ArrowInvalid, pa.ArrowTypeError):
        return pa.array([None if v is None else str(v) for v in values], pa.string())


_COUNTS = {}


def page(path, sheet=None, offset=0, limit=50):
    """Some rows of a file, to look at it: (names of columns, rows as lists, rows in all).

    Text and Parquet files are not read whole: DuckDB scans them and stops after the rows
    asked for. The count of a file is taken once and remembered while the file does not change.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix in TEXT:
        scan, arguments = "read_csv(?, delim = ?, header = true)", [str(path), TEXT[suffix]]
    elif suffix == ".parquet":
        scan, arguments = "read_parquet(?)", [str(path)]
    else:
        table = read(path, sheet)
        part = table.slice(offset, limit)
        return table.column_names, [list(r) for r in zip(*[c.to_pylist() for c in part.columns])], len(table)
    con = duckdb.connect()
    try:
        cursor = con.execute(f"SELECT * FROM {scan} LIMIT ? OFFSET ?", arguments + [limit, offset])
        names = [d[0] for d in cursor.description]
        rows = [list(r) for r in cursor.fetchall()]
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        if key not in _COUNTS:
            if len(_COUNTS) > 256:
                _COUNTS.clear()
            _COUNTS[key] = con.execute(f"SELECT count(*) FROM {scan}", arguments).fetchone()[0]
        return names, rows, _COUNTS[key]
    except duckdb.Error as e:
        raise TableError(str(e).splitlines()[0])
    finally:
        con.close()


def _name(name):
    return '"' + name.replace('"', '""') + '"'


def _text(value):
    return "'" + str(value).replace("'", "''") + "'"


def literal(value):
    """The value of a parameter as a leaf of a filter."""
    if isinstance(value, str):
        return ["str", value]
    if isinstance(value, (bool,)) or type(value).__name__ == "bool_":
        return ["bool", bool(value)]
    number = float(value)
    if number != number:
        raise TableError("a parameter read by the filter has no value")
    return ["num", number]


def with_parameters(tree, columns, parameters, used):
    """A filter with every name that is not a column replaced by the value of that parameter.

    A column wins over a parameter of the same name. Names of parameters found go into "used".
    """
    def named(name):
        if name in columns or name not in parameters:
            return ["name", name]
        used.add(name)
        return literal(parameters[name])
    from .expressions import resolve
    return resolve(tree, named)


def condition(tree, columns):
    """A filter, as the tree of an expression, to SQL. Names are columns of the table."""
    k = tree[0]
    if k == "num":
        return repr(float(tree[1]))
    if k in ("str", "code"):
        return _text(tree[1])
    if k == "bool":
        return "TRUE" if tree[1] else "FALSE"
    if k == "name":
        if tree[1] not in columns:
            raise TableError(f"'{tree[1]}' is not a column ({', '.join(columns)}) nor a parameter")
        return _name(tree[1])
    if k == "neg":
        return f"(-{condition(tree[1], columns)})"
    if k == "not":
        return f"(NOT {condition(tree[1], columns)})"
    if k == "bin":
        a, b = condition(tree[2], columns), condition(tree[3], columns)
        if tree[1] in ("**", "^"):
            return f"pow({a}, {b})"
        return f"({a} {OPERATORS[tree[1]]} {b})"
    if k == "cmp":
        return f"({condition(tree[2], columns)} {COMPARISONS[tree[1]]} {condition(tree[3], columns)})"
    if k in ("and", "or"):
        return "(" + f" {k.upper()} ".join(condition(t, columns) for t in tree[1]) + ")"
    if k == "call":
        function = tree[1].lower()
        if function not in FUNCTIONS or tree[3]:
            raise TableError(f"'{tree[1]}' is not a function of filters: {', '.join(sorted(FUNCTIONS))}")
        arguments = [condition(t, columns) for t in tree[2]]
        if function == "oneof":
            if len(arguments) < 2:
                raise TableError("oneof(column, value, ...) needs a column and at least one value")
            return f"({arguments[0]} IN ({', '.join(arguments[1:])}))"
        return f"{FUNCTIONS[function]}({', '.join(arguments)})"
    raise TableError("A filter compares columns with values; conditions written '? ... ?' are not used here")


def classified(table, groupings, sums, keep=None):
    """A table with the codes of some columns replaced along classifications and its rows added up.

    "groupings" is a list of (column, pairs, tree): pairs are (code, code it becomes, weight);
    "tree" is, for a hierarchy, the (code, code above it) of every code under the level asked,
    and None for a plain mapping. "sums" are the columns added up, each value times the
    weights; the other columns ("keep", or all) say which rows go together.

    In a hierarchy a row is counted once: where the table has, for the same other columns, a
    row of a code and rows of codes under it, the one nearest the level asked is taken, since
    it is the total already. Returns (table, rows left out for having a code not classified).
    """
    names = table.column_names
    kept = [n for n in (keep or names) if n not in sums]
    for column in [g[0] for g in groupings] + list(sums) + kept:
        if column not in names:
            raise TableError(f"No column '{column}'; there are: {', '.join(names)}")
    if not sums:
        raise TableError("'classify' adds rows up: say with 'sum' which columns")
    for column, _, _ in groupings:
        if column not in kept:
            raise TableError(f"The column '{column}' that is classified is not among the columns kept")
    con = duckdb.connect()
    try:
        con.register("the_table", table)
        joins, weights, out_of, conditions = [], [], [], []
        for at, (column, pairs, tree) in enumerate(groupings):
            con.register(f"map{at}", pa.table({"origin": pa.array([p[0] for p in pairs], pa.string()),
                                               "destination": pa.array([p[1] for p in pairs], pa.string()),
                                               "weight": pa.array([float(p[2]) for p in pairs], pa.float64())}))
            joins.append(f"JOIN map{at} ON CAST(t.{_name(column)} AS VARCHAR) = map{at}.origin")
            weights.append(f"map{at}.weight")
            out_of.append(f"CAST({_name(column)} AS VARCHAR) NOT IN (SELECT origin FROM map{at})")
            if tree is not None:
                con.register(f"above{at}", pa.table({"code": pa.array([p[0] for p in tree], pa.string()),
                                                     "ancestor": pa.array([p[1] for p in tree], pa.string())}))
                same = " AND ".join(f"o.{_name(n)} IS NOT DISTINCT FROM t.{_name(n)}" for n in kept if n != column)
                conditions.append(
                    f"NOT EXISTS (SELECT 1 FROM above{at} a JOIN the_table o ON CAST(o.{_name(column)} AS VARCHAR) = a.ancestor "
                    f"WHERE a.code = CAST(t.{_name(column)} AS VARCHAR){' AND ' + same if same else ''})")
        keys = [f"map{[g[0] for g in groupings].index(n)}.destination AS {_name(n)}"
                if n in [g[0] for g in groupings] else f"t.{_name(n)}" for n in kept]
        added = [f"SUM(t.{_name(s)} * {' * '.join(weights)}) AS {_name(s)}" for s in sums]
        sql = (f"SELECT {', '.join(keys + added)} FROM the_table t {' '.join(joins)} "
               f"{'WHERE ' + ' AND '.join(conditions) if conditions else ''} "
               f"GROUP BY {', '.join(str(i + 1) for i in range(len(keys)))} ORDER BY {', '.join(str(i + 1) for i in range(len(keys)))}")
        answer = con.sql(sql).to_arrow_table()
        out = con.sql(f"SELECT count(*) FROM the_table WHERE {' OR '.join(out_of)}").fetchall()[0][0]
        return answer, out
    except duckdb.Error as e:
        raise TableError(str(e).splitlines()[0])
    finally:
        con.close()


AGGREGATES = {"sum": "sum({c})", "count": "count(*)", "available": "count({c})", "mean": "avg({c})",
              "min": "min({c})", "max": "max({c})"}


def aggregated(table, aggregates, keep=None):
    """The rows that are alike in the columns kept become one. "aggregates" is a list of
    (function, column, name); "keep" the columns that say which rows go together, or, when
    none is given, every column that is not put together."""
    names = table.column_names
    for function, column, _ in aggregates:
        if function not in AGGREGATES:
            raise TableError(f"'{function}' is not one of: {', '.join(AGGREGATES)}")
        if column not in names:
            raise TableError(f"No column '{column}'; there are: {', '.join(names)}")
    together = [c for c in aggregates]
    keys = list(keep) if keep else [n for n in names if n not in {c for _, c, _ in together}]
    for key in keys:
        if key not in names:
            raise TableError(f"No column '{key}'; there are: {', '.join(names)}")
    out = [name or f"{function}_{column}" for function, column, name in together]
    if len(set(out + keys)) != len(out + keys):
        raise TableError("Two columns of the answer would have the same name; give one another name with 'as'")
    parts = [_name(k) for k in keys] + [f"{AGGREGATES[f].format(c=_name(c))} AS {_name(o)}" for (f, c, _), o in zip(together, out)]
    sql = f"SELECT {', '.join(parts)} FROM the_table" + (f" GROUP BY {', '.join(_name(k) for k in keys)}" if keys else "")
    con = duckdb.connect()
    try:
        con.register("the_table", table)
        return con.sql(sql + (f" ORDER BY {', '.join(_name(k) for k in keys)}" if keys else "")).to_arrow_table()
    except duckdb.Error as e:
        raise TableError(str(e).splitlines()[0])
    finally:
        con.close()


def ordered(table, orders):
    """The rows of a table in the order of some of its columns: a list of (column, descending)."""
    if not orders:
        return table
    names = table.column_names
    for column, _ in orders:
        if column not in names:
            raise TableError(f"No column '{column}' to order by; there are: {', '.join(names)}")
    con = duckdb.connect()
    try:
        con.register("the_table", table)
        keys = ", ".join(f"{_name(c)} {'DESC' if descending else 'ASC'} NULLS LAST" for c, descending in orders)
        return con.sql(f"SELECT * FROM the_table ORDER BY {keys}").to_arrow_table()
    except duckdb.Error as e:
        raise TableError(str(e).splitlines()[0])
    finally:
        con.close()


def select(table, where=None, columns=()):
    """Rows of a table that pass a filter, and some of its columns, maybe under other names.

    "where" is the tree of an expression; "columns" is a list of (column, new name or None).
    Rows keep their order.
    """
    names = table.column_names
    chosen = []
    for column, alias in columns:
        if column not in names:
            raise TableError(f"No column '{column}'; there are: {', '.join(names)}")
        chosen.append(_name(column) + (f" AS {_name(alias)}" if alias else ""))
    final = [alias or column for column, alias in columns]
    if len(set(final)) != len(final):
        raise TableError("A column is asked for twice under the same name")
    sql = f"SELECT {', '.join(chosen) or '*'} FROM the_table"
    if where is not None:
        sql += f" WHERE {condition(where, names)}"
    con = duckdb.connect()
    try:
        con.register("the_table", table)
        return con.sql(sql).to_arrow_table()
    except duckdb.Error as e:
        raise TableError(str(e).splitlines()[0])
    finally:
        con.close()
