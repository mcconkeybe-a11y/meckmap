import datetime as dt
import gzip
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from jcb_data import comps, county  # noqa: E402
from jcb_data.storage import LocalStore  # noqa: E402

TODAY = dt.date(2026, 12, 21)


def rec(key, mt, **kw):
    r = {"ListingKey": key, "ListingId": "CAR" + key[-4:], "ModificationTimestamp": mt, "MlgCanView": True,
         "PropertyType": "Residential", "PropertySubType": "Single Family Residence", "StandardStatus": "Active",
         "Latitude": 35.23, "Longitude": -80.84, "StreetNumber": "100", "StreetName": "Main", "StreetSuffix": "Street",
         "ListPrice": 500000, "LivingArea": 2000, "PostalCode": "28205-1234", "LotSizeArea": 0.2, "LotSizeUnits": "Acres",
         "PublicRemarks": "nice", "AgentPhone": "dropped"}
    r.update(kw)
    return r


def page(store, seq, recs):
    data = gzip.compress("\n".join(json.dumps(r) for r in recs).encode())
    store.write("raw/%07d_%s.jsonl.gz" % (seq, recs[-1]["ModificationTimestamp"].replace(":", "")), data)


class CompsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.blob = LocalStore(os.path.join(self.tmp.name, "blob"))
        self.sp = LocalStore(os.path.join(self.tmp.name, "sp"))

    def tearDown(self):
        self.tmp.cleanup()

    def db(self):
        return sqlite3.connect(os.path.join(self.tmp.name, "sp", "comps.sqlite"))

    def test_fold_dedupe_delete_prune_universe(self):
        page(self.blob, 1, [rec("CAR1", "2026-01-01T00:00:00Z"), rec("CAR2", "2026-01-02T00:00:00Z"),
                            rec("CAR3", "2026-01-03T00:00:00Z", Latitude=36.5),            # outside 30 mi
                            rec("CAR4", "2026-01-04T00:00:00Z", StandardStatus="Closed", CloseDate="2024-01-05"),
                            rec("CAR5", "2026-01-05T00:00:00Z", PropertyType="Commercial Sale")])
        t = comps.run(self.blob, self.sp, today=TODAY)
        self.assertEqual(t["listings"], 5)
        self.assertEqual(t["detail"], 2)                     # CAR1, CAR2 only
        # overlap page (resent), a newer version, an older stale version, and a removal
        page(self.blob, 2, [rec("CAR1", "2026-01-01T00:00:00Z"),
                            rec("CAR2", "2026-02-01T00:00:00Z", StandardStatus="Closed", CloseDate="2026-01-30", ClosePrice=510000),
                            rec("CAR2", "2025-12-01T00:00:00Z", ListPrice=1),
                            rec("CAR1", "2026-02-02T00:00:00Z", MlgCanView=False)])
        t = comps.run(self.blob, self.sp, today=TODAY)
        self.assertEqual(t["pages"], 1)                      # page 1 not folded twice
        con = self.db()
        self.assertIsNone(con.execute("select 1 from listings_current where listing_key='CAR1'").fetchone())
        r = con.execute("select standard_status, close_price, postal_code, address from listings_current where listing_key='CAR2'").fetchone()
        self.assertEqual(r, ("Closed", 510000.0, "28205", "100 Main Street"))
        p = json.loads(zlib.decompress(con.execute("select payload from raw_records where listing_key='CAR2'").fetchone()[0]))
        self.assertNotIn("AgentPhone", p)
        self.assertEqual(p["PublicRemarks"], "nice")
        self.assertEqual(con.execute("select count(*) from raw_records").fetchone()[0], 1)
        meta = json.load(open(os.path.join(self.tmp.name, "sp", "comps.json")))
        self.assertEqual(meta["detail_closed_since"], "2024-10-21")
        # a year later CAR2's closing ages out of the detail set but stays in listings_current
        t = comps.run(self.blob, self.sp, today=dt.date(2028, 6, 1))
        self.assertEqual(t["pruned"], 1)
        self.assertEqual(self.db().execute("select count(*) from raw_records").fetchone()[0], 0)

    def test_empty_run_does_not_publish(self):
        t = comps.run(self.blob, self.sp, today=TODAY)
        self.assertEqual(t["listings"], 0)
        self.assertIsNone(self.sp.read("comps.sqlite"))


