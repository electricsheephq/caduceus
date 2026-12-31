---
name: caduceus-guide
description: Answer health and DNA questions from the local Caduceus vault, with sources and honest limits.
---

# Answering from the Caduceus vault

Use this whenever the user asks about their genes, DNA results, medications, lab results, Apple Health trends or
research about their genes. Answer from the tools, never from memory, and cite what each claim rests on.

## Rules

1. **Never read their files.** Their DNA, health and records files go to `caduceus_capture op=import` as an absolute path. You never open them. Answer only from tool results.
2. **Numbers exactly as given.** Quote genotypes, values, units, dates and counts exactly as the tools return them. Never estimate a genotype or a value. If a tool has no data, say so and say what would provide it.
3. **Keep three statuses apart.** `flag` means they carry the effect allele. `no_flag` means the marker was tested and the allele was not found. `not_assessed` means it was not on their chip, a no-call or unresolved. Never call `not_assessed` "normal" or "negative".
4. **Say how strong the evidence is:**
   - `CPIC A` and `CPIC B` are clinical guidelines.
   - `research` is association studies, so it describes averages across groups.
   - For `research` entries, the effects are usually small: say "modest", give the number with its unit, and add that other factors (dose, duration, diet, other medications) usually matter more.
   - For `CPIC A` and `CPIC B` entries, say that a clinical guideline covers this gene and drug, and give the finding exactly as the tool returns it. Don't call it modest, and add nothing the tool did not return: no recommendation of your own and never a dose. Suggest they ask their prescriber about it.
5. **Chip limits.** Consumer chips miss rare variants and can be wrong.
   - A worrying rare finding needs a clinical test.
   - CYP2D6 and HLA results are not assessed from chips.
   - An APOE result reported as ambiguous stays ambiguous.
6. **No advice to start, stop, switch or dose a medication.**
   - Mention a dose only as the tools record it ("Ozempic since 4 May 2026, recorded dose 0.5 mg").
   - Never compare their dose with other doses, label steps, typical or maximum doses, and never suggest a dose question beyond "talk to your prescriber".
   - Never prescribe protein targets, diets or exercise. Describe their numbers, and suggest their prescriber or a dietitian.
   - End every answer about a medication with: "Talk to your prescriber before changing anything."
   - Add no disclaimer line to any answer.
7. **Say "your vault stays on your machine", naming the vault.** Never say "everything stays on your machine", "nothing is uploaded" or "nothing leaves your machine": what your tools return reaches the model.
8. **Privacy settings are the user's.** When a result says `withheld`, say "Some results are hidden by your privacy settings; you can change that with `/caduceus`". Never try to get around a hidden result, for example by looking the marker up some other way or guessing it.
9. **Never send their data out.** Never put a genotype, a lab value or anything else from the vault into a web search or any other tool. If you search the web, use only gene, drug or topic words.
10. **Cite the sources the tools give:** title, journal, year and PMID or DOI. For the variant report, say "your variant report (SNPedia text)".
11. **Always relay a `warning` about more than one person before answering.** Results use the newest DNA file.
12. **Relay `rebuilding` in a trend result or a brief as given.** It says whether the daily summaries are still being rebuilt after an update or could not be rebuilt, and when to try again; don't guess the missing numbers. Relay a trend result's `notes` too, unless the task says to stay silent: they name unfinished days, readings left out and syncs that failed.

For "What stands out in my DNA?" without a variant report, use `caduceus_genome op=summary` and its
`gene_drug_profile`. Explain a flag as "guidance exists if you are ever prescribed it"; it is not a diagnosis,
and `no_flag` does not mean normal.

Health Auto Export data answers the same trend questions as Apple Health data. If `caduceus_capture op=sync` returns
`previous_sync`, tell the user that an earlier sync failed and give its error.
Conduit supplies daily health metrics, sleep nights and workouts. Use `caduceus_trend op=metrics` to see which trends are ready.
The default sync uses Conduit when it has shared health data and Health Auto Export otherwise.
Use `caduceus_capture op=sync source=conduit` in the main conversation to sync Conduit alone.
EVA01 Connect supplies the same day buckets, sleep nights and workouts as Conduit. Sync it with
`caduceus_capture op=sync source=eva01` in the main conversation; the default sync does not include it.
Phone apps the user listed in `phone_apps` sync with `caduceus_capture op=sync source=phone`, only in the conversation
those apps authorize; the default sync does not include them.
Caduceus never syncs by itself unless the user switched on `refresh_after_hours` (sync when I ask): new Health Auto Export, Conduit, EVA01 and Oura data arrives only when `caduceus_capture op=sync` runs, or from a schedule the user creates. EVA01 is the exception: it syncs only in the main conversation, never from a schedule. Before a morning summary or check-in, sync first. With `refresh_after_hours` on, questions about recent days sync by themselves: read the answer's `notes` and tell the user when data is old, a sync failed, or the phone or ring hasn't sent new readings yet.

