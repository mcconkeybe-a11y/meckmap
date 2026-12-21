-- New-home permits: the building permit itself (not its trade permits) under USDC 101 (single family detached), 102 (attached), 103 (two family).
create or replace function is_new_home(usdc text) returns boolean
  language sql immutable as $$ select usdc ~ '^\s*10[123]\M' $$;
create or replace function is_demolition(usdc text) returns boolean
  language sql immutable as $$ select usdc ~ '^\s*64[5-9]\M' $$;

-- All permits, legacy and Accela, in one shape. Where both feeds carry the same
-- permit number the Accela row wins.
create or replace view permit as
  select 'accela' as source, permit_number, pid, address, zip, issue_date, completion_date, status,
         work_type, usdc, description, project_name, cost, heated_sf, total_sf, units, jurisdiction,
         geom, first_seen, last_seen,
         is_new_home(usdc) and work_type = 'New' as new_home, is_demolition(usdc) as demolition
    from permit_accela
  union all
  select 'legacy', l.permit_number, l.pid, l.address, l.zip, l.issue_date, l.completion_date, l.status,
         l.work_type, l.usdc, l.description, l.project_name, l.cost, l.heated_sf, l.total_sf, l.units,
         l.jurisdiction, l.geom, l.first_seen, l.last_seen,
         is_new_home(l.usdc) and coalesce(l.work_type, 'New') = 'New', is_demolition(l.usdc)
    from permit_legacy l
   where not exists (select 1 from permit_accela a where a.permit_number = l.permit_number);

-- Everything the one-glance page needs for a parcel, in one round trip.
-- p_mls = false leaves every MLS-derived figure out (for users without MLS access).
create or replace function glance(p_pid text, p_mls boolean default false) returns jsonb
  language sql stable as $$
