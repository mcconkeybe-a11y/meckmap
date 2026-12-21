"""County GIS layers that feed the database.

Each layer maps one Mecklenburg County FeatureServer layer to one table.

mode
  archive   permanent record. Rows are upserted on a natural key and never
            deleted; first_seen / last_seen show when the county published them.
  snapshot  current state. Rows are keyed on the county's object id and rows
            the county no longer publishes are removed when a full pass ends.

cols        curated, typed columns: (column, source field, type).
            Every other attribute is kept in the attrs jsonb column.
drop        attributes that are never stored (personal contact details).
every_hours how often a full pass is started.
"""

BASE = "https://meckgis.mecklenburgcountync.gov/server/rest/services"

T, N, D, I = "text", "numeric", "timestamptz", "integer"

LAYERS = {
    "permit_accela": dict(
        service="AccelaAllPermits", mode="archive", geom="Point", every_hours=24,
        key=["permit_number"], page=2000,
        drop=["owner_phone", "owner_email_address", "owner_address", "owner_city",
              "owner_state", "owner_zip_code"],
        cols=[("permit_number", "permit_number", T), ("pid", "cama_parcel_number", T),
              ("address", "project_address", T), ("zip", "zip_code", T),
              ("issue_date", "issue_date", D), ("completion_date", "completion_date", D),
              ("status", "permit_status", T), ("work_type", "type_of_work", T),
              ("usdc", "usdc_code_and_description", T),
              ("description", "description_of_work", T), ("project_name", "project_name", T),
              ("cost", "building_construction_cost_customer", N),
              ("heated_sf", "heated_square_feet", N), ("total_sf", "total_square_feet", N),
              ("units", "number_of_units", N), ("jurisdiction", "tax_jurisdiction", T),
              ("owner_name", "owner_name", T)],
    ),
    "permit_legacy": dict(
        service="BuildingPermits", mode="archive", geom="Point", every_hours=168,
        key=["permitnum"], page=2000, drop=[],
        cols=[("permit_number", "permitnum", T), ("pid", "parcelnum", T),
              ("address", "projadd", T), ("zip", "zipcode", T),
              ("issue_date", "issuedate", D), ("completion_date", "compldate", D),
              ("status", "permitstat", T), ("work_type", "worktype", T),
              ("usdc", "usdcdesc", T), ("description", "workdesc", T),
              ("project_name", "projname", T), ("cost", "bldgcost", N),
              ("heated_sf", "heatsqft", N), ("total_sf", "totalsqft", N),
              ("units", "numunits", N), ("jurisdiction", "taxjuris", T),
              ("owner_name", "ownname", T)],
    ),
    "certificate_of_occupancy": dict(
        service="CertificateOfOccupancy", mode="archive", geom="Point", every_hours=24,
        key=["permit_number", "parcel_number", "co_date"], page=2000, drop=[],
        cols=[("permit_number", "permit_number", T), ("pid", "parcel_number", T),
              ("address", "project_address", T), ("co_date", "co_date", D),
              ("issue_date", "issue_date", D), ("usdc", "usdc_code", T),
              ("cost", "project_cost", N), ("units", "number_of_units", N),
              ("heated_sf", "heated_square_feet", N), ("work_type", "type_of_work", T),
              ("status", "permit_status", T)],
    ),
    "parcel_sale": dict(
        service="TaxParcelSales", mode="archive", geom=None, every_hours=168,
        key=["parcelid", "transferid", "saledate", "legalreference"], page=2000, drop=[],
        cols=[("pid", "parcelid", T), ("sale_date", "saledate", D),
              ("sale_price", "saleprice", N), ("sold_as_vacant", "soldasvacantflag", T),
              ("land_use", "landusefulldescription", T), ("deed_type", "deeddescription", T),
              ("legal_reference", "legalreference", T), ("validity", "salesvalidity", T),
              ("grantor", "grantor", T), ("grantee", "grantee", T)],
    ),
    "parcel_cama": dict(
        service="TaxParcel_camadata", mode="snapshot", geom="MultiPolygon", every_hours=168,
        page=1000, drop=[],
        cols=[("pid", "pid", T), ("address", "address", T), ("mail_zip", "zipcode", T),
              ("owner_last", "ownrlstnme", T), ("owner_first", "ownrfrstnme", T),
              ("mail_address", "mailaddr1", T), ("mail_city", "city", T),
              ("mail_state", "state", T), ("land_use", "landuse_description", T),
              ("neighborhood", "neighbordesc", T), ("acres", "gisacres", N),
              ("land_value", "totlandval", N), ("building_value", "totalbldgval", N),
              ("total_value", "totalvalue", N), ("heated_area", "heatedarea", N),
              ("year_built", "yearbuilt", I), ("bedrooms", "bedrooms", N),
              ("sale_date", "saledate", D), ("sale_price", "saleprice", N),
              ("vacant_or_improved", "vacorimprov", T), ("legal_desc", "legaldesc", T),
              ("deed_book", "deed_book", T), ("deed_page", "deed_page", T)],
    ),
    "parcel_zoning": dict(
        service="ParcelsZoningZipcode", mode="snapshot", geom=None, every_hours=168,
        page=2000, drop=[],
        cols=[("pid", "pid", T), ("zone_class", "zone_class", T), ("zip", "zip", T),
              ("acres", "gisacres", N)],
    ),
}