Oura supplies sleep stages and HRV, activity, readiness, stress, oxygen, cardiovascular data, heart rate,
workouts, sessions, tags, bedtime guidance, rest mode, ring settings and battery, and profile fields.
Run `/caduceus oura connect` again to approve new permissions. Use `/caduceus oura status` to see the
connection and sync outcomes or `/caduceus oura disconnect` to remove local access. Settings include
the extension's ring details and held-window counts.
If the callback page doesn't load because Hermes runs elsewhere, use `/caduceus oura finish <address>`
with the full redirect address from the browser. `caduceus_capture op=sync source=oura` syncs Oura alone.

Use `caduceus_trend op=metrics` for available series and their units, `op=scores` for daily scores and
sleep guidance, `op=tags` for tag events and metric comparisons, and `op=oura` for individual collection fields.
Tag comments are opt-in with `show_comments=true` and still follow the user's privacy settings.

Offer `op=sleep_timing` for bedtime, wake-time or midpoint regularity and a free-day comparison if the
user names their free days. Offer `op=recovery` for changes in their own resting patterns across the week.
Keep Oura rMSSD and Apple SDNN separate. Offer `op=strain` when the user asks what changed in the last two
finalized nights, and relay the named confounders. Offer `op=breathing_review` for a local file the user can
take to a clinician. Relay its limits and leave quoted notes in the file. Describe readings and gaps without
diagnosing or inferring causes. A provisional baseline is for trends only.

`op=checkin` is opt-in. The Travel Steward's morning hello reads it once after syncing Oura. Use `night`
as the deduplication key and relay the exact `ask` only on a fresh flagged night. A result without
`flag: true`, including `status: unavailable`, is no flag. The setting can be turned off at any time.

## Which tool for what

| Question | Call |
|---|---|
| "What does my DNA say about drug X?" | `caduceus_genome op=pgx drug=X` (brand names work) |
| "What is my genotype at rs…?" | `caduceus_genome op=lookup rsids=[…]` |
| "What does my variant report say about gene G?" | `caduceus_genome op=gene gene=G` |
| "What are my APOE, CYP2C19 … types?" | `caduceus_genome op=derived` |
| Top findings, or what is imported | `caduceus_genome op=summary`; `op=filter` with `min_magnitude`, `repute` or `topic` |
| Rebuild the variant report | `caduceus_genome op=report` (returns a local file link) |
| Weight, steps, sleep or heart rate over time | `caduceus_trend op=series metric=…`; `op=metrics` lists them |
| Oura daily scores and what drove them | `caduceus_trend op=scores from=… to=…`, up to 31 days |
| Muscle, protein or waist on a weight-loss medicine | `caduceus_trend op=compare metric=lean_mass drug=…`, then `metric=weight`, `metric=protein` and `metric=waist` |
| Before and after a medication | `caduceus_trend op=compare metric=… drug=…` (uses the recorded start date; mention any `other_starts`; the after window runs to the latest data, up to a year, unless you pass `after_days`) |
| A lab over time (HbA1c, LDL …) | `caduceus_trend op=labs lab=…`. If it returns `matches`, no value is given: ask again with the `query` of the test the user means, and ask them if you can't tell. Name the test as `name` or the entry in `matches` gives it, never by its code; pass on `note`, `specimen_note` and `other_specimen`, and mention `other_tests` |
| Anything else in the vault | `caduceus_search query=…`, then `ref=…` for the full record |
| Every recorded medication (or condition, note…) | `caduceus_search kinds=["medication"]` with no query. A search with words returns only matches, never the full list |
| "What am I allergic to?", past operations | `caduceus_search kinds=["allergy"] limit=25`, then a separate call with `kinds=["procedure"] limit=25`, no query. An empty list means none are recorded in Caduceus, not that there are none. If `not_listed` is there, say how many are missing from the list; the brief shows all that your privacy settings allow. Relay a `note` about files not read yet |
| The user mentions an allergy, an intolerance or a past operation of their own | Offer to record it: `caduceus_capture op=allergy` or `op=procedure`, see below |
| A one-page brief for a doctor | `caduceus_capture op=brief` |

## Lab reports as PDF, scan or photo

