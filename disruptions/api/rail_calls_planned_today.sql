-- PLANNED-timetable call source for live per-call serving: every UPCOMING call of every Vy/NSB
-- and SJ Norge journey currently in the ET feed, with its scheduled (aimed) departure/arrival, stop
-- and order.
--
-- SJ NORGE (KIX-39, 2026-10-15): SJN's trains reach ET through Bane NOR (dataSource 'BNR') with
-- lineRef 'SJN:Line:*' and the legacy ref '<train number>:<date>' in datedVehicleJourneyRef, so
-- their jkey is e.g. '47:2026-10-14' (no codespace to strip) and their operator, read from the
-- lineRef downstream, is 'SJN'. They are served zero-shot by the rail heads as no-SX calls plus the
-- ET relay -- measured in docs/sjn/LEARNINGS.md, where the same heads rank SJN better than Vy.
--
-- This is the forward-looking sibling of rail_calls_today.sql (disruptions/api/). That table is
-- for realized actuals (recordedCalls only, departure-only) so it cannot answer "will this train
-- -- which has NOT run yet -- be cancelled / late?". Here we take ALL calls of each journey's last
-- snapshot, from recordedCalls (past stops) AND estimatedCalls (the upcoming stops, which
-- create_rail_calls.sql skips unless cancelled), keeping the AIMED times. The future stops come
-- from estimatedCalls; that's the planned timetable a freshly-reported situation needs.
--
-- DROP-IN: exposes the columns predict_calls.sql reads from rail_calls (jkey, lineRef, stop_place,
-- stop_name, stop_order, aimed_dep, aimed_arr) -- for live serving, point predict_calls' call
-- source at this table instead of rail_calls. call_cancelled here is what ET ALREADY declares
-- (not the model's prediction); call_source distinguishes recorded vs estimated stops.
--
-- WHETHER A PASSENGER MAY USE A CALL is a property of the call, not of the stop, and it is the one
-- thing a stop list cannot say (2026-09-01). SIRI's two boarding activities carry it, and Vy uses
-- them to close the local stretch of a long-distance run: the 16:23 Oslo S - Bergen calls Sandvika,
-- Asker, Drammen and Hokksund with arrivalBoardingActivity = NO_ALIGHTING -- board for Bergen, but
-- nobody gets off before Hønefoss. Without these two columns the matcher happily offered that train
-- to an Oslo - Drammen registration: one cancellation reached five registered journeys and eight
-- devices, none of whom could have been on that train. Measured on VYG the same day: 56 mid-journey NO_ALIGHTING calls on F4
-- (24 of its 28 journeys) and 417 mid-journey NO_BOARDING calls across F4, R31 and RE30.
--
-- The reading is fail-open and the rule lives HERE, in one place per source table, so nothing
-- downstream has to remember the vocabulary: only an explicit prohibition prohibits. Most operators
-- leave both fields NULL on most calls (RUT, KOL, TRO, SKY, OST: the large majority), and a NULL
-- means "not stated", never "not allowed" -- reading it as a prohibition would silently stop
-- alerting for whole operators. PASS_THRU is a call the vehicle does not serve at all, so it bars
-- both sides. An origin has no arrival and a terminal no departure, and the feed marks them
-- NO_ALIGHTING / NO_BOARDING accordingly; that costs nothing, since the matcher already requires an
-- aimed time on the side it is using.
--
-- HORIZON: ET only carries journeys it currently knows (active + near-future within the operating
-- day), so the forward horizon is bounded by how far ahead ET emits -- not a full multi-day plan.
-- A NeTEx planned-timetable feed would extend it; ET is the pragmatic source already wired here.
-- CURRENT_DATE() partition prune keeps it a tiny scan; re-run as often as you want fresh.
--
-- WHY ET AND NOT GTFS AS THE JOURNEY SOURCE: the GTFS timetable
-- (ent-data-sharing-ext-prd.timetable_gtfs.gtfs_last_recorded_ent_v1) is a richer schedule, but
-- its trip_id is a NeTEx ServiceJourney ref -- it does NOT match SX affected_journeys, which are
-- DatedServiceJourney refs (0 native matches). A parsed train-number+date bridge finds only ~57%
-- of SX-named trains, because GTFS is the BASE schedule and SX skews toward the replacement /
-- renumbered / extra runs that only ET carries. ET's datedVehicleJourneyRef shares SX's namespace,
-- so it is the correct journey source. GTFS is used ONLY to resolve stop_name below (by StopPlace,
-- not by journey), since the NSR quays join returns the ref but a NULL name.
CREATE OR REPLACE TABLE `disruptions.rail_calls_planned_today` AS
WITH last_snap AS (
  SELECT
    -- An EXTRA journey is known by its estimatedVehicleJourneyCode alone (2026-11-30): Vy's rail
    -- extras are `VYG:DatedServiceJourney:242_ROA-OSL_2026-11-25_ExtraJourney`, datedVehicleJourneyRef
    -- NULL, and in Oct-Nov 2026 every Vy/SJN rail journey was either that (298) or a dated one that
    -- is never an extra (60 316). Vy runs the uncancelled part of a train that way: on 2026-11-25
    -- it cancelled R31 242 Jaren-Oslo S at 16 of 17 calls and ran Roa-Oslo S as the extra above,
    -- same train number, same aimed times, and this table -- keeping dated refs only -- told every
    -- Tøyen -> Oslo S traveller «innstilt» about a train that left Tøyen at 07:00. See `replaced`.
    REGEXP_REPLACE(COALESCE(datedVehicleJourneyRef, estimatedVehicleJourneyCode), r'^[A-Za-z]+:', '') AS jkey,
    datedVehicleJourneyRef IS NULL AS extra_journey,
    -- A replacement BUS sent as an extra journey: read only for its train number (`bus_trains`),
    -- never a row of this table, which the rail models score.
    datedVehicleJourneyRef IS NULL
      AND NOT EXISTS (SELECT 1 FROM UNNEST(vehicleModes) AS m WHERE UPPER(m) = 'RAIL') AS bus_extra,
    lineRef,
    cancellation AS journey_cancelled,
    recordedCalls,
    estimatedCalls
  FROM `ent-anshar-prd.realtime.siri_realtime_et_production`
  -- YESTERDAY'S partition too (2026-09-21). ET publishes a journey ~22 h ahead, and Vy cancels
  -- some of them the day before and never sends them again: on 2026-09-21 nine L1 morning trains
  -- were stop-cancelled at 07:00-10:00 UTC the day before, had no row in today's partition, and
  -- so were absent from this table while their healthy neighbours were in it -- /impact told a
  -- Lillestrøm-Asker 07:10 registration "ingen aktive avvik". The partition is ingestion time,
  -- so "today's journeys" is a property of the CALLS (today_journeys below), not of the partition.
  -- The same rebuild at 16:00 also gained 264 journeys due LATER TODAY that had no snapshot
  -- since their publication yesterday -- a quarter of the table -- so an evening registration
  -- was scored against no trains at all until ET touched them again.
  -- Cost: about one more day's rail partition per rebuild (measured 14.1 -> 22.2 GB at 16:00).
  -- togvarsel_features_today.sql has read both partitions since it existed, for the same reason.
  -- `OR _PARTITIONTIME IS NULL` reads the streaming buffer too (see last_ingestion_time.sql).
  WHERE (DATE(_PARTITIONTIME) BETWEEN DATE_SUB(CURRENT_DATE(), INTERVAL 1 DAY) AND CURRENT_DATE()
         OR _PARTITIONTIME IS NULL)
    AND (lineRef LIKE 'VYG:%' OR lineRef LIKE 'SJN:%')
    -- Every extra, but only the RAIL ones become calls (`calls` below): the ~200 extras a day Vy and
    -- SJN file under train lines are replacement BUSES (`VYG:ServiceJourney:<uuid>-242-2026-11-25-0`,
    -- vehicleModes ["BUS"]), which the rail models must not score.
    AND (datedVehicleJourneyRef IS NOT NULL
         OR (IFNULL(extraJourney, FALSE) AND estimatedVehicleJourneyCode IS NOT NULL))
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY COALESCE(datedVehicleJourneyRef, estimatedVehicleJourneyCode)
    ORDER BY SAFE.TIMESTAMP(recordedAtTime) DESC) = 1
),
calls AS (
  -- recorded (operated / past) stops -- planned times + the REALIZED departure delay, which the
  -- 2026-07-02 propagation features (line_pre_*/net_pre_*/line_now_*/own_prev_delay in
  -- predict_calls*.sql) read as the live-observable state. Same delay definition as
  -- create_rail_calls.sql: actual vs aimed departure, minutes.
  SELECT
    s.jkey, s.lineRef, rc.stopPointRef AS quay, rc.order AS stop_order, 'recorded' AS call_source,
    (rc.cancellation OR s.journey_cancelled) AS call_cancelled,
    (IFNULL(rc.departureBoardingActivity, 'BOARDING')  NOT IN ('NO_BOARDING',  'PASS_THRU')) AS boarding_allowed,
    (IFNULL(rc.arrivalBoardingActivity,   'ALIGHTING') NOT IN ('NO_ALIGHTING', 'PASS_THRU')) AS alighting_allowed,
    SAFE.TIMESTAMP(rc.aimedDepartureTime) AS aimed_dep,
    SAFE.TIMESTAMP(rc.aimedArrivalTime)   AS aimed_arr,
    TIMESTAMP_DIFF(SAFE.TIMESTAMP(rc.actualDepartureTime),
                   SAFE.TIMESTAMP(rc.aimedDepartureTime), MINUTE) AS dep_delay_min,
    s.extra_journey
  FROM last_snap AS s, UNNEST(s.recordedCalls) AS rc
  WHERE NOT s.bus_extra
  UNION ALL
  -- estimated (upcoming / future) stops -- ALL of them (the forward schedule), planned times
  SELECT
    s.jkey, s.lineRef, ec.stopPointRef, ec.order, 'estimated',
    (ec.cancellation OR s.journey_cancelled),
    (IFNULL(ec.departureBoardingActivity, 'BOARDING')  NOT IN ('NO_BOARDING',  'PASS_THRU')),
    (IFNULL(ec.arrivalBoardingActivity,   'ALIGHTING') NOT IN ('NO_ALIGHTING', 'PASS_THRU')),
    SAFE.TIMESTAMP(ec.aimedDepartureTime),
    SAFE.TIMESTAMP(ec.aimedArrivalTime),
    CAST(NULL AS INT64),
    s.extra_journey
  FROM last_snap AS s, UNNEST(s.estimatedCalls) AS ec
  WHERE NOT s.bus_extra
),
-- ---- TRAINS VY HAS SET UP A REPLACEMENT BUS FOR (2026-11-30) ---------------------------------
-- (train number, service date) of every Vy replacement bus in the feed, which Vy files under the
-- number of the train it stands in for: a dated `DatedServiceJourney:BUS-244_JAR-OS_<hash>_26-11-25`
-- (a call row of this table, which predict_calls.sql does not score) or a bus extra
-- `ServiceJourney:<uuid>-242-2026-11-25-0` (no row at all). rail_calls_removed_today.sql matches
-- the same way for a train taken out of the plan (66 of 66 on the 2026-09-01 Gjøvikbanen closure).
-- ponytail: a NUMBER match, so a bus covering part of a train's cancelled stretch flags all of it;
-- match the bus's stop names if «buss for tog» on a stop the bus skips turns out to matter.
bus_trains AS (
  SELECT DISTINCT
    REGEXP_EXTRACT(jkey, r'ServiceJourney:BUS-(\d+)_') AS trainno,
    SAFE.PARSE_DATE('%y-%m-%d', REGEXP_EXTRACT(jkey, r'_(\d{2}-\d{2}-\d{2})$')) AS service_date
  FROM last_snap
  WHERE NOT extra_journey AND REGEXP_CONTAINS(jkey, r'ServiceJourney:BUS-\d+_')
  UNION DISTINCT
  SELECT DISTINCT
    REGEXP_EXTRACT(jkey, r'-(\d+)-\d{4}-\d{2}-\d{2}(?:-\d+)?(?:#\d+)?$'),
    SAFE.PARSE_DATE('%Y-%m-%d', REGEXP_EXTRACT(jkey, r'-(\d{4}-\d{2}-\d{2})(?:-\d+)?(?:#\d+)?$'))
  FROM last_snap
  WHERE bus_extra AND lineRef LIKE 'VYG:%'
),
-- Yesterday's partition also holds yesterday's finished journeys. Keep a journey only if one of
-- its calls is aimed today or later (Oslo) -- which is what the today-only partition delivered in
-- practice, since a snapshot ingested after 00:00 UTC is a call at or after 02:00 Oslo.
today_journeys AS (
  SELECT DISTINCT jkey
  FROM calls
  WHERE DATE(COALESCE(aimed_dep, aimed_arr), 'Europe/Oslo') >= CURRENT_DATE('Europe/Oslo')
),
dedup AS (
  -- a stop can appear in both lists across the journey's life; keep one (prefer recorded)
  SELECT c.*
  FROM calls AS c
  JOIN today_journeys USING (jkey)
  WHERE COALESCE(aimed_dep, aimed_arr) IS NOT NULL
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY jkey, stop_order ORDER BY (call_source = 'recorded') DESC) = 1
),
-- StopPlace -> human name from GTFS (the NSR quays join yields stopPlaceRef but a NULL name).
-- A small recent window of GTFS partitions covers every currently-served stop; names are stable.
gtfs_names AS (
  SELECT parent_station AS stop_place, ANY_VALUE(stop_name) AS stop_name
  FROM `ent-data-sharing-ext-prd.timetable_gtfs.gtfs_last_recorded_ent_v1`
  WHERE (agency_id LIKE 'VYG:%' OR agency_id LIKE 'SJN:%')
    AND operating_date BETWEEN DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY)
                           AND DATE_ADD(CURRENT_DATE(), INTERVAL 2 DAY)
    AND parent_station IS NOT NULL
  GROUP BY parent_station
),
resolved AS (
SELECT
  d.jkey, d.lineRef, d.quay,
  q.stopPlaceRef            AS stop_place,
  COALESCE(n.stop_name, q.name) AS stop_name,
  d.stop_order, d.aimed_dep, d.aimed_arr, d.dep_delay_min,
  DATE(COALESCE(d.aimed_dep, d.aimed_arr), 'Europe/Oslo') AS call_date,
  d.call_cancelled, d.call_source, d.boarding_allowed, d.alighting_allowed,
  -- When this state was read. The predict files measure "the last hour" and the ask horizon from
  -- it rather than from CURRENT_TIMESTAMP(), because this table is rebuilt on a TTL and is up to
  -- that old when they run (see `asof` in predict_calls.sql).
  CURRENT_TIMESTAMP() AS built_at,
  d.extra_journey
FROM dedup AS d
LEFT JOIN `ent-data-sharing-ext-prd.national_stop_registry.quays_last_version` AS q
  ON d.quay = q.id
LEFT JOIN gtfs_names AS n
  ON q.stopPlaceRef = n.stop_place
),
-- ---- CALLS AN EXTRA JOURNEY REPLACED (2026-11-30) -------------------------------------------
-- A cancelled call of a dated train that an uncancelled extra journey with the SAME TRAIN NUMBER
-- serves at the same stop place within 2 min: the train runs, under another id. Vy did this to 290
-- trains on 43 days, 1 Sep - 29 Nov 2026 (2 387 departure calls; the extra recorded running at
-- 1 826). ET's cancellation stays as it is, because the line and network state features in
-- predict_calls.sql average `call_cancelled` and training's rail_calls counted these calls
-- cancelled (it never had the extras). What changes is a RIDE: `impact._trip_cells` and
-- `journey_status._trains` skip this train for a ride whose boarding and alighting calls are both
-- replaced by one extra, which then answers it. A ride with one end replaced and the other not --
-- boarding at Gran, inside the bus stretch, for Oslo S -- is still cancelled, and still says so.
-- Train number: Vy's `DatedServiceJourney:<nr>_...` on both sides; any other ref gives NULL and
-- matches nothing.
replaced AS (
  SELECT o.jkey, o.stop_order, MIN(x.jkey) AS replaced_by
  FROM resolved AS o
  JOIN (SELECT * FROM resolved WHERE extra_journey) AS x
    ON REGEXP_EXTRACT(x.jkey, r'^DatedServiceJourney:(\d+)_') = REGEXP_EXTRACT(o.jkey, r'^DatedServiceJourney:(\d+)_')
   AND x.stop_place = o.stop_place
   AND ABS(TIMESTAMP_DIFF(COALESCE(x.aimed_dep, x.aimed_arr), COALESCE(o.aimed_dep, o.aimed_arr), MINUTE)) <= 2
   AND NOT IFNULL(x.call_cancelled, FALSE)
  WHERE NOT o.extra_journey AND IFNULL(o.call_cancelled, FALSE)
  GROUP BY o.jkey, o.stop_order
)
SELECT r.*, p.replaced_by,
  -- A cancelled call of a dated Vy train with a replacement bus under its number that day. Read by
  -- the ET relay's text («Vy har satt opp buss for tog») and the «I dag» strip.
  (IFNULL(r.call_cancelled, FALSE) AND NOT r.extra_journey AND b.trainno IS NOT NULL) AS bus_for_train
FROM resolved AS r
LEFT JOIN replaced AS p USING (jkey, stop_order)
LEFT JOIN bus_trains AS b
  ON b.trainno = REGEXP_EXTRACT(r.jkey, r'^DatedServiceJourney:(\d+)_')
 AND b.service_date = SAFE.PARSE_DATE('%y-%m-%d', REGEXP_EXTRACT(r.jkey, r'_(\d{2}-\d{2}-\d{2})$'));