# Polygon overlays, all stored in the one "overlay" table: (service, label field).
# A parcel is tested against each of these for the at-a-glance page.
OVERLAYS = {
    "fema_floodplain": ("FEMAFloodplain", "fld_zone"),
    "fema_floodway": ("FEMAFloodway", None),
    "community_floodplain": ("CommunityFloodplain", "fld_zone"),
    "community_floodway": ("CommunityFloodway", None),
    "water_quality_buffer": ("WaterQualityBuffers", "label"),
    "post_construction_district": ("PostConstructionDistricts", "district"),
    "historic_district": ("HistoricDistricts", "districtname"),
    "drinking_water_watershed": ("DrinkingWaterWatershed", "name"),
    "charlotte_zoning": ("CityofCharlotteZoning", "zoneclass"),
    "jurisdiction": ("Jurisdictions", "name"),
    "elementary_school": ("CMSElementarySchoolDistricts", "elem_name"),
}
for _name, (_svc, _label) in OVERLAYS.items():
    LAYERS["overlay:" + _name] = dict(
        service=_svc, mode="snapshot", geom="MultiPolygon", every_hours=720,
        page=500, drop=[], cols=[], table="overlay", overlay=_name, label=_label)


def table_of(name):
    return LAYERS[name].get("table", name)


def ddl():
    """CREATE TABLE statements for every county table, built from LAYERS."""
    out = []
    for name, L in LAYERS.items():
        if L.get("table") == "overlay":
            continue
        cols = ",\n  ".join(f"{c} {t}" for c, _, t in L["cols"])
        geom = f",\n  geom geometry({L['geom']}, 4326)" if L["geom"] else ""
        out.append(
            f"create table if not exists {name} (\n  key text primary key,\n  {cols},\n"
            f"  attrs jsonb not null default '{{}}'{geom},\n"
            f"  run_id integer not null,\n"
            f"  first_seen timestamptz not null default now(),\n"
            f"  last_seen timestamptz not null default now()\n);")
        idx = [c for c, _, _ in L["cols"] if c in ("pid", "issue_date", "sale_date", "co_date", "zip")]
        out += [f"create index if not exists {name}_{c}_idx on {name} ({c});" for c in idx]
        if name == "parcel_cama":
            out.append("create index if not exists parcel_cama_address_idx on parcel_cama (address text_pattern_ops);")
        if L["geom"]:
            out.append(f"create index if not exists {name}_geom_idx on {name} using gist (geom);")
    out.append(
        "create table if not exists overlay (\n  key text primary key,\n  layer text not null,\n"
        "  label text,\n  attrs jsonb not null default '{}',\n"
        "  geom geometry(MultiPolygon, 4326),\n  run_id integer not null,\n"
        "  first_seen timestamptz not null default now(),\n"
        "  last_seen timestamptz not null default now()\n);")
    out.append("create index if not exists overlay_geom_idx on overlay using gist (geom);")
    out.append("create index if not exists overlay_layer_idx on overlay (layer);")
    return "\n".join(out)
