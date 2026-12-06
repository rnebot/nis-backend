"""Data gathering from outside: fetch what the sources of a model ask, keep it, and pin it.

    python -m nexus_core fetch MODEL.nxm [--refresh] [--source NAME ...]

What a provider answers is kept as a snapshot: a Parquet file in the cache,
named by a hash of its content. Beside the model, a lock file says which
snapshot answers each source:

    <model>.lock.json
    {"format": "nis-lock", "version": 1,
     "sources": {"Milk": {"request": "eurostat:apro_mk_farm?geo=ES", "snapshot": "9f2c...",
                          "rows": 174, "fetched": "2026-12-02T18:20:11", "url": "https://..."}}}

A build reads the lock and the snapshot, never the provider: the same lock
gives the same build, with or without a network. A source whose request is
not the one in the lock has to be fetched again; nothing does that silently.
"""
import hashlib
import io
import json
import time
from pathlib import Path

import pyarrow.parquet as pq

from . import providers, store
from .language import imported, kind, load

FORMAT, VERSION = "nis-lock", 1


def lock_path(model):
    return Path(model).with_suffix(".lock.json")


def read_lock(model):
    """Sources of the lock of a model: name -> entry. Empty when there is none, or not one of ours."""
    path = lock_path(model)
    try:
        lock = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(lock, dict) or lock.get("format") != FORMAT or not isinstance(lock.get("sources"), dict):
        return {}
    return {k: v for k, v in lock["sources"].items() if isinstance(v, dict)}


def write_lock(model, sources):
    lock = {"format": FORMAT, "version": VERSION, "model": Path(model).name,
            "sources": {name: sources[name] for name in sorted(sources)}}
    lock_path(model).write_text(json.dumps(lock, indent=1, sort_keys=True) + "\n")


def snapshot_path(snapshot):
    return store.cache_root() / "data" / f"{snapshot}.parquet"


def keep(table):
    """Write a table as a snapshot; returns its name. The same content gives the same name."""
    buffer = io.BytesIO()
    pq.write_table(table, buffer)
    content = buffer.getvalue()
    snapshot = hashlib.sha256(content).hexdigest()[:16]
    path = snapshot_path(snapshot)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + f".tmp{time.time_ns()}")
        temporary.write_bytes(content)
        temporary.replace(path)
    return snapshot


def locked(lock, name, request):
    """The path of the snapshot that answers a source, with why not when it does not.

    Returns (path or None, reason): reason is "" when the snapshot is there.
    """
    entry = lock.get(name)
    if entry is None:
        return None, "has not been fetched"
    if entry.get("request") != request:
        return None, "asks something else than when it was fetched"
    path = snapshot_path(str(entry.get("snapshot", "")))
    if not path.exists():
        return None, "was fetched, but its data is not in the cache of this machine"
    return path, ""


def external_sources(model):
    """(name, location, attributes, request) of the sources that name a provider, imports included."""
    found = []
    for m in imported(model)[0]:
        for s in m.statements:
            if kind(s) == "Source":
                attributes = [(a.key, a.value) for a in s.attributes]
                request = providers.request(s.location, attributes)
                if request:
                    found.append((s.name, s.location, attributes, request))
    return found


def fetch(path, text=None, refresh=False, only=None):
    """Fetch what the sources of a model ask and are not yet answered by the lock.

    "refresh" asks again also what is answered; "only" limits it to some sources.
    Returns one dict per source that names a provider: name, request, status
    ("fetched", "kept" or "failed"), message, snapshot, rows, fetched.
    """
    path = Path(path).resolve()
    model = load(path, text)
    lock = read_lock(path)
    report, changed = [], False
    for name, location, attributes, request in external_sources(model):
        entry = lock.get(name, {})
        there, reason = locked(lock, name, request)
        row = {"name": name, "request": request, "status": "kept", "message": "",
               "snapshot": entry.get("snapshot", ""), "rows": entry.get("rows"),
               "fetched": entry.get("fetched", "")}
        wanted = only is None or name in only
        if wanted and (refresh or there is None):
            try:
                table, url = providers.fetch(location, attributes)
            except providers.FetchError as e:
                row.update(status="failed", message=str(e))
                report.append(row)
                continue
            previous = entry.get("snapshot")
            entry = {"request": request, "snapshot": keep(table), "rows": len(table), "url": url,
                     "fetched": time.strftime("%Y-%m-%dT%H:%M:%S")}
            lock[name] = entry
            changed = True
            row.update(status="fetched", snapshot=entry["snapshot"], rows=entry["rows"],
                       fetched=entry["fetched"],
                       message="" if previous in (None, entry["snapshot"]) else "the data has changed")
        elif there is None:
            row.update(status="failed", message=f"'{name}' {reason}")
        report.append(row)
    if changed:
        write_lock(path, lock)
    return report
