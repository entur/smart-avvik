-- Build disruptions.disruptions_initial_today: TODAY's NSB and SJN situations in the INITIAL-version
-- per-situation feature/label shape, so predict_calls.sql can score the live incidents' calls.
--
-- SJN (SJ Norge's own messages) since KIX-42, 2026-10-24, for predict_calls.sql's flagged branch.
-- The impact label below reads Vy's rail_calls_today, so it is 0 for SJN.
--
-- create_disruptions_initial.sql does the full 2-year build of disruptions.disruptions_initial
-- (the training population). This script applies the SAME first-version feature snapshot and
-- reopening/impact labelling, but scoped to today's SIRI-SX partition (DATE(_PARTITIONTIME) =
-- CURRENT_DATE() plus the unpartitioned streaming buffer, participantRef IN ('NSB', 'SJN')), and to
-- yesterday's for a situation nothing today has touched (see `all_versions`). It is a plain CREATE OR
-- REPLACE over today's partition — no EXECUTE IMMEDIATE, no 2-year scan, no dedup against the
-- training table.
--
-- IN-PROGRESS vs COMPLETED: unlike the training build (inner JOIN on the reopening message and
-- reopen_minutes BETWEEN 1 AND 10080), this uses a LEFT JOIN to end_times and applies NO
-- reopen-window filter, so situations that have NOT reopened yet are KEPT — with reopen_ts,
-- reopen_minutes and (therefore) impact_minutes NULL. That is intentional: today's incidents are
-- usually still ongoing when scored, and nothing live reads the labels (predict.sql, the duration
-- model's serving query, was removed on 2026-11-07).
--
-- IMPACT LABEL uses rail_calls_today (today's ET slice), NOT the 2-year rail_calls — today's
-- incidents' calls only live in the recent slice. Refresh rail_calls_today first
-- (rail_calls_today.sql) so each incident's onset + 12h window is covered; otherwise
-- impact_minutes collapses to reopen_minutes (and is NULL while a situation has not reopened).
--
-- Impact thresholds (15 min / 60 min gap / 12 h cap) are inlined literals here — identical to
-- create_disruptions_initial.sql's DECLAREs; keep them in sync if you tune them there.

CREATE OR REPLACE TABLE `disruptions.disruptions_initial_today` AS
WITH all_versions AS (
  SELECT
    participantRef, situationNumber, version, creationTime,
    COALESCE(SAFE.TIMESTAMP(versionedAtTime), ingestionTime) AS event_ts,
    severity, planned, reportType, priority, validityPeriods, summaries, descriptions, affects,
    -- The stops a version names, every way SX can name one: once here, so the first version's
    -- (`affected_stops`, a feature) and the latest's (`latest_affected_stops`, served) cannot drift.
    (
      SELECT ARRAY_AGG(stop_ref ORDER BY stop_ref)
      FROM (
        SELECT stops.stopPointRef AS stop_ref
        FROM UNNEST(affects.stopPoints) AS stops WHERE stops.stopPointRef IS NOT NULL
        UNION DISTINCT
        SELECT sp.stopPlaceRef
        FROM UNNEST(affects.stopPlaces) AS sp WHERE sp.stopPlaceRef IS NOT NULL
        UNION DISTINCT
        SELECT sp.stopPointRef
        FROM UNNEST(affects.networks) AS n, UNNEST(n.affectedLines) AS al,
             UNNEST(al.routes) AS r, UNNEST(r.stopPoints.stopPoints) AS sp
        WHERE sp.stopPointRef IS NOT NULL
        UNION DISTINCT
        SELECT sp.stopPointRef
        FROM UNNEST(affects.vehicleJourneys) AS vj, UNNEST(vj.routes) AS r,
             UNNEST(r.stopPoints.stopPoints) AS sp
        WHERE sp.stopPointRef IS NOT NULL
      )
    ) AS named_stops
  FROM `ent-anshar-prd.realtime.siri_realtime_sx_production`
  -- `OR _PARTITIONTIME IS NULL` reads the streaming buffer too (see last_ingestion_time.sql).
  WHERE (DATE(_PARTITIONTIME) BETWEEN DATE_SUB(CURRENT_DATE(), INTERVAL 1 DAY) AND CURRENT_DATE()
         OR _PARTITIONTIME IS NULL)
    AND participantRef IN ('NSB', 'SJN')
  -- YESTERDAY'S partition only for a situation with no version today (2026-11-30). Vy publishes the
  -- next morning's «Innstilt A–B» messages the evening before and does not send them again, so at
  -- 00:00 UTC they left this table: R31 240/242/270 on 2026-11-25, announced at 19:39Z the day
  -- before, lost their message at 01:00 Oslo, our ET relay took over under a new situation id, and
  -- two registered devices were pushed a second time at 01:02. A situation that HAS a version today
  -- keeps today's versions only, as before: Vy re-sends a multi-day closure under one number
  -- («Stengt: Roa–Gjøvik», c53e3391, 23-29 Nov), and its first version yesterday would move the
  -- onset back a day and end its 12 h reach (predict_calls.sql `base`) early this morning.
  QUALIFY (DATE(_PARTITIONTIME) = CURRENT_DATE() OR _PARTITIONTIME IS NULL)
       OR NOT LOGICAL_OR(DATE(_PARTITIONTIME) = CURRENT_DATE() OR _PARTITIONTIME IS NULL)
              OVER (PARTITION BY participantRef, situationNumber)
),
-- First version = feature snapshot AND clock start (onset).
first_version AS (
  SELECT *
  FROM all_versions
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY participantRef, situationNumber
    ORDER BY event_ts ASC, version ASC, creationTime ASC
  ) = 1
),
-- Latest version = what the operator says NOW. Served only, never a feature: the columns above
-- stay first-version (training parity, and `categories` is keyed on that text). Without this the
-- card kept quoting v1 after the operator had moved on -- 2026-10-02 22:11 UTC, RE11 still said
-- «Stengt: Tønsberg» 47 min after Vy published v2 «Åpnet: Tønsberg» (GENERAL).
latest_version AS (
  SELECT
    participantRef, situationNumber,
    reportType AS latest_report_type,
    -- Served only, like the text: Vy moves a stretch between versions («Innstilt Drammen–Lillestrøm»
    -- became «… Drammen–Oslo S»; 103 of 3 327 NSB situations over the 14 days to 2026-11-13).
    named_stops AS latest_affected_stops,
    (SELECT x.value FROM UNNEST(summaries) AS x
     WHERE x.value IS NOT NULL AND (x.language IS NULL OR UPPER(x.language) = 'NO')
     LIMIT 1) AS latest_summary,
    (SELECT x.value FROM UNNEST(descriptions) AS x
     WHERE x.value IS NOT NULL AND (x.language IS NULL OR UPPER(x.language) = 'NO')
     LIMIT 1) AS latest_description,
    (SELECT x.value FROM UNNEST(summaries) AS x
     WHERE x.value IS NOT NULL AND UPPER(x.language) = 'EN'
     LIMIT 1) AS latest_summary_en,
    (SELECT x.value FROM UNNEST(descriptions) AS x
     WHERE x.value IS NOT NULL AND UPPER(x.language) = 'EN'
     LIMIT 1) AS latest_description_en
  FROM all_versions
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY participantRef, situationNumber
    ORDER BY event_ts DESC, version DESC, creationTime DESC
  ) = 1
),
-- Observed reopening = earliest snapshot announcing the line is back.
end_times AS (
  SELECT participantRef, situationNumber, MIN(event_ts) AS reopen_ts
  FROM all_versions
  WHERE EXISTS (
    SELECT 1 FROM UNNEST(summaries) AS s
    WHERE (s.language IS NULL OR UPPER(s.language) = 'NO')
      AND (s.value = 'Toget kjører igjen' OR s.value LIKE 'Åpnet%')
  )
  GROUP BY participantRef, situationNumber
),
base AS (
  SELECT
    fv.participantRef,
    fv.situationNumber,
    fv.creationTime,
    fv.event_ts                                        AS onset_ts,
    et.reopen_ts,
    TIMESTAMP_DIFF(et.reopen_ts, fv.event_ts, MINUTE)  AS reopen_minutes,
    fv.severity,
    fv.planned,
    fv.reportType,
    fv.priority,
    (
      SELECT TIMESTAMP_DIFF(MAX(SAFE.TIMESTAMP(v.endTime)), fv.event_ts, MINUTE)
      FROM UNNEST(fv.validityPeriods) AS v
      WHERE SAFE.TIMESTAMP(v.endTime) > fv.event_ts
        AND SAFE.TIMESTAMP(v.endTime) < TIMESTAMP_ADD(fv.event_ts, INTERVAL 365 DAY)
    ) AS declared_window_minutes,
    (SELECT x.value FROM UNNEST(fv.summaries) AS x
     WHERE x.value IS NOT NULL AND (x.language IS NULL OR UPPER(x.language) = 'NO')
     LIMIT 1) AS summary,
    (SELECT x.value FROM UNNEST(fv.descriptions) AS x
     WHERE x.value IS NOT NULL AND (x.language IS NULL OR UPPER(x.language) = 'NO')
     LIMIT 1) AS description,
    -- The operator's own English, from the same first version as the Norwegian above. Served
    -- only (the notification payload's `summary_en`/`description_en`), never a feature.
    (SELECT x.value FROM UNNEST(fv.summaries) AS x
     WHERE x.value IS NOT NULL AND UPPER(x.language) = 'EN'
     LIMIT 1) AS summary_en,
    (SELECT x.value FROM UNNEST(fv.descriptions) AS x
     WHERE x.value IS NOT NULL AND UPPER(x.language) = 'EN'
     LIMIT 1) AS description_en,
    lv.latest_summary, lv.latest_description, lv.latest_summary_en, lv.latest_description_en,
    lv.latest_report_type, lv.latest_affected_stops,
    -- Vy's all-clear: an INCIDENT whose latest version is GENERAL («Åpnet», «Normal hastighet»,
    -- «Toget kjører igjen»). Measured 2026-09-20..10-06: 377 of 383 such NSB situations say exactly
    -- that, and the other 6 («Planlegger buss for tog» and the like) were CLOSED by Vy. Serving drops
    -- these (predict_calls.sql); bus operators use GENERAL for live problems, so this is NSB-only.
    -- It is inert for SJN, which never republishes as GENERAL and never closes (267 situations
    -- 2025-10..2026-10): each SJN message only reaches its own train's 12 h window anyway.
    (fv.reportType = 'INCIDENT' AND lv.latest_report_type = 'GENERAL') AS all_clear,
    fv.named_stops AS affected_stops,
    (
      SELECT ARRAY_AGG(journey_ref ORDER BY journey_ref)
      FROM (
        SELECT journeys.framedVehicleJourneyRef.datedVehicleJourneyRef AS journey_ref
        FROM UNNEST(fv.affects.vehicleJourneys) AS journeys
        WHERE journeys.framedVehicleJourneyRef.datedVehicleJourneyRef IS NOT NULL
        UNION DISTINCT
        SELECT dvjr
        FROM UNNEST(fv.affects.vehicleJourneys) AS journeys, UNNEST(journeys.datedVehicleJourneyRefs) AS dvjr
        WHERE dvjr IS NOT NULL
        UNION DISTINCT
        -- plain vehicleJourneyRefs: ServiceJourney refs (RUT/KOL, replacement buses), NOT date-scoped
        SELECT vjr
        FROM UNNEST(fv.affects.vehicleJourneys) AS journeys, UNNEST(journeys.vehicleJourneyRefs) AS vjr
        WHERE vjr IS NOT NULL
      )
    ) AS affected_journeys,
    -- affected_lines: needed by the per-call models' num_lines feature (predict_calls.sql).
    -- Mirrors create_disruptions.sql's affected_lines; additive column, existing consumers ignore it.
    (
      SELECT ARRAY_AGG(line_ref ORDER BY line_ref)
      FROM (
        SELECT journeys.lineRef AS line_ref
        FROM UNNEST(fv.affects.vehicleJourneys) AS journeys WHERE journeys.lineRef IS NOT NULL
        UNION DISTINCT
        SELECT al.lineRef
        FROM UNNEST(fv.affects.networks) AS n, UNNEST(n.affectedLines) AS al WHERE al.lineRef IS NOT NULL
      )
    ) AS affected_lines,
    EXTRACT(MONTH     FROM fv.event_ts AT TIME ZONE 'Europe/Oslo') AS month,
    EXTRACT(DAY       FROM fv.event_ts AT TIME ZONE 'Europe/Oslo') AS day,
    EXTRACT(DAYOFWEEK FROM fv.event_ts AT TIME ZONE 'Europe/Oslo') AS dayofweek,
    EXTRACT(HOUR      FROM fv.event_ts AT TIME ZONE 'Europe/Oslo') AS hour
  FROM first_version AS fv
  LEFT JOIN end_times AS et USING (participantRef, situationNumber)
  LEFT JOIN latest_version AS lv USING (participantRef, situationNumber)
  WHERE (fv.severity IS NULL OR fv.severity != 'NO_IMPACT')
    -- SJ publishes unfilled template fields («{START1} at du bruker annen transport», «Bruk andre
    -- tog til {STASJON}»): 6 of 267 SJN situations in a year, 0 of 119 807 NSB messages. Such a
    -- text would reach the card and the wording model as is, so the situation is dropped and its
    -- train falls through to the no-SX and ET-relay branches like any train nobody wrote about.
    AND NOT EXISTS (SELECT 1 FROM UNNEST(ARRAY_CONCAT(fv.summaries, fv.descriptions)) AS x
                    WHERE REGEXP_CONTAINS(x.value, r'\{[^}]+\}'))
    AND NOT REGEXP_CONTAINS(CONCAT(IFNULL(lv.latest_summary, ''), ' ', IFNULL(lv.latest_description, '')),
                            r'\{[^}]+\}')
),
-- Impacted calls (cancel or big delay) at affected stops, within the look window.
-- rail_calls_today (today's ET), NOT rail_calls (2-year) — today's incidents' calls live in
-- the recent slice. impact_delay_min = 15, impact_window_hour = 12 (inlined; see header).
impacted AS (
  SELECT b.situationNumber, r.aimed_dep AS ts
  FROM base AS b
  JOIN `disruptions.rail_calls_today` AS r
    ON r.stop_place IN UNNEST(b.affected_stops)
   AND r.aimed_dep BETWEEN b.onset_ts AND TIMESTAMP_ADD(b.onset_ts, INTERVAL 12 HOUR)
   AND (r.call_cancelled OR r.dep_delay_min >= 15)
),
-- Anchor each situation at onset so the first episode always starts at the clock start.
anchored AS (
  SELECT situationNumber, onset_ts, onset_ts AS ts FROM base
  UNION ALL
  SELECT i.situationNumber, b.onset_ts, i.ts FROM impacted AS i JOIN base AS b USING (situationNumber)
),
-- Sessionize: a gap > impact_gap_min (60 min) starts a new episode; episode 1 contains onset.
sessed AS (
  SELECT situationNumber, onset_ts, ts,
    SUM(CASE WHEN prev_ts IS NULL OR TIMESTAMP_DIFF(ts, prev_ts, MINUTE) > 60 THEN 1 ELSE 0 END)
      OVER (PARTITION BY situationNumber ORDER BY ts) AS session_id
  FROM (
    SELECT situationNumber, onset_ts, ts,
      LAG(ts) OVER (PARTITION BY situationNumber ORDER BY ts) AS prev_ts
    FROM anchored
  )
),
impact_tail AS (
  SELECT situationNumber, TIMESTAMP_DIFF(MAX(ts), MIN(onset_ts), MINUTE) AS tail_minutes
  FROM sessed WHERE session_id = 1 GROUP BY situationNumber
)
SELECT
  b.*,
  GREATEST(b.reopen_minutes, IFNULL(t.tail_minutes, 0)) AS impact_minutes
FROM base AS b
LEFT JOIN impact_tail AS t USING (situationNumber)
