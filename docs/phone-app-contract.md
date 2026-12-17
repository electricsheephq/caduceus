# Phone-app health source contract `caduceus-phone/1`

Caduceus can copy health data from an app or gadget that keeps it in your Hermes profile and offers it through one
Hermes tool. The public [hermes-gadget SDK](https://github.com/electricsheephq/hermes-gadget-sdk) can host your plugin
scaffold; the health tool itself you write from this contract. Your app can be a gadget, a phone app (for example a
TestFlight build) or anything else that keeps its data in the Hermes profile. EVA01 Connect is the reference
implementation (section 8 lists where it differs).

Trust: Caduceus trusts the plugins you install. The checks below stop a wrong setting from calling a tool that isn't a
health source; they can't make a malicious plugin safe.

## 1. Connecting an app
**List it.** The user adds the app to `config.yaml` (Caduceus's settings tool won't add or change this list):
```yaml
plugins:
  entries:
    caduceus:
      settings:
        phone_apps:
          - "my-gadget:my_health:My Ring"
```
Each entry is the plugin id (its Hermes plugin key), the tool name and a label, split at the first two colons; the
label is the rest. Labels must be unique, and so must each plugin/tool pair. `eva-pocket:eva01_health` is reserved for
EVA01's own source (`source=eva01`). An empty list means no phone apps.

**Declare your tool.** Register the tool first; answer Caduceus's questions only if registration succeeded, and keep
answering them while your plugin is loaded. Each question carries a `query_id`; echo it in your answer. Use a tool
name and toolset of your own (the tool name must end in `_health`):
```python
import json

CONTRACT = "caduceus-phone/1"

def register(ctx):
    registration = ctx.register_tool("my_health", "my_gadget", SCHEMA, handle)
    if registration is None:  # the name is taken: don't declare a tool you don't own
        return
    def declare(query_id=None, **_payload):  # answer each query, echoing its query_id
        ctx.emit("phone_app", {"contract": CONTRACT, "tool": "my_health", "query_id": query_id})
    ctx.subscribe("caduceus:phone_app_query", declare)

def handle(args, session_id=None, **_context):
    if not allowed(session_id):  # your authorization check (section 2)
        return json.dumps({"ok": False, "error": "unauthorized"})
    return json.dumps(answer(args))  # always return a JSON string
```
Hermes publishes your event as `<your plugin>:phone_app`; no other plugin can send it under your name.

**What Caduceus checks, in order.** The plugin is loaded in this profile; it declared exactly the listed tool for
`caduceus-phone/1` (Caduceus asks with `caduceus:phone_app_query` and waits a few seconds); the tool name ends in
`_health`. Only then does it call the tool, first with `{"kind": "overview"}`, which must answer `"ok": true` with
`"contract": "caduceus-phone/1"`. If any check fails, Caduceus reports it, calls nothing else for that app, and tries
again on the next sync. Caduceus asks at every sync and uses only the answers to that sync's question, so answer every
`phone_app_query` while your plugin is loaded.

**Sync.** `caduceus_capture op=sync source=phone` syncs every listed app; results are reported per label, and one
app's failure doesn't stop the others. Rows are stored with provider `phone`; each app and device is its own source,
and every key includes the plugin, the tool and the device id, so two apps with the same device id never overwrite each
other. Trends rank `phone` after EVA01 and before Health Auto Export (sleep hours still prefer Oura first); within
`phone`, the largest daily total, the average of measurements and the longest night win.

## 2. Who may read (required)
- Check every call, `overview` included, using trusted Hermes context: your handler receives the caller's
  `session_id`. Answer only the conversation the user authorized (eva-pocket pins one configured session id).
- Refuse a delegated subagent, a fork, a subprocess, and any call whose context you can't verify, with
  `{"ok": false, "error": "unauthorized"}`. Answer a scheduled job only if the user separately agreed to scheduled
  reads.
- Tell users: Caduceus copies the data into its vault on their machine, where Caduceus's own privacy settings apply,
  and tool results the agent reads can enter the conversation and so reach the model provider they chose.

## 3. Calls and replies
| `kind` | Other args | Reply |
|---|---|---|
| `overview` | none | `{"ok": true, "contract": "caduceus-phone/1", "devices": [{"id", "name", "time_zone", "last_sync"?}]}` (complete, never split) |
| `daily` | `device_id`, `start_date`, `end_date` | `{"ok": true, "truncated": <bool>, "days": [...]}` |
| `sleep` | same | `{"ok": true, "truncated": <bool>, "nights": [...]}` |
| `workouts` | same | `{"ok": true, "truncated": <bool>, "workouts": [...]}` |

- Request dates are calendar days (`YYYY-MM-DD`) in the device's current `time_zone` (an IANA name such as
  `Europe/Berlin`). `start_date` is included, `end_date` is not. Caduceus works out "today" in the device's zone.
