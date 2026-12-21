"""Keep Mecklenburg County's public GIS layers as files: two SQLite archives and a few GeoJSON maps.

A "tick" works on whatever is due until its time budget runs out. Each layer is read in object-id
order, a page at a time, and its place is saved after every page, so a pass cut short carries on
from the same page at the next tick. Working copies live in private Blob storage; a file goes to
SharePoint (County folder) only when a pass over it has finished.
"""
import datetime as dt
import gzip
import json
import logging
import os
import sqlite3
import tempfile
import time

from .layers import LAYERS, ORDER

log = logging.getLogger("jcb_data.county")
STATE = "county/state.json"
WORK = "county/work/"          # Blob prefix for working copies


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _iso_ms(v):
    if v in (None, ""):
        return None
    try:
        t = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(milliseconds=int(v))
    except (TypeError, ValueError, OverflowError):
        return v
    return t.date().isoformat() if (t.hour, t.minute, t.second) == (0, 0, 0) else t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(v):
    if v is None or isinstance(v, (int, float)):
        return v
    try:
        return float(str(v).replace(",", "").replace("$", "").strip())
    except ValueError:
        return None


def _text(v):
    if v is None:
        return None
    v = str(v).strip()
    return v or None


KIND = {"text": _text, "num": _num, "date": lambda v: v}


def _table_sql(name, L):
    cols = ", ".join("%s %s" % (c, "REAL" if k == "num" else "TEXT") for c, _, k in L["index"])
    return ("create table if not exists %s (key TEXT PRIMARY KEY, %s, a TEXT NOT NULL, run_id INTEGER, "
            "first_seen TEXT, last_seen TEXT)" % (name, cols))


def _open_db(store, fname, tmpdir):
    path = os.path.join(tmpdir, fname)
    if not os.path.exists(path):
        raw = store.read(WORK + fname)
        with open(path, "wb") as f:
            if raw:
                f.write(raw)
    con = sqlite3.connect(path)
    con.execute("pragma journal_mode=off")
    return con, path


def _save_db(store, con, path, fname):
    con.commit()
    with open(path, "rb") as f:
        store.write(WORK + fname, f.read())


def due(state, now=None):
    now = now or _now()
    running, waiting = [], []
    for name in ORDER:
        s = state.get(name, {})
        if s.get("cursor") is not None:
            running.append(name)
            continue
        fin = s.get("finished")
        if not fin or now - dt.datetime.fromisoformat(fin) >= dt.timedelta(hours=LAYERS[name]["every_hours"] - 2):
            waiting.append(name)
    return running + waiting


def _pass_sqlite(name, L, api, con, st, deadline, today):
    info = api.layer_info(L["service"])
    oid = info["objectIdField"]
    dates = {f["name"] for f in info.get("fields", []) if f.get("type") == "esriFieldTypeDate"}
    con.execute(_table_sql(name, L))
    for c, _, _ in L["index"]:
        con.execute("create index if not exists ix_%s_%s on %s(%s)" % (name, c, name, c))
    if st.get("cursor") is None:
        st.update(cursor=-1, run_id=st.get("run_id", 0) + 1, rows=0, started=today)
    cols = [c for c, _, _ in L["index"]]
    ins = ("insert into %s (key,%s,a,run_id,first_seen,last_seen) values (?,%s,?,?,?,?) "
           "on conflict(key) do update set %s, a=excluded.a, run_id=excluded.run_id, last_seen=excluded.last_seen"
           % (name, ",".join(cols), ",".join("?" * len(cols)), ",".join("%s=excluded.%s" % (c, c) for c in cols)))
    drop = set(L.get("drop", [])) | {oid, "Shape__Area", "Shape__Length"}
    while time.monotonic() < deadline:
        feats = api.page(L["service"], oid, st["cursor"], L["page"])
        if not feats:
            if L["mode"] == "snapshot":
                con.execute("delete from %s where run_id <> ?" % name, (st["run_id"],))
            con.commit()
            st.update(cursor=None, finished=_now().isoformat())
            return True
        rows = {}
        for attrs, _ in feats:
            st["cursor"] = max(st["cursor"], int(attrs.get(oid) or 0))
            a = {k: (_iso_ms(v) if k in dates else v) for k, v in attrs.items() if k not in drop and v not in (None, "")}
            if L["mode"] == "archive":
                key = "|".join("" if attrs.get(k) is None else str(_iso_ms(attrs[k]) if k in dates else attrs[k]).strip()
                               for k in L["key"])
            else:
                key = str(attrs.get(oid))
            idx = [KIND[k](a.get(src)) for _, src, k in L["index"]]
            rows[key] = [key] + idx + [json.dumps(a, separators=(",", ":")), st["run_id"], today, today]
        con.executemany(ins, list(rows.values()))
        con.commit()
        st["rows"] += len(feats)
    return False


