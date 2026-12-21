# JCB data plant (Azure, no AI)

Pulls the data JCB's tools need, on a timer, for pennies a month, inside the existing
`meckmap-mls-sync` Function App. It has no database server.

| What | Source | When (Eastern) | Where it lands |
|---|---|---|---|
| MLS raw pages | MLS Grid, through the MeckMap job only (the one MLS puller) | 6:15 AM | private Blob `mls-data/raw/` |
| `comps.sqlite` + `comps.json` | built from those raw pages, **no MLS requests** | 7:00 AM | MeckMap site › MLS (licensees only) |
| `county_permits.sqlite` | County GIS: Accela permits (daily), certificates of occupancy (weekly), legacy permits (monthly) | 1:00–5:40 AM | MeckMap site › County |
| `county_parcels.sqlite` | County GIS: CAMA parcels, zoning, recorded sales (weekly) | 1:00–5:40 AM | MeckMap site › County |
| streets, CMS school zones, ZIPs, NPAs, jurisdictions (`*.geojson.gz`) | County GIS (monthly) | 1:00–5:40 AM | MeckMap site › County |

`comps.sqlite` has the same tables and columns as brant-pc's `publish_comps_db.py`, so
`export_comps.py`, the submarket report, lot-valuation and spec-pricing read it unchanged.
Checked 2026-12-21: rebuilt from the 120,406 detail records in brant-pc's Dec 20 file, every
listings_current row and payload matched, and `export_comps.py` returned identical comps.

Permits and sales are a permanent archive: rows the county later drops are kept.

## Wiring

In `function_app.py` of the MeckMap job:

```python
from jcb_data.functions import bp as jcb_bp
app.register_functions(jcb_bp)
```

and include `jcb_data/` in the zip. It uses the settings the MLS job already has
(`MECKMAP_DRIVE_ID`, `MECKMAP_STATE_ACCOUNT`, `MECKMAP_STATE_CONTAINER`). `JCB_COUNTY_OFF=1` pauses
the county pulls. The HTTP function `jcb-county-check` answers whether Azure can reach the county server.

## Tests

```
python -m pytest -q azure/tests
```