class FakeCounty:
    """Stand-in for the county server: two point layers and one map layer."""
    def __init__(self, n=4500):
        self.requests = 0
        self.rows = {"AccelaAllPermits": [{"objectid": i, "permit_number": "RES-%05d" % i, "issue_date": 1766275200000,
                                           "cama_parcel_number": "0831141%d" % (i % 10), "zip_code": "28205",
                                           "latitude": 35.2, "longitude": -80.8, "owner_phone": "555"} for i in range(1, n + 1)]}
        self.calls = []

    def layer_info(self, service):
        self.requests += 1
        return {"objectIdField": "objectid", "fields": [{"name": "issue_date", "type": "esriFieldTypeDate"},
                                                       {"name": "co_date", "type": "esriFieldTypeDate"},
                                                       {"name": "saledate", "type": "esriFieldTypeDate"},
                                                       {"name": "issuedate", "type": "esriFieldTypeDate"}]}

    def page(self, service, oid, after, size, geometry=False, fields="*"):
        self.requests += 1
        self.calls.append(service)
        rows = [r for r in self.rows.get(service, []) if r["objectid"] > after][:size]
        if geometry:
            return [({"objectid": 1, "wholestname": "MAIN ST"}, {"type": "LineString", "coordinates": [[0, 0], [1, 1]]})] if after < 1 else []
        return [(dict(r), None) for r in rows]

    def count(self, service):
        return 1


class CountyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.blob = LocalStore(os.path.join(self.tmp.name, "blob"))
        self.sp = LocalStore(os.path.join(self.tmp.name, "sp"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_resume_archive_and_publish(self):
        api = FakeCounty()
        # zero budget: nothing happens but the manifest
        county.tick(self.blob, self.sp, api, budget_seconds=0)
        self.assertIsNone(self.sp.read("County/county_permits.sqlite"))
        s = county.tick(self.blob, self.sp, api, budget_seconds=60, only="permit_accela")
        self.assertIn("permit_accela", s["done"])
        con = sqlite3.connect(os.path.join(self.tmp.name, "sp", "County", "county_permits.sqlite"))
        self.assertEqual(con.execute("select count(*) from permit_accela").fetchone()[0], 4500)
        a = json.loads(con.execute("select a from permit_accela limit 1").fetchone()[0])
        self.assertNotIn("owner_phone", a)
        self.assertEqual(a["issue_date"], "2025-12-21")
        # the county drops rows: the archive keeps them
        api.rows["AccelaAllPermits"] = api.rows["AccelaAllPermits"][:100]
        county.tick(self.blob, self.sp, api, budget_seconds=60, only="permit_accela")
        con = sqlite3.connect(os.path.join(self.tmp.name, "sp", "County", "county_permits.sqlite"))
        self.assertEqual(con.execute("select count(*) from permit_accela").fetchone()[0], 4500)

    def test_geojson_and_due(self):
        api = FakeCounty()
        s = county.tick(self.blob, self.sp, api, budget_seconds=60, only="streets")
        self.assertEqual(s["done"], ["streets"])
        doc = json.loads(gzip.decompress(self.sp.read("County/streets.geojson.gz")))
        self.assertEqual(doc["features"][0]["properties"]["wholestname"], "MAIN ST")
        state = json.loads(self.blob.read(county.STATE))
        self.assertNotIn("streets", county.due(state))
        self.assertIn("permit_accela", county.due(state))


if __name__ == "__main__":
    unittest.main()
