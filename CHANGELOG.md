# Changelog

All notable changes to Caduceus are recorded here. Versions follow [Semantic Versioning](https://semver.org/).

## 0.15.0 — 2027-01-02

**Lab reports as PDF, scan or photo** (#19). Off until you switch it on with the setting `lab_reports`. Give your agent the
file's path. You get a page that shows the report in full and, below it, each line beside what was read. Nothing is saved before you say yes.
"Read" doesn't mean right: look at the whole page first, because a single line doesn't show which column or heading it belongs to.

- **Two readers.** This Mac reads the report with what macOS has, without a connection. With `lab_reports: both`, your agent's
  model reads scans and photos too, before it sees the Mac's reading; its provider then sees the picture. With
  `lab_reports: mac`, only this Mac reads the picture, and your agent gets the lines it found. We recommend `both`,
  unless the page, with name and date of birth, must not leave your Mac as a picture. A photo that you send in the chat reaches
  the provider in any case. Write a few words first and then the file's path instead: Hermes attaches a picture if the message
  starts with its path. Keep the setting `vault_hint` on: its note tells the agent, before it has loaded our tools, never to open your report
  itself. In real chats without that, it opened the file first, 4 times out of 4. The note comes if your message is recognizably
  about health, so say "lab report" and don't send only a file's name. It is an instruction, not a lock: an agent with file tools could still do it.
  On a computer that is no Mac, `mac` does not work, and `both` reads photos but no PDFs, and you check every line. A line that the readers see differently, or that doesn't fit its own
  normal range, is marked, and is saved only once you have checked or corrected it.
- **Tried on 48 invented photos,** tilted, dark and blurred, with 720 results: with both readers, 510 needed no question, 210 were
  marked, and none was wrong without a mark. The Mac alone had something wrong in 128 lines, so with `mac` you check every line
  of a picture. In 100 invented PDFs with real text, all 1,500 lines were right. In the 48 of them with plausible values, 47 of
  720 lines were asked about, nearly all because the Mac misread the picture of the page.
- **A line counts as read only if the page is understood, too.** As soon as a report mentions urine or another specimen, you are asked
  for every result below what it is from, because the end of such a section can't be read for sure; urine then never joins your blood
  results. Any row between the results that isn't a plain column title or a known blood panel marks what stands around it: "Direct"
  below "Bilirubin", "Specimen hemolyzed" below a potassium. A file that also lists earlier results, a value in another column than the others, two tables side by side, several days or
  patients in one file, and "Reactive" or "Detected" alone are always asked about, too.
- **"250.000" can be 250 or 250,000.** If a report has such numbers, you are asked once which sign it puts before the decimals. Then
  the lines show the numbers that will be stored. Without your answer they can't be saved.
- **Nothing is made up.** A missing day is asked for, a missing unit stays missing, and no test code is added. A result that your
  records already have is not saved twice. Lines that could not be read are listed.
- **One command takes a report out again,** with its results and the kept copy. You type it, and it needs a code from its preview,
  as for an allergy; your agent can't do it.

## 0.14.3 — 2027-01-01

**Removing an allergy or operation that you added is up to you alone.** Until now, your agent could do it by passing the
confirmation itself, and the entry was gone for good. A maintainer of the Hermes catalog pointed that out.

- **Your agent now only names the command,** such as `/caduceus remove allergy:3`. You type it, and it shows the entry and a
  random code. Only the same command with `confirm` and that code removes it, within 10 minutes and only if the entry hasn't
  changed since.
- **`/caduceus erase` needs a code now, too.** `/caduceus erase confirm` alone only shows the preview again, so only someone who
  has seen what would go can confirm it. A vault whose content can't be counted any more can be erased as well.
- **A correction keeps the earlier version.** Before, it replaced it. Your agent can show what an entry said before, and
  undo a wrong correction. If you remove the entry, its earlier versions go too.
- **A changed dose keeps the old one** in the audit trail of your vault.

**Known limits:** an agent that may use a shell, edit files or control the screen can still read the code or change the files directly. Versions from before this
release that a correction replaced are gone. Entries from imported files can only
be changed by a new file, as before.

## 0.14.2 — 2026-12-31

This release also contains 0.14.1, 0.14.0 and 0.13.0 below, which were not released on their own.

**A lab result without a unit is shown, not only counted** (#102). Some hospitals send a result as a bare whole number. Beside
results in mg/dL, a glucose of 166 was only "1 with no unit". Now the answer and the brief list it with its date and say that
it was recorded without a unit. It still never joins the other results or the chart, because nobody can tell which unit is meant.
That also holds if the only results with a unit have a sign, such as "<5 mg/L".

## 0.14.1 — part of 0.14.2

Six small faults in lab names, the overview and the brief's chart (#102). All were found with invented people.

- **A urine result no longer slips into a short date range.** If you also have glucose from blood on file, a question about one
  month could still answer with glucose from urine, with a note. Now it says that there is no result in these dates.
- **A test named "Protein, Urine" keeps all its results.** Before, those whose record also names the specimen were left out if
  others don't.
- **"Neutrophil count" is not answered with a test given as a share,** also when the laboratory writes "percent", "% of WBC"
  or "/100 WBC" instead of "%". Both tests are named to choose from.
- **"Urine albumin/creatinine ratio" finds "Albumin/Creatinine Ratio, Urine".** Before, it was only listed.
- **A combination written without spaces,** such as "Metformin 500 mg/sitagliptin 50 mg", gets its own mark in the brief's
  chart. Before, it counted as a renewal of metformin. The medication table was right. Another strength of a combination is
  no longer a new start.
- **The overview says that it syncs nothing,** if "sync when I ask" is on. Before, an answer could say "data until yesterday"
  although today's steps were ready to be synced.

## 0.14.0 — part of 0.14.2

**A lab result that a hospital withdrew stays gone.** Until now, importing an older file afterwards brought it back, and
nothing in the answer said so. Found with invented people: 35 of 1,500.

- **Only exactly that result** stays away: the same record with the same test, time and value. A different value or time, a
  correction, or a copy with a later date than the withdrawal is shown, so a valid result isn't hidden. A blood pressure
  sent again with one new number is shown with both.
- **The import says so:** "Observation: skipped 1 resource(s) (withdrawn by the hospital in another file)".
- **It also works in the other order,** when a result marked as entered in error arrives before the older file and names the
  test, the time and the value. Words without a digit in place of the number, such as "Entered in error", count as no value.
- **What is remembered** is a hash, dates and a status number: no name, no value.

**A withdrawal removes its own result and no other hospital's.** Two hospitals can use the same short number for two results.
Until now, withdrawing one hospital's glucose also deleted the other's potassium of the same time.

- **Another test or another patient stays,** if codes, names and values, or the patients, show that the result is another
  hospital's. In doubt it goes, as before, for example if the withdrawal gives no value.
- **A time written differently is recognised:** a withdrawal that gives only the day, or only an issue date, finds its result
  if test and value agree. Before, the withdrawn result stayed.

**Known limits**
- A withdrawal that gives only an issue date takes every result with its number, test and value, and one that gives only the
  day takes every such result of that day, unless the file shows that the result is newer.
- If an older withdrawal with the same time is imported after a newer version of the result, the newer version goes, until an
  export shows by the same kind of date that it is newer.
- A withdrawal that you imported before this version isn't remembered, until a newer export repeats it with the value. If it
  doesn't name the value, an older file can still bring the result back.
- Before 0.13.0, two records with a whole number, a titer, a range or yes and no shared one row without a value. If the one
  whose record was not kept is withdrawn and the withdrawal doesn't name its value, an older file can bring that result back.
- If the hospital sends exactly the same result again as valid, it stays away unless the file shows that it is newer: both
  the withdrawal and the new copy need the same kind of date, or the copy must be marked as a correction of a result that
  was on file.
- An earlier value of a withdrawn result, for example from before a correction, can come back with an older file, unless
  that value was on file when the withdrawal came and both files are dated.
- A withdrawal with only a short number and no readable test removes the result, but isn't remembered. The same goes for an
  undated one that says "Entered in error" in place of a result in words, such as "Positive" or "<5".
- Results that the `standard` privacy level hides, such as mental health scores, are not covered: a report that mentions them
  is only hidden as long as they are on file. Diagnoses, medicines and reports are not covered either.
- A withdrawal can't be matched if the hospital gives a record a new number or address in each export, or writes the time
  zone or unit differently. If the withdrawal of a blood pressure arrives before the older file, it has to name both parts.

## 0.13.0 — part of 0.14.2

**What a hospital file holds is now in the answer, or the answer says that something was left out.** Found by letting a
model answer 300 questions about invented people, and by the larger test with invented records.

- **Lab results sent as a whole number, a titer, a range, or yes and no** have their value now. Before, "1:80" was on file
  without a value. A titer stays as it is written ("<1:10") and is never turned into a number.
- **Two different whole numbers of one day** (a pain score of 3 in the morning and 8 in the evening, both sent without a
  time) are both kept. Before, only the first was.
- **mg/dL and MG/DL are one unit.** The results stand in one series instead of being counted as "in another unit". Only
  spellings that can't change the size are joined: mU/L and MU/L stay apart.
- **Ruled-out allergies and withdrawn results** leave a sentence: "In at least one imported file, an allergy entry is marked
  as ruled out or entered in error." The entry isn't listed or named.
- **Codes that only begin like LOINC,** such as `2024-LAB-1`, no longer hide a test from the brief for a specialist.

**Upgrading:** nothing to do. Results from files you imported before get their value when the vault is first opened. That
needs some free disk space: if the disk is full, nothing changes and the vault doesn't open until there is space again. It
changes stored entries, so keep a copy of the vault if you want to be able to go back to exactly the old state. Going back
to 0.12.1 keeps the values that were filled in, but such results that you import there have none again, and stay without one
until you import a newer export with a newer version.

**Known limits**
- Until now, several such results with the same test and the same time shared one entry. It isn't known whose value it kept,
  so it stays without a value until you import a newer export. After a correction one of them can stay missing, even after a newer export. If one panel
  held two values of the same test, only one shows until then.
- A result that the hospital sent without an ID gets no value either. A newer export adds it with its value, and the old
  entry without one stays beside it.
- If a hospital changed such a result without marking it as changed, the first value shows until you import a newer export.
  Then both show, as with other results.
- A period, a series of samples, or a coded result without words is still on file without a value.
- The sentence about left-out entries needs an import with 0.11.0 or later.

## 0.12.1 — 2026-12-26

**The daily check's steps average changes.** Until now it took today's steps so far for a full day. After two quiet days,
the first steps of a morning could look like a low day, and a normal week could read "a bit lower than usual".

- **Your number will be different.** `op=check` now averages the last three full days of steps, so it is usually higher
  than before. Example: 11,147 and 9,023 steps on two full days and 1,528 so far today gave 7,233; now today is left out.
- **Three quiet full days still say "low".** But a low can show a day later than before, because a day counts once it is
  over.
- **It says which days it used,** and it compares steps only when there is a sign that the three days arrived in full: today
  already has steps, and the app, export or device that counted each day's steps sent some for a later day too. So a phone
  that last synced yesterday at noon doesn't make yesterday a low day, even if a ring has steps from today.
- **It says why something was not compared,** for example "resting_heart_rate (needs a value on each of the last 3 days,
  today included)". Before, that could sound as if there were no data to compare with.

Resting heart rate, sleep and weight are compared as before. The session plan uses the same check, so it changes too.

**Known limits:** If a source sent only part of a day and never the rest, but did send later days, that part counts as a full
day. The day you make an Apple export is only partly in it. If your answer for that day comes from the export, steps are not
compared for the next three days, unless you import a newer one.

**Upgrading:** nothing to do, and stored data doesn't change.

## 0.12.0 — 2026-12-25

**Sync when I ask.** Set `refresh_after_hours`, for example to 3, and a question about recent days first syncs each
source whose last good sync is older than that, then answers. It is off until you switch it on. Before, a morning answer
could leave out last night because nobody had synced, without a warning.

- **It covers** Oura, Conduit, Health Auto Export and, in the main conversation, EVA01 Connect, once you have synced them
  yourself. Listed phone apps are not included.
- **You wait at most about 10 seconds.** After that the answer comes from the stored data and says per source how old it
  is. The sync finishes in the background.
- **A failed sync and data that was never sent are told apart.** "A newer sync failed" is one note; "the phone hasn't
  sent any readings after 2026-12-24 yet" is another. Either way, a question about 15 minutes later tries again.
- **A quiet phone is named.** A sync can work and still bring old data. If EVA01 Connect's phone last sent health data
  longer ago than your setting, every such answer says when that was, for example "the phone had last sent health data at
  2026-12-24 08:00".
- **Never** for DNA, labs, records or a time long past, and never on a timer of its own. The daily check you scheduled
  counts as a question.
- **Your data goes nowhere new.** It is the same sync as `op=sync`, into the vault on your machine.

**Known limits**
- The daily check still counts today's steps so far as a full day, which can give a false low-steps signal. `op=check`
  now says so in a note; comparing only full days is planned.
- A scheduled job can't read EVA01 Connect, so its answers say how old that data is.
- For Oura, Conduit and Health Auto Export only the newest day is checked: if part of today is there, or Oura counts a nap
  as sleep but the night is missing, the answer can't tell that more is on its way.
- With several phones on EVA01 Connect, the note gives the time of the one that has been quiet longest, not its name.
- If one of two phones on the same app fails, the note names that phone, and it is asked again with the next sync.
- Tested with invented data. How long a real first sync of the morning takes depends on Oura and your connection.

**Upgrading:** nothing to do, and stored data doesn't change. Going back to 0.11.0 only ends the syncs before an answer.

## 0.11.0 — 2026-12-24

**Wrong numbers fixed, and answers that say what is missing.** We tested Caduceus with one million invented people whose
exports are doubled, half-finished, late or wrongly dated, and fixed most of the wrong numbers this found. The rest are
under Known limits, and real exports can still differ. Answers and the brief now carry notes: a day that isn't over,
readings left out, or a last sync that failed.

- **Lab results print as recorded:** `0.004` no longer becomes `0`, and `<9.1` is no longer left out of the general
  brief. The newest version of a result is the one shown. The brief says how many results it leaves out and why, and
  names the same test filed under another name. If a laboratory gives several ranges, for example by sex, the brief says
  so and doesn't pick one.
- **A lab asked for by name answers only with that test.** "AST" could return "Fasting glucose". Now a value comes from
  a code, a known short name or the same test name ("total cholesterol", "platelets" and "hemoglobin A1c" find the usual
  spellings). A test whose name says ratio or % is not taken for the plain test. Anything else returns names without
  values, and your agent asks. Results that say they are from urine or another specimen are kept out of a blood series
  or carry a note.
- **Repeat prescriptions of one medicine share a row** in the brief, with a count. A new strength or a combination keeps
  its own row. "Before and after" starts on the first day of the course, whatever the strength, and lists the other
  starts. A recorded stop, or more than 400 days after a completed prescription, begins a new course.
- **Medicine labels** under the brief's charts no longer overlap.
- **A brief for one specialty** now names the tests that are on file without a standard code. Before, an endocrinology
  brief could leave out the only HbA1c without saying so.
- **Allergies and operations** are read from FHIR records and Apple Health clinical records, and your agent can record
  what you tell it. The brief shows both near the top, and shows when an allergy has the same name as a current
  medication. If a journal note mentions an allergy, the brief names its date. Files you imported earlier need one
  `caduceus_capture op=replay`; your agent offers it.
- **A second Apple Health export:** each day answers with the newest export that has data for it. Before, corrected or
  deleted readings were added to the old ones.
- **The last day of an Apple Health export** is usually half a day. For daily totals and sleep, the source with the
  fullest day now answers for it, unless another source ranks above Apple Health (for sleep, Oura does by default).
- **Body fat** is answered in percent. Before, 22 % came back as `0.22 %`.
- **Units:** calories written `Cal` and weights in stone are read. Readings in a unit Caduceus can't convert are left
  out, and the answer says how many.
- **Oura:** another account can no longer overwrite your data. Each sync reads the last 14 days of scores, nights and
  workouts again (7 days for daytime heart rate and sessions, 62 for rest mode and tags), so late and corrected records
  arrive. Nights marked as deleted stop counting, and workouts Oura no longer returns are left out, with a note. A rest
  mode or tag that lasted more than a week now gets its end. Before, rest mode could stay on in your daily scores for
  good, and a long "sick" tag could count as one day.
- **Health Auto Export:** a file replaces only the part of a day it covers, an older file no longer overwrites newer
  data, and the summary of a night that crosses noon stays whole. A sync asks again for days it could not read.
- **Conduit:** each sync reads the last 62 days again, so a day that arrived late is picked up.
- **One malformed health record** no longer stops a file: it is skipped and counted.

**Known limits**
- An empty day in a new export or sync can also mean missing history, so the older value stays. Deleting the only
  reading of a day therefore doesn't remove it. Deleted Oura sessions and tags still count.
- A reading you delete on the phone keeps its last daily value if it came through EVA01 Connect. That app can't yet say
  "deleted", and it looks the same as a sync during which the phone was locked.
- A night that disappears from Oura without being marked as deleted loses its hours but keeps its other readings, such
  as heart rate, breathing and deep sleep.
- A workout deleted in Oura still counts if that sync returned no other workout, or if it is older than 14 days.
- Without Oura's "personal info" permission, or if Oura rejects a login before it expires, the account can't be checked.
  Without the permission, a stored session, tag or rest mode also keeps its first version, so a rest mode can stay on,
  even if you approve the permission later.
- Data that arrives very late isn't read. For Oura the limit is 14 days, or 7 for daytime heart rate, sessions and its
  older tags without an end, or 62 for rest mode and other tags. It is 62 days for Conduit, EVA01 Connect and phone apps
  (less if you set a shorter first sync), and about 2 days for the Health Auto Export sync. Importing a Health Auto
  Export file fills a gap left by that sync.
- A night that Health Auto Export sends as single sleep stages is still split at noon.
- Two short cures of the same medicine less than 400 days apart count as one course; the other start is listed.
- A lab result that was withdrawn returns if you import an older file afterwards. Two final versions with the same id
  and no version or issue date are both shown.
- Lab names have no list of synonyms: "TSH" doesn't find "Thyrotropin", but the answer says how to list the names on
  file.
- The allergy and medication match is by name only, not by drug family.
- The notes and the Oura sync go by this computer's date. Someone far west of it isn't told in the evening that the day
  isn't over. Someone far east of it gets last night's Oura sleep only from a sync after the date has changed here; the
  sync says so. Until then, heart rate from that new day can count for the day before.

**Upgrading:** daily summaries are rebuilt once, the first time you ask for a trend or a brief. Stored readings don't
change. If you have imported two Apple Health exports, the days they share are corrected by your next export. Going back
to 0.10.1 brings the old numbers back; allergies and operations stay stored and can turn up in a search, but the brief
doesn't show them.

## 0.10.1 — 2026-12-23

**A lab answer always carries the name of the test it came from.** Asking for "hemoglobin" could return HbA1c, and "LDL" could return
VLDL, under the name you typed. The health brief printed them the same way. If you asked for labs by name in an earlier
version, compare those answers with the original report.

- **One near match** now answers under its own recorded name.
- **Several matches** are listed with their names and no numbers, and your agent asks again for the right one.
- **Other tests with the same word** are named beside the answer and under the brief's lab tables, so a second test with
  that word in its name isn't missed.
- **Names are found more often:** words in any order ("free T4" for "T4, Free"), tests stored without a code ("ferritin"
  for "Ferritin, serum"), and other alphabets in upper or lower case.
- **An empty date range** says so, instead of answering with another test.

Codes such as `718-7` work as before, and so do the short names HbA1c, LDL and glucose when your records use their usual
codes.

**Upgrading:** nothing to do, and stored data doesn't change. Going back to 0.10.0 brings the wrong answers back.

## 0.10.0 — 2026-12-17

**Connect your own phone app.** Any app or gadget that keeps its health data in this Hermes profile can now feed
Caduceus through one Hermes tool that follows the new [phone-app contract](docs/phone-app-contract.md)
(`caduceus-phone/1`). EVA01 Connect is the reference implementation.

- **`caduceus_capture op=sync source=phone`** syncs every app listed in `phone_apps` (in `config.yaml`, as
  `plugin:tool:Label`). Rows are stored with provider `phone`, one source per app and device, and every key includes
  the app, so two apps with the same device id never overwrite each other.
- **Caduceus calls only tools that declare themselves.** At each sync it asks the listed plugins, and calls a tool only
  if its own plugin answered for it; the tool name must end in `_health`, and its overview must name the contract.
  `op=settings` can't change `phone_apps`.
- **Corrections and deletions are explicit:** sending an entry again replaces it; leaving it out changes nothing;
  deletes are sent on purpose and apply only to that app and device. A reply that is cut short is read again in parts.
- **Trends rank phone apps after EVA01** and before Health Auto Export; sleep hours still prefer Oura first.
- `phone_backfill_days` (default 365) sets the first sync; later syncs read again from up to 62 days before the last
  successful one.
- README section and setup walkthrough: connect your own app (the public hermes-gadget SDK can host the plugin
  scaffold), with a privacy and consent checklist.
- EVA01 Connect is unchanged.

**Upgrading:** nothing to do. On first open the sync index is rebuilt once and daily rollups are recomputed once (the
default source order gained `phone`); values for existing sources don't change. Going back to 0.9.0 keeps phone rows,
but 0.9.0 ranks them like Apple Health export data and doesn't use them for signals, so trends can differ.

## 0.9.0 — 2026-12-16

**A new health source: EVA01 Connect.** Caduceus can now copy the health data the EVA01 Connect iPhone app already
synced into this Hermes profile, in the same shape as Conduit.

- **`caduceus_capture op=sync source=eva01`** copies EVA01's day buckets (the same metrics as Conduit), sleep nights and
  workouts into the vault, one source per device. The first sync reads 365 days (`eva01_backfill_days`); later syncs
  read again from 62 days before the last successful sync (or `eva01_backfill_days`, if shorter), because EVA01 Connect
  can upload up to 60 days of data at once. Run it in the main conversation: EVA01 Connect shares health data only
  there, so a scheduled sync (the Health sync blueprint or another cron job) can't read it.
- **Trends rank EVA01 after Apple Health and Conduit**, before Health Auto Export; `source_preference` accepts `eva01`.
  Sleep hours still prefer Oura first.
- **Day boundaries use the phone's time zone.** If EVA01 doesn't report one, Caduceus uses this machine's time zone and
  says so in the sync's warnings. Sleep nights keep the phone's offset.
- **A first sync that finds nothing yet** (a new phone that hasn't uploaded) fails with a clear message, so the next
  sync reads the same days again.
- **Settings show whether EVA01 Connect is available** (`health_sources.eva01.available`).
- **Values Caduceus can't use** (a different unit, an out-of-range number, a summary with no value) are counted in the
  sync's `skip_reasons` and don't fail the sync.
- `sync_sources: ["auto"]` is unchanged and does not include EVA01.
- The setup and guide skills now say that Caduceus never syncs by itself, and when to sync first.
- CI also runs the real Hermes loader tests on Hermes v1.0.0.

**Upgrading:** nothing to do. On first open the vault's sync index is rebuilt once so repeated EVA01 syncs are allowed,
and the daily trend rollups are recomputed once because the default source order changed; values for existing sources
do not change. Going back to 0.8.x keeps any EVA01 rows in the vault; 0.8.x ranks them like Apple Health export data
and splits an EVA01 night that ends after noon, so its trends can differ on days with EVA01 data.

## 0.8.1 — 2026-12-10

**Fixes from the Hermes plugin catalog review.** Nothing changes in what Caduceus stores, syncs or answers.

- **Oura credentials come through Hermes's secret reader.** Caduceus reads `OURA_CLIENT_ID` and `OURA_CLIENT_SECRET` with Hermes's profile-scoped `get_secret` instead of the process environment, so each Hermes profile sees only its own values. plugin.yaml declares both as optional secrets (`optional_env`), so installing Caduceus never asks for them. If Hermes cannot read them in a call that lost its profile scope, Caduceus says so instead of falling back to another store.
- **The macOS Keychain stays as a read-only fallback.** The client secret's item is named by the `oura_keychain_service` setting, and the new `oura_client_id_keychain_service` setting names the client ID's item (defaults `OURA_CLIENT_SECRET` and `OURA_CLIENT_ID`, as before). Caduceus refuses to use the secret's item, or the secret's value, as the client ID, because the client ID is part of the consent link.
- **The client secret goes only to Oura.** Token exchanges and refreshes accept only an HTTPS token endpoint on ouraring.com. The disclosure now says exactly this: the client secret goes only to Oura's token endpoint, and the public client ID is also part of the consent link.
- **Conduit is called through Hermes's public plugin API.** The Conduit sync calls `conduit_health` with `ctx.dispatch_tool` in Caduceus's plugin scope, passing the conversation's session so Conduit's own main-conversation check still applies. It no longer imports Hermes's internal tool registry. Settings report Conduit as available when the Conduit plugin (`conduit_push`, the name Conduit installs under) is loaded; a Conduit plugin renamed to anything else reads as not installed. If Conduit is loaded but its health tool is not, the sync says that instead of "not installed".

**Upgrading:** nothing to do in a normal Hermes setup. If your Oura client ID and secret are in the profile's `.env`, the Hermes process environment or the macOS Keychain under the default names, they are found as before. Environment values are now read only through Hermes: under a multiplexing gateway each profile sees only its own `.env` values, and outside Hermes only the settings and Keychain items count. If several Hermes profiles on one Mac use Oura, give each its own Keychain service names in these two settings.

## 0.8.0 — 2026-12-05

**Computed signals from your Oura and Apple Health data, and an opt-in check-in flag.** Five new `caduceus_trend` ops work out signals when you ask, from records Caduceus already stores. Nothing new is synced, no new permission is needed, and no score is stored. The four tools are unchanged.

- **`op=sleep_timing`:** your sleep onset, end and midpoint, and how much they vary from night to night (after 7 nights). With work and free days labelled, it compares their midpoints. The Sleep Regularity Index needs full 24-hour sleep and wake data, which Oura's night records do not give, so it says so instead of guessing.
- **`op=recovery`:** your last 7 days against your own earlier baseline. Oura's nightly HRV (rMSSD), lowest heart rate and sleep duration stay separate from Apple's HRV (SDNN) and resting heart rate; they are never blended or converted. Oura's own readiness contributors are shown as numbers under Oura's documented names; anything else is withheld and counted.
- **`op=strain`:** temperature deviation, night-time heart rate, HRV and breathing rate, each compared with your own last 28 nights. It reports `unusual` only when 2 or more signals are well outside your usual range (beyond 2 robust deviations) on 2 consecutive nights. It lists what changed and common causes such as alcohol, travel, poor sleep or heat. It never names an illness.
- **`op=breathing_review`:** writes a report file for a clinician: nightly blood-oxygen average, Oura's breathing disturbance index and breathing-rate trend, with any symptoms you noted in your journal. It states plainly that this is not an apnea test.
- **`op=checkin`:** off by default; turn it on with the `checkin_signal` setting. After a night that ended within the last 24 hours, it uses the strain rule and returns a flag with the night it describes, the contributors and a gentle question rather than a conclusion. It only reads: the caller shows it at most once per night.

**How the signals are worked out:**
- Each signal is compared with your own baseline: the median and spread of the previous 28 days, with the day being scored left out. HRV is compared on a log scale.
- **Coverage first.** With fewer than 7 earlier values the answer is "not enough data yet", never a zero. 7 to 13 values give a trend marked "provisional", which never raises a flag. 14 or more give the full result.
- Signals with a long Apple history use the latest 28 valid days straight away.
- Oura's stress and recovery durations are shown in minutes.
- If the samples file exists but cannot be opened, every op says `unavailable` instead of showing empty results. A damaged database file gives an error instead (#86).

**Privacy:** under a policy that hides wellness, every new op returns only a withheld count. Hidden journal notes are counted, not shown.

**Upgrading:** nothing to do. 0.7.0's storage and syncing are unchanged, and no table is added or altered.

**Known limits:**
- **Sleep midpoint on a clock-change night:** the midpoint is the halfway point between the bedtime and wake-time clock readings. On a night the clock changes, it can be up to 30 minutes from the local time at the halfway instant, and on a spring-forward night it can name a time the clock skipped. It affects only `op=sleep_timing`, never a flag.

## 0.7.0 — 2026-12-05

**Every Oura data point, with syncing that is never worse than 0.5.1.** 0.7.0 reads every Oura collection and field that 0.6.0 reads: 64 metrics, tags, sessions, workouts, heart-rate and ring-battery series, and the raw-record reader. 0.6.0 is a pre-release, and the 0.6.1 and 0.6.2 candidates were never released.

- **0.5.1's Oura sync is unchanged.** The code that stores 0.5.1's Oura collections is byte for byte the 0.5.1 code, pinned by a test. Every row and every result 0.5.1 produces is produced the same way.
- **The added collections are stored as Oura sends them.**
  - They go into new tables, filled by a second sync step that runs after the 0.5.1 sync.
  - New metrics, totals and tag lists are worked out from those stored records when you ask.
  - Nothing is ever deleted by sync.
- **One Oura account per vault.** Caduceus checks which Oura account sent the data.
  - A sync from a different account stores nothing, and status says so.
  - A verified correction never overwrites a record whose owner is unknown. It is kept beside it, marked as a conflict version, and shown in `op=oura`.
- **A problem in one date range does not block newer data.**
  - A range with an unreadable record or a conflict is kept and read again on later syncs, 16 ranges per sync in rotation.
  - Newer days keep syncing.
- **The added sync step never renews your Oura token,** so it cannot leave you needing to reconnect.

**Different from the 0.6.0 pre-release:**
- Events you delete in Oura stay stored until `/caduceus erase` (#78 tracks safe removal).
- Heart-rate readings are grouped into local days by each night's offset.
- Each sync reads the last seven days again.
- Day totals come from stored records.
- Legacy score details follow 0.5.1 exactly, without 0.6.0's text filter.
- With two `sleep_time` records on one day, the one Oura changed most recently is used.
- Oura score requests take their dates from `from` and `to` only, as 0.5.1 does. 0.6.0 also accepted `start` and `end`.

**Upgrading:**
- **From 0.5.1:** run `/caduceus oura connect` once to approve the added Oura permissions. Until then, syncs work as in 0.5.1. The new tables are additive, and 0.5.1 still opens a 0.7.0 vault.
- **From 0.6.0:** stored Oura records are copied into the new tables the first time the vault opens, and checked. The originals stay.

**Known limits:**
- **Clinical replay right after an Oura sync:** when an Oura sync finishes, its extension step starts, with a cooperative deadline of 3 minutes counted from that point. While the step runs, a clinical-records replay is refused with status `blocked` ("an import job is running"), as it is during any sync. Run the replay again once the step has finished.

## 0.6.0 — 2026-12-01

- **Every Oura collection.** Caduceus now reads all of Oura's API data collections. New ones:
  - heart rate through the day;
  - tags, including the older tag format;
  - meditation and breathing sessions;
  - rest-mode periods;
  - bedtime guidance;
  - ring battery and ring configuration;
  - your age, height, weight and sex.

  Caduceus never stores your Oura email.
- **Every documented field is a data point.** Sleep stages and durations, readiness, sleep and activity contributors, activity time and MET minutes, resilience contributors, night HRV in five-minute steps, and more. `caduceus_trend op=metrics` lists them all with units. Days you already synced get the new data points once, from the stored Oura documents, with no new download.
- **Tags.** `caduceus_trend op=tags` lists your Oura tags. With `metric=` it compares that metric on tagged days and untagged days. `op=scores` also shows bedtime guidance, rest mode and the day's tags.
- **Permissions approved later are filled in (#70).** Each Oura collection keeps its own sync start, so a permission you approve later reads its own back-fill window.
- **A permission you did not approve no longer fails the sync.** Caduceus skips that collection with one warning and reads the rest.
- To get the new collections, run `/caduceus oura connect` once more and approve the added permissions (tags, sessions, personal info, ring configuration).
- No webhooks: Oura's push updates need a public web address. Caduceus runs on your machine, so it checks Oura when you or a schedule ask.

## 0.5.1 — 2026-12-01

- **Oura permissions are read correctly (#72).** Oura returns the permissions you approved as `extapi:<name>`, and 0.5.0 dropped them. So `/caduceus oura status` said "none recorded", and a sync could not skip a collection you had not approved. 0.5.1 reads them. A connection made with 0.5.0 needs no reconnect. Its next token refresh records the permissions, and syncs use them from the one after that.

## 0.5.0

- **Conduit sync.** Read daily health metrics, sleep nights and workouts already in this Hermes profile into the local vault.
- **Oura Ring sync.** Connect Oura to store daily health and sleep data in your local vault. Ask for trends or the scores and contributors for a date range.
- **Health sync.** The existing daily blueprint uses Conduit when available, or Health Auto Export otherwise, and includes Oura when connected. You can choose which sources it reads.
- **Provider preference.** Daily trends pick the best available provider for each metric. Change the order in `source_preference`.
- **Hidden topics stay hidden in more places (#50).** Separate fields are no longer joined with spaces before the topic check, so one field's last word can't switch off a topic in the next. Observations, conditions and research items are checked on every string Caduceus shows or matches, not only by their stored category. Reports already in the vault are re-indexed once. Reference-range labels are no longer shown; the numbers stay.
- **No duplicate Condition row after a category conflict (#39).** A later dated copy with the text Caduceus kept now updates that row instead of adding a second one.

## 0.4.4 — 2026-11-30

### Changed
- **No disclaimer line in replies.** The agent no longer ends health answers with "this is information, not medical advice". The line is gone from every place that steers a reply:
  - the vault note added to a chat's first health question;
  - the `caduceus_genome` and `caduceus_trend` tool descriptions;
  - the `limits` lists and the `guidance` and `disclaimer` fields in tool results;
  - the research-watch and daily-check scheduled prompts;
  - the guide, research, session and setup skills.
- **Unchanged: the medication-safety rule.** Wherever it was before, its wording is the same: never suggest starting, stopping or changing a medication or its dose, and for any medication decision say to talk to the prescriber. It is now also in the research-watch prompt and the research skill, which before had only the closing line. Medication answers still end with "Talk to your prescriber before changing anything." Other health answers (labs, trends, research items that touch no medication) now end without a closing line.
- **Unchanged: the accuracy limits.** These still come with every result: the consumer-chip caveat, each gene–drug entry's own limits and evidence level, and the labels for unconfirmed and ambiguous calls.
- **Unchanged: documents.** The rebuilt variant report and the doctor brief keep their printed notes word for word, as do the README and the plugin listing.
- **Already scheduled jobs keep their old prompt.** Hermes stores the prompt text in each scheduled job, so a research-watch or daily-check schedule you created before 0.4.4 still ends with the old line. To change it, remove the schedule and arm the blueprint again.

## 0.4.3 — 2026-11-24

### Fixed
- **Background jobs use the active Hermes profile (#63).** Imports, the Health Auto Export sync, clinical replay, the research watch and the demo run in a background thread. Hermes keeps the active profile in a context variable, which a new thread does not inherit. So under a non-default profile (for example in Hermes Desktop) these jobs opened the default profile's vault.
  - The symptom: a file import failed with `FOREIGN KEY constraint failed`, and the profile vault kept a source with no import run.
  - Each job now runs in a copy of the caller's context.
  - A Hermes setup that sets the profile for the whole process was not affected.
- **After upgrading:**
  - Re-run any import that failed. Sources are stored by content hash, so the orphan source is reused.
  - If you used a non-default profile, look in `~/.hermes/plugin-data/caduceus/`. With 0.4.2 or earlier, a Health Auto Export sync or a research watch there may have saved its results into that default-profile folder. Caduceus never reads or deletes it.

## 0.4.2 — 2026-11-17

### Fixed
- **Word checks see one plain space between words, whatever the text used.** The phrases that mark a sensitive topic ("breast cancer", "Lynch syndrome") expect one space between their words. Text written with a non-breaking space, a tab, a line break or repeated spaces could name a hidden topic and still be shown. Every read-time word check now reads text in several ways and counts a topic when any of them names it:
  - the text as stored, so nothing is shown that 0.4.1 withheld;
  - the text with full-width letters and ligatures folded, soft hyphens, zero-width spaces and joiners, the word joiner and the BOM inside words removed (or read as spaces; other invisible characters, such as text-direction marks and the combining grapheme joiner, are tracked in #50) and each run of whitespace made one space;
  - each line on its own, so one line's last word never switches off a topic at the start of the next.
- **Fields are checked one at a time.** Report attachment metadata and linked imaging words are checked as separate fields.
- **A report's own status is checked**, because fetch returns it.
- Categories given at import are unchanged from 0.4.1. Normalizing them is tracked in #50, because a normalized match would pre-empt the clinical-code and medication-name rules that follow.

## 0.4.1 — 2026-11-17

### Fixed
- **A clinical report's attachment metadata gets the every-topic check (#43).** A report whose attachment title named two sensitive topics could be fetched, title included, when only the second topic was hidden. Search, browse and fetch now withhold the whole report, counted and never described, when any word stored with its attachments (titles, content types) names a hidden topic. Each title is checked on its own line, so one title's last word cannot hide the next title's topic.
- **Linked imaging metadata gets the same check.** A report's linked imaging study is withheld and counted when its stored status, body sites, modalities or counts name a hidden topic.
- **Hidden areas in the session plan carry no counts of their own.** A category the privacy settings hide is listed as hidden whenever the vault holds DNA results, after the visible areas, and looks the same whether or not it has findings. Its findings still add to the overall `withheld` total, as everywhere in Caduceus, so with a single hidden category that total can still show that it holds something.

## 0.4.0 — 2026-11-17

### Added
- **Clinical series are discoverable (#21).** `caduceus_trend op=metrics` also returns `clinical_series`: one entry per series stored from records, with name, units, count, date range, sources, FHIR categories and a `query` that `op=labs` accepts. A hospital's own code is queried as `system|code`. Rows hidden by the privacy settings are dropped before grouping and only counted.
- **Reference ranges as recorded (#24).** Each lab point returns every reference range on its record, with units, text, type, applies-to and age. When a range is in other units than the result, the point says so instead of showing unlike numbers side by side. HbA1c and glucose ranges are converted only when their units match. The brief shows recorded range text with its units.
- **Consent is remembered (#28).** `caduceus_capture op=consent` records the user's answer per sensitive category, so the guided session asks once. It never changes what is shown: that still comes only from the privacy settings.
- **Phenotype notes (#28).** `caduceus_capture op=phenotype` records a confirmation or correction against a marker, a derived call or a trait. Lookups and gene views show the notes, and `caduceus_search kinds=["phenotype"]` lists them. A note is never filed more loosely than its marker, and it is shown only when its marker is.
- **A brief for a specialty (#28).** `op=brief specialty=<name> questions=[...]` writes a brief with that specialty's labs (with reference ranges as recorded) and genes, and ends with the user's own questions.
- **Clinical reports and documents (#22).** FHIR DiagnosticReport, DocumentReference, Composition and ImagingStudy (metadata only) are stored and searchable by title, conclusion and narrative. `caduceus_search kinds=["report"]` lists them, and fetch shows the linked results and imaging studies. Text attachments sent inline are read locally. PDFs and images are only listed, and their bytes are not kept. Attachment links are never followed.
- **Report privacy.** A report is filed under the strictest category of its codes, its text, its attachment titles, its linked results and any results it contains. It is withheld whole whenever a result or study it links or contains is hidden.
- **Import receipts (#21).** FHIR imports report `report`, `ignored_by_type` (each resource type still not read, by name) and `observation_by_category`.
- **A plan for the first guided session (#28).** `caduceus_capture op=session_plan` returns, in one read-only call, the agenda the `caduceus-session` skill used to assemble by hand: your own latest numbers with reference ranges, actionable findings by evidence and chip reliability, a count per sensitive area (findings only after consent and only when the privacy settings show them), gene–drug results with matching recorded medications, carrier and screening, and traits with their phenotype notes. Hidden items are counted, never described.
- **Recover records earlier versions missed (#31).** `caduceus_capture op=replay` re-reads your stored clinical files locally, in their original order, in a private scratch copy, and adds only the conditions, uncoded results and reports that are missing: Conditions with only a recorded date, uncoded results an older version merged, and reports, documents and imaging studies from before 0.4.0. It never changes or deletes a stored record, and a record a later file retracted stays gone. It refuses, writing nothing, when a stored file is missing or unreadable, when an import's effects cannot be told apart, or when two imports overlapped. `op=settings` shows `clinical_replay.needed`, and the guide offers it after an update. The reply is counts and ids only.

### Changed
- **Text naming two sensitive topics is checked against both (#43).** Journal notes, phenotype notes, medications (including doses, and the note and reason text of imported records), report text and brief questions are shown only when none of the sensitive categories their words name is hidden. This covers search, browse and fetch, capture replies, lookups, the brief, the session plan, trend start dates and the research watch, which no longer sends such a medication's name out as a search term. Stored categories are unchanged. Text is scanned only for the categories you hide, so nothing is scanned when none is hidden.
- **Honest counts (#21).** Settings, `/caduceus` status and the erase preview give observations, lab results, vital signs and other, with counts per standard FHIR category, instead of calling every Observation a lab result.
- Records in the older FHIR DSTU2 shape (a single category object) are read.

### Fixed
- **One row, not two, after a category conflict (#32).** A Condition whose later copy gained an onset and named a different sensitive category no longer gains a second row when an onset-less copy arrives, and an identical re-send changes nothing.
- **A retraction no longer withdraws a different text-only Condition (#33).** Providers reuse bare ids. For a stored Condition with neither a code system nor a code, a retraction must now also carry the same name.

## 0.3.3 — 2026-11-17

### Fixed
- Heart rate day summaries from the Health Auto Export app, with a minimum, average and maximum but no quantity, were skipped. They are now read using the average.
- After this update, the next sync re-reads earlier days once so the skipped history is filled in. If the app's reply for some of those days cannot be read in that sync, the sync still succeeds and reports it in its warnings, but those days are not re-read again (#37).
- The sync's sample count no longer counts a day twice when two requests both return it.

## 0.3.2 — 2026-11-16

### Fixed
- **The Health Auto Export sync reads times written with 12-hour time on macOS (#35).** It accepts a narrow no-break space before AM or PM and hours written without a leading zero.
- **Workouts whose source is an object are read.** The source's name is kept with the workout.
- **A PM time with a long fraction of a second is no longer stored as AM.** 0.3.1 read `01:05:09.123456 PM` as 01:05:09 and dropped the mark. A fraction with AM or PM is now refused, and 24-hour times with a fraction are read as before.
- **Failed syncs say why entries were skipped.** Reasons and counts are reported, with no health values or device names.

## 0.3.1 — 2026-11-14

### Fixed
- **The Health Auto Export sync reads the real server (#25).**
  - **What was wrong.** 0.3.0's sync expected the app's file-export format. The app's MCP server sends day buckets with `start` and `end` but no `date`, writes times with AM and PM, and names weight `weight_body_mass`. So a first sync imported nothing yet still moved its start forward.
  - **Now.** The sync reads these replies and asks for `weight_body_mass`. It asks for whole days in the phone's own time zone, so a day is never split when the phone and the computer are in different time zones. Sleep arrives as one total per night and is placed on the night that ends that morning.
  - **Nights in bed without sleep.** A night that records time in bed but no sleep, as an iPhone without a Watch can, is read and stores no sleep.
  - **If one kind can't be read.** If no entry of one kind (health metrics, sleep or workouts) can be read, the sync fails, says which kind, and keeps its start, so the next sync reads those days again.
- **Gene views list every marker that matters (#27).** `caduceus_genome op=gene` now includes the gene's derived-call markers and its knowledge-pack markers, not only those with a variant-report row, so APOE lists both rs429358 and rs7412. The gene's derived call (the APOE type, for example) comes first. Every marker result now has an `annotations` list, empty when there is none.
- **A marker follows its gene's privacy category.** In 0.3.0, `op=lookup` showed a drug-response marker even with `pgx` hidden, and `op=derived` could show the genotypes behind a call when one of those markers was hidden.
  - A marker that the knowledge pack or a derived call uses for a gene is now shown only when that gene's category is allowed.
  - A derived call is shown only when every marker it rests on can be shown.
  - Gene views, lookups, gene–drug checks, derived calls and the summary's gene–drug profile follow these rules. Variant-report listings (filters, top findings, the rebuilt report) follow each annotation's own category, as before.
  - At `standard`, APOE stays hidden and is counted.
- **FHIR results without a code stay apart (#20).** Two results with no LOINC or other code, on the same date with the same value, used to be stored as one. Their names now keep them apart.
  - The first time 0.3.1 opens an older vault, it re-keys these rows once. Corrections made before the upgrade still hold.
- **Conditions with only a recorded date are kept (#23).** A FHIR Condition with no onset date but a `recordedDate` used to be skipped. It is now stored with its onset unknown, and search shows it as "onset unknown; recorded <date>".
  - When a later export gives the onset, the condition keeps a single row, with that onset, and a sensitive privacy category stays. A later copy without the onset still updates its status.
  - A retraction removes it whether or not the retraction gives an onset.
  - No date is invented, and a Condition with neither date is still skipped.
- **Erase names the schedules that keep running (#26).** `/caduceus erase` and its confirmation say that schedules armed with `/blueprint` keep running, and what each one's next run does:
  - the research watch starts a new vault;
  - the Health Auto Export sync imports the last `hae_backfill_days` days again (90 when the setting is missing or invalid, as the sync itself uses);
  - the daily check finds nothing until data returns.
- **Mixed sleep formats in one Health Auto Export file (#18).**
  - A file whose first or last night has another source's sleep summary no longer clears the sleep stages already stored for that night. In the reported case, a 6-hour night dropped to 2 hours.
  - Where one source gives both a summary and the stages for the same night, the summary is used and the stages are left out (counted as `sleep_segments_omitted`), so the night is no longer counted twice.
  - A source whose summary a file uses also replaces that source's earlier rows for the night, so they no longer add to the summary.

### Upgrading
- Files imported before 0.3.1 are not read again, so conditions and results that earlier versions skipped or merged stay that way for now. Recovering them is tracked in #31.

### Added
- **The `caduceus-session` skill (#28, first step).** Ask your agent to walk you through your results. It covers one area at a time:
  1. your own numbers first;
  2. then the findings you can act on;
  3. sensitive results only after you say yes;
  4. gene–drug results after asking what you take now;
  5. light traits last.

  It ends with a brief for your clinician. The brief shows what your privacy settings allow, so the skill first asks whether any sensitive area should stay out; you hide it with `/caduceus hide <category>`. It gives the questions for your clinician in the chat.

### Changed
- The vault's `condition` table gains a `recorded` column, added automatically the first time 0.3.1 opens the vault.

### Docs
- The disclosure in the README, the manifest and SECURITY.md says the Health Auto Export sync "sends none of your data out", the same words as the catalog entry.

## 0.3.0 — 2026-11-14

### Added
- **Health Auto Export (#13).**
  - `caduceus_capture op=import` takes the Health Auto Export app's JSON export (a `.json` file or a zip of them). Steps, weight, lean mass, body fat, BMI, waist, protein, active energy, resting and average heart rate, HRV, VO2 max, blood glucose, blood pressure and sleep land on the same trends as an Apple Health export. Workouts are stored without routes.
  - `caduceus_capture op=sync` reads new data from the app's MCP server through Hermes. It is off until the operator adds the server to `plugins.entries.caduceus.mcp_allowlist`. The first sync reads 90 days (`hae_backfill_days`), and a first sync that fails or is interrupted keeps that start for the next try. Later ones start two days before the last day read in full, and a day whose reply was too large is read again by the next sync. A sync in which no reply could be read fails and says so, and the next one reads those days again. A server error is reported as a fixed message; the server's own text is never passed on. Set `hae_mcp_server` when the server has another name. `/blueprint caduceus:hae-sync` runs it daily and stays silent unless a sync fails, including one that failed in the background (the next result reports it as `previous_sync`).
  - A later export or sync of the same day replaces the earlier value, so a day's steps never double. Sleep is replaced a whole night at a time, the same noon-to-noon night the trends count. A file's first and last nights of sleep stages are only added to, because an export can hold just part of them; a night's summary always replaces it. Where an Apple Health export also covers a day, its samples are used for that day.
  - Health Auto Export imports and syncs run one at a time; a second one waits for the first to finish.
  - `.hae` AutoSync files are the app's private format and cannot be imported.

### Changed
- `samples.db` gains a `provider` column, added automatically the first time 0.3.0 opens it. Trend numbers for data you already have do not change.

### Docs
- The setup skill's shell rule covers Caduceus commands only, since the report-problem skill also asks for `hermes --version`.

## 0.2.2 — 2026-11-14

### Fixed
- Genome results now give repute as `good`, `bad` or `neutral`, the same values `caduceus_genome op=filter` accepts, so a returned value can be passed straight back. The filter accepts any casing (`Bad`, `bad`, `BAD`). An unknown value is now an error instead of an unfiltered list. The rebuilt report keeps its "Good" and "Bad" labels. (#14)

### Docs
- The README and the setup skill say where each part runs: `/caduceus …` commands in Hermes chat, the `caduceus_*` tools for the agent, and only `hermes plugins …` in a shell. There is no `hermes caduceus` shell command. `/caduceus help` says so too. (#15)

## 0.2.1 — 2026-11-12

### Fixed
- The brief's weight and lean mass panels now compare around the start of your GLP-1 medicine when one is recorded, so they match the chat. Before, a later start of any other medicine moved them. (#9)
- `/caduceus erase confirm` now also refuses while a Caduceus request is still running in another chat (a brief, a report, a record being saved); run it again when that finishes. Requests that arrive during an erase wait until it finishes. Research results kept in memory are cleared every time. (#10)
- Vaults whose Apple Health export was imported before 0.2.0 now get lean mass, protein and waist from the samples already stored. Caduceus rebuilds its daily summaries once, in the background, the first time you ask about a trend, so no new export is needed. (#11)

## 0.2.0 — 2026-11-11

### Added
- **`/caduceus erase`.** It lists what Caduceus stored on this machine. `/caduceus erase confirm` deletes the vault, the samples, the copied files, the reports and the demo files, and nothing else. It refuses while an import, the demo or a research watch is running in the same Hermes process. Settings stay. Only the user can run it; no tool erases.
- **GLP-1 companion metrics.** `lean_mass`, `protein` (grams a day, one source a day) and `waist` from Apple Health work in every trend operation, including before-and-after comparisons around a medication start. Pounds, inches and milligrams are converted. The health brief adds lean mass and protein panels.
- **The demo persona has a smart scale's lean mass, a food log's protein and waist entries**, so *"Am I losing muscle on Ozempic?"* has an answer. Earlier demo numbers are unchanged. In a vault that already holds the old demo, run `/caduceus erase confirm` and then `/caduceus demo` to see them.
- The guide skill covers muscle and protein questions: numbers and dates, no diet or exercise prescriptions.

### Notes
- Existing vaults get the new metrics when you import a new Apple Health export.

## 0.1.5 — 2026-11-11

### Docs
- **The launch video plays in the README.** It sits right under the "Watch the demo on X" link.

## 0.1.4 — 2026-11-11

### Docs
- **The README links to the launch video.** "Watch the demo on X" sits right under the opening sentence.

## 0.1.3 — 2026-11-10

### Added
- **A reminder for every model, so smaller ones answer from your vault.** Some smaller models answered "Why isn't my Ozempic working?" from general knowledge, without calling any Caduceus tool, so the guidance in the tool results never reached them. Now the first health, medication or DNA question in each chat carries one short fixed note for the model. It says:
  - answer from the `caduceus_*` tools and cite them;
  - never suggest starting, stopping, switching or changing a medication, its form or its dose, and say to talk to the prescriber.

  The note:
  - fires only on health, medication or DNA wording: drug names from the knowledge pack and from your recorded medications, words like genotype or HbA1c, and everyday words like sleep or weight only in a message with "I", "me" or "my";
  - needs data in your vault;
  - holds none of your data, and never blocks a message.

  The new `vault_hint` setting (on by default) turns it off.

### Docs
- **The README opens with what Caduceus does for you, then gets you to a first result.**
  - It installs with `hermes plugins install electricsheephq/caduceus --enable`.
  - A "Try it" walkthrough runs the demo and shows the cited answer you get.
- **New README sections:** a comparison with stock Hermes, the settings, where it works, troubleshooting, and how to report a bug.
- **CONTRIBUTING.md** is new.

## 0.1.2 — 2026-11-09

### Added
- **A gene–drug profile in the DNA summary.** With or without a variant report, `caduceus_genome op=summary` lists:
  - the genes where you carry an effect allele, with the medicines that published guidance covers for them;
  - the derived calls.

  A flag means guidance exists if the medicine is ever prescribed; "no flag" does not mean normal. Your privacy settings apply as everywhere else.
- **A check that a vault holds one person.** When you import a second DNA file, Caduceus compares it with the earlier ones on shared markers and says plainly whether it looks like the same person. While the vault holds more than one person's DNA, results carry a warning.
- **Listing your medications.** `caduceus_search` with `kinds=["medication"]` and no query lists your recorded medications, newest first.

### Changed
- **Answers stay careful even when the agent skips the guide skill.**
  - Trend comparisons, trends about a medication, and search results that include a medication carry a short instruction for the agent. It says this is information with limits, not medical advice, and never to suggest starting, stopping or changing a medication or its dose; for any medication decision, talk to the prescriber.
  - A comparison around a medication's start points to the gene–drug check for that medicine, and the tool descriptions carry the same rules.
- **Trends say where your data ends.** Results give your data's full date range and say when the window you asked for stops before it.
- **Search results say they are filtered** by your words, and how to list everything of one kind. A misspelt kind is an error that names the valid kinds, never an empty list.

### Fixed
- **Apple Health exports from iPhones set to other languages now import.** The export is found by its content, not its file name: Spanish and Brazilian Portuguese phones write `exportar.xml`, and Norwegian and Danish phones write `eksport.xml`. An unzipped export XML imports too.
- **Gene lookups work without a variant report.** `op=gene` answers from the built-in knowledge pack's markers.
- **The demo recovers from a crash** between saving its files (#3).
- **Unrecognised files:** the message now says that whole-genome VCF files are not supported yet.

## 0.1.1 — 2026-11-09

### Added
- **`/caduceus demo`:** loads an invented demo person into an empty vault, so you can try Caduceus without your own data. It refuses when the vault already holds your files, so the two never mix.
- **More DNA raw data:** MyHeritage and FamilyTreeDNA files (`.csv`, `.csv.gz`, or zipped). Living DNA files are labelled as Living DNA.

### Changed
- **The research watch puts your own gene–drug pairs first** (#2).
  - The first digest runs one query per current medication (its knowledge-pack genes and markers, with genetic terms, over five years). Papers that mention your markers come next (LitVar2), then general results.
  - Later digests use the same order, and every item says why it was picked.
  - The search terms still depend only on your medications, your topics and the public knowledge pack, never on your genotypes.
- **Doses:** answers mention a dose only as recorded, and never compare it with other doses.

### Fixed
- **A research watch run that fails after its call returned** is reported once, to the next run, instead of being lost (#1).

## 0.1.0 — 2026-11-08

### Added
- **The vault**
  - A local SQLite vault, plus a separate samples database for Apple Health.
  - Each imported file is stored once by SHA-256.
  - Imports are resumable, and a re-import is a no-op.
- **Imports**
  - **DNA raw data:** 23andMe v3, v4 and v5, and AncestryDNA, as `.zip` or `.txt`.
  - **Promethease reports:** decoded without running their scripts and kept verbatim, then rebuilt as a self-contained variant report in Caduceus' own design, with a parity check.
  - **Apple Health exports:** weight, steps, heart rate, HRV, sleep, blood pressure, glucose and more. Steps and sleep are de-duplicated across sources, and time zones are handled.
  - **Health records:** the export's `clinical-records/` and standalone FHIR R4 JSON (labs, conditions and medications).
- **Four tools:**
  - `caduceus_search`: full-text search with cited snippets.
  - `caduceus_genome`: genotype lookup, gene views, gene–drug checks (CPIC plus GLP-1 research), derived calls such as APOE and CYP2C19, and the rebuilt report.
  - `caduceus_trend`: series, before/after comparisons around a medication start, lab series and a daily signal check.
  - `caduceus_capture`: import, status, confirmed medication records, notes, the research watch, settings and a one-page health brief.
- **Privacy levels:** `open` (the default) and `standard`, which hides Alzheimer's risk, hereditary cancer risk, carrier status, mental health and reproductive results until unlocked. Hidden categories apply at every level. The user sets these with `/caduceus`.
- **Research watch:** Europe PMC, LitVar2 and ClinVar. It sends only gene, drug and topic terms, and gives a first top-3 digest, then only new items.
- **Two automation blueprints:** `research-watch` and `daily-check`.
- **Skills:** `caduceus-setup`, `caduceus-guide`, `caduceus-research` and `caduceus-report-problem`.
- **Health records handled with care.**
  - Results marked entered-in-error or cancelled, and refuted diagnoses, are skipped, and removed if an earlier import stored them.
  - Corrected results replace the originals.
  - Stopped medications never get an invented stop date.
- **Sensitive codes.** Diagnoses are recognised from their codes as well as their text (ICD-10, ICD-9-CM, SNOMED CT, LOINC screening codes), including codes carried as values. This covers Alzheimer's disease and the dementias, genetic cancer risk and family history, and carrier status, as well as mental health and reproductive health.
- **Medications keep their own category.** A contraceptive is reproductive and an antidepressant is mental health, in the brief, before/after comparisons, search and the research watch. Hiding `medication` hides every medication. Medications the privacy settings hide are never used as research search terms.
- **Record identity.** Retractions are scoped by the record's `fullUrl` (including `urn:uuid`) and compare times as instants and every coding; medication retractions also check the drug and start. A value that another record still reports is kept, and a correction is attributed only to the record that made it. A later import updates a medication's status. Confirming a new dose for the same medication event updates the stored dose.
- **Categories hold.** A sensitive record never moves to another category, and a panel's parts carry none of the panel's own value or narrative. A medication reply under a hidden category says only that it was saved. Older vaults gain new columns when opened.
- **A synthetic demo persona** (`tests/synth/persona.py`): DNA raw data, a variant report and an Apple Health export with health records, for demos and end-to-end tests. It contains no real person's data.
- **A real Hermes loader test** in CI, plus local-only checks on a maintainer's own files that print totals only.