def _pass_geojson(name, L, api, deadline):
    info = api.layer_info(L["service"])
    oid = info["objectIdField"]
    after, feats = -1, []
    while True:
        if time.monotonic() >= deadline:
            return None
        page = api.page(L["service"], oid, after, L["page"], geometry=True, fields=L.get("fields", "*"))
        if not page:
            break
        for props, geom in page:
            after = max(after, int(props.get(oid) or 0))
            props = {k: v for k, v in props.items() if k not in ("Shape__Area", "Shape__Length")}
            feats.append({"type": "Feature", "properties": props, "geometry": geom})
    doc = {"type": "FeatureCollection", "name": name, "pulled": _now().isoformat(), "features": feats}
    return gzip.compress(json.dumps(doc, separators=(",", ":")).encode(), mtime=0)


def tick(blob, sharepoint, api, budget_seconds=480, only=None):
    """Advance due layers for up to budget_seconds. Returns a summary dict."""
    deadline = time.monotonic() + budget_seconds
    raw = blob.read(STATE)
    state = json.loads(raw) if raw else {}
    today = _now().date().isoformat()
    done, partial, errors = [], [], {}
    finished_files = set()
    with tempfile.TemporaryDirectory(prefix="jcb_county_") as tmp:
        open_dbs = {}
        for name in ([only] if only else due(state)):
            if time.monotonic() >= deadline:
                break
            L = LAYERS[name]
            st = state.setdefault(name, {})
            try:
                if L["mode"] == "geojson":
                    data = _pass_geojson(name, L, api, deadline)
                    if data is None:
                        partial.append(name)
                        continue
                    sharepoint.write("County/" + L["file"], data, "application/gzip")
                    st.update(finished=_now().isoformat(), bytes=len(data))
                    done.append(name)
                else:
                    if L["file"] not in open_dbs:
                        open_dbs[L["file"]] = _open_db(blob, L["file"], tmp)
                    con, path = open_dbs[L["file"]]
                    complete = _pass_sqlite(name, L, api, con, st, deadline, today)
                    _save_db(blob, con, path, L["file"])
                    (done if complete else partial).append(name)
                    if complete:
                        finished_files.add(L["file"])
            except Exception as e:          # one bad layer must not stop the others
                log.exception("county layer %s failed", name)
                errors[name] = str(e)[:300]
                st["last_error"] = errors[name]
            blob.write(STATE, json.dumps(state, indent=1).encode(), "application/json")
        for fname in sorted(finished_files):
            con, path = open_dbs[fname]
            busy = [n for n, L in LAYERS.items() if L.get("file") == fname and state.get(n, {}).get("cursor") is not None]
            if busy:
                continue                    # publish only a file with no pass half done
            con.execute("vacuum")
            con.close()
            with open(path, "rb") as f:
                sharepoint.write("County/" + fname, f.read())
        for con, _ in open_dbs.values():
            try:
                con.close()
            except Exception:
                pass
    manifest = {n: {k: state.get(n, {}).get(k) for k in ("finished", "rows", "last_error")} for n in ORDER}
    manifest["_note"] = ("Mecklenburg County public GIS, pulled by JCB's Azure job. Permits and sales are kept "
                         "as a permanent archive; parcels are the current snapshot.")
    sharepoint.write("County/manifest.json", json.dumps(manifest, indent=1).encode(), "application/json")
    summary = {"done": done, "partial": partial, "errors": errors, "requests": api.requests}
    log.info("county tick: %s", summary)
    return summary


def check(api):
    """Can this machine reach the county server? Returns counts for two layers."""
    return {"AccelaAllPermits": api.count("AccelaAllPermits"),
            "StreetCenterline": api.count("StreetCenterline")}
