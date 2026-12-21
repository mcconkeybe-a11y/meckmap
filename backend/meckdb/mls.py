"""Replicate Canopy MLS (MLS Grid) into Postgres, inside MLS Grid's usage rules.

The rules this module enforces by construction (MLS Grid Best Practices Guide):
  * one request at a time: a Postgres advisory lock means only one process,
    on any machine, can be talking to MLS Grid;
  * at least 0.6 s between requests (under 2 per second);
  * hourly and 24-hour request and download caps, counted in mls_request_log
    so they hold across restarts;
  * replication only: `ModificationTimestamp gt <watermark>`, never a range,
    pages taken in order through @odata.nextLink, and the watermark only ever
    moves forward, so no request is ever sent twice;
  * a record that comes back with MlgCanView false is deleted.
"""
import gzip
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://api.mlsgrid.com/v2/Property"
SYSTEM = "carolina"
MIN_INTERVAL = 0.6
HOUR_REQ_CAP, HOUR_BYTES_CAP = 6500, 2_800_000_000
DAY_REQ_CAP, DAY_BYTES_CAP = 36000, 35_000_000_000
LOCK_ID = 74110001
_last = 0.0


class Stop(Exception):
    """A usage cap or a lock says not to call MLS Grid now."""


def _token():
    tok = (os.environ.get("MLSGRID_TOKEN") or "").strip()
    path = os.environ.get("MLSGRID_TOKEN_FILE")
    if not tok and path and os.path.isfile(path):
        with open(path, encoding="utf-8", errors="ignore") as f:
            m = re.search(r"\b[0-9a-fA-F]{40}\b", f.read())
            tok = m.group(0) if m else ""
    if not tok:
        raise Stop("no MLS Grid token: set MLSGRID_TOKEN or MLSGRID_TOKEN_FILE")
    return tok


def _check_budget(cur):
    cur.execute("""select count(*) filter (where at > now() - interval '1 hour'),
                          coalesce(sum(bytes) filter (where at > now() - interval '1 hour'), 0),
                          count(*), coalesce(sum(bytes), 0),
                          extract(epoch from now() - max(at))
                   from mls_request_log where at > now() - interval '24 hours'""")
    hr, hb, dr, db, since = cur.fetchone()
    for used, cap, label in ((hr, HOUR_REQ_CAP, "requests this hour"), (hb, HOUR_BYTES_CAP, "bytes this hour"),
                             (dr, DAY_REQ_CAP, "requests in 24 h"), (db, DAY_BYTES_CAP, "bytes in 24 h")):
        if used >= cap:
            raise Stop(f"{used} {label} is at the cap of {cap}; waiting for the window to roll")
    return since


def _request(conn, url):
    """One spaced, counted GET. The request is logged before it is sent, so a
    crash can never leave a request uncounted."""
    global _last
    cur = conn.cursor()
    since = _check_budget(cur)
    wait = MIN_INTERVAL - (time.monotonic() - _last)
    if since is not None:
        wait = max(wait, MIN_INTERVAL - float(since))
    if wait > 0:
        time.sleep(wait)
    cur.execute("insert into mls_request_log default values returning id")
    log_id = cur.fetchone()[0]
    conn.commit()
    _last = time.monotonic()
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + _token(), "Accept-Encoding": "gzip,deflate"})
    status, raw = 0, b""
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            status, raw = r.status, r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
    except urllib.error.HTTPError as e:
        status = e.code
    finally:
        cur.execute("update mls_request_log set bytes=%s, status=%s where id=%s", (len(raw), status, log_id))
        conn.commit()
    if status != 200:
        raise Stop(f"MLS Grid answered HTTP {status}; will try again on the next run")
    return json.loads(raw)


def _first_url(watermark):
    parts = [f"OriginatingSystemName eq '{SYSTEM}'"]
    if watermark:
        parts.append(f"ModificationTimestamp gt {watermark}")
    else:
        parts.append("MlgCanView eq true")       # initial import
    q = {"$filter": " and ".join(parts), "$top": "5000"}
    return BASE + "?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)


def _n(v):
    return v if isinstance(v, (int, float)) else None


def _row(r):
    lid = r.get("ListingId") or ""
    pid = re.sub(r"\D", "", r.get("ParcelNumber") or "") or None
    addr = r.get("UnparsedAddress") or " ".join(
        str(r[k]) for k in ("StreetNumber", "StreetDirPrefix", "StreetName", "StreetSuffix") if r.get(k))
    acres = _n(r.get("LotSizeArea")) if (r.get("LotSizeUnits") or "Acres") == "Acres" else _n(r.get("LotSizeAcres"))
    lat, lon = _n(r.get("Latitude")), _n(r.get("Longitude"))
    return dict(
        listing_key=r["ListingKey"], listing_id=lid, mls_number=re.sub(r"^CAR", "", lid), pid=pid,
        status=r.get("StandardStatus"), property_type=r.get("PropertyType"),
        property_sub_type=r.get("PropertySubType"), list_price=_n(r.get("ListPrice")),
        original_list_price=_n(r.get("OriginalListPrice")), close_price=_n(r.get("ClosePrice")),
        listing_contract_date=r.get("ListingContractDate"),
        purchase_contract_date=r.get("PurchaseContractDate"), close_date=r.get("CloseDate"),
        address=addr or None, city=r.get("City"), zip=r.get("PostalCode"),
        subdivision=r.get("SubdivisionName"), living_area=_n(r.get("LivingArea")), lot_acres=acres,
        year_built=r.get("YearBuilt") if isinstance(r.get("YearBuilt"), int) else None,
        new_construction=r.get("NewConstructionYN"), beds=_n(r.get("BedroomsTotal")),
        baths=_n(r.get("BathroomsTotalInteger")), zoning=r.get("CAR_ZoningSpecification"),
        builder=r.get("BuilderName"), list_office=r.get("ListOfficeName"),
        modification_ts=r.get("ModificationTimestamp"),
        lon=lon if lat and lon else None, lat=lat if lat and lon else None, raw=json.dumps(r))


