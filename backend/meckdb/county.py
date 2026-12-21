"""Load Mecklenburg County GIS layers into Postgres.

Every pass pages through a layer in object-id order, one request at a time,
and saves its place after each page, so a pass that is cut short (a timeout,
a restart) carries on from the same page the next time `tick` runs.
"""
import datetime as dt
import gzip
import json
import struct
import time
import urllib.parse
import urllib.request

from .layers import BASE, LAYERS, table_of

SPACING = 0.5          # seconds between requests to the county server
USER_AGENT = "meckmap-sync/1.0"
_last = 0.0


def _get(url, params):
    global _last
    wait = SPACING - (time.monotonic() - _last)
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(
        url + "?" + urllib.parse.urlencode(params),
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
    for attempt in range(5):
        _last = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
            data = json.loads(raw)
            if "error" in data:
                raise RuntimeError(f"county server: {data['error']}")
            return data
        except Exception as e:
            if attempt == 4 or getattr(e, "code", 0) == 500:
                raise
            time.sleep(5 * 2 ** attempt)


def _fix(v):
    """The county's GeoJSON output writes some whole-number fields as the raw
    bits of the integer read as a float (653800 arrives as 3.23e-318). Any
    float that small is one of those; turn it back into the integer."""
    if isinstance(v, float) and 0 < abs(v) < 1e-300:
        return int.from_bytes(struct.pack("<d", v), "little", signed=True)
    return v


def _num(v):
    v = _fix(v)
    if v is None or isinstance(v, (int, float)):
        return v
    try:
        return float(str(v).replace(",", "").replace("$", "").strip())
    except ValueError:
        return None


def _date(v):
    if v in (None, ""):
        return None
    try:
        return dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(milliseconds=int(v))
    except (ValueError, OverflowError):
        return None


def _text(v):
    if v is None:
        return None
    v = str(v).strip()
    return v or None


CAST = {"text": _text, "numeric": _num, "timestamptz": _date,
        "integer": lambda v: None if _num(v) is None else int(_num(v))}

GEOM_SQL = {
    "Point": "ST_GeomFromGeoJSON(%s)",
    "MultiPolygon": "ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_GeomFromGeoJSON(%s)), 3))",
}


def _upsert_sql(name, L):
    table = table_of(name)
    if table == "overlay":
        cols = ["key", "layer", "label", "attrs", "geom", "run_id"]
    else:
        cols = ["key"] + [c for c, _, _ in L["cols"]] + ["attrs"] + (["geom"] if L["geom"] else []) + ["run_id"]
    vals = [GEOM_SQL[L["geom"]] if c == "geom" else "%s" for c in cols]
    sets = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "key")
    return (f"insert into {table} ({', '.join(cols)}) values ({', '.join(vals)}) "
            f"on conflict (key) do update set {sets}, last_seen=now()")


def _row(name, L, oid_field, date_fields, feat, run_id):
    p = feat.get("properties") or {}
    oid = p.get(oid_field, feat.get("id"))
    geom = json.dumps(feat["geometry"]) if L["geom"] and feat.get("geometry") else None
    drop = set(L["drop"]) | {oid_field, "Shape__Area", "Shape__Length"}
    curated_src = {src for _, src, _ in L["cols"]}
    attrs = {}
    for k, v in p.items():
        if k in drop or k in curated_src or v in (None, ""):
            continue
        attrs[k] = _date(v).isoformat() if k in date_fields and _date(v) else _fix(v)
    if L.get("table") == "overlay":
        label = _text(p.get(L["label"])) if L["label"] else None
        return oid, [f"{L['overlay']}:{oid}", L["overlay"], label, json.dumps(attrs), geom, run_id]
    if L["mode"] == "archive":
        key = "|".join("" if p.get(k) is None else str(p.get(k)).strip() for k in L["key"])
    else:
        key = str(oid)
    row = [key] + [CAST[t](p.get(src)) for _, src, t in L["cols"]] + [json.dumps(attrs)]
    if L["geom"]:
        row.append(geom)
    row.append(run_id)
    return oid, row


