"""County layers the data plant keeps, and how often.

archive   permanent record in a SQLite file: upserted on a natural key, never deleted, so if the
          county retires or trims a feed what we already have stays (the permit feeds have done both).
snapshot  current state in a SQLite file: rows the county no longer publishes are dropped when a
          full pass ends.
geojson   reference map layer written as one gzipped GeoJSON file (streets, school zones, ...).

index     (column, source field, kind) pulled out of the attributes for fast lookups. Every other
          attribute is kept, unchanged except dates (ISO text), in the JSON column "a".
drop      attributes never stored (personal contact details).
Field names follow the county's services as profiled 2026-12-20/21.
"""

DAY, WEEK, MONTH = 24, 168, 720

PERMIT_DROP = ["owner_phone", "owner_email_address", "owner_address", "owner_city", "owner_state",
               "owner_zip_code"]

LAYERS = {
    # --- county_permits.sqlite -------------------------------------------------------------
    "permit_accela": dict(
        service="AccelaAllPermits", mode="archive", file="county_permits.sqlite", every_hours=DAY,
        key=["permit_number"], page=2000, drop=PERMIT_DROP,
        index=[("pid", "cama_parcel_number", "text"), ("issue_date", "issue_date", "date"),
               ("zip", "zip_code", "text"), ("lat", "latitude", "num"), ("lon", "longitude", "num")]),
    "certificate_of_occupancy": dict(
        service="CertificateOfOccupancy", mode="archive", file="county_permits.sqlite", every_hours=WEEK,
        key=["permit_number", "parcel_number", "co_date"], page=2000, drop=[],
        index=[("pid", "parcel_number", "text"), ("co_date", "co_date", "date"),
               ("permit_number", "permit_number", "text")]),
    "permit_legacy": dict(
        service="BuildingPermits", mode="archive", file="county_permits.sqlite", every_hours=MONTH,
        key=["permitnum"], page=2000, drop=[],
        index=[("pid", "parcelnum", "text"), ("issue_date", "issuedate", "date"),
               ("zip", "zipcode", "text")]),
    # --- county_parcels.sqlite -------------------------------------------------------------
    "parcel_cama": dict(
        service="TaxParcel_camadata", mode="snapshot", file="county_parcels.sqlite", every_hours=WEEK,
        page=2000, drop=[],
        index=[("pid", "pid", "text"), ("address", "address", "text"), ("land_value", "totlandval", "num"),
               ("building_value", "totalbldgval", "num"), ("year_built", "yearbuilt", "num")]),
    "parcel_zoning": dict(
        service="ParcelsZoningZipcode", mode="snapshot", file="county_parcels.sqlite", every_hours=WEEK,
        page=2000, drop=[], index=[("pid", "pid", "text"), ("zone_class", "zone_class", "text")]),
    "parcel_sale": dict(
        service="TaxParcelSales", mode="archive", file="county_parcels.sqlite", every_hours=WEEK,
        key=["parcelid", "transferid", "saledate", "legalreference"], page=2000, drop=[],
        index=[("pid", "parcelid", "text"), ("sale_date", "saledate", "date"), ("price", "saleprice", "num")]),
    # --- reference map layers (GeoJSON) ----------------------------------------------------
    "streets": dict(service="StreetCenterline", mode="geojson", file="streets.geojson.gz",
                    every_hours=MONTH, page=2000,
                    fields="wholestname,streetclass,thoroughfaretype,ll_add,ul_add,lr_add,ur_add,l_zipcode,r_zipcode,l_juris"),
    "cms_elementary": dict(service="CMSElementarySchoolDistricts", mode="geojson",
                           file="cms_elementary.geojson.gz", every_hours=MONTH, page=200, fields="*"),
    "cms_middle": dict(service="CMSMiddleSchoolDistricts", mode="geojson",
                       file="cms_middle.geojson.gz", every_hours=MONTH, page=200, fields="*"),
    "cms_high": dict(service="CMSHighSchoolDistricts", mode="geojson",
                     file="cms_high.geojson.gz", every_hours=MONTH, page=200, fields="*"),
    "zip_codes": dict(service="ZipCodeBoundaries", mode="geojson", file="zip_codes.geojson.gz",
                      every_hours=MONTH, page=100, fields="*"),
    "npa": dict(service="NeighborhoodProfileAreas", mode="geojson", file="npa.geojson.gz",
                every_hours=MONTH, page=200, fields="*"),
    "jurisdictions": dict(service="Jurisdictions", mode="geojson", file="jurisdictions.geojson.gz",
                          every_hours=MONTH, page=50, fields="*"),
}

ORDER = list(LAYERS)   # nightly permits first, then weekly, then monthly
