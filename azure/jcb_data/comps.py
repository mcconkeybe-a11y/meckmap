"""Build comps.sqlite on Azure from the raw MLS pages the MeckMap job saves. No MLS Grid requests.

Same file, tables and columns as brant-pc's publish_comps_db.py, so export_comps.py, the submarket
report, lot-valuation and spec-pricing read it unchanged:
    listings_current  31 columns for every Canopy listing seen (all types, all counties)
    raw_records       current payload (comp fields only) for sale/lease/land listings within 30 miles
                      of Charlotte, Closed in the last 26 months or still on the market
    sync_state, comps_meta
The previous comps.sqlite (kept in private Blob) is the state: each run folds in only the raw pages
it has not seen, keeps the newest ModificationTimestamp per listing, and prunes closings that aged out.
The finished file goes to the MeckMap site's MLS folder, which only MLS licensees can open.
"""
import datetime as dt
import gzip
import json
import logging
import math
import os
import sqlite3
import tempfile
import zlib

log = logging.getLogger("jcb_data.comps")
RAW_PREFIX = "raw/"
WORK = "comps/comps.sqlite"
CENTER = (35.2271, -80.8431)
RADIUS_MI = 30.0
CLOSED_MONTHS = 26
ACTIVE = ("Active", "Active Under Contract", "Pending", "Coming Soon")
TYPES = ("Residential", "Residential Lease", "Land")

COLS = [("listing_key", "TEXT PRIMARY KEY"), ("listing_id", "TEXT"), ("property_type", "TEXT"),
        ("property_subtype", "TEXT"), ("subdivision", "TEXT"), ("address", "TEXT"), ("latitude", "REAL"),
        ("longitude", "REAL"), ("listing_contract_date", "TEXT"), ("close_date", "TEXT"),
        ("modification_ts", "TEXT"), ("standard_status", "TEXT"), ("list_price", "REAL"),
        ("close_price", "REAL"), ("living_area", "REAL"), ("lot_acres", "REAL"), ("bedrooms", "INTEGER"),
        ("bathrooms_full", "INTEGER"), ("bathrooms_half", "INTEGER"), ("year_built", "INTEGER"),
        ("new_construction_yn", "INTEGER"), ("dom", "INTEGER"), ("zoning", "TEXT"), ("mlg_can_view", "INTEGER"),
        ("unit_number", "TEXT"), ("postal_code", "TEXT"), ("original_list_price", "REAL"),
        ("purchase_contract_date", "TEXT"), ("parcel_number", "TEXT"), ("builder_raw", "TEXT"),
        ("list_office_raw", "TEXT")]
NAMES = [c for c, _ in COLS]

# Same list as publish_comps_db.py KEEP.
KEEP = {
    "ListingKey", "ListingId", "StandardStatus", "MlsStatus", "PropertyType", "PropertySubType",
    "ClosePrice", "CloseDate", "ListPrice", "OriginalListPrice", "PreviousListPrice",
    "ListingContractDate", "PurchaseContractDate", "OffMarketDate", "DaysOnMarket",
    "CumulativeDaysOnMarket", "CAR_DaysOnMarketToClose", "LivingArea", "AboveGradeFinishedArea",
    "BedroomsTotal", "BathroomsFull", "BathroomsHalf", "BathroomsTotalInteger", "YearBuilt",
    "NewConstructionYN", "DevelopmentStatus", "CAR_ConstructionType", "CAR_ProposedCompletionDate",
    "StreetNumber", "StreetDirPrefix", "StreetName", "StreetSuffix", "StreetDirSuffix", "UnitNumber",
    "City", "PostalCode", "CountyOrParish", "SubdivisionName", "Latitude", "Longitude",
    "LotSizeArea", "LotSizeUnits", "CAR_ZoningSpecification", "ParcelNumber", "GarageSpaces",
    "AssociationFee", "AssociationYN", "Levels", "Stories", "BuilderName", "BuilderModel",
    "ConcessionsAmount", "ModificationTimestamp", "MajorChangeType", "PriceChangeTimestamp",
    "StatusChangeTimestamp", "ListAgentFullName", "ListOfficeName", "BuyerOfficeName",
    "SpecialListingConditions", "CAR_CompSaleYN", "MlgCanView", "PublicRemarks", "ArchitecturalStyle",
}


