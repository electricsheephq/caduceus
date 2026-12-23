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
retain their original timestamp-based keys. The collection view displays UTC timestamps and stored values.
Battery flags reflect the stored state, with charging taking precedence over in-charger.
Oura reads respect wellness visibility. Collection pages and extension score fields check displayed text
for hidden topics. A blocked string withholds the entire tag, session, or workout. Legacy score fields
follow the 0.5.1 behavior.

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
1 (limited) to 5 (exceptional). The extension derives metrics from stored records when asked. For heart rate
and battery, each day's UTC boundaries use the winning sleep night's offset. A missing offset uses the nearest
earlier night, then the nearest later night, then UTC. Day boundaries never move backward through travel.
Heart-rate buckets show the mean, minimum, and maximum. Session and workout totals use Oura's `day`,
with durations calculated from the start and end timestamps.

The longest `long_sleep` supplies the day's night measurements and HRV series, with the longest
`sleep` as a fallback. `hrv_rmssd` averages the night's numeric readings when the array has a valid timestamp
and a positive interval. `hrv_rmssd_sleep` reports the night's `average_hrv`.
The sleep heart-rate array stays in its document. To trend heart rate, use `heart_rate_oura`.
Asleep phase runs still contribute to `sleep_hours` using noon-to-noon nights. Oura workouts stay
out of the Apple Health workout table.

Use `op=scores` for daily snapshots up to 31 days and `op=tags` for events and optional metric
comparisons. A `tag` filter matches a visible type code or custom name. Pass `show_comments=true` to
include visible comments and legacy tag text. Comparisons describe tagged versus untagged days and
cannot establish cause. Battery readings are available on request.

Each sync reads the last 14 days again for scores, nights and workouts, so late or corrected records and
permissions approved within that time are filled in. Older gaps stay. A night stops counting when Oura marks it as
deleted; a night that only stops coming back loses its hours but keeps its other readings. A workout stops counting when a later sync read its day and Oura
no longer returned it, and answers say how many were left out. A deleted workout keeps counting if it was the only
one returned. Sessions and tags deleted in Oura stay.

Run `/caduceus oura connect` again to approve new permissions. The extension reconciles the last seven days, rest
mode and `enhanced_tag` the last 62, and heart rate from two days earlier when it resumes after a longer gap. A rest mode
or tag that began earlier than that keeps the end it had. It retries up to 16 held windows per collection on each sync.
Its status includes held counts and the last pass outcome. A verified conflict is shown beside the stored row with `conflict_version: true`, while trends
use the stored row. Disconnect keeps local data. Erase removes it along with the rest of the vault.