with lot as (
  select pid, ST_Union(geom) as geom, ST_Transform(ST_Union(geom), 2264) as g_ft
    from parcel_cama where pid = p_pid group by pid
), dims as (
  select l.pid, l.geom, l.g_ft, ST_PointOnSurface(l.geom) as pt,
         ST_Area(l.g_ft) as area_sf,
         ST_OrientedEnvelope(l.g_ft) as env
    from lot l
), sides as (
  select d.*,
         ST_Distance(ST_PointN(ST_ExteriorRing(env), 1), ST_PointN(ST_ExteriorRing(env), 2)) as s1,
         ST_Distance(ST_PointN(ST_ExteriorRing(env), 2), ST_PointN(ST_ExteriorRing(env), 3)) as s2
    from dims d
), main as (
  select c.* from parcel_cama c where c.pid = p_pid
   order by c.heated_area desc nulls last, c.total_value desc nulls last limit 1
), ov as (
  select o.layer, o.label,
         round((100 * ST_Area(ST_Intersection(ST_Transform(o.geom, 2264), s.g_ft))
                / nullif(s.area_sf, 0))::numeric, 1) as pct
    from sides s join overlay o on ST_Intersects(o.geom, s.geom)
), near_permit as (
  select p.* from sides s join permit p
      on ST_DWithin(p.geom::geography, s.pt::geography, 805)
   where p.issue_date > now() - interval '24 months'
     and (p.new_home or p.demolition)
), near_mls as (
  select m.* from sides s join mls_listing m
      on ST_DWithin(m.geom::geography, s.pt::geography, 805)
   where p_mls and m.property_type = 'Residential'
), rules as (
  select coalesce(jsonb_object_agg(rule, value), '{}'::jsonb) as r from viability_rule
), facts as (
  select s.area_sf, least(s.s1, s.s2) as width_ft, greatest(s.s1, s.s2) as depth_ft,
         (select zone_class from parcel_zoning z where z.pid = p_pid limit 1) as zoning,
         coalesce((select max(pct) from ov where layer in ('fema_floodplain', 'community_floodplain')), 0) as flood_pct,
         coalesce((select max(pct) from ov where layer = 'water_quality_buffer'), 0) as buffer_pct,
         (select label from ov where layer = 'historic_district' limit 1) as historic
    from sides s
)
select case when not exists (select 1 from lot) then null else jsonb_build_object(
  'pid', p_pid,
  'parcel', (select jsonb_build_object(
      'address', m.address, 'zip', (select zip from parcel_zoning z where z.pid = p_pid limit 1), 'owner', concat_ws(', ', m.owner_last, m.owner_first),
      'mail_address', concat_ws(', ', m.mail_address, m.mail_city, m.mail_state, m.mail_zip),
      'land_use', m.land_use, 'neighborhood', m.neighborhood, 'legal', m.legal_desc,
      'acres', m.acres, 'year_built', nullif(m.year_built, 0), 'heated_area', m.heated_area,
      'land_value', m.land_value, 'building_value', m.building_value, 'total_value', m.total_value,
      'land_share_of_value', round((m.land_value / nullif(m.total_value, 0))::numeric, 2),
      'last_sale_date', m.sale_date::date, 'last_sale_price', m.sale_price,
      'deed', concat_ws('-', m.deed_book, m.deed_page), 'vacant_or_improved', m.vacant_or_improved,
      'records_on_parcel', (select count(*) from parcel_cama where pid = p_pid)) from main m),
  'lot', (select jsonb_build_object(
      'area_sf', round(f.area_sf), 'width_ft_est', round(f.width_ft::numeric, 1),
      'depth_ft_est', round(f.depth_ft::numeric, 1), 'zoning', f.zoning,
      'centroid', (select jsonb_build_array(round(ST_X(pt)::numeric, 6), round(ST_Y(pt)::numeric, 6)) from sides),
      'note', 'Width and depth are the sides of the tightest rectangle around the lot, not surveyed frontage.')
      from facts f),
  'overlays', coalesce((select jsonb_agg(jsonb_build_object('layer', layer, 'label', label, 'pct_of_lot', pct)
                                       order by layer) from ov), '[]'::jsonb),
  'permits', coalesce((select jsonb_agg(x order by x.issue_date desc nulls last) from (
      select permit_number, issue_date::date as issue_date, completion_date::date as completion_date, status,
             work_type, usdc, description, project_name, cost, heated_sf, units, source
        from permit where pid = p_pid order by issue_date desc nulls last limit 60) x), '[]'::jsonb),
  'certificates_of_occupancy', coalesce((select jsonb_agg(x order by x.co_date desc nulls last) from (
      select permit_number, co_date::date as co_date, usdc, work_type, heated_sf, units
        from certificate_of_occupancy where pid = p_pid) x), '[]'::jsonb),
  'sales', coalesce((select jsonb_agg(x order by x.sale_date desc nulls last) from (
      select distinct sale_date::date as sale_date, sale_price, deed_type, legal_reference, validity,
             sold_as_vacant, grantor, grantee
        from parcel_sale where pid = p_pid) x), '[]'::jsonb),
  'nearby_half_mile_24mo', (select jsonb_build_object(
      'new_home_permits', count(*) filter (where new_home),
      'demolition_permits', count(*) filter (where demolition),
      'median_new_home_heated_sf', percentile_cont(0.5) within group (order by heated_sf)
                                     filter (where new_home and heated_sf > 0),
      'median_new_home_permit_cost', percentile_cont(0.5) within group (order by cost)
                                     filter (where new_home and cost > 0),
      'recent', (select coalesce(jsonb_agg(y), '[]'::jsonb) from (
          select permit_number, issue_date::date as issue_date, address, usdc, heated_sf, cost, project_name, status
            from near_permit where new_home order by issue_date desc limit 25) y))
      from near_permit),
  'mls', case when not p_mls then null else jsonb_build_object(
      'on_parcel', coalesce((select jsonb_agg(x order by x.modification_ts desc) from (
          select mls_number, status, property_type, property_sub_type, list_price, close_price,
                 listing_contract_date, close_date, living_area, new_construction, modification_ts,
                 (select coalesce(jsonb_agg(jsonb_build_object('at', e.at, 'kind', e.kind, 'from', e.old_value,
                         'to', e.new_value) order by e.at), '[]'::jsonb)
                    from mls_listing_event e where e.listing_key = m.listing_key) as history
            from mls_listing m where m.pid = regexp_replace(p_pid, '\D', '', 'g')) x), '[]'::jsonb),
      'new_closed_half_mile_12mo', (select jsonb_build_object(
          'count', count(*), 'median_price', percentile_cont(0.5) within group (order by close_price),
          'median_price_per_sf', round((percentile_cont(0.5) within group
                                        (order by close_price / nullif(living_area, 0)))::numeric),
          'median_living_area', percentile_cont(0.5) within group (order by living_area))
          from near_mls where status = 'Closed' and close_date > current_date - 365
           and (new_construction or year_built >= extract(year from close_date) - 1)),
      'resale_closed_half_mile_12mo', (select jsonb_build_object(
          'count', count(*), 'median_price', percentile_cont(0.5) within group (order by close_price),
          'median_price_per_sf', round((percentile_cont(0.5) within group
                                        (order by close_price / nullif(living_area, 0)))::numeric))
          from near_mls where status = 'Closed' and close_date > current_date - 365
           and not (coalesce(new_construction, false) or year_built >= extract(year from close_date) - 1)),
      'new_on_market_half_mile', coalesce((select jsonb_agg(y) from (
          select mls_number, status, address, list_price, living_area, builder, listing_contract_date
            from near_mls where status in ('Active', 'Active Under Contract', 'Pending', 'Coming Soon')
             and new_construction order by list_price) y), '[]'::jsonb)) end,
  'screen', (select jsonb_build_object(
      'facts', jsonb_build_object('floodplain_pct', f.flood_pct, 'stream_buffer_pct', f.buffer_pct,
                                  'historic_district', f.historic),
      'rules_set', r.r <> '{}'::jsonb,
      'checks', jsonb_strip_nulls(jsonb_build_object(
          'lot_width', case when r.r ? 'min_lot_width_ft' then f.width_ft >= (r.r->>'min_lot_width_ft')::numeric end,
          'lot_area', case when r.r ? 'min_lot_area_sf' then f.area_sf >= (r.r->>'min_lot_area_sf')::numeric end,
          'floodplain', case when r.r ? 'max_floodplain_pct' then f.flood_pct <= (r.r->>'max_floodplain_pct')::numeric end,
          'stream_buffer', case when r.r ? 'max_stream_buffer_pct' then f.buffer_pct <= (r.r->>'max_stream_buffer_pct')::numeric end,
          'zoning', case when r.r ? 'allowed_zoning' then r.r->'allowed_zoning' ? f.zoning end,
          'not_historic', case when r.r ? 'exclude_historic' and (r.r->>'exclude_historic')::boolean
                               then f.historic is null end)))
      from facts f, rules r),
  'as_of', (select jsonb_object_agg(source, last_finished) from sync_state)
) end;
$$;