def _num(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _int(v):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def address(r):
    """Same as pipeline.assemble_address on brant-pc."""
    parts = [r.get("StreetNumber"), r.get("StreetDirPrefix"), r.get("StreetName"),
             r.get("StreetSuffix"), r.get("StreetDirSuffix")]
    a = " ".join(p.strip() for p in parts if p and p.strip())
    u = r.get("UnitNumber")
    if u and u.strip():
        a = "%s #%s" % (a, u.strip())
    return a or None


def row(r):
    """listings_current row, computed exactly as pipeline.normalize_record does for these columns."""
    lot = _num(r.get("LotSizeArea"))
    if lot is not None and (r.get("LotSizeUnits") or "Acres") != "Acres":
        lot = lot / 43560.0 if r.get("LotSizeUnits") == "Square Feet" else None
    nc = r.get("NewConstructionYN")
    return [r["ListingKey"], r.get("ListingId"), r.get("PropertyType"), r.get("PropertySubType"),
            r.get("SubdivisionName"), address(r), _num(r.get("Latitude")), _num(r.get("Longitude")),
            r.get("ListingContractDate"), r.get("CloseDate"), r["ModificationTimestamp"], r.get("StandardStatus"),
            _num(r.get("ListPrice")), _num(r.get("ClosePrice")), _num(r.get("LivingArea")), lot,
            _int(r.get("BedroomsTotal")), _int(r.get("BathroomsFull")), _int(r.get("BathroomsHalf")),
            _int(r.get("YearBuilt")), None if nc is None else int(bool(nc)), _int(r.get("DaysOnMarket")),
            r.get("CAR_ZoningSpecification"), 1 if r.get("MlgCanView") else 0, r.get("UnitNumber"),
            (r.get("PostalCode") or "")[:5] or None, _num(r.get("OriginalListPrice")),
            r.get("PurchaseContractDate"), r.get("ParcelNumber"), r.get("BuilderName"), r.get("ListOfficeName")]


def month_shift(d, months):
    m = d.month - months
    y = d.year + (m - 1) // 12
    m = (m - 1) % 12 + 1
    leap = y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)
    return dt.date(y, m, min(d.day, [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]))


class Universe:
    def __init__(self, today):
        self.dlat = RADIUS_MI / 69.0
        self.dlon = RADIUS_MI / (69.0 * math.cos(math.radians(CENTER[0])))
        self.cutoff = month_shift(today, CLOSED_MONTHS).isoformat()

    def __call__(self, r):
        lat, lon = _num(r.get("Latitude")), _num(r.get("Longitude"))
        if r.get("PropertyType") not in TYPES or lat is None or lon is None or not r.get("MlgCanView"):
            return False
        if abs(lat - CENTER[0]) > self.dlat or abs(lon - CENTER[1]) > self.dlon:
            return False
        st = r.get("StandardStatus")
        return st in ACTIVE or (st == "Closed" and (r.get("CloseDate") or "") >= self.cutoff)


def create(con):
    con.execute("create table listings_current (%s)" % ", ".join("%s %s" % c for c in COLS))
    con.execute("create index ix_comps_latlon on listings_current(latitude, longitude)")
    con.execute("create table raw_records (listing_key TEXT NOT NULL, modification_ts TEXT NOT NULL, "
                "payload BLOB NOT NULL, PRIMARY KEY (listing_key, modification_ts)) WITHOUT ROWID")
    con.execute("create table sync_state (run_id text primary key, status text, new_watermark text)")
    con.execute("create table comps_meta (k text primary key, v text)")


