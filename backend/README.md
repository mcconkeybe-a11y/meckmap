# MeckMap data platform

A permanent Postgres/PostGIS database of Mecklenburg County parcel, permit and
sales records and Canopy MLS listings, kept current on Azure, with one API call
that returns everything MeckMap needs to judge a lot at a glance.

## What is in the database

| Table | Source | Kept as |
|---|---|---|
| `permit_accela` | County GIS `AccelaAllPermits` (2024 on) | permanent archive, refreshed daily |
| `permit_legacy` | County GIS `BuildingPermits` (1990 on) | permanent archive, refreshed weekly |
| `certificate_of_occupancy` | County GIS `CertificateOfOccupancy` | permanent archive, daily |
| `parcel_sale` | County GIS `TaxParcelSales` (every recorded transfer) | permanent archive, weekly |
| `parcel_cama` | County GIS `TaxParcel_camadata` (parcel shape, owner, values, building) | current snapshot, weekly |
| `parcel_zoning` | County GIS `ParcelsZoningZipcode` | current snapshot, weekly |
| `overlay` | Floodplain, floodway, stream buffers, post-construction districts, historic districts, watersheds, city zoning, jurisdiction, elementary zones | current snapshot, monthly |
| `mls_listing`, `mls_listing_event` | MLS Grid (Canopy) replication | current listings plus every status and price change seen |

"Permanent archive" rows are never deleted: if the county retires a feed, what
was loaded stays. The view `permit` joins the two permit feeds.

Owner phone numbers, email addresses and mailing addresses in the permit feed
are not stored.

## The one call

`select glance('<parcel id>', <include MLS?>)` returns one JSON document:
parcel and owner, lot area and estimated width and depth, zoning, every overlay
touching the lot with the share of the lot it covers, permits, certificates of
occupancy and sales on the parcel, new-home and demolition permits within half
a mile in the last 24 months, and (for MLS licensees only) listing history on
the parcel and nearby new and resale closings.

The `screen` section applies the thresholds in the `viability_rule` table. That
table ships empty: no thresholds are assumed. Rules it understands:
`min_lot_width_ft`, `min_lot_area_sf`, `max_floodplain_pct`,
`max_stream_buffer_pct`, `allowed_zoning` (a list), `exclude_historic`.

```sql
insert into viability_rule (rule, value) values ('min_lot_width_ft', '50');
```

## Rules the sync follows

**MLS Grid.** One request at a time (a database lock makes a second sync
refuse to start), at least 0.6 s apart, hourly and 24-hour caps counted in
`mls_request_log`, replication by `ModificationTimestamp gt <watermark>` only,
records marked `MlgCanView = false` deleted. MLS data is only returned by the
API to signed-in users listed in `MLS_USERS`. Run exactly one MLS sync against
this token: when this one is switched on, the older scheduled sync should be
switched off.

**County.** Public GIS services, one request at a time, half a second apart,
identified as `meckmap-sync`.

## Running it

```
export DATABASE_URL="host=... dbname=meckmap user=... password=... sslmode=require"
python -m meckdb init          # create tables and functions
python -m meckdb county        # work on whatever county layers are due
python -m meckdb mls           # pull MLS changes (needs MLSGRID_TOKEN)
python -m meckdb status
python -m meckdb glance 09109209 --mls
```

Every command can be stopped and re-run; each carries on where it left off.
The first full county load is about 3.4 million rows.

## Deploying to Azure

From Azure Cloud Shell (it has `az`, `func` and `git` already):

```
git clone -b claude/azure-data-platform https://github.com/mcconkeybe-a11y/meckmap && cd meckmap
az group create -n meckmap -l eastus2
az deployment group create -g meckmap -f infra/main.bicep \
  -p appUsers="a@example.com,b@example.com" mlsUsers="a@example.com" \
     entraClientId=<app registration id> siteOrigin=https://<where MeckMap is served>
     # it prompts for the database password and the MLS Grid token
cd backend && func azure functionapp publish <functionApp output> --python
```

The Function App creates the tables on its first run and the timers take it
from there: county layers every 15 minutes until caught up, MLS hourly.

The template has been checked with `bicep build` but has not yet been deployed
to a subscription.
