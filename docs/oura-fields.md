# Oura API v2 fields

Caduceus stores the full JSON of each document in these ten collections. The table lists the fields used by
trends and scores. All documents use `id` and `day`, falling back to `start_day` when supplied. A document over
256 KB is skipped and counted.

| Collection | Fields used | Metric or use |
|---|---|---|
| `daily_sleep` | `score`, `contributors` | `sleep_score` (score), daily scores |
| `daily_readiness` | `score`, `temperature_deviation`, `contributors` | `readiness_score` (score), `temperature_deviation` (degC), daily scores |
| `daily_activity` | `score`, `steps`, `active_calories`, `contributors` | `activity_score` (score), `steps` (count), `active_energy` (kcal), daily scores |
| `daily_stress` | `stress_high`, `recovery_high`, `day_summary`, `contributors` if present | `stress_high_minutes` and `recovery_high_minutes` (seconds divided by 60), daily scores |
| `daily_resilience` | `level`, `contributors` | `resilience_level` (1 limited, 2 adequate, 3 solid, 4 strong, 5 exceptional), daily scores |
| `daily_spo2` | `spo2_percentage.average`, `breathing_disturbance_index` | `spo2_sleep` (%), `breathing_disturbance_index` (count) |
| `daily_cardiovascular_age` | `vascular_age` | `cardiovascular_age` (years) |
| `vO2_max` | `vo2_max`, `timestamp` | `vo2max_oura` (mL/min·kg), stored as `oura:vo2max` |
| `sleep` | `type`, `bedtime_start`, `bedtime_end`, `total_sleep_duration`, `time_in_bed`, `sleep_phase_5_min`, `average_hrv`, `lowest_heart_rate`, `average_heart_rate`, `average_breath` | `sleep_hours` (h), `hrv_rmssd_sleep` (ms), `lowest_heart_rate_sleep` and `average_heart_rate_sleep` (count/min), `breath_rate_sleep` (count/min) |
| `workout` | `id`, `day` | Stored as a document only, so Apple Health workout listings stay free of Oura duplicates |

Day metrics use the document's timestamp offset when present. Otherwise they use the newest stored sleep offset,
or UTC when none is available. A new value for the same metric and local day replaces the previous value. Nulls
produce no sample. Every new Oura metric uses an `oura:` sample type. Steps, energy and sleep hours use their
existing HealthKit types.

Sleep periods of type `long_sleep` or `sleep` supply intervals. Runs of `1`, `2` and `3` are deep, core and REM in
five-minute steps from `bedtime_start`. Awake runs (`4`) add no interval. Without phases, the total sleep duration
supplies one unspecified asleep interval. The longest `long_sleep` supplies the day's ring measurements, or the
longest `sleep` when there is no `long_sleep`. Nights run noon to noon. A complete sleep response replaces the
Oura intervals for its window, in one transaction.

The 0.5.0 sync omits session, tag, enhanced tag, rest mode, sleep time, the five-minute heart-rate series and
personal information. The `heartrate` permission stays because sleep periods carry heart-rate fields.
