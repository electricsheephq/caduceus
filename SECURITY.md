# Security and data handling

Please report vulnerabilities privately: [open a security advisory](https://github.com/electricsheephq/caduceus/security/advisories/new).
Do not put security problems, or any health data, in public issues.

We aim to acknowledge reports within 3 business days and to share a decision or fix plan within 14 days.

## Security report scope

- Results shown that the privacy settings should hide (a category the user hid, or a sensitive category that is still locked at the `standard` level).
- Any vault data leaving the machine other than as disclosed below, and genotypes in particular.
- An imported file that escapes the plugin's limits. That covers zip path traversal, XML entity expansion, inflate or object-count bombs, script execution, and markup injected into a rebuilt report or brief.
- One Hermes profile's vault readable from another.
- A path the user supplies that reads a file Hermes refuses to read.
- Credentials or secrets exposed through the plugin.

## Out of scope

- Hermes core bugs: report them to [Hermes Agent upstream](https://github.com/NousResearch/hermes-agent/security).
- How your model provider handles conversation content. Tool results are part of the conversation (see the disclosure).
- The accuracy of third-party annotations (SNPedia text in your own Promethease report, CPIC guidance, published research). Report these as ordinary bugs if Caduceus misstates them.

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

The same disclosure appears in the README and the manifest.

## Boundaries

**Storage**
- Everything lives in the profile's `plugin-data/caduceus/` directory:
  - `vault.db`: genome, records, research and the search index;
  - `samples.db`: health samples from Apple Health export, Conduit, EVA01 Connect, Health Auto Export and Oura, plus the Oura documents;
  - `sources/`: one copy of each imported file, by SHA-256, never overwritten;
  - `reports/`: rebuilt variant reports and health briefs; with `lab_reports` on, also a copy of each lab report that was read,
    the pictures of its pages and its check page, with whatever the report shows, such as name and date of birth. They stay,
    also if nothing was saved, until you take the report out with `/caduceus remove` or use `/caduceus erase`;
  - `demo-files/`: the synthetic demo persona's files, if you ran `/caduceus demo`;
  - `oura/token.json`: the per-profile Oura tokens (mode `0600` in a `0700` folder), written with an atomic replace.
- Oura refresh tokens are single-use. Caduceus locks `oura/token.lock`, re-reads the token before refreshing and
  saves the reply before releasing the lock. The client secret comes from the `OURA_CLIENT_SECRET` secret, read
  through Hermes's profile-scoped secret reader, or from the macOS Keychain item named in the `oura_keychain_service`
  setting. It is sent only to Oura's token endpoint. Keep it out of plugin config and chat.
- `/caduceus oura disconnect` deletes `oura/token.json` and `oura/token.lock`. Synced documents stay in the vault.
  `/caduceus erase confirm <code>` deletes both the Oura folder and the stored data. To revoke Oura's access grant, remove
  the app in your Oura account settings. Both commands leave environment and Keychain credentials in place.
- **Lab reports and your agent's own tools:** an agent that can open files can open a report itself, and its model's provider then sees the page. With `vault_hint` on, a note tells it not to, if your message is recognizably about health ("my lab report", not only a file's name); that is an instruction, not a lock.
- **Lab reports, with `lab_reports: both`:** the provider of the model that looks at pictures gets the whole picture of every scanned or
  photographed page: name, date of birth, and also subjects you have hidden in Caduceus. With `mac` it gets only the lines that were
  read and the file's name. With `off`, the default, nothing is read.
- **Deleting is up to you.** Caduceus gives the agent no tool that removes an allergy or operation you added, a lab report, or the vault.
  `/caduceus remove <entry>` and `/caduceus erase` first show what would go, with a random code. Only
  `… confirm <code>` deletes, once and within 10 minutes. A single entry must also be unchanged since; erasing always takes everything. The code comes only
  from the preview.
  - **The limit:** an agent that may use a shell, edit files or control the screen can read the code or change `vault.db` directly. Caduceus can't
    prevent that; Hermes's own approval settings can help.
  - An imported file can take back an entry that came from an imported file, as the hospital's correction. It never touches
    entries you added.
  - A corrected allergy or operation keeps its earlier versions inside the entry; they go when you remove it. After a changed
    dose, the audit trail keeps the old one.
  - The agent can leave single lines of a saved lab report out (`skip`) and bring them back (`checked`); the kept report stays.
  - The agent can replace or clear an answer it remembered with `op=consent`, and a second brief of the same day replaces the
    first. Neither changes what is shown or hidden, or a record.
- `/caduceus erase` lists what would be deleted. `/caduceus erase confirm <code>` deletes those files and folders, and nothing else in the directory. It refuses while an import, the reading of a lab report, the demo, a research watch, a summary rebuild or another Caduceus request is running in the same Hermes process. Requests that arrive during an erase wait until it finishes. No tool of Caduceus can erase. Plugin settings stay.
- Nothing is encrypted at rest. Encrypted levels are not built yet, and no release is scheduled for them. Protect the profile directory as you would the original files.

**Reading files**
- The plugin reads a file only when `caduceus_capture op=import` or `op=lab_report` names its absolute path.
- The Health Auto Export sync reads only from the MCP server named in the `hae_mcp_server` setting, and only after the operator adds that name to `plugins.entries.caduceus.mcp_allowlist`. It calls the server through Hermes (`ctx.call_mcp`), so Caduceus never handles the server's token.
- That path goes through Hermes' own read guard (`agent.file_safety`) before it is opened.
- Importers read only the stored copy.
- Tool descriptions and skills tell the agent never to open these files itself.

**Untrusted input**
- Every imported file is treated as hostile.
  - Health Auto Export payloads, from files or the sync, are hostile too: size caps apply, unknown metrics are ignored, and workout routes, heart-rate series and metadata are never stored.
  - Zip members are streamed, never extracted, and odd member names are refused.
  - Decompressed bytes, line length, decoded objects and the compression ratio are all capped while streaming.
  - XML with entity declarations is refused before parsing.
  - The Promethease report's scripts are never run. Its data is decoded from the page text.
- Rebuilt reports and briefs:
  - escape every string;
  - embed their data in an inert `application/json` block;
  - load nothing from the network.

**Privacy policy**
- Every tool result is filtered through `core/policy.allowed`. Withheld items are counted and never described.
- Unknown categories, and malformed settings, fail closed.
- The agent can read the privacy settings but cannot change them. Only the user's `/caduceus privacy|hide|show|unlock|lock` commands, or the config file, write them.

**Network**
- Caduceus's own code uses the network only for the research watch. The Health Auto Export sync asks Hermes's MCP client to call the server the operator allowed; the HAE Mac app serves it on the same machine. The research watch:
  - HTTPS only;
  - a fixed host allowlist (`www.ebi.ac.uk`, `eutils.ncbi.nlm.nih.gov`, `www.ncbi.nlm.nih.gov`, `api.cpicpgx.org`);
  - redirects refused;
  - timeouts, retries and a response-size cap;
  - NCBI requests rate-limited.
- Query terms come from the knowledge pack (its watch list, and the genes and markers it links to the user's medications), the user's medication names with their brand names, their chosen topics, and article IDs that LitVar2 returns. They never come from genotypes: two users with the same medications send the same requests. Matches to the user's genotypes are computed locally.

**Writes and health statements**
- Medication records need the user's confirmation: the tool returns a preview, and writes only on `confirm=true`.
- Results are framed as information with limits, never as instructions to start, stop or dose a medication.
