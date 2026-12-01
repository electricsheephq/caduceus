# Oura API v2 fields

Caduceus polls all 19 data collections exposed by Oura API v2, subject to your approved permissions.
Use `caduceus_trend op=metrics` to see which numeric series have data and
`op=series metric=<name> bucket=day` to read one. Use `op=oura collection=<name>` for the
stored fields, with optional `from` and `to` dates. Responses are capped at 32 KiB and omit raw interval
series. The response names related metrics available through `op=series`. Pass `next_offset` as `offset`
for the next page. `oversized_records` counts individual records too large to fit in a page.
Omit the collection name to see the available collections.

Documents retain their JSON, capped at 256 KB. Caduceus never requests the `email` scope and
never stores or displays the `email` returned by `personal_info`. Heart-rate and battery readings
are timestamp-keyed samples. Their collection rows use the sample's UTC timestamp and stored value.
Battery flags reflect the stored state, with charging taking precedence over in-charger.
All Oura reads respect wellness visibility and check displayed text for hidden topics. A blocked
string withholds the entire tag, session, or workout.

| Collection | Fields stored | Metrics (name and unit) | Where to ask |
|---|---|---|---|
| `daily_sleep` | `id`, `contributors`, `day`, `score`, `timestamp` | `sleep_score` (score), `sleep_deep_sleep` (score), `sleep_efficiency` (score), `sleep_latency` (score), `sleep_rem_sleep` (score), `sleep_restfulness` (score), `sleep_timing` (score), `sleep_total_sleep` (score) | `op=scores`, `op=series`, `op=oura` |
| `daily_readiness` | `id`, `contributors`, `day`, `score`, `temperature_deviation`, `temperature_trend_deviation`, `timestamp` | `readiness_score` (score), `temperature_deviation` (degC), `readiness_temperature_trend_deviation` (degC), `readiness_activity_balance` (score), `readiness_body_temperature` (score), `readiness_hrv_balance` (score), `readiness_previous_day_activity` (score), `readiness_previous_night` (score), `readiness_recovery_index` (score), `readiness_resting_heart_rate` (score), `readiness_sleep_balance` (score), `readiness_sleep_regularity` (score) | `op=scores`, `op=series`, `op=oura` |
| `daily_activity` | `id`, `active_calories`, `average_met_minutes`, `class_5_min`, `contributors`, `day`, `equivalent_walking_distance`, `high_activity_met_minutes`, `high_activity_time`, `inactivity_alerts`, `low_activity_met_minutes`, `low_activity_time`, `medium_activity_met_minutes`, `medium_activity_time`, `met`, `meters_to_target`, `non_wear_time`, `resting_time`, `score`, `sedentary_met_minutes`, `sedentary_time`, `steps`, `target_calories`, `target_meters`, `timestamp`, `total_calories` | `activity_score` (score), `steps` (count), `active_energy` (kcal), `activity_average_met_minutes` (MET·min), `activity_equivalent_walking_distance` (m), `activity_high_activity_met_minutes` (MET·min), `activity_high_activity_time` (min), `activity_inactivity_alerts` (count), `activity_low_activity_met_minutes` (MET·min), `activity_low_activity_time` (min), `activity_medium_activity_met_minutes` (MET·min), `activity_medium_activity_time` (min), `activity_meters_to_target` (m), `activity_non_wear_time` (min), `activity_resting_time` (min), `activity_sedentary_met_minutes` (MET·min), `activity_sedentary_time` (min), `activity_target_calories` (kcal), `activity_target_meters` (m), `activity_total_calories` (kcal), `activity_meet_daily_targets` (score), `activity_move_every_hour` (score), `activity_recovery_time` (score), `activity_stay_active` (score), `activity_training_frequency` (score), `activity_training_volume` (score) | `op=scores`, `op=series`, `op=oura` |
| `daily_stress` | `id`, `day`, `day_summary`, `recovery_high`, `stress_high` | `stress_high_minutes` (min), `recovery_high_minutes` (min) | `op=scores`, `op=series`, `op=oura` |
| `daily_resilience` | `id`, `day`, `contributors`, `level` | `resilience_level` (level), `resilience_sleep_recovery` (score), `resilience_daytime_recovery` (score), `resilience_stress` (score) | `op=scores`, `op=series`, `op=oura` |
| `daily_spo2` | `id`, `breathing_disturbance_index`, `day`, `spo2_percentage` | `spo2_sleep` (%), `breathing_disturbance_index` (count) | `op=series`, `op=oura` |
| `daily_cardiovascular_age` | `id`, `day`, `pulse_wave_velocity`, `vascular_age` | `cardiovascular_age` (years), `cv_pulse_wave_velocity` (m/s) | `op=series`, `op=oura` |
| `vO2_max` | `id`, `day`, `timestamp`, `vo2_max` | `vo2max_oura` (mL/min·kg) | `op=series`, `op=oura` |
| `sleep` | `id`, `average_breath`, `average_heart_rate`, `average_hrv`, `awake_time`, `bedtime_end`, `bedtime_start`, `day`, `deep_sleep_duration`, `efficiency`, `heart_rate`, `hrv`, `latency`, `light_sleep_duration`, `low_battery_alert`, `lowest_heart_rate`, `movement_30_sec`, `period`, `readiness`, `readiness_score_delta`, `rem_sleep_duration`, `restless_periods`, `sleep_algorithm_version`, `sleep_analysis_reason`, `sleep_phase_30_sec`, `sleep_phase_5_min`, `sleep_score_delta`, `time_in_bed`, `total_sleep_duration`, `type`, `ring_id`, `app_sleep_phase_5_min` | `sleep_hours` (h), `hrv_rmssd_sleep` (ms), `lowest_heart_rate_sleep` (count/min), `average_heart_rate_sleep` (count/min), `breath_rate_sleep` (count/min), `night_awake_time` (min), `night_deep_sleep_duration` (min), `night_efficiency` (%), `night_latency` (min), `night_light_sleep_duration` (min), `night_period` (count), `night_readiness_score_delta` (score), `night_rem_sleep_duration` (min), `night_restless_periods` (count), `night_sleep_score_delta` (score), `night_time_in_bed` (min), `night_total_sleep_duration` (min), `hrv_rmssd` (ms) | `op=series`, `op=oura` |
| `heartrate` | `timestamp`, `bpm`, `source` | `heart_rate_oura` (bpm) | `op=series`, `op=oura` |
| `workout` | `id`, `activity`, `calories`, `day`, `distance`, `end_datetime`, `intensity`, `label`, `source`, `start_datetime` | `workout_minutes` (min), `workout_calories` (kcal), `workout_distance` (m) | `op=series`, `op=oura` |
| `session` | `id`, `day`, `end_datetime`, `heart_rate`, `heart_rate_variability`, `mood`, `motion_count`, `start_datetime`, `type` (including the series arrays) | `session_minutes` (min), `session_count` (count) | `op=series`, `op=oura` |
| `tag` | `id`, `day`, `text`, `timestamp`, `tags` | — | `op=tags` or `op=scores`, `op=oura` |
| `enhanced_tag` | `id`, `tag_type_code`, `start_time`, `end_time`, `start_day`, `end_day`, `comment`, `custom_name` | — | `op=tags` or `op=scores`, `op=oura` |
| `sleep_time` | `id`, `day`, `optimal_bedtime`, `recommendation`, `status` | — | `op=scores`, `op=oura` |
| `rest_mode_period` | `id`, `end_day`, `end_time`, `episodes`, `start_day`, `start_time` | — | `op=scores`, `op=oura` |
| `ring_battery_level` | `timestamp`, `level`, one state (`charging`, `in_charger`, or empty) | `ring_battery` (%) | `op=series`, `op=oura` |
| `ring_configuration` | `id`, `color`, `design`, `firmware_version`, `hardware_type`, `set_up_at`, `size` | — | `/caduceus oura status`, `op=oura` |
| `personal_info` | `id`, `age`, `weight`, `height`, `biological_sex` | — | `op=oura` |
| Webhooks | — | — | Webhooks require a public HTTPS endpoint. Caduceus runs locally and polls, so it leaves webhooks unused. |