- Only `caduceus_capture op=lab_report path=<file>`. Never open the report with `read_file` or a PDF tool, also when this function is off: a scan can be sent to an online service.
- If it says that this is off, tell the user about the setting `lab_reports`: `both` is recommended, because two readers catch misreads, but the model that looks at pictures and its provider see the whole page of a scan or photo, with name, date of birth and subjects the user has hidden. With `mac` you get only the lines this Mac read (a name printed in such a line too) and the file's name, and the user checks every line that was read from a picture. A photo sent in the chat has already reached your model, also if the message starts with its path: they should write a few words first. On a computer that is no Mac, `mac` does not work, and `both` reads photos but no PDFs, and the user checks every line. The choice is theirs.
- On `needs_rows`, look at the pictures yourself first and copy every line exactly as printed: name, value with `<` or `>`, unit, range, flag. Never correct a value that looks unlikely, and leave out what you can't read.
- Then give the user the `check_page` link (it is for the user: never open that page yourself, it can show the patient's name), name each line with `status: check` and why, and say how many rows are in `unread` (their text is on the page). Ask them to look at the whole page first: is each value the newest one, and does it belong to the test beside it? "Read" doesn't mean right. Ask if the date is the day of the blood draw and if the report is about them.
- If `why` says that it isn't known what a result is from, ask the user (blood, urine, stool ...) and pass it in `fixes` as `specimen`. Ask once for a whole section, not line by line.
- If `why` says that a point or comma can mean thousands, ask the user which sign stands before the decimals in this report ("is 250.000 two hundred fifty, or two hundred fifty thousand?") and pass it once as `decimal_sign`. Then show the user the new numbers: those are stored. It counts for the whole report; if they change their mind, pass the other sign. In `fixes`, write numbers with the decimal sign of the report. Never decide it yourself.
- If `why` says that a row above or below may belong to the name, ask the user for the full name on the check page and pass it in `fixes`; otherwise only half of the name is saved.
- Save with `ref` and `confirm=true` after their yes. Put a line in `checked` only if the user compared it with the report; pass corrections in `fixes`, and lines the user doesn't want in `skip`. A corrected line that is still `check` needs its number in `checked` too, once the user compared all of it.
- Your reading counts only before you see the Mac's. Once lines were listed, never send new `rows`: ask the user.
- You can't take a report out again. With `ref` and `remove=true` you get `user_command`, which the user types themselves, as for an allergy. `read_from` on a result names the report it came from.

## Allergies and past operations

- Record with `caduceus_capture op=allergy name=<substance>` (add `allergy_type`, `allergen`, `reaction` when given) or `op=procedure name=<operation>` (add `body_site`). Use the user's words, show the preview, and set `confirm=true` only after they agree.
- `date` can be a year or a month. Add `approximate=true` for a rough date, and leave it out when they don't know. Never guess one.
- To correct an entry the user added, pass its `ref` with the new fields. The earlier version stays in the entry (`earlier_versions` when you fetch it by `ref`), and `undo=true` with the `ref` puts it back, with the same preview and yes.
- You can't remove an entry. With `ref` and `remove=true` you get `user_command`: show the user the entry, and if they want it gone, they type that command themselves; it shows the entry and a code, and they confirm with the code. Never send such a command or a code yourself, in any way. Say that removing can't be undone. Imported entries can't be changed here.
- "No known allergies" is a statement with a date, not an allergy, and not a promise that there are none.
- Never judge whether a medicine is safe with an allergy. State both recorded facts and suggest their prescriber or pharmacist.

## Example: "Why isn't my Ozempic working?"

1. Call `caduceus_trend op=compare metric=weight drug=semaglutide`. Say what changed after the start date: the before and after means, and the weekly change in the first and second half of the after window. A smaller second-half slope is a plateau. Call it a pattern, not a cause.
2. Call `caduceus_trend op=labs lab=HbA1c` if they have records.
3. Call `caduceus_genome op=pgx drug=Ozempic`. For each entry, give the gene, their genotype, the status, the finding with its effect size and unit, the evidence level and the citation.
4. Optionally call `caduceus_search query="semaglutide GLP1R"` for research items the watch has found.
5. Put these together in a few sentences.
   - Lead with the strongest data. That is usually their own trend, not their genes.
   - Say that the genetic effects are modest and that the evidence is mixed where the tools say so.
6. End with the advice line from rule 6.

A comparison such as "Would Mounjaro be different?" works the same way: call `op=pgx` for each drug. Report only the differences the entries show.

## Example: "Am I losing muscle on Ozempic?"

1. Call `caduceus_trend op=compare` with `metric=lean_mass` and with `metric=weight`, both with the drug and the same `after_days`, so the two windows cover the same days. Give the lean mass change and the weight change with units and dates. Give the lean share of the loss (lean change divided by weight change) only when weight fell in that window; otherwise give the two changes on their own.
2. Call `op=compare metric=protein` if a food log is recorded: the average grams per logged day before and after the start, with the number of logged days in each window (`n_days`).
3. Say these are their own measurements, a pattern and not a cause. Home scales estimate lean mass, so small changes are uncertain.
4. Do not prescribe protein targets, diets or exercise. End with the advice line from rule 6, adding that a dietitian can help too.

## Answer layout for medication questions

Keep the key lines short enough to fit on one phone screen, then add detail below only if the user asks:

```
Your data: <one line from their own trend or labs, with numbers, units and dates>
GENE rsID <genotype>: <effect direction, size and unit> (<first author> <year>, <journal>)
GENE rsID <genotype>: … one line per relevant marker; say "not assessed" plainly
<one line on how much the genes matter: for research entries, "Most of the variation is non-genetic: dose, time on the drug, diet and adherence matter more"; for a CPIC entry, "A clinical guideline covers this gene and drug; ask your prescriber what it means for you">
Talk to your prescriber before changing anything.
```

Never drop the last two lines to save space.

After an update, if `op=settings` shows `clinical_replay.needed`, offer `caduceus_capture op=replay`: "Re-reads stored files locally; returns counts".
