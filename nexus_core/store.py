"""The store: one directory per build, one Arrow file per table.

A build is immutable and named by a hash of what it was made from, so a
solver never sees a model half written and results stay tied to the exact
model behind them. Tables are read memory-mapped: several processes share
the same pages and nothing is copied.

Layout of a build directory:

    meta.json               name, hash, counts, files, issues
    <table>.arrow           parameters, scenarios, carriers, processors,
                            interfaces, populations, members, definitions, queries,
                            terms, feeds, exchanges, indicators, sources
    fed_<population>.arrow  fed values, one column per fed interface
    results/<scenario>.arrow and .json

Variables. Each interface of each processor is one variable, numbered:

    explicit processors     0 .. E-1, column "var" of the interfaces table
    member m of population  var_base + m * n_interfaces + local

so the members of a population are never written out one by one.
A reference to a variable is a pair (pop, idx): pop = -1 and idx = var for
an explicit interface; pop = population id and idx = local for that
interface in every member.
"""
import json
import os
from pathlib import Path

import pyarrow as pa

EXPLICIT = -1
# In the terms of a definition: not a variable but a constant, the coefficient itself
CONSTANT = -2


def cache_root():
    """Where builds live. Local disk on purpose: not a synchronised folder."""
    root = os.environ.get("NIS_CACHE")
    return Path(root) if root else Path.home() / ".cache" / "nis"


def build_dir(build_id):
    return cache_root() / "builds" / build_id


def write_table(directory, name, columns, schema=None):
    """Write a dict of equal-length columns as one Arrow file, in one batch."""
    table = pa.table(columns, schema=schema)
    path = Path(directory) / f"{name}.arrow"
    with pa.OSFile(str(path), "wb") as sink:
        with pa.ipc.new_file(sink, table.schema) as writer:
            for batch in table.combine_chunks().to_batches():
                writer.write_batch(batch)
    return path


def write_arrow(directory, name, table):
    """Write an Arrow table as it is."""
    path = Path(directory) / f"{name}.arrow"
    with pa.OSFile(str(path), "wb") as sink:
        with pa.ipc.new_file(sink, table.schema) as writer:
            for batch in table.combine_chunks().to_batches():
                writer.write_batch(batch)
    return path


def read_table(directory, name):
    """Memory-mapped Arrow table, or None when the file does not exist."""
    path = Path(directory) / f"{name}.arrow"
    if not path.exists():
        return None
    return pa.ipc.open_file(pa.memory_map(str(path), "r")).read_all()


def column(table, name):
    """A numeric column as a numpy array (no copy when the column has no nulls)."""
    return table.column(name).combine_chunks().to_numpy(zero_copy_only=False)


def rows(table):
    """A small table as a list of dicts."""
    return table.to_pylist() if table is not None else []


def read_meta(directory):
    return json.loads((Path(directory) / "meta.json").read_text())


def write_json(path, data):
    Path(path).write_text(json.dumps(data, indent=1, sort_keys=True, allow_nan=False, default=_plain))


def _plain(value):
    if hasattr(value, "item"):
        return value.item()
    raise TypeError(f"Not serialisable: {type(value)}")
