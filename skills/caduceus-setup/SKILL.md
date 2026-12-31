---
name: caduceus-setup
description: Set up Caduceus — import DNA raw data, a Promethease report, an Apple Health export and health records, then choose privacy and research watches.
---

# Caduceus setup

Use this when the user has just installed Caduceus, asks to set it up, or wants to add their DNA, Promethease, Apple
Health or medical records. Go one step at a time, and keep each message short.

## Where each part runs

- `/caduceus …` and `/blueprint caduceus:…` are chat commands that the user types in Hermes chat. They are not shell commands.
- You work through the tools: `caduceus_capture`, `caduceus_genome`, `caduceus_trend` and `caduceus_search`.
- In a shell, the only Caduceus commands are `hermes plugins …`: install, enable and list. There is no `hermes caduceus` shell command, so never run one. For anything else, call a tool, or ask the user to type the chat command.

## 0. What to say first

In two or three sentences:
- Caduceus keeps a private vault of their health data, and it stays on their machine.
- To answer a question, your tools read only the slices it needs. Those slices reach the model they chose, like any message.
- The research watch is on by default (the `research_watch` setting turns it off). It sends only gene and topic words, the names of their recorded medications, and public marker and article IDs (never genotypes) to Europe PMC and NCBI.

Say "your vault stays on your machine", naming the vault. Never say "everything stays on your machine", "nothing is
uploaded", "nothing leaves your machine" or "nothing was sent":
the slices your tools return do reach the model, so those claims are false.

## 1. Import their files

Ask which of these they have. They don't need all of them:

| File | Where it comes from |
|---|---|
| 23andMe raw data (`.zip` or `.txt`) | Their 23andMe account settings: request a raw data download. |
| AncestryDNA raw data (`.zip`) | Their AncestryDNA settings: download DNA data. |
| MyHeritage raw data (`.zip` or `.csv`) | MyHeritage DNA settings: download raw DNA data. |
| FamilyTreeDNA Family Finder raw data (`.csv.gz`) | FamilyTreeDNA → Family Finder → download raw data (the build 37 file). |
| Living DNA raw data (`.zip` or `.txt`) | Living DNA settings: download raw data. |
| Promethease report (`.zip` or `.html`) | The report file they downloaded from Promethease. |
| Apple Health export (`export.zip`) | iPhone Health app → their picture → Export All Health Data, then AirDrop or save it to this machine. If Health Records is connected, the export includes their clinical records. |
| Lab report as PDF, scan or photo | Their lab's portal, or a photo of the paper. See "Lab reports" below: off until they switch it on. |
| Health records as FHIR JSON | Patient portals that offer a FHIR or "download my record" export. |

**No files yet?** They can try Caduceus with an invented demo person: they type `/caduceus demo`, wait about a minute,
then ask "Why isn't my Ozempic working?". The demo only loads into an empty vault, so it never mixes with their own
data. Say it is not a real person.

For each file:
1. **Get its absolute path on this machine.**
   - When they attach a file, use the local path from the attachment note.
   - On Telegram, files over 20 MB cannot be sent: ask them to put the file on this machine and give you its path.
   - **Never open, read, quote or summarise the file yourself, even when it is attached.** It is their DNA and medical data.
2. **Call `caduceus_capture` with `op=import` and `path=<absolute path>`.** Caduceus copies the file into its vault and imports it. A large import keeps running in the background. If the result says `running`, check with `op=status` and an `import_run_id` (or with no id) until it finishes.
3. **Report the counts it returns in one line.** For example: "960k genotypes from your 23andMe v3 file" or "25k variant report records".
   - **If it says `skipped`, it was already imported.**
   - **If it says `failed`, show the error and stop on that file.**

### Lab reports as PDF, scan or photo

This is off until the user switches it on with the plugin setting `lab_reports`. Never change it yourself. Offer it if they
have such reports, and say both sides in plain words before they choose:
- **`both` (recommended):** this Mac and your model read a scan or photo separately, so misreads stand out and the user has
  fewer lines to check. The provider of the model that looks at pictures sees the whole page, with name, date of birth and subjects the user has hidden.
- **`mac`:** only this Mac sees the picture, and the user checks every line that was read from a picture. This is the choice if the page
  must not leave the Mac as a picture. You still get the lines that were read and the file's name; if a name is printed
  in the row of a result, it can be in there.

This is made for a Mac. On another computer `mac` does not work, and with `both` only your model reads, photos but no
PDFs, and the user checks every line: say so, and don't promise fewer checks.

With `mac`, ask the user to write a few words first and then the file's path. A photo sent in the chat has already reached your
model, and Hermes also attaches a picture if the message starts with its path.

This Mac reads pages with text in them alone, also a scan whose scanner added a text layer, and you get the lines. With `both`, your model also sees every page that is only a
picture or is turned, also inside a PDF. Import a report with `caduceus_capture op=lab_report path=<absolute path>`, not with
`op=import`; `caduceus-guide` has the steps. Never open the report yourself. The only exception is a picture that
`op=lab_report` asks you to look at. The check page is for the user, so never open that yourself either. Nothing is saved before the user has seen the lines and said yes.

### Health Auto Export

- **JSON export:** in HAE, export metrics as JSON using Manual Export, or an automation that saves JSON files to a
  folder. Import that file with `caduceus_capture op=import`.
- **Live sync:** if the HAE app's MCP server is running and configured in Hermes, the operator adds its server name
  to `plugins.entries.caduceus.mcp_allowlist` in `config.yaml`. If that name is not `health-auto-export`, also set
  the Caduceus setting `hae_mcp_server` to the same name: the allowlist grants access, the setting picks the server.
  Then call `caduceus_capture op=sync source=hae`;
  `/blueprint caduceus:hae-sync` keeps it current.