_COLS = ["listing_key", "listing_id", "mls_number", "pid", "status", "property_type", "property_sub_type",
         "list_price", "original_list_price", "close_price", "listing_contract_date",
         "purchase_contract_date", "close_date", "address", "city", "zip", "subdivision", "living_area",
         "lot_acres", "year_built", "new_construction", "beds", "baths", "zoning", "builder",
         "list_office", "modification_ts"]
_UPSERT = (
    f"insert into mls_listing ({', '.join(_COLS)}, geom, raw) values ("
    + ", ".join(f"%({c})s" for c in _COLS)
    + ", ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326), %(raw)s) on conflict (listing_key) do update set "
    + ", ".join(f"{c}=excluded.{c}" for c in _COLS[1:])
    + ", geom=excluded.geom, raw=excluded.raw, last_seen=now()")


def _apply(cur, records):
    """Store one page: deletions, upserts and the change events between them."""
    gone = [r["ListingKey"] for r in records if r.get("MlgCanView") is False]
    keep = {r["ListingKey"]: _row(r) for r in records if r.get("MlgCanView") is not False}
    if gone:
        cur.execute("delete from mls_listing where listing_key = any(%s)", (gone,))
    if not keep:
        return
    cur.execute("select listing_key, status, list_price, close_price from mls_listing "
                "where listing_key = any(%s)", (list(keep),))
    old = {k: (s, lp, cp) for k, s, lp, cp in cur.fetchall()}
    cur.executemany(_UPSERT, list(keep.values()))
    events = []
    for k, n in keep.items():
        at = n["modification_ts"]
        if k not in old:
            events.append((k, at, "new", None, n["status"]))
            continue
        s, lp, cp = old[k]
        if s != n["status"]:
            events.append((k, at, "status", s, n["status"]))
        if n["list_price"] is not None and (lp is None or float(lp) != float(n["list_price"])):
            events.append((k, at, "price", None if lp is None else str(lp), str(n["list_price"])))
        if n["close_price"] is not None and cp is None:
            events.append((k, at, "close", None, str(n["close_price"])))
    if events:
        cur.executemany("insert into mls_listing_event (listing_key, at, kind, old_value, new_value) "
                        "values (%s, %s, %s, %s, %s)", events)


def sync(conn, budget_seconds=480, max_pages=None, log=print):
    """Pull whatever changed since the watermark. Safe to call as often as
    wanted: with nothing new it costs one request."""
    deadline = time.monotonic() + budget_seconds
    cur = conn.cursor()
    cur.execute("select pg_try_advisory_lock(%s)", (LOCK_ID,))
    if not cur.fetchone()[0]:
        raise Stop("another MLS sync is running")
    try:
        cur.execute("insert into sync_state (source) values ('mls') on conflict do nothing")
        cur.execute("select watermark, next_link from sync_state where source='mls'")
        watermark, next_link = cur.fetchone()
        if not watermark and not next_link:
            watermark = os.environ.get("MLS_BACKFILL_FROM") or None
        conn.commit()
        url, pages, total = next_link or _first_url(watermark), 0, 0
        while url and time.monotonic() < deadline and (max_pages is None or pages < max_pages):
            try:
                data = _request(conn, url)
            except Stop:
                if url == next_link:           # a stale page link: restart from the watermark next run
                    cur.execute("update sync_state set next_link=null where source='mls'")
                    conn.commit()
                raise
            recs = data.get("value", [])
            _apply(cur, recs)
            top = max((r.get("ModificationTimestamp") or "" for r in recs), default="")
            if top and (not watermark or top > watermark):
                watermark = top
            url = data.get("@odata.nextLink")
            pages, total = pages + 1, total + len(recs)
            cur.execute("update mls_request_log set rows=%s where id=(select max(id) from mls_request_log)",
                        (len(recs),))
            cur.execute("update sync_state set watermark=%s, next_link=%s, rows_last_run=%s, "
                        "run_started=coalesce(run_started, now()), last_error=null, updated_at=now() "
                        "where source='mls'", (watermark, url, total))
            if not url:
                cur.execute("update sync_state set last_finished=now(), run_started=null where source='mls'")
            conn.commit()                      # page, watermark and next link land together
            log(f"mls: page {pages}, {total} records, watermark {watermark}")
        return total
    finally:
        conn.rollback()
        cur.execute("select pg_advisory_unlock(%s)", (LOCK_ID,))
        conn.commit()
