"""Stable Oura metric names and the documented fields they project."""

DAILY_DOCUMENT_ORDER = "fetched_at DESC, document_id ASC"

# Collection: metric, unit, field path. Contributor values are scores, even when
# their names describe timing or a physiological measurement.
DAY_METRICS = {
    "daily_sleep": (
        ("sleep_deep_sleep", "score", "contributors.deep_sleep"),
        ("sleep_efficiency", "score", "contributors.efficiency"),
        ("sleep_latency", "score", "contributors.latency"),
        ("sleep_rem_sleep", "score", "contributors.rem_sleep"),
        ("sleep_restfulness", "score", "contributors.restfulness"),
        ("sleep_timing", "score", "contributors.timing"),
        ("sleep_total_sleep", "score", "contributors.total_sleep"),
    ),
    "daily_readiness": (
        ("readiness_temperature_trend_deviation", "degC", "temperature_trend_deviation"),
        ("readiness_activity_balance", "score", "contributors.activity_balance"),
        ("readiness_body_temperature", "score", "contributors.body_temperature"),
        ("readiness_hrv_balance", "score", "contributors.hrv_balance"),
        ("readiness_previous_day_activity", "score", "contributors.previous_day_activity"),
        ("readiness_previous_night", "score", "contributors.previous_night"),
        ("readiness_recovery_index", "score", "contributors.recovery_index"),
        ("readiness_resting_heart_rate", "score", "contributors.resting_heart_rate"),
        ("readiness_sleep_balance", "score", "contributors.sleep_balance"),
        ("readiness_sleep_regularity", "score", "contributors.sleep_regularity"),
    ),
    "daily_activity": (
        ("activity_average_met_minutes", "MET·min", "average_met_minutes"),
        ("activity_equivalent_walking_distance", "m", "equivalent_walking_distance"),
        ("activity_high_activity_met_minutes", "MET·min", "high_activity_met_minutes"),
        ("activity_high_activity_time", "min", "high_activity_time"),
        ("activity_inactivity_alerts", "count", "inactivity_alerts"),
        ("activity_low_activity_met_minutes", "MET·min", "low_activity_met_minutes"),
        ("activity_low_activity_time", "min", "low_activity_time"),
        ("activity_medium_activity_met_minutes", "MET·min", "medium_activity_met_minutes"),
        ("activity_medium_activity_time", "min", "medium_activity_time"),
        ("activity_meters_to_target", "m", "meters_to_target"),
        ("activity_non_wear_time", "min", "non_wear_time"),
        ("activity_resting_time", "min", "resting_time"),
        ("activity_sedentary_met_minutes", "MET·min", "sedentary_met_minutes"),
        ("activity_sedentary_time", "min", "sedentary_time"),
        ("activity_target_calories", "kcal", "target_calories"),
        ("activity_target_meters", "m", "target_meters"),
        ("activity_total_calories", "kcal", "total_calories"),
        ("activity_meet_daily_targets", "score", "contributors.meet_daily_targets"),
        ("activity_move_every_hour", "score", "contributors.move_every_hour"),
        ("activity_recovery_time", "score", "contributors.recovery_time"),
        ("activity_stay_active", "score", "contributors.stay_active"),
        ("activity_training_frequency", "score", "contributors.training_frequency"),
        ("activity_training_volume", "score", "contributors.training_volume"),
    ),
    "daily_resilience": (
        ("resilience_sleep_recovery", "score", "contributors.sleep_recovery"),
        ("resilience_daytime_recovery", "score", "contributors.daytime_recovery"),
        ("resilience_stress", "score", "contributors.stress"),
    ),
    "daily_cardiovascular_age": (
        ("cv_pulse_wave_velocity", "m/s", "pulse_wave_velocity"),
    ),
    "sleep": (
        ("night_awake_time", "min", "awake_time"),
        ("night_deep_sleep_duration", "min", "deep_sleep_duration"),
        ("night_efficiency", "%", "efficiency"),
        ("night_latency", "min", "latency"),
        ("night_light_sleep_duration", "min", "light_sleep_duration"),
        ("night_period", "count", "period"),
        ("night_readiness_score_delta", "score", "readiness_score_delta"),
        ("night_rem_sleep_duration", "min", "rem_sleep_duration"),
        ("night_restless_periods", "count", "restless_periods"),
        ("night_sleep_score_delta", "score", "sleep_score_delta"),
        ("night_time_in_bed", "min", "time_in_bed"),
        ("night_total_sleep_duration", "min", "total_sleep_duration"),
    ),
}

# Collection: metric, sample type, unit. Session and workout samples already
# contain a day's total; their rollup does not sum imported events a second time.
OTHER_METRICS = {
    "sleep": (("hrv_rmssd", "oura:hrv_rmssd", "ms"),),
    "heartrate": (("heart_rate_oura", "oura:heart_rate", "bpm"),),
    "ring_battery_level": (("ring_battery", "oura:ring_battery", "%"),),
    "session": (("session_minutes", "oura:session_minutes", "min"), ("session_count", "oura:session_count", "count")),
    "workout": (("workout_minutes", "oura:workout_minutes", "min"),
                ("workout_calories", "oura:workout_calories", "kcal"),
                ("workout_distance", "oura:workout_distance", "m")),
}

NEW_METRICS = {name: ("oura:" + name, unit, "mean")
               for fields in DAY_METRICS.values() for name, unit, _ in fields}
NEW_METRICS.update({name: (kind, unit, "mean")
                    for fields in OTHER_METRICS.values() for name, kind, unit in fields})