- `.hae` AutoSync files are HAE's private format and cannot be imported.

### Conduit

If `caduceus_capture op=settings` shows `health_sources.conduit.available`, offer a sync. Ask the user to turn on
Health sharing in Conduit's iPhone app and let it sync to this Hermes profile. Then call
`caduceus_capture op=sync source=conduit` in the main conversation and report the counts.
The default sync uses Conduit when it has shared health data and Health Auto Export otherwise.

### EVA01 Connect

If `caduceus_capture op=settings` shows `health_sources.eva01.available`, offer a sync. Ask the user to let the EVA01
Connect iPhone app sync to this Hermes profile. Then call `caduceus_capture op=sync source=eva01` in the main
conversation and report the counts. EVA01 syncs only in the main conversation, so don't add `eva01` to
`sync_sources` for a schedule: a scheduled sync would fail every day.

### Your own phone app

If the user wants to connect another app or gadget, walk through these steps one at a time and check each result
before the next. Never ask the user to paste health data into the conversation.
1. The app's Hermes plugin is installed in this profile and linked to it (its own setup). Installing the
   hermes-gadget SDK alone connects nothing.
2. The plugin answers only the conversation the user authorized; scheduled reads need their separate OK.
3. The phone or gadget has uploaded once.
4. The user lists it in `config.yaml` under `phone_apps` as `plugin:tool:Label` (the tool name ends in `_health`);
   `op=settings` can't change this list. The plugin must declare that tool (docs/phone-app-contract.md).
5. Call `caduceus_capture op=sync source=phone` in the authorized conversation and report the counts per app. If a
   check fails, read the message to the user as it is: Caduceus called nothing else for that app, and any data it
   read before the failure stays stored.

Caduceus never syncs by itself unless the user switched on `refresh_after_hours` (sync when I ask): new Health Auto Export, Conduit, EVA01 and Oura data arrives only when `caduceus_capture op=sync` runs, or from a schedule the user creates. EVA01 is the exception: it syncs only in the main conversation, never from a schedule. Before a morning summary or check-in, sync first. With `refresh_after_hours` on, questions about recent days sync by themselves: read the answer's `notes` and tell the user when data is old, a sync failed, or the phone or ring hasn't sent new readings yet.

### Oura Ring

Offer `/caduceus oura connect` if the user wants to link a ring. They need an Oura developer app with the redirect
`http://localhost:8765/callback`, a client ID (the `oura_client_id` setting, the `OURA_CLIENT_ID` secret in Hermes or
a macOS Keychain item), and a client secret as the `OURA_CLIENT_SECRET` secret in Hermes or in the macOS Keychain. After they approve access in their browser, use `caduceus_capture op=sync source=oura` and report
the counts. Check `health_sources.oura` in settings for connection and sync status.

Oura can supply daily scores and bedtime guidance, heart rate and HRV, sessions, workouts, tags, ring details
and profile fields. Run `/caduceus oura connect` again to approve new permissions. In `caduceus_trend`,
use `op=metrics` to see numeric series and their units, `op=scores` for the day, `op=tags` for events or
a tagged-day comparison, and `op=oura` to read collection fields.

## 2. Their medications

Ask which medications they take and roughly when each started. These dates let Caduceus compare trends before and after.

For each one:
1. Call `caduceus_capture` with `op=medication`, `drug`, `event=start`, `date` (ISO) and `dose` if known.
2. Show the user the preview it returns.
3. Only after they agree, call it again with `confirm=true`. Never set `confirm=true` on your own.

Then ask about allergies or intolerances and past operations. Record each with `op=allergy` or `op=procedure` and `name`, with the same preview and yes. A year is enough for `date`; leave it out when they don't know.

## 3. Privacy

Explain the two levels in plain words:
- **open** (the default): everything they imported can be shown.
- **standard**: hides results in categories people often prefer not to know until they choose to. These are Alzheimer's risk (APOE), hereditary cancer risk, carrier status, mental health and reproductive health. Each can be unlocked one at a time.

The user changes these themselves; you cannot. They type:
- `/caduceus privacy standard` (or `open`)
- `/caduceus hide <category>` or `/caduceus show <category>`
- `/caduceus unlock <category>` or `/caduceus lock <category>`

`/caduceus help` lists the categories. Some users want to decide before they see anything, so offer this before the first results.

## 4. Research watch and daily check

Offer, and explain what each costs:
- **Research watch:** `/blueprint caduceus:research-watch` sends a digest of new studies and ClinVar changes about their genes and medications (weekly by default). The first run shows 3 studies, led by any on their own gene–drug pairs (for example GLP1R and semaglutide). After that it reports only new ones, and stays silent when there is nothing new.
- **Topics:** to add topics such as "APOE" or "GLP-1 receptor agonists", they set `research_topics` in the Caduceus settings, or you can pass `topics` to a one-off `op=watch_run`.
- **Daily check:** `/blueprint caduceus:daily-check` checks their Apple Health trends once a day and messages them only when something is outside its threshold. It costs one model call a day.

## 5. Finish

Call `caduceus_genome op=summary` and `caduceus_capture op=settings`, then tell them in a few lines:
- what is in the vault;
- their privacy level;
- that they can now ask questions such as "Why isn't my Ozempic working?" or "What do my genes say about statins?";
- that `caduceus_genome op=report` rebuilds their variant report as a local page;
- that `caduceus_capture op=brief` writes a one-page health brief with charts to bring to a doctor.