def sync_layer(conn, name, deadline, log=print):
    """Advance one layer until it finishes or `deadline` (time.monotonic) passes.
    Returns True when the pass is complete."""
    L = LAYERS[name]
    url = f"{BASE}/{L['service']}/FeatureServer/0"
    cur = conn.cursor()
    cur.execute("insert into sync_state (source) values (%s) on conflict do nothing", (name,))
    cur.execute("select run_id, cursor, rows_last_run from sync_state where source=%s for update", (name,))
    run_id, cursor, rows = cur.fetchone()
    if cursor is None:                       # start a new pass
        run_id, cursor, rows = run_id + 1, -1, 0
        cur.execute("update sync_state set run_id=%s, cursor=%s, rows_last_run=0, run_started=now(), "
                    "last_error=null, updated_at=now() where source=%s", (run_id, cursor, name))
    conn.commit()

    meta = _get(url, {"f": "json"})
    oid_field = meta["objectIdField"]
    date_fields = {f["name"] for f in meta["fields"] if f["type"] == "esriFieldTypeDate"}
    sql = _upsert_sql(name, L)

    page = L["page"]
    while time.monotonic() < deadline:
        try:
            data = _get(url + "/query", {
                "where": f"{oid_field} > {cursor}", "orderByFields": oid_field,
                "outFields": "*", "resultRecordCount": page, "outSR": 4326,
                "returnGeometry": "true" if L["geom"] else "false",
                "geometryPrecision": 6, "f": "geojson"})
        except Exception:
            if page <= 10:
                raise
            page = max(10, page // 5)        # heavy shapes: ask for fewer at a time
            log(f"{name}: server error, retrying with {page} per request")
            continue
        feats = data.get("features", [])
        if not feats:
            table = table_of(name)
            if L["mode"] == "snapshot":      # drop rows the county no longer publishes
                if table == "overlay":
                    cur.execute("delete from overlay where layer=%s and run_id<>%s", (L["overlay"], run_id))
                else:
                    cur.execute(f"delete from {table} where run_id<>%s", (run_id,))
            cur.execute("update sync_state set cursor=null, last_finished=now(), updated_at=now() "
                        "where source=%s", (name,))
            conn.commit()
            log(f"{name}: pass {run_id} complete, {rows} rows")
            return True
        batch = {}
        for f in feats:
            oid, row = _row(name, L, oid_field, date_fields, f, run_id)
            cursor = max(cursor, oid)
            batch[row[0]] = row              # a key repeated in the page: last one wins
        cur.executemany(sql, list(batch.values()))
        rows += len(feats)
        cur.execute("update sync_state set cursor=%s, rows_last_run=%s, updated_at=now() where source=%s",
                    (cursor, rows, name))
        conn.commit()
        log(f"{name}: {rows} rows (object id {cursor})")
    return False


def due(conn):
    """Layers to work on, passes already under way first."""
    cur = conn.cursor()
    cur.execute("select source, cursor, last_finished from sync_state")
    state = {s: (c, f) for s, c, f in cur.fetchall()}
    now = dt.datetime.now(dt.timezone.utc)
    running, waiting = [], []
    for name, L in LAYERS.items():
        c, finished = state.get(name, (None, None))
        if c is not None:
            running.append(name)
        elif finished is None or now - finished > dt.timedelta(hours=L["every_hours"]):
            waiting.append(name)
    conn.commit()
    return running + waiting


def tick(conn, budget_seconds=480, only=None, log=print):
    """Work through whatever is due for up to `budget_seconds`."""
    deadline = time.monotonic() + budget_seconds
    for name in ([only] if only else due(conn)):
        if time.monotonic() >= deadline:
            break
        try:
            sync_layer(conn, name, deadline, log)
        except Exception as e:               # one bad layer must not stop the others
            conn.rollback()
            conn.cursor().execute("update sync_state set last_error=%s, updated_at=now() where source=%s",
                                  (str(e)[:500], name))
            conn.commit()
            log(f"{name}: ERROR {e}")
