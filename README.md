# Caduceus: Personalized Health & DNA AI

![Caduceus: Personalized Health & DNA AI](docs/media/banner.jpg)

Health answers that cite your own DNA, Apple Health and records, plus new research, from a vault on your machine.

▶ **[Watch the demo on X](https://x.com/ElectricSheepIO/status/2120162156058407228)**

https://github.com/user-attachments/assets/3a4fc6dc-913e-4c0b-8b0d-a36032022330

[![Latest release](https://img.shields.io/github/v/release/electricsheephq/caduceus)](https://github.com/electricsheephq/caduceus/releases/latest)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Hermes 0.23.0 or newer](https://img.shields.io/badge/Hermes-%E2%89%A5%200.23.0-6f42c1)](https://github.com/NousResearch/hermes-agent)
[![CI](https://github.com/electricsheephq/caduceus/actions/workflows/ci.yml/badge.svg)](https://github.com/electricsheephq/caduceus/actions/workflows/ci.yml)

> Information with limits, not medical advice. Caduceus never tells you to start, stop or change a medication.

## Install

```bash
hermes plugins install electricsheephq/caduceus --enable
```

It needs Hermes Agent 0.23.0 or newer and nothing else: no API keys, no extra packages. Restart Hermes, then try the
demo below. To use your own files, tell your agent **"set up Caduceus"**. The setup skill takes you through:
1. importing your files;
2. recording your medications;
3. choosing a privacy level;
4. turning on the research watch.

Once your files are in, ask **"walk me through my results"**. The session skill goes one area at a time, asks
before it shows any sensitive result, and ends with a brief for your clinician.

Caduceus is also in the Hermes plugin catalog. Installing it by name (`hermes plugins install caduceus --enable`) needs a
Hermes that can read the current catalog ([hermes-agent#151856](https://github.com/NousResearch/hermes-agent/issues/151856));
the line above always works. Without `--enable`, Hermes installs the plugin switched off; `hermes plugins enable caduceus`
turns it on.

### Where each part runs

| Where | What you use |
|---|---|
| Hermes chat (CLI or Desktop; messaging apps are not tested yet) | The commands you type: `/caduceus help`, `/caduceus demo`, `/caduceus privacy …`, `/caduceus erase`, and the watches `/blueprint caduceus:research-watch` and `/blueprint caduceus:daily-check` |
| Your agent | The tools `caduceus_capture`, `caduceus_genome`, `caduceus_trend` and `caduceus_search`. Ask in plain words and the agent calls them |
| A shell | For Caduceus, only the `hermes plugins …` commands: install, enable and list (for example `hermes plugins install electricsheephq/caduceus --enable`). There is no `hermes caduceus` shell command |

## Try it

1. Install with the line above and restart Hermes.
2. Type `/caduceus demo`. Caduceus writes three files for an invented person and imports them in about a minute:
   - a DNA raw-data file;
   - a variant report;
   - an Apple Health export with health records.

   The demo loads only into an empty vault, so it never mixes with your own data.
3. Ask *"Why isn't my Ozempic working?"*. One answer comes back, and each part names its source:
   - **Apple Health:** weight fell about 0.3 kg a week for three months after the recorded semaglutide start, then levelled off.
   - **Health records:** HbA1c went from 8.4% to 7.8%, still above the reference range.
   - **Genome:** one marker linked to how people respond to this kind of drug is flagged. Its evidence is small and mixed: one 2023 study found an effect, and a 2026 study found none. The answer also cites a 2026 *Nature* study on genetics and weight loss with this drug class.
   - **Next step:** bring these numbers to the prescriber.

   Then try *"Would Mounjaro be different for me?"* and *"Am I losing muscle on Ozempic?"*.
4. When you are done, `/caduceus erase` shows what would be deleted and a code. `/caduceus erase confirm <code>` then deletes everything Caduceus stored on this machine, the demo included.

## What you get

Caduceus brings these into one SQLite vault on your own machine:
- your 23andMe, AncestryDNA, MyHeritage, FamilyTreeDNA or Living DNA raw data;
- your Promethease report;
- your Apple Health export;
- your US health records.

What that gives you:
- **One answer from all your data:** your genotype, your weight curve, your lab results and published research, each cited.
- **A GLP-1 companion:** lean mass, protein and waist from Apple Health sit beside your weight, so "Am I losing muscle on Ozempic?" gets your own numbers before and after the start date.
- **Your vault stays on your machine:** search, imports and reports run locally. The agent reads only the slices a question needs.
- **Your variant report, rebuilt offline:** your Promethease report becomes a self-contained page in Caduceus' own design. Caduceus also writes a one-page health brief with charts to bring to your doctor.
- **It keeps watching new research about your genes and medications:** studies on your own gene–drug pairs come first, and a digest arrives only when something new appears.

| Your variant report, rebuilt offline | A one-page brief for your doctor |
|---|---|
| ![The rebuilt variant report: record counts, then summaries by magnitude, drug response, good news and what is worth a closer look](docs/media/screenshot-variant-report.png) | ![The health brief: medications, then the weekly weight average with the Ozempic start marked and the plateau after it](docs/media/screenshot-health-brief.png) |

*The screenshots use the synthetic demo persona, not a real person's data.*

## How it compares

| | Stock Hermes (attached files and memory) | Caduceus |
|---|---|---|
| A DNA raw-data file (600,000 lines or more) | Too big to read whole; the agent sees slices of raw text | Imported once; any marker is looked up in milliseconds |
| An Apple Health export | Too big to read whole | Daily trends with units and coverage gaps |
| Where your data lives | Chat attachments and memory notes | One SQLite vault on your machine |
| Gene–drug checks | The model's general knowledge | CPIC guidance plus GLP-1 research, each cited with its evidence level |
| Before and after a medication start | No | A trend comparison around the start date |
| New research | No | A research watch on your own gene–drug pairs |

Other health plugins in the Hermes catalog read Apple Health, records or medications. When Caduceus launched in November
2026, none of them read DNA raw data or watched research.

## What it reads

| File | How to get it |
|---|---|
| 23andMe raw data (v3, v4, v5), `.zip` or `.txt` | Request your raw data download in your 23andMe settings |
| AncestryDNA raw data, `.zip` | Download your DNA data in your AncestryDNA settings |
| MyHeritage raw data, `.zip` or `.csv` | Download your raw DNA data in your MyHeritage DNA settings |
| FamilyTreeDNA Family Finder raw data, `.csv.gz` | Family Finder → download raw data (the build 37 file) |
| Living DNA raw data, `.zip` or `.txt` | Download your raw data in your Living DNA settings |
| Promethease report, `.zip` or `.html` | The report file you downloaded from Promethease |
| Apple Health export: the `.zip` from an iPhone in any language, or the export XML inside it | iPhone Health app → your picture → Export All Health Data. With Health Records connected, the zip includes your clinical records |
| Health Auto Export JSON (or a zip of JSON exports) | In Health Auto Export, use Manual Export or an automation that saves metrics as JSON |
| FHIR R4 JSON (labs, conditions, medications, allergies, procedures, reports and documents) | A patient portal's FHIR or "download my record" export |

Give your agent the file's path, and Caduceus copies the file into its vault and imports it.
- The agent is told never to open these files itself.
- Big imports keep running in the background, and re-importing a file does nothing.
- An interrupted import resumes where it stopped.
- A FHIR condition that gives only the date it was recorded is kept, with its onset unknown. Results without a code
  are told apart by name.
- Diagnostic reports, documents and notes are stored and searchable; imaging studies are kept as metadata. Text
  attachments sent inline are read locally; PDFs and images are only listed, and attachment links are never followed.
- **Lab reports as PDF, scan or photo** (off by default): set `lab_reports` to `both` (recommended) or `mac` and give your agent the file's path.
  This Mac reads the report without a connection, and your agent gets the lines it found, as with any other answer. With `both`,
  your agent's model looks at scans and photos too, so you have to check fewer lines yourself, and the provider of the model
  that looks at pictures sees the whole page, with name, date of birth and subjects you have hidden. Choose `mac` if the page must not leave your Mac as
  a picture: your agent then gets only the lines that were read (a name printed in such a line too) and the file's name, and you check every line that was read from a
  picture. A photo that you send in the chat reaches the provider in any case. With `mac`, write a few words first and then the
  path, because Hermes attaches a picture if the message starts with its path. This is made for a Mac: on another computer
  `mac` does not work, and with `both` only the model reads, photos but no PDFs, and you check every line against your photo. You see a page that shows the report in full
  and each line beside what was read. Look at the whole page first: "read" doesn't mean right; doubtful lines are marked, and nothing is saved before you say yes. To take a report out again, type `/caduceus remove`
  with the name your agent gives you.
- Allergies, intolerances and past operations come from your records, or tell your agent ("I'm allergic to penicillin",
  "I had a hernia repair in 2019"): it shows you the entry first, a rough date is fine, and you can have it corrected. A
  correction keeps the earlier version. Removing an entry you added is up to you: your agent names the command, such as
  `/caduceus remove allergy:3`, you type it, and it shows the entry and a code to confirm with. "No known allergies" in a record is kept as that statement and its date, never as an allergy. The health
  brief lists both near the top and says plainly when none are recorded.
- After an update, `caduceus_capture op=settings` says when stored clinical files hold records an earlier version skipped, merged
  or ignored. `caduceus_capture op=replay` re-reads them locally and adds only what is missing, never changing a stored
  record; it refuses, writing nothing, when the history can't be rebuilt exactly. Importing the same file again does nothing; if
  replay refuses, download a fresh export and import that.
- A vault holds one person. A second DNA file is compared with the first on shared markers, and if it looks like a
  different person, you are told, and answers carry a warning. Keep each person in their own Hermes profile.

**Caduceus never syncs by itself, unless you switch on "sync when I ask".** Live-sync data (Health Auto Export's MCP server, Conduit, EVA01 Connect and Oura)
arrives only when you or your agent call `caduceus_capture op=sync`, or from a schedule you create (EVA01 Connect only
from the main conversation, never a schedule); exported files arrive with `caduceus_capture op=import`. Answers read what is already stored, so ask for a sync before a morning summary or check-in.

**Sync when I ask** (off by default): set `refresh_after_hours`, for example to 3. A question about recent days (sleep,
steps, heart rate and other trends, the daily check, the brief, the session plan) then first syncs each source
whose last good sync is older than that.
- **What it reads:** Oura, Conduit, Health Auto Export and, in the main conversation, EVA01 Connect, once you have
  synced them yourself. If `sync_sources` doesn't contain `auto`, only the sources it lists are synced; for the others
  the answer still says how old the data is. Listed phone apps are not included.
- **How long you wait:** at most about 10 seconds. After that the answer comes from the stored data, says per source how
  old it is, and the sync finishes in the background.
- **When there is nothing new:** the answer tells a failed sync apart from a source that has nothing for today yet, for
  example because the phone hasn't sent it. Either way, a question about 15 minutes later tries again.
- **When the phone went quiet:** a sync can work and still bring old data. If a phone on EVA01 Connect last sent health data
  longer ago than your setting, the answer says when that was. The other sources don't give Caduceus a time it can use.
- **Never** for DNA, labs, records or a time long past, and never on a timer of its own. A schedule you created counts
  as asking: the daily check then syncs first too.
- **Where the data goes:** nowhere new. It is the same sync as `op=sync`, into the vault on your machine.

### Health Auto Export

For a **JSON export**, use Manual Export in Health Auto Export (HAE), or an automation that saves JSON files to a
folder, then import the file with `caduceus_capture op=import`. `.hae` AutoSync files are HAE's private format and
cannot be imported.

For **live sync**, run the HAE app's MCP server and configure it in Hermes. The operator allows its server name in
`config.yaml` (use your configured name if different):

```yaml
plugins:
  entries:
    caduceus:
      mcp_allowlist: [health-auto-export]
```

Then call `caduceus_capture op=sync source=hae`. `/blueprint caduceus:hae-sync` uses your configured health sources daily and stays silent unless a
sync fails, including one that failed in the background after its call returned. The `hae_mcp_server` setting
defaults to `health-auto-export`. If your server has another name, put that name in the allowlist and set
`hae_mcp_server` to it too: the allowlist grants access, and the setting picks the server. `hae_backfill_days`
defaults to 90 for the first sync, and a first sync that fails or is interrupted keeps that start for the next try.
Later syncs start two days before the last day read in full. A day whose reply was too large is read again by the
next sync. A sync in which no reply could be read fails and says so, and the next one reads those days again. If only some
replies could not be read, later syncs ask for those days up to three more times, then say once that they are missing.
If one kind of data was never readable, those days are asked for again as soon as it is. A
sync whose replies were all empty does not count its days as read. When
the server answers with an error, Caduceus reports a fixed message and never passes on the server's own text.
The sync asks for whole days in the phone's own time zone. If no entry of one kind (health metrics, sleep or
workouts) can be read, the sync fails, says which kind, and the next one reads those days again.
If a file holds a night's sleep summary and that night's stages from the same source, the summary is used, so the
night counts once. On its first and last day a file replaces only the time it covers, so a morning and an evening export
add up. An older file never replaces data that goes later in the day; the import then says which days it kept.

### Conduit

Install the `conduit_push` plugin in the same Hermes profile. Turn on Health sharing in the Conduit app on your
iPhone and let it sync. In the main conversation, ask for `caduceus_capture op=sync source=conduit`. The first sync
reads 365 days by default (`conduit_backfill_days`). Later syncs read again from 62 days before the last successful sync
(or `conduit_backfill_days`, if shorter), so a day that reached Conduit late is still picked up. A first sync that finds
no values fails, and the next one reads those days again. If you delete a value on the phone, such as a weight, the next
sync removes it here too, unless Conduit sends nothing else for that day or says its reply is incomplete.
Caduceus reads the data already in Hermes, so the phone can be offline during this step.

Caduceus copies Conduit's day buckets, sleep nights and workouts into the vault. From there, Caduceus's own privacy
settings govern who can read the data. Conduit's subagent restriction applies to the sync call itself.

### EVA01 Connect

Install the `eva-pocket` plugin in the same Hermes profile and let the EVA01 Connect iPhone app sync. In the main
conversation, ask for `caduceus_capture op=sync source=eva01`. The first sync reads 365 days by default
(`eva01_backfill_days`). Later syncs read again from 62 days before the last successful sync (or `eva01_backfill_days`,
if shorter), because EVA01 Connect can upload up to 60 days of data at once. Caduceus reads the data already in Hermes,
so the phone can be offline during this step. EVA01 uses the same day buckets, sleep nights and workouts as Conduit;
trends rank it after Apple Health and Conduit. `sync_sources: ["auto"]` does not include it.

EVA01 Connect shares health data only with the main conversation, so a scheduled sync (the Health sync
blueprint or another cron job) can't read it. Ask for `op=sync source=eva01` in the main conversation, for
example at the start of a morning summary.

Caduceus copies EVA01's data into the vault. From there, Caduceus's own privacy settings govern who can read it.
EVA01 Connect's main-conversation restriction applies to the sync call itself.

### Connect your own phone app

Any phone app or gadget can feed Caduceus if it keeps its health data in your Hermes profile and offers it through one
Hermes tool that follows the [phone-app contract](docs/phone-app-contract.md). EVA01 Connect works this way. The public
[hermes-gadget SDK](https://github.com/electricsheephq/hermes-gadget-sdk) can host your plugin scaffold; your tool
follows the contract and declares itself to Caduceus. Your app can be a gadget or a phone app (for example a
TestFlight build).

1. **Install the app's Hermes plugin** in the same profile as Caduceus. Installing the SDK alone doesn't connect
   anything: follow the plugin's own setup to link it to this profile.
2. **Authorize your conversation.** The plugin decides who may read the data; it should answer only the conversation
   you chose (and, if you want scheduled syncs, only with your separate OK).
3. **Let the phone upload.** Open the app and let it sync to Hermes once.
4. **List the app for Caduceus** in `config.yaml` (Caduceus's settings tool won't add it); the tool name must end in
   `_health`:
   ```yaml
   plugins:
     entries:
       caduceus:
         settings:
           phone_apps:
             - "my-gadget:my_health:My Ring"
   ```
   The app's plugin must also declare that tool to Caduceus (the contract shows how); Caduceus calls nothing else.
5. **Sync once** in the authorized conversation: `caduceus_capture op=sync source=phone`. The first sync reads 365
   days (`phone_backfill_days`). Check the counts it reports.

Before you connect an app, check:
- it keeps your health data in your own Hermes profile and sends nothing elsewhere;
- it answers only the conversation you authorized, never a subagent;
- you know what it collects and how to delete it;
- Caduceus then keeps a copy in its vault on this machine, under Caduceus's own privacy settings, and anything the
  agent reads can enter the conversation and reach your model provider.

### Oura Ring

Register an app in the [Oura developer portal](https://developer.ouraring.com/) with the redirect URI
`http://localhost:8765/callback`. Give Caduceus the client ID in the `oura_client_id` setting, as the `OURA_CLIENT_ID`
secret in Hermes (the profile's `.env`), or in the macOS Keychain under the service named in the
`oura_client_id_keychain_service` setting (default `OURA_CLIENT_ID`). Put the client secret in Hermes as the
`OURA_CLIENT_SECRET` secret, or in the macOS Keychain under the service named in the `oura_keychain_service` setting
(default `OURA_CLIENT_SECRET`). Caduceus reads the `OURA_CLIENT_ID` and `OURA_CLIENT_SECRET` secrets through Hermes's
profile-scoped secret reader and Keychain items directly, and sends the client secret only to Oura's token endpoint.
Keychain items belong to your macOS account, not to a Hermes profile: if
several profiles on one Mac use Oura, give each its own service names in these settings. Run
`/caduceus oura connect`, then open the link and approve access. Check the connection with `/caduceus oura status`.
If Hermes runs on another machine and the callback page doesn't load, copy the full address and run
`/caduceus oura finish <address>`.

Ask for `caduceus_capture op=sync source=oura` to sync Oura on its own. The first sync reads 365 days by default
(`oura_backfill_days`). Later syncs start 14 days before the last synced day. The API requires an active Oura membership. Use `caduceus_trend op=scores` for up to 31 days
of scores and contributors, and `op=series` for a metric over time. [Oura fields](docs/oura-fields.md) lists the
collections and metrics.

The Health sync blueprint keeps its `caduceus:hae-sync` key. Auto uses Conduit when it has shared health data and
Health Auto Export otherwise, and adds Oura when connected. Set `sync_sources: [conduit, hae, oura]` to use all three.
Sync EVA01 Connect with `source=eva01` and phone apps with `source=phone`, in the conversation they're linked to. For
each trend metric and day, the default order is Apple Health export, Conduit, EVA01 Connect, phone apps, Health Auto
Export, then Oura. Sleep hours prefer Oura first. An Apple Health export stops part-way through its last day. Where it
ranks best on that day, steps, energy, protein and sleep take the largest total of any source. To change a metric's order, add a
`source_preference` entry such as `steps:conduit,apple,hae,oura`.
After a newer Apple Health export, each day and metric answers with that export; days it has nothing for keep the older one's.

## Tools

| Tool | What it does |
|---|---|
| `caduceus_search` | Full-text search across your annotations, research, labs, conditions, medications, allergies, past operations, clinical reports and notes, with cited snippets; lists everything of one kind, such as your medications; fetches a report with its linked results |
| `caduceus_genome` | Your genotype at any marker, gene views (every marker Caduceus knows for the gene, its derived call first), gene–drug checks (CPIC guidance plus GLP-1 research), derived calls (APOE, CYP2C19, CYP2C9 and others), a gene–drug profile, top findings, and the rebuilt variant report |
| `caduceus_trend` | Health trends with units, coverage gaps and a calculation version. Oura daily scores and contributors, comparisons around a medication start, lab reference ranges, clinical series and a daily signal check. |
| `caduceus_capture` | Imports and their progress, medications, allergies and past operations (recorded only after you confirm), notes, phenotype notes that confirm or correct a finding, consent answers for a guided session, a one-call plan for a first session, the research watch, settings, the health brief (also for a specialty, with your questions), and recovery of records earlier versions missed |

A gene–drug result keeps three outcomes apart:
- **flag:** you carry the effect allele;
- **no flag:** it was tested and is absent;
- **not assessed:** not on your chip, or a no-call.

"Not assessed" is never reported as normal.

## Privacy

| Level | What shows |
|---|---|
| `open` (default) | Everything you imported, except categories you hide |
| `standard` | Alzheimer's risk (APOE), hereditary cancer risk, carrier status, mental health and reproductive results stay hidden until you unlock each one |

You change these yourself, with `/caduceus privacy standard`, `/caduceus hide <category>`, `/caduceus unlock <category>`
and so on (`/caduceus help` lists them), or in the plugin settings. Your agent can read the settings but cannot change
them. Hidden results are counted, never described. A marker follows its gene's category: hiding `pgx` hides the
drug-response genes' markers in gene views, lookups, gene–drug checks and the summary's gene–drug profile, and a
derived call shows only when every marker behind it can. Variant-report listings (filters, top findings, the rebuilt
report) follow each annotation's own category. Your own words (notes, phenotype notes, medication notes and doses,
report text and brief questions) are shown only when every sensitive topic they name is visible, so a note about
anxiety during pregnancy stays hidden when either topic is. A clinical report is withheld whole when anything it links
is hidden. Consent answers are remembered so a guided session asks once, but they never change what is shown.

Disclosure — imports, search and reports run locally, and the vault is never uploaded as a
whole; tool results (slices of your data) enter the conversation, so the model provider you
chose sees them; a hook adds one fixed note, holding none of your data, to the first health, medication or DNA question of each chat when the vault has data or reading lab reports is on (off with the `vault_hint` setting); the research watch (on by default, runs when you or the agent ask for it or on a schedule you
create, off with the `research_watch` setting) sends gene and topic terms, the names of medications you recorded,
and public marker and article IDs, never genotypes, to Europe PMC and NCBI; the Health Auto Export sync (off until you allow that app's MCP server for Caduceus in Hermes config, and run only when you or the agent ask for it, on a schedule you create or, if you switch on "sync when I ask", before an answer about recent days) reads Apple Health data from that server through Hermes's own MCP client and sends none of your data out; scheduled checks run model turns billed
like any message;
no telemetry. The Conduit sync reads health data the Conduit app already stored in this Hermes profile, through Conduit's own tool, and sends nothing out. The EVA01 sync reads health data the EVA01 Connect app already stored in this Hermes profile, through its own tool, and sends nothing out. The phone app sync reads health data that the apps you list in phone_apps already stored in this Hermes profile, through each app's own tool, and sends nothing out.
Oura sync is off until you run `/caduceus oura connect`. It sends your access token and date ranges to Oura's API
(api.ouraring.com) and stores the replies in your vault on this machine. It sends your Oura app's client secret only to Oura's token endpoint (on ouraring.com); the client ID, which is public, is also part of the consent link.
Includes a report-a-problem skill: the agent drafts a bug report, asks you to
check it holds no health data, and files it to this repository with `gh` only after you
approve the draft.

To delete one allergy or operation that you added, or a lab report, type `/caduceus remove <entry>`; your agent can tell you the entry's name, such as `allergy:3`. To delete everything Caduceus stored, run `/caduceus erase`: it shows what would go and a code, and `/caduceus erase confirm <code>` deletes it. Your settings stay, and so do schedules you created with `/blueprint`: the
preview names each one and what its next run will do.

Your data lives in your Hermes profile's `plugin-data/caduceus/`. It is not encrypted at rest. Encrypted and local-model privacy levels are not built yet, and no release is scheduled for them. See [SECURITY.md](SECURITY.md) for the boundaries.

## Settings

| Setting | Default | What it does |
|---|---|---|
| `privacy_level` | `open` | `open` or `standard` (see Privacy above) |
| `hidden_categories` | none | Categories never shown at any level |
| `unlocked_categories` | none | Sensitive categories you chose to see at `standard` |
| `research_watch` | on | Lets research-watch runs query Europe PMC and NCBI with gene, drug and topic terms. Genotypes are never sent |
| `research_topics` | none | Topics to watch besides your genes and medications |
| `lab_reports` | `off` | `both` (recommended) or `mac`: reads lab reports as PDF, scan or photo (see Imports above) |
| `vault_hint` | on | Adds the short fixed note to the first health question of each chat (see Accuracy and limits) |

Change them in the plugin settings, or for privacy with `/caduceus` commands.

## Where it works

| Surface | Status |
|---|---|
| Hermes CLI | Tested: imports by path, `/caduceus` commands, questions |
| Hermes Desktop | Tested with the demo: attach a file or give its path |
| Messaging apps (Telegram and others) | Not tested yet. Questions should work in any chat with your agent. Telegram caps files at 20 MB, so import big exports from the CLI or Desktop by path |

## Research watch and daily check

- **`/blueprint caduceus:research-watch`:**
  - **What it does:** a digest of new studies (Europe PMC, LitVar2) and ClinVar changes about your genes, medications and chosen topics, weekly by default.
  - **First run:** 3 studies to start with. Studies on your own gene–drug pairs come first (for example a gene you carry and a medicine you take, from the last five years), then papers that mention your markers, then general results. Each item says why it was picked.
  - **After that:** only new ones, in the same order, and nothing when there is nothing new.
  - **What it sends:** gene and topic words, the names of medications you recorded, marker IDs from the built-in knowledge pack, and article IDs. Which terms it sends depends only on your medications and topics, never on your genotypes.
  - **When it runs:** when you or your agent ask for it, or on the schedule the blueprint creates. It is on by default; the `research_watch` setting turns it off.
- **`/blueprint caduceus:daily-check`:** once a day, checks your Apple Health trends (resting heart rate, sleep, weight and the steps of full days) and messages you only when something is outside its threshold. It costs one model call a day.

## Accuracy and limits

- **Chips miss things.** Consumer DNA chips test common variants. Rare variants can be missed or miscalled: in one large study, most rare pathogenic chip calls did not confirm. Anything important needs a clinical test.
- **Some genes can't be read from chips.** CYP2D6, HLA types and copy-number changes are reported as *not assessed*. An ambiguous APOE pattern stays ambiguous.
- **Small effects, labelled evidence.** Genetic effects on drug response are usually small. Every result carries its evidence level (a CPIC guideline, or research association), its sources and its limits.
- **No medical advice.** Caduceus never tells you to start, stop or change a medication. Talk to your prescriber.
- **A reminder for every model.** The first health, medication or DNA question in each chat carries one short fixed note for the model: answer from your vault's tools, never open your DNA, health or lab report files itself, and leave medication decisions to your prescriber. It keeps smaller models from answering from general knowledge. The note holds none of your data; the `vault_hint` setting turns it off.

## Data sources and licences

The Oura OAuth design follows [ktortti/oura-mcp](https://github.com/ktortti/oura-mcp) for PKCE and locked single-use
refresh. The endpoint table follows [davidmosiah/oura-mcp](https://github.com/davidmosiah/oura-mcp). Both are MIT
licensed. Caduceus implements its own code.

- **CPIC:** gene–drug guidance data, CC0.
- **NCBI:** ClinVar, dbSNP and LitVar2 (public).
- **Europe PMC:** article metadata.
- **SNPedia:** its text (CC BY-NC-SA 3.0) appears only from your own Promethease report. Caduceus keeps it on your machine, labels it, and never ships or fetches it.

## Development

Python 3.11+, standard library only.

```bash
python -m pip install pytest
python -m pytest
```

Tests use synthetic data generated at test time and never touch the network. Module contracts are in
[docs/contracts.md](docs/contracts.md), agent guidance in [AGENTS.md](AGENTS.md), and how to contribute in
[CONTRIBUTING.md](CONTRIBUTING.md). Where Caduceus is going: [VISION.md](VISION.md) and [ROADMAP.md](ROADMAP.md).

## Troubleshooting

| Problem | What to do |
|---|---|
| `hermes plugins install caduceus` can't find it | Use `hermes plugins install electricsheephq/caduceus --enable` |
| The `caduceus_*` tools don't show up | Run `hermes plugins enable caduceus`, then restart Hermes |
| An import seems stuck | Big Apple Health exports take a few minutes and keep running in the background. Ask your agent for the import status |
| "That path cannot be read" | Caduceus refuses credential files and other profiles' secrets. Give the path of the export itself |
| `/caduceus demo` refuses to load | It loads only into an empty vault. Try it in a fresh Hermes profile |
| The agent answers without citing your data | Keep the `vault_hint` setting on, or say "use Caduceus" in your question |

## Report a bug

- **Bugs:** use the [bug form](https://github.com/electricsheephq/caduceus/issues/new?template=bug_report.yml). Your agent can draft it: ask it to "report a problem with Caduceus". Never put health data in a report; describe the problem with the demo persona's data instead.
- **Security or privacy problems:** [report them privately](https://github.com/electricsheephq/caduceus/security/advisories/new) (see [SECURITY.md](SECURITY.md)).

[Releases](https://github.com/electricsheephq/caduceus/releases) · [CHANGELOG](CHANGELOG.md) · [CONTRIBUTING](CONTRIBUTING.md) · [LICENSE](LICENSE)

## Licence

Apache-2.0. Made by [Electric Sheep](https://github.com/electricsheephq) for Hermes Agent.