def meta_get(con, k, default=None):
    r = con.execute("select v from comps_meta where k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def fold(con, records, universe):
    """Apply records (any order, duplicates allowed). Returns counts."""
    n = {"seen": 0, "newer": 0, "removed": 0, "detail": 0}
    best = {}
    for r in records:
        lk, mt = r.get("ListingKey"), r.get("ModificationTimestamp")
        if not lk or not mt:
            continue
        n["seen"] += 1
        if lk not in best or mt > best[lk]["ModificationTimestamp"]:
            best[lk] = r
    cur = con.cursor()
    ins = "insert or replace into listings_current (%s) values (%s)" % (",".join(NAMES), ",".join("?" * len(NAMES)))
    for lk, r in best.items():
        have = cur.execute("select modification_ts from listings_current where listing_key=?", (lk,)).fetchone()
        mt = r["ModificationTimestamp"]
        if have and have[0] >= mt:
            continue
        n["newer"] += 1
        cur.execute("delete from raw_records where listing_key=?", (lk,))
        if not r.get("MlgCanView", True):       # no longer distributable: remove everywhere
            cur.execute("delete from listings_current where listing_key=?", (lk,))
            n["removed"] += 1
            continue
        cur.execute(ins, row(r))
        if universe(r):
            rec = {k: v for k, v in r.items() if k in KEEP and v not in (None, "", [], {})}
            cur.execute("insert into raw_records values (?,?,?)",
                        (lk, mt, zlib.compress(json.dumps(rec, separators=(",", ":")).encode(), 9)))
            n["detail"] += 1
    return n


def prune(con, universe):
    """Drop detail rows for closings that have aged past the lookback."""
    q = ("delete from raw_records where listing_key in (select listing_key from listings_current "
         "where standard_status='Closed' and (close_date is null or close_date < ?))")
    return con.execute(q, (universe.cutoff,)).rowcount


def _pages(blob, after_name):
    for name in blob.list(RAW_PREFIX):
        if name > after_name and name.endswith(".jsonl.gz"):
            yield name


def run(blob, sharepoint, today=None, publish=True):
    today = today or dt.date.today()
    uni = Universe(today)
    with tempfile.TemporaryDirectory(prefix="jcb_comps_") as tmp:
        path = os.path.join(tmp, "comps.sqlite")
        raw = blob.read(WORK)
        if raw:
            with open(path, "wb") as f:
                f.write(raw)
        raw = None
        con = sqlite3.connect(path)
        con.execute("pragma journal_mode=off")
        if not con.execute("select name from sqlite_master where name='listings_current'").fetchone():
            create(con)
        last = meta_get(con, "raw_last_page", "")
        totals = {"pages": 0, "seen": 0, "newer": 0, "removed": 0, "detail": 0}
        for name in _pages(blob, last):
            recs = [json.loads(l) for l in gzip.decompress(blob.read(name)).splitlines() if l.strip()]
            n = fold(con, recs, uni)
            for k in n:
                totals[k] += n[k]
            totals["pages"] += 1
            last = name
            con.execute("insert or replace into comps_meta values ('raw_last_page', ?)", (json.dumps(last),))
            con.commit()
        totals["pruned"] = prune(con, uni)
        wm = con.execute("select max(modification_ts) from listings_current").fetchone()[0]
        con.execute("delete from sync_state")
        con.execute("insert into sync_state values ('COMPS_PUBLISH','success',?)", (wm or "",))
        listings = con.execute("select count(*) from listings_current").fetchone()[0]
        detail = con.execute("select count(*) from raw_records").fetchone()[0]
        published = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta = {"file": "comps.sqlite", "source_watermark": wm, "store_synced": published,
                "published_utc": published, "listings_rows": listings, "detail_rows": detail,
                "detail_missing_payload": 0, "detail_radius_mi": RADIUS_MI, "detail_center": list(CENTER),
                "detail_closed_since": uni.cutoff, "detail_statuses": ["Closed"] + list(ACTIVE),
                "detail_property_types": list(TYPES), "columns": NAMES, "built_by": "azure jcb_data",
                "raw_last_page": last}
        con.executemany("insert or replace into comps_meta values (?,?)", [(k, json.dumps(v)) for k, v in meta.items()])
        con.commit()
        ok = con.execute("pragma integrity_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError("comps.sqlite integrity_check: %s" % ok)
        if totals["pages"] or totals["pruned"]:
            con.execute("vacuum")
        con.close()
        with open(path, "rb") as f:
            data = f.read()
        blob.write(WORK, data)
        meta["mb"] = round(len(data) / 1e6, 1)
        if publish and listings:
            sharepoint.write("comps.sqlite", data)
            sharepoint.write("comps.json", json.dumps(meta, indent=1).encode(), "application/json")
    totals.update(listings=listings, detail=detail, watermark=wm)
    log.info("comps run: %s", totals)
    return totals
