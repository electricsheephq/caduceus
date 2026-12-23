"""Privacy level and categories: decides what the tools may show. Anything unknown fails closed.

Levels in v0.1: ``open`` (default: everything shows unless the user hid it) and ``standard`` (the
right-not-to-know categories stay hidden until the user unlocks them). Hidden categories apply at
every level. ``private`` and ``local`` arrive with encryption and local-model routing in v0.4.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from typing import Callable, Iterable


class Category(StrEnum):
    GENERAL = "general"
    PGX = "pgx"                    # drug response
    TRAIT = "trait"
    WELLNESS = "wellness"          # Apple Health trends
    RECORDS = "records"            # labs, conditions
    MEDICATION = "medication"
    RESEARCH = "research"
    ALZHEIMERS = "alzheimers"      # sensitive from here down
    CANCER_RISK = "cancer_risk"
    CARRIER = "carrier"
    MENTAL_HEALTH = "mental_health"
    REPRODUCTIVE = "reproductive"


SENSITIVE = frozenset({
    Category.ALZHEIMERS, Category.CANCER_RISK, Category.CARRIER,
    Category.MENTAL_HEALTH, Category.REPRODUCTIVE,
})
LEVELS = ("open", "standard")
DEFAULTS = {"privacy_level": "open", "hidden_categories": [], "unlocked_categories": []}


@dataclass(frozen=True)
class Policy:
    level: str = "open"
    hidden: frozenset = frozenset()
    unlocked: frozenset = frozenset()
    errors: tuple = ()             # settings that were invalid and were replaced by stricter values

    @classmethod
    def from_settings(cls, get: Callable[[str, object], object]) -> "Policy":
        errors: list[str] = []
        level = get("privacy_level", DEFAULTS["privacy_level"])
        if level in (None, ""):
            level = DEFAULTS["privacy_level"]
        if level not in LEVELS:
            errors.append(f"privacy_level {level!r} is not one of {', '.join(LEVELS)}; using standard")
            level = "standard"
        hidden, bad_hidden, malformed = _categories(get("hidden_categories", []))
        if malformed:
            errors.append("hidden_categories is not a list; using standard until it is fixed")
            level = "standard"
        unlocked, bad_unlocked, malformed_u = _categories(get("unlocked_categories", []))
        if malformed_u:
            errors.append("unlocked_categories is not a list; nothing is unlocked")
            unlocked = frozenset()
        errors += [f"unknown hidden category {name!r}" for name in bad_hidden]
        errors += [f"unknown unlocked category {name!r}" for name in bad_unlocked]
        return cls(level=level, hidden=hidden, unlocked=unlocked, errors=tuple(errors))

    def describe(self) -> dict:
        shown_sensitive = sorted(c.value for c in SENSITIVE if allowed(self, c))
        return {
            "privacy_level": self.level,
            "hidden_categories": sorted(c.value for c in self.hidden),
            "unlocked_categories": sorted(c.value for c in self.unlocked),
            "sensitive_categories_shown": shown_sensitive,
            "settings_errors": list(self.errors),
        }


def _categories(raw: object) -> tuple[frozenset, list[str], bool]:
    if raw is None:
        return frozenset(), [], False
    if isinstance(raw, str):
        raw = [part for part in raw.split(",") if part.strip()]
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset(), [], True
    good, bad = set(), []
    for item in raw:
        try:
            good.add(Category(str(item).strip().lower()))
        except ValueError:
            bad.append(str(item))
    return frozenset(good), bad, False


def allowed(policy: Policy, category: object) -> bool:
    """True when the tools may show an item of *category*. Unknown categories are refused."""
    try:
        cat = category if isinstance(category, Category) else Category(str(category))
    except ValueError:
        return False
    if cat in policy.hidden:
        return False
    if policy.level != "open" and cat in SENSITIVE and cat not in policy.unlocked:
        return False
    return True


_GENE_CATEGORY = {
    **dict.fromkeys(("APOE", "APP", "PSEN1", "PSEN2", "TREM2"), Category.ALZHEIMERS),
    **dict.fromkeys(
        ("BRCA1", "BRCA2", "MLH1", "MSH2", "MSH6", "PMS2", "EPCAM", "APC", "MUTYH", "TP53", "PALB2",
         "CHEK2", "ATM", "CDH1", "PTEN", "STK11", "BARD1", "BRIP1", "RAD51C", "RAD51D"),
        Category.CANCER_RISK,
    ),
}
# Gene symbols written inside text (a genoset title such as "APOE e4/e4" carries no gene list). Matched as
# whole, case-sensitive words. APC is left out: "APC resistance" is the Factor V Leiden phrase, not the gene.
_GENE_WORD = re.compile(
    r"(?<![A-Za-z0-9])(" + "|".join(sorted((g for g in _GENE_CATEGORY if g != "APC"), key=len, reverse=True))
    + r")(?![A-Za-z0-9])"
)
_GENE_TEXT_CATEGORY = tuple(
    (re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(sorted(
        (gene for gene, cat in _GENE_CATEGORY.items() if cat == category and gene != "APC"),
        key=len, reverse=True)) + r")(?![A-Za-z0-9])"), category)
    for category in sorted(set(_GENE_CATEGORY.values()))
)
_TEXT_CATEGORY = (
    (re.compile(r"alzheimer|dementia|\bapo-?e(?:[234]|\b)", re.I), Category.ALZHEIMERS),
    (re.compile(r"\bbrca[12]?\b", re.I), Category.CANCER_RISK),
    (re.compile(r"\bcarriers?\b|carrier status", re.I), Category.CARRIER),
    (re.compile(r"(breast|ovarian|colorectal|prostate|pancrea\w*) cancer|lynch syndrome|hereditary cancer", re.I),
     Category.CANCER_RISK),
    # "ST depression" (an ECG finding) and other non-psychiatric uses of the word are not mental health.
    (re.compile(r"schizo(?:phreni|affective|id\b|typal)|bipolar|dysthymi|autis|adhd|attention[- ]deficit|anxiety"
                r"|(?<!\bst )(?<!\bst-)(?<!-t )(?<!\bpr )(?<!segment )(?<!wave )(?<!respiratory )(?<!marrow )(?<!\bcns )"
                r"depress(?:i(?!on of (?:the )?st\b)|ed mood)"
                r"|psychiatr|psychos[ie]s|psychotic|\bptsd\b|post-?traumatic|\bocd\b|obsessive[- ]compulsive"
                r"|anorexia nervosa|bulimi|eating disorder|binge[- ]eating|substance use|addiction|suicid|self-harm"
                r"|(?:alcohol|opioid|cannabis|cocaine|stimulant|substance|drug) (?:use disorder|dependence|abuse)"
                r"|panic disorder|\bphq-?9\b|\bgad-?7\b", re.I), Category.MENTAL_HEALTH),
    (re.compile(r"infertil|miscarriage|pregnan|endometriosis|\bpcos\b|polycystic ovar|erectile dysfunction"
                r"|contracepti|\bivf\b|in vitro fertili|abortion|menstrua", re.I), Category.REPRODUCTIVE),
)


# Markers whose category is fixed, whatever text a record carries: APOE (e2/e3/e4), and the BRCA founder variants
# (SNPedia: rs80357906 = BRCA1 5382insC, 23andMe i4000378; rs80359550 = BRCA2 6174delT, i4000379; DisGeNET ties
# rs80357914 to BRCA1 185delAG). Listing a wrong one only hides that marker, so the list fails closed.
MARKER_CATEGORY = {
    **dict.fromkeys(("rs429358", "rs7412"), Category.ALZHEIMERS),
    **dict.fromkeys(("rs80357906", "i4000378", "rs80359550", "i4000379", "rs80357914"), Category.CANCER_RISK),
}
# The base category of each kind of record: hiding "medication" hides every medication, whatever else it is.
_KIND_BASE = {"observation": Category.RECORDS, "condition": Category.RECORDS, "medication": Category.MEDICATION,
              "allergy": Category.RECORDS, "procedure": Category.RECORDS, "research": Category.RESEARCH,
              "pgx": Category.PGX}


def visible(policy: Policy, category: object, *, kind: str | None = None) -> bool:
    """True when an item may be shown: its own category and the base category of its kind are both allowed."""
    base = _KIND_BASE.get(kind or "")
    return allowed(policy, category) and (base is None or allowed(policy, base))


# Invisible characters: soft hyphen, zero-width space and joiners, word joiner, BOM. Inside a word they split it;
# between words a zero-width space may be the only break. Each reading below takes one of the two views.
_INVISIBLE = "\u00ad\u200b\u200c\u200d\u2060\ufeff"
_DROP_INVISIBLE = dict.fromkeys(map(ord, _INVISIBLE))
_SPACE_INVISIBLE = dict.fromkeys(map(ord, _INVISIBLE), " ")


def plain_text(text: object, *, invisible_as_space: bool = False) -> str:
    """Text as the topic patterns expect it: compatibility forms folded (NFKC: full-width letters, ligatures),
    invisible characters dropped (or read as spaces), and every run of whitespace (non-breaking spaces, tabs, line
    breaks, repeated spaces) made one plain space. The patterns put exactly one space between the words of a phrase."""
    table = _SPACE_INVISIBLE if invisible_as_space else _DROP_INVISIBLE
    return " ".join(unicodedata.normalize("NFKC", str(text)).translate(table).split())


def _readings(text: object) -> tuple[str, ...]:
    """Every way the topic checks read a text; a topic counts when any reading names it.

    The text as stored comes first, so whatever an earlier version matched still matches: normalizing can fold a
    boundary away ("BRCA1" plus a superscript "1" becomes "BRCA11"), so it may only add matches. Then the whole text
    as one plain line, with invisible characters dropped and with them read as spaces, so a phrase wrapped onto the
    next line is found. Then each line on its own, so one line's last word ("bone marrow") never switches off a
    topic at the start of the next ("Depression ...").
    """
    raw = str(text)
    if raw and raw.isascii() and raw == " ".join(raw.split()):
        return (raw,)  # every normalization gives back the same single line
    forms = (raw, plain_text(raw), plain_text(raw, invisible_as_space=True), *map(plain_text, raw.splitlines()))
    return tuple(dict.fromkeys(form for form in forms if form))


def sensitive_categories(text: str, *, among: Iterable[Category] = SENSITIVE) -> frozenset[Category]:
    """Named sensitive categories, evaluating only patterns for the requested categories."""
    selected = SENSITIVE.intersection(among)
    if not selected or not text:
        return frozenset()
    readings = _readings(text)
    return frozenset(cat for pattern, cat in (*_GENE_TEXT_CATEGORY, *_TEXT_CATEGORY)
                     if cat in selected and any(pattern.search(reading) for reading in readings))


def hidden_sensitive(policy: Policy) -> frozenset[Category]:
    hidden = SENSITIVE & policy.hidden
    if policy.level != "open":
        hidden |= SENSITIVE - policy.unlocked
    return hidden


def text_visible(policy: Policy, *texts: str) -> bool:
    """Check only hidden sensitive topics; when none are hidden, do not scan the text.

    Each argument is checked on its own, so one field's last word never reaches into the next field.
    """
    hidden = hidden_sensitive(policy)
    return not hidden or not any(sensitive_categories(text, among=hidden) for text in texts)


def text_checker(policy: Policy):
    """Check individual strings under one policy, with a cache local to the current read."""
    hidden = hidden_sensitive(policy)
    if not hidden:
        return None

    def check(text):
        return not sensitive_categories(text, among=hidden)

    cached = lru_cache(maxsize=1024)(check)

    def visible_text(text):
        return cached(text) if isinstance(text, str) and len(text) <= 256 else check(text)

    return visible_text


def categorize(*, genes: Iterable[str] = (), text: str = "", markers: Iterable[str] = (),
               default: Category = Category.GENERAL) -> Category:
    """Pick a category for an annotation. A sensitive match always wins over the default."""
    for marker in markers or ():
        cat = MARKER_CATEGORY.get(str(marker or "").strip().lower())
        if cat is not None:
            return cat
    for gene in genes or ():
        cat = _GENE_CATEGORY.get(str(gene).strip().upper())
        if cat is not None:
            return cat
    if text:
        match = _GENE_WORD.search(text)
        if match:
            return _GENE_CATEGORY[match.group(1)]
        for pattern, cat in _TEXT_CATEGORY:
            if pattern.search(text):
                return cat
    return default


# Drugs prescribed mainly for a sensitive condition. Used only for the user's own medications: a gene–drug record
# about citalopram is drug-response information, but a citalopram prescription says something about its owner.
_MEDICATION_DRUGS = (
    (re.compile(r"\b(?:citalopram|escitalopram|fluoxetine|fluvoxamine|paroxetine|sertraline|vilazodone|vortioxetine"
                r"|venlafaxine|desvenlafaxine|duloxetine|levomilnacipran|amitriptyline|clomipramine|desipramine|doxepin"
                r"|imipramine|nortriptyline|protriptyline|trimipramine|bupropion|mirtazapine|trazodone|nefazodone"
                r"|phenelzine|tranylcypromine|esketamine|aripiprazole|brexpiprazole|cariprazine|clozapine|haloperidol"
                r"|lurasidone|olanzapine|paliperidone|quetiapine|risperidone|ziprasidone|asenapine|iloperidone"
                r"|lumateperone|lithium|atomoxetine|viloxazine|methylphenidate|dexmethylphenidate|lisdexamfetamine"
                r"|amphetamine|dextroamphetamine|buprenorphine|disulfiram|acamprosate|zoloft|lexapro|prozac|paxil"
                r"|celexa|effexor|cymbalta|wellbutrin|abilify|seroquel|zyprexa|risperdal|latuda|vraylar|rexulti"
                r"|adderall|vyvanse|ritalin|concerta|strattera|suboxone|trintellix|alprazolam|lorazepam|clonazepam"
                r"|diazepam|buspirone|xanax|ativan|klonopin|valium|methadone|naltrexone|vivitrol)\b", re.I), Category.MENTAL_HEALTH),
    (re.compile(r"\b(?:levonorgestrel|norethindrone|norgestimate|norgestrel|desogestrel|drospirenone|etonogestrel"
                r"|norelgestromin|segesterone|medroxyprogesterone|ulipristal|mifepristone|misoprostol|clomiphene"
                r"|sildenafil|tadalafil|vardenafil|avanafil|plan b|nexplanon|mirena|kyleena|skyla|liletta"
                r"|depo-provera|nuvaring|annovera|xulane|yaz|yasmin|viagra|cialis|levitra|clomid)\b", re.I),
     Category.REPRODUCTIVE),
)


def medication_topics(text: str) -> frozenset[Category]:
    """Every sensitive topic the drug names in *text* point to."""
    return frozenset(cat for pattern, cat in _MEDICATION_DRUGS if pattern.search(text or ""))


def medication_category(text: str) -> Category:
    """The category of one of the user's medications, from its name and any text the record gives."""
    category = categorize(text=text, default=Category.MEDICATION)
    if category in SENSITIVE:
        return category
    for pattern, cat in _MEDICATION_DRUGS:
        if pattern.search(text or ""):
            return cat
    return Category.MEDICATION
