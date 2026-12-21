-- MeckMap database: tables that are not generated from the county layer list.
-- (County tables are created by `python -m meckdb init` from meckdb/layers.py.)

create extension if not exists postgis;

-- One row per sync source: where it stands and when it last finished.
create table if not exists sync_state (
  source        text primary key,
  run_id        integer not null default 0,
  cursor        bigint,                 -- county: last object id loaded in the pass under way
  watermark     text,                   -- MLS: greatest ModificationTimestamp received
  next_link     text,                   -- MLS: the page to request next, if a pull is under way
  run_started   timestamptz,
  last_finished timestamptz,
  rows_last_run bigint default 0,
  last_error    text,
  updated_at    timestamptz not null default now()
);

-- Every MLS Grid request ever sent, so the rate limits hold across restarts
-- and across whichever machine runs the sync.
create table if not exists mls_request_log (
  id     bigserial primary key,
  at     timestamptz not null default now(),
  bytes  bigint not null default 0,
  status integer,
  rows   integer
);
create index if not exists mls_request_log_at_idx on mls_request_log (at);

-- Canopy MLS listings (current state). `raw` is the full MLS Grid record.
create table if not exists mls_listing (
  listing_key        text primary key,
  listing_id         text,
  mls_number         text,              -- listing_id without the CAR prefix
  pid                text,              -- county parcel number, digits only
  status             text,
  property_type      text,
  property_sub_type  text,
  list_price         numeric,
  original_list_price numeric,
  close_price        numeric,
  listing_contract_date date,
  purchase_contract_date date,
  close_date         date,
  address            text,
  city               text,
  zip                text,
  subdivision        text,
  living_area        numeric,
  lot_acres          numeric,
  year_built         integer,
  new_construction   boolean,
  beds               numeric,
  baths              numeric,
  zoning             text,
  builder            text,
  list_office        text,
  modification_ts    timestamptz,
  geom               geometry(Point, 4326),
  raw                jsonb not null,
  first_seen         timestamptz not null default now(),
  last_seen          timestamptz not null default now()
);
create index if not exists mls_listing_pid_idx on mls_listing (pid);
create index if not exists mls_listing_status_idx on mls_listing (status);
create index if not exists mls_listing_close_idx on mls_listing (close_date);
create index if not exists mls_listing_zip_idx on mls_listing (zip);
create index if not exists mls_listing_geom_idx on mls_listing using gist (geom);

-- Status and price changes observed sync to sync: the permanent price history.
create table if not exists mls_listing_event (
  id           bigserial primary key,
  listing_key  text not null references mls_listing on delete cascade,
  at           timestamptz not null,
  kind         text not null,           -- new | status | price | close
  old_value    text,
  new_value    text
);
create index if not exists mls_listing_event_key_idx on mls_listing_event (listing_key);

-- Screening thresholds for the at-a-glance verdict. Empty until JCB sets them:
-- nothing is assumed. `value` is jsonb so a rule can be a number or a list.
create table if not exists viability_rule (
  rule       text primary key,
  value      jsonb not null,
  note       text,
  updated_at timestamptz not null default now()
);