Oura duration fields shown in minutes are divided by 60. The numbered `resilience_level` runs from
1 (limited) to 5 (exceptional). Daily records use their own offset when one is available. For a date-only record
projected from a sync reply, Caduceus compares eligible stored sleep nights with nights observed in that sync,
using the latest day and bedtime. An observed version takes precedence for the same sleep ID, even when a
partial reply leaves the stored night unchanged. UTC is the fallback when there is no usable sleep offset.
An omitted unchanged daily record keeps its existing bounds. Timestamp-only heart rate and battery readings
use the latest stored sleep offset to assign local days. Heart-rate series include a minimum, mean,
maximum and reading count for each day at the rollup level. Session and workout totals use Oura's
local `day`, with durations calculated from the start and end timestamps.

The longest `long_sleep` supplies the day's night measurements and HRV series, with the longest
`sleep` as a fallback. HRV samples use the series timestamp and interval and omit null readings.
The sleep heart-rate array stays in its document. To trend heart rate, use `heart_rate_oura`.
Asleep phase runs still contribute to `sleep_hours` using noon-to-noon nights. Oura workouts stay
out of the Apple Health workout table.

Use `op=scores` for daily snapshots up to 31 days and `op=tags` for events and optional metric
comparisons. A `tag` filter matches a visible type code or custom name. Pass `show_comments=true` to
include visible comments and legacy tag text. Comparisons describe tagged versus untagged days and
cannot establish cause. Battery readings are available on request.

Run `/caduceus oura connect` again to approve new permissions. Each dated collection has its own cursor,
so a newly approved collection can backfill independently. `/caduceus oura status` shows the ring
details and the outcome of the last sync by collection. Caduceus keeps stored Oura documents until
`/caduceus erase` removes them along with the rest of the vault. Events deleted in Oura remain
stored and visible in `op=tags`, `op=scores` and `op=oura`. A complete read replaces sleep and event totals
for the date window. When a returned session or workout moves, both dates refresh if the request covered the old
day, including either spare day. An old day outside the request keeps its prior total, so the moved event can
count on both days (#79 item 4). Complete daily reads rebuild trends for returned days and days whose winning
record moved. Trends and scores choose the latest
fetch, breaking a tie with the smallest natural document ID. An incomplete read can add new records. Each new
daily record updates its day's trends, even on a spare day returned by Oura. A new sleep period refreshes the
in-window mornings its intervals touch and updates measurements and HRV for its night when that night is in the
window. New sessions and workouts refresh totals for their days. These sleep and event totals use the records
returned in that reply, using the stored version of each existing ID until a complete retry.
On an established account, an unverified read skips profiles, records and readings, including ring configuration.
It holds existing cursors and creates no new ones. A vault without an established account can sync without
personal info and release a held cursor after a complete retry.
Cancellation keeps the retry start even if samples have already been saved. Rollups and the Oura heart-rate
range include those committed samples. If a sync stops before publication, a committed read of the affected
collection can publish pending summaries even when it saves no new samples. The read must be verified on an
established vault. A vault without an established account can also publish pending summaries from a committed
unverified read.

Version 0.5.1 can open a vault containing the Oura observation table. Its trend rebuild includes the metrics
it knows. On return to the newer version, the first trend read restores the newer summaries from stored samples.
