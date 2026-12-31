# Roadmap

Updated 2027-01-02, after 0.15.0.

**Status: maintenance.** Fixes (Now) continue. The Next items are paused and have no release date. 0.5.0 added the Oura Ring and Conduit sources at the owner's request, 0.7.0 added every Oura data point on 0.5.1's unchanged sync, 0.8.0 added computed signals and an opt-in check-in at the owner's request, and 0.8.1 made the changes the Hermes plugin catalog review asked for.

The work is grouped into Now, Next and Later. Only Now and Next count toward progress. Later items have no release date, and a version number is set only when a release is cut. The [CHANGELOG](CHANGELOG.md) lists what shipped. The [VISION](VISION.md) gives the goal and the non-goals.

## Now: 0.7.x follow-ups

- [ ] **Remove events deleted in Oura, safely (#78, stage 2):** only after a live check shows how Oura reports a deleted event. Until then, sync never deletes, and `/caduceus erase` removes stored records.
- [ ] **0.7.0 review follow-ups (#79):** each one has a revisit trigger.
- [ ] **Oura permission approved later (#70):** since 0.11.0 the next sync fills in the last 14 days. Older skipped days are still not read.
- [ ] **Small leftovers in lab names and the brief's chart (#102).**
- [ ] **Matching records (#112):** versions dated against their status, an older withdrawal after a newer version, and speed.
- [ ] **Acute check-in, silent pilot (candidate):** hourly Apple Watch heart rate and steps through Conduit. It records would-have-fired events and messages no one until a separate approval. It needs an hourly Conduit sync, which gets its own design note first.

## Next: Hermes' public plugin SDK

- [ ] **Move to `hermes_sdk` by 31 January 2027 (#120):** today three names come from inside Hermes.

## Next: reports from PDFs and photos

- [x] **Lab reports as PDF, scan or photo (#19, 0.15.0):** read on the Mac, checked by the user, off by default.
- [ ] **Other medical reports, and reading without a Mac (#19):** read medical reports from PDFs, including image-only pages, on the user's machine. It uses macOS PDFKit and Vision OCR, with Python extras as a fallback. The user reviews what was read before anything is saved.

## Later (no release date)

- **Encrypted (`private`) and local-model (`local`) privacy levels.** They are not built yet, and no release is scheduled for them.
- **More record formats:** C-CDA, and more portal exports.
- **More live sources:** wearable sources beyond Health Auto Export, Conduit, EVA01 Connect, phone apps and Oura.
- **Daily-check baselines:** compare against the user's own baseline before raising an alert.
- **Search:** local embeddings alongside full-text search.
- **Desktop:** a Caduceus pane in Hermes Desktop.
- **Genome:**
  - local imputation;
  - polygenic scores with their caveats;
  - a carrier view;
  - household members.
- **Japanese record sources.**

## Shipped

- **0.1:** the vault, DNA and Promethease imports, the rebuilt variant report, Apple Health trends, the research watch and the daily check.
- **0.2:** GLP-1 companion metrics (lean mass, protein, waist), `/caduceus erase`, and the doctor brief compared around the medication start.
- **0.3:** the Health Auto Export sync, gene views with every relevant marker, and the first guided-session skill.
- **0.4:** lab and vital series with reference ranges, clinical reports and documents, remembered consent, phenotype notes, specialty briefs, and the first guided session agenda. 0.4.1 and 0.4.2 fixed privacy gaps in report text.
- **0.5:** Conduit and Oura Ring as health sources, one count per day when sources overlap, word checks on every field (#50), and no duplicate condition after a category conflict (#39).
- **0.6:** a pre-release that read every Oura collection. 0.7 replaced it.
- **0.7:** every Oura data point: 64 metrics, tags, sessions, workouts, heart-rate and ring-battery series, and the raw-record reader. It keeps 0.5.1's Oura sync byte for byte, stores the added data in new tables, keeps one Oura account per vault, and never deletes during sync.
- **0.8:** computed signals from stored Oura and Apple Health data: sleep timing, recovery trends per source, a strain panel, a breathing-review file for a clinician, and an opt-in check-in flag. Each compares against the user's own baseline, is coverage-gated, and never diagnoses.
- **0.9:** EVA01 Connect as a phone health source, ranked after Apple Health and Conduit.
- **0.10:** connect your own phone app through the `caduceus-phone/1` contract.
- **0.11:** allergies and past operations (#29), days a Health Auto Export sync could not read are asked for again (#37), and wrong numbers fixed after a test with invented people. Every pull request now repeats that test on a small scale.
- **0.12:** sync when I ask, an opt-in setting: a question about recent days first syncs sources whose data is too old.
- **0.13:** whole numbers, titers, ranges and yes or no from hospital files keep their value, and an answer says when an import left out entries marked as withdrawn, ruled out or not done.
- **0.14:** a lab result that a hospital withdrew stays gone, and a withdrawal no longer removes another hospital's result. Only the user can remove an entry they added.