- An entry's `date` is the local day where it happened, so entries recorded in another time zone keep their dates
  when the user travels. Caduceus checks a night or workout `date` against its own timestamp's offset. Daily metrics
  and workouts without `start` and `end` are placed in the device's current zone; their dates and values don't
  change.
- Timestamps (`wake_time`, `start`, `end`, `last_sync`) are ISO 8601 with an offset or `Z`; one without is rejected.
- **Nights.** Key each sleep segment by when it ends, at that timestamp's local time: a segment ending before 18:00
  belongs to that day's night; one ending at or after 18:00 to the next day's night. Send one entry per night with the
  total `asleep_min` of its segments (0 to 1440; 0 deletes the night) and the `wake_time` of its last segment.
- **Workouts.** A workout belongs to the local day it starts (at its `start` timestamp's offset). `id` is a non-empty
  string, unique and stable per device; `type`, if sent, is a string such as `running`. When `start` and `end` are
  given they set the times and `duration_min` is informational; otherwise the workout is placed at noon on `date` and
  lasts `duration_min`.
- Per device: at most one entry per date for days and nights. Device `id`s are stable, non-empty strings, unique within
  one overview. All numbers are finite.

Examples (invented values):
```json
{"kind": "overview"}
→ {"ok": true, "contract": "caduceus-phone/1",
   "devices": [{"id": "ring-1", "name": "My Ring", "time_zone": "Europe/Berlin", "last_sync": "2027-01-10T07:02:11+01:00"}]}
{"kind": "daily", "device_id": "ring-1", "start_date": "2027-01-09", "end_date": "2027-01-11"}
→ {"ok": true, "truncated": false, "days": [{"date": "2027-01-10",
   "metrics": {"steps": {"sum": 8412, "unit": "count"}, "resting_heart_rate": {"avg": 58, "min": 55, "max": 61, "unit": "count/min"}}}]}
{"kind": "sleep", "device_id": "ring-1", "start_date": "2027-01-10", "end_date": "2027-01-11"}
→ {"ok": true, "truncated": false, "nights": [{"date": "2027-01-10", "asleep_min": 432, "wake_time": "2027-01-10T06:48:00+01:00"}]}
{"kind": "workouts", "device_id": "ring-1", "start_date": "2027-01-10", "end_date": "2027-01-11"}
→ {"ok": true, "truncated": false, "workouts": [{"id": "w-881", "date": "2027-01-10", "type": "running",
   "duration_min": 31.5, "start": "2027-01-10T17:05:00+01:00", "end": "2027-01-10T17:36:30+01:00"}]}
```

## 4. Daily metrics
`metrics` must be an object. Each value is a number, `null` (delete, section 5) or a summary object with `sum`, `avg`,
`min`, `max`, `latest`, `count` and `unit`. Caduceus reads totals from `sum`, then `latest`, and everything else from
`avg`, then `latest`. If `unit` is given it must match the table. Percentages use the 0-100 scale (values outside it
are rejected); heart rate variability is SDNN.

| Metric | Unit | Read as |
|---|---|---|
| steps, flights_climbed | count | total |
| distance_walking_running, distance_cycling | m | total |
| active_energy | kcal | total |
| exercise_time, stand_time | min | total |
| heart_rate, resting_heart_rate, walking_heart_rate_average, respiratory_rate | count/min | average |
| heart_rate_variability (SDNN) | ms | average |
| oxygen_saturation, body_fat_percentage | % (0-100) | average |
| blood_pressure_systolic, blood_pressure_diastolic | mmHg | average |
| wrist_temperature | degC | average |
| body_mass | kg | average |
| height, six_minute_walk_distance | m | average |
| vo2_max | mL/min·kg | average |
| walking_speed | m/s | average |

Caduceus stores every metric in the table; trend and signal views read a subset (the README lists them). In a summary
object, a statistic that is `null` or not a number is ignored. A value with another unit, outside the allowed range,
or with no usable statistic is reported in the sync's `skip_reasons` and doesn't fail the sync. Unknown metric names
are ignored.

## 5. Corrections and deletions
- Sending an entry again replaces what Caduceus stored for the metrics, night or workout it contains.
- Leaving something out means "unchanged". Caduceus never deletes because a reply is empty, malformed, cut short or
  refused.
- To delete, send it explicitly, in the window of the day it belongs to: a metric for a day as `null` in `metrics`; a
  whole day's metrics as `{"date": ..., "deleted": true}` in `days` (nights and workouts are deleted on their own); a
  night as `asleep_min: 0`; a workout as `{"id": ..., "date": <its start day>, "deleted": true}` (the `date` places it
  in a window; the `id` picks the workout). Keep returning a delete for at least the re-read interval (section 6).
  Deletes affect only that app and device.
- A reply whose envelope is malformed (not an object, `ok` missing, the list missing or not a list, `truncated` missing
  or not a boolean, more entries than the limit) is not used at all. Inside a usable reply, an entry that breaks
  this contract (a missing or invalid field, a `date` that doesn't match its own timestamp, a value that isn't a
  number, `null` or a summary object) is skipped and reported. That kind then fails for the sync, and later syncs
  start from the same place until your app sends the entry correctly. Caduceus checks every delete before writing,
  and if any entry in a window breaks the contract it applies none of that window's deletes.

## 6. Size, completeness and errors
- Caduceus asks for at most 92 days per call. Return at most 400 days or nights and 500 workouts per reply, and set
  `truncated` truthfully on every dated reply. A truncated reply is discarded, split and read again in halves; a
  truncated single day fails that kind for this sync and keeps the start of the next sync where it was.
- Errors: `{"ok": false, "error": code}` with `unauthorized`, `nothing_shared`, `unknown_device`,
  `invalid_<field>` or `temporarily_unavailable`. Caduceus shows a fixed message for each code and never repeats text
  from your reply. Data read before a failure stays stored; the next sync reads the failed days again.
- The first sync reads `phone_backfill_days` days (default 365, from 1 to 3650). Later syncs start
  `max(2, min(62, phone_backfill_days))` days before the last successful sync's last day (and never more than 3650 days
  back). At the default that covers data delivered up to 60 days late; a smaller backfill shortens it.

## 7. Checklist for app builders
- Keep health data only in the user's own Hermes profile; the tool reads from there and sends nothing out.
- Authorize every call (section 2); never answer a subagent or another conversation.
- Never log health values; logs carry counts and dates at most.
- Tell users what your app collects, how to delete it, and what Caduceus does with a copy (section 2).
- Before you ship: from the user's conversation, run an overview, a daily, a sleep and a workouts call, then
  `caduceus_capture op=sync source=phone`, and check the counts it reports.

## 8. EVA01 Connect (reference implementation) differences
EVA01 predates this contract and keeps its own source (`source=eva01`, provider `eva01`). It is connected by a fixed
built-in binding, so it doesn't declare its tool and sends no `contract` marker; it refuses with `subagent`; it may
send percentages as 0-1 or 0-100; it sends no `truncated` (Caduceus treats a reply at the size limit as cut short);
the zero-minute night is its only delete; and for EVA01 "today" is this machine's date.
