"""Shared normalization utilities.

Important split:
- norm_team()/norm_team_sql() are the legacy 9-char miner join keys. Do not
  change them without re-validating every certified edge.
- norm_entity_team()/norm_league() are richer context/entity keys for purity,
  reporting, and the learned entity registry.
"""
from __future__ import annotations

import re
import math
import unicodedata
from functools import lru_cache
from datetime import date, datetime
from pathlib import Path

def finite_probability(value, *, scale=1.0) -> float | None:
    """Validate an observed probability without coercion or imputation."""
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not 0 <= value <= scale or not math.isfinite(value)):
        return None
    return float(value)


def pick_probability_pct(pick) -> float | None:
    """Respect explicit missing-evidence flags on current AND archived rows."""
    if pick.get("probability_available") is False:
        return None
    return finite_probability(pick.get("avg_p"), scale=100.0)


def format_pick_probability(pick, *, digits=0) -> str:
    probability = pick_probability_pct(pick)
    return f"{probability:.{digits}f}%" if probability is not None else "unavailable"


def format_event_note(note: dict) -> str:
    """Render recorded evidence without treating cohort history as a forecast."""
    label = str(note.get("label") or note.get("market") or "Event").replace(" Goals", "")
    probability = finite_probability(note.get("probability"))
    text = (f"recorded probability {probability:.1%}" if probability is not None
            else "fixture probability unavailable")
    rate = finite_probability(note.get("cohort_rate"))
    if rate is not None:
        text += f"; descriptive cohort rate {rate:.1%}"
        n = note.get("cohort_n")
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            text += f" (n={n})"
    return f"{label}: {text}"


# Historical miner/source join noise tokens. Keep byte-compatible in spirit with
# the certified backtests.
_NOISE = re.compile(
    r"\b(fc|cf|sc|ac|cd|ca|club|deportivo|atletico|athletic|real|sporting|"
    r"u17|u18|u19|u20|u21|u23|ii|b|w|women|reserves?|res)\b",
    re.IGNORECASE,
)

_DASHES = str.maketrans({"–": "-", "—": "-", "−": "-", "‐": "-", "‑": "-"})

_ENTITY_NOISE = re.compile(
    r"\b(fc|cf|sc|ac|cd|ca|club|deportivo|atletico|athletic|real|sporting)\b",
    re.IGNORECASE,
)

_ACCENT_FROM = (
    "ÀÁÂÃÄÅĀĂĄÇĆČĎĐÈÉÊËĒĖĘĚÌÍÎÏĪĮİŁÑŃŇÒÓÔÕÖØŌŐŔŘŚŠŞȘŤȚÙÚÛÜŪŮŰŲÝŸŽŹŻ"
    "àáâãäåāăąçćčďđèéêëēėęěìíîïīįıłñńňòóôõöøōőŕřśšşșťțùúûüūůűųýÿžźż"
)
_ACCENT_TO = (
    "AAAAAAAAACCCDDEEEEEEEEIIIIIIILNNNOOOOOOOORRSSSSTTUUUUUUUUYYZZZ"
    "aaaaaaaaacccddeeeeeeeeiiiiiiilnnnoooooooorrssssttuuuuuuuuyyzzz"
)

# Single-char → single-char translation table for fold_ascii.
# NFKD decomposition + combining-mark removal handles most accented Latin
# characters, but several Nordic/extended letters (ø Ø ð Ð Ł ł Đ đ etc.)
# do NOT decompose under NFKD.  Without this table they get silently
# stripped by [^a-z] filters, producing broken keys like "strmsgods"
# for "Strømsgodset" instead of the correct "stromsgod".
_ACCENT_TABLE = str.maketrans(_ACCENT_FROM, _ACCENT_TO)


def fold_ascii(text: object) -> str:
    """Unicode-fold to lowercase ASCII-ish text before punctuation stripping.

    Handles three categories of characters:
    1. Multi-char ligatures (ß Æ Œ) — replaced before NFKD
    2. Single-char accents that NFKD won't decompose (ø Ø Ł ł Đ đ etc.)
       — replaced via _ACCENT_TABLE before NFKD
    3. Standard combining-mark accents (é å ü etc.) — handled by NFKD
       decomposition + combining-char removal
    """
    s = str(text or "").translate(_DASHES)
    s = s.replace("ß", "ss").replace("ẞ", "SS")
    s = s.replace("Æ", "AE").replace("æ", "ae")
    s = s.replace("Œ", "OE").replace("œ", "oe")
    # Apply accent table for characters that NFKD does not decompose.
    # This must happen BEFORE NFKD so that, e.g., "Strømsgodset" →
    # "Stromsgodset" before NFKD processes the rest.
    s = s.translate(_ACCENT_TABLE)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.lower()


def compact_key(text: object) -> str:
    """ASCII-fold, lowercase, keep alphanumeric only."""
    return re.sub(r"[^a-z0-9]", "", fold_ascii(text))


def norm_team_legacy(name: str, width: int = 9) -> str:
    """Pre-2026-10-05 team join key: diacritics DELETED, not transliterated.

    Frozen byte-for-byte. Historical artefacts (settled-result exports,
    warehouse caches, archived ledgers) were written under this key, so
    readers keep it available as a SECOND lookup key alongside the fixed
    ``norm_team``. Never use it to write new keys.
    """
    s = str(name or "").lower()
    s = _NOISE.sub(" ", s)
    s = re.sub(r"[^a-z]", "", s)
    return s[:width]


def norm_team(name: str, width: int = 9) -> str:
    """Team join key used by miners, warehouse joins and settlement.

    2026-10-05 fix: the input is ASCII-FOLDED (transliterated) first, so
    accented names keep their letters: "Türkiye" -> ``turkiye`` (was
    ``trkiye``), "Beşiktaş" -> ``besiktas`` (was ``beikta``), "Atlético"
    -> ``atletico``. Deleting diacritics produced keys that joined to
    nothing and disagreed with :func:`ledger_team_key`, splitting one real
    fixture into two identities.

    This is a transliteration-only change: no fuzzy matching, no aliasing.
    The frozen pre-fix behaviour remains available as
    :func:`norm_team_legacy` for reader-side dual-key lookups against data
    persisted before the fix.
    """
    s = fold_ascii(name)
    s = _NOISE.sub(" ", s)
    s = re.sub(r"[^a-z]", "", s)
    return s[:width]


# ---------------------------------------------------------------------------
# Curated exonym / spelling alias layer (explicit, reviewed, NEVER fuzzy).
#
# Source of truth: Config/entity_overrides.json -> "teams". Entries map a
# raw spelling to ONE canonical display name; both spellings therefore
# collapse onto a single canonical key. Transliteration alone cannot join
# exonyms such as Türkiye/Turkey (the 2022 rename) or Czechia/Czech
# Republic, so they are curated here rather than guessed.
# ---------------------------------------------------------------------------

_OVERRIDES_CANDIDATE_PATHS = ("Config/entity_overrides.json", "config/entity_overrides.json")


def _overrides_path():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    for rel in _OVERRIDES_CANDIDATE_PATHS:
        p = root / rel
        if p.exists():
            return p
    return None


_TEAM_ALIAS_CACHE: dict[str, str] | None = None

# Set when the curated alias config could not be loaded, so callers and
# tests can assert the degradation was announced rather than silent.
ALIAS_CONFIG_WARNINGS: list[str] = []


def _warn_alias_config(detail: str) -> None:
    """Announce loudly that the curated alias layer is NOT in effect.

    Degrading to pre-alias behaviour is safe (keys simply stop merging
    exonyms); degrading SILENTLY is not, because every Turkiye/Turkey-class
    fixture then splits again with no operator signal. Never half-applied:
    the table is all-or-nothing.
    """
    import sys as _sys

    msg = ("!! TEAM ALIAS CONFIG UNAVAILABLE - running with ZERO curated "
           f"aliases (exonym fixtures WILL split): {detail}")
    ALIAS_CONFIG_WARNINGS.append(msg)
    print(msg, file=_sys.stderr)


def team_alias_table() -> dict[str, str]:
    """Curated raw-spelling -> canonical-name team aliases (cached).

    Keys are indexed in several deterministic key spaces (raw text,
    ASCII-folded text, compact key, fixed and legacy norm_team keys) so a
    curated entry resolves whichever spelling a source emits.
    """
    global _TEAM_ALIAS_CACHE
    if _TEAM_ALIAS_CACHE is not None:
        return _TEAM_ALIAS_CACHE
    import json

    table: dict[str, str] = {}
    path = _overrides_path()
    if path is None:
        _warn_alias_config("Config/entity_overrides.json not found")
    if path is not None:
        try:
            data = json.loads(path.read_text())
            teams = data.get("teams") if isinstance(data, dict) else None
            if not isinstance(teams, dict):
                _warn_alias_config(f"{path}: no usable 'teams' object")
        except Exception as exc:
            _warn_alias_config(f"{path}: unreadable/malformed JSON ({exc})")
            teams = None
        if isinstance(teams, dict):
            for raw, canonical in teams.items():
                canon = str(canonical or "").strip()
                if not canon:
                    continue
                for key in (
                    str(raw),
                    fold_ascii(raw),
                    compact_key(raw),
                    norm_team(str(raw), width=64),
                    norm_team_legacy(str(raw), width=64),
                ):
                    if key:
                        table.setdefault(key, canon)
    _TEAM_ALIAS_CACHE = table
    return table


def clear_team_alias_cache() -> None:
    global _TEAM_ALIAS_CACHE
    _TEAM_ALIAS_CACHE = None
    ALIAS_CONFIG_WARNINGS.clear()
    _canonical_team_key_cached.cache_clear()


def resolve_team_alias(name: object) -> tuple[str, str | None]:
    """Return ``(canonical_name, matched_alias_key)`` for a raw team name.

    ``matched_alias_key`` is ``None`` when no curated alias applied — the
    raw name is then returned unchanged. Deterministic dictionary lookup
    only; nothing here guesses similarity.
    """
    raw = str(name or "")
    table = team_alias_table()
    for key in (raw, fold_ascii(raw), compact_key(raw),
                norm_team(raw, width=64), norm_team_legacy(raw, width=64)):
        if key and key in table:
            return table[key], key
    return raw, None


# ---------------------------------------------------------------------------
# Distinct-entity (squad) markers.
#
# "Turkey" and "Turkey U21" are DIFFERENT teams that play on the same day,
# in the same market, often with the same selection. The legacy noise
# regex deletes these tokens, so both sides key as "turkey" — identity
# collapse in the dangerous direction. These tokens are therefore carried
# into the canonical key as an explicit suffix and act as a hard veto on
# any merge between names whose markers differ.
# ---------------------------------------------------------------------------

_SQUAD_MARKERS: dict[str, str] = {}
for _age in range(14, 24):
    _SQUAD_MARKERS[f"u{_age}"] = f"u{_age}"
    _SQUAD_MARKERS[f"u{_age}s"] = f"u{_age}"
_SQUAD_MARKERS["u2x"] = "u2x"
for _tok in ("b", "ii"):
    _SQUAD_MARKERS[_tok] = "b"
for _tok in ("iii", "c"):
    _SQUAD_MARKERS[_tok] = "c"
for _tok in ("w", "women", "womens", "ladies", "feminine", "femenino", "fem"):
    _SQUAD_MARKERS[_tok] = "w"
for _tok in ("res", "reserve", "reserves"):
    _SQUAD_MARKERS[_tok] = "res"
# NB: "junior(s)" is deliberately NOT a marker — it is part of real senior
# club names (Boca Juniors, Argentinos Juniors, Barnsley?); only
# unambiguous squad words are listed.
for _tok in ("youth", "academy"):
    _SQUAD_MARKERS[_tok] = "youth"


# Curated real clubs whose name BEGINS with what looks like a squad
# marker. Explicit list, never a heuristic: "W Connection" (Trinidad) is a
# senior men's club, not a women's side; "B 1903" and "B36 Torshavn" are
# Danish/Faroese club names. Compared on the folded name.
MARKER_EXEMPT_NAMES: frozenset[str] = frozenset({
    "w connection", "w connection fc",
    "b 1903", "b 1903 copenhagen", "b 1908", "b 68", "b 71", "b 36",
    "b36", "b36 torshavn", "b68 toftir", "b71 sandoy",
})


def _age_marker(value: str) -> str | None:
    """Return a canonical U-age marker for a numeric token, if supported."""
    try:
        age = int(re.sub(r"[^0-9]", "", value))
    except ValueError:
        return None
    if 14 <= age <= 23:
        return f"u{age}"
    return None


def _squad_marker_analysis(name: object) -> tuple[frozenset[str], str]:
    """Return ``(markers, club_stem_text)`` for a raw team name.

    Detection is deterministic and token based: no similarity, no guessed
    club aliases.  Marker words are removed from the stem so operational
    keys are built from ``club stem + squad suffix`` rather than from a
    marker-contaminated stem such as ``ajaxyouth_youth``.
    """
    folded = re.sub(r"[^a-z0-9 ]", " ", fold_ascii(name))
    folded = re.sub(r"\s+", " ", folded).strip()
    if not folded:
        return frozenset(), ""
    if folded in MARKER_EXEMPT_NAMES:
        return frozenset(), folded

    words = re.findall(r"[a-z0-9]+", folded)
    markers: set[str] = set()
    remove: set[int] = set()

    for i, word in enumerate(words):
        mapped = _SQUAD_MARKERS.get(word)
        if mapped is not None:
            markers.add(mapped)
            remove.add(i)
            continue

        # Feed truncation: ``U2`` is not an age, it is an imprecise second
        # team marker used by several result feeds for U20/U21/U23 rows.
        if word == "u2":
            markers.add("u2x")
            remove.add(i)
            continue

        # U-21 / U 21 (punctuation has already become a word boundary).
        if word == "u" and i + 1 < len(words):
            age = _age_marker(words[i + 1])
            if age:
                markers.add(age)
                remove.update({i, i + 1})
                continue

        # Under 21 / Sub 20 are explicit youth-level spellings.
        if word in {"under", "sub"} and i + 1 < len(words):
            age = _age_marker(words[i + 1])
            if age:
                markers.add(age)
                remove.update({i, i + 1})
                continue

        # Locale-specific marker words.  ``Primavera`` is also the name of
        # senior Brazilian clubs, so treat it as a squad marker only when it
        # follows a club stem (e.g. ``Milan Primavera``), never as the first
        # token in ``Primavera EC`` / ``Primavera SP`` / ``Primavera``.
        if word == "primavera" and i > 0:
            markers.add("youth")
            remove.add(i)
            continue
        if word == "amateure" and len(words) > 1:
            markers.add("res")
            remove.add(i)
            continue
        if word == "frauen":
            markers.add("w")
            remove.add(i)
            continue
        if word == "jong":
            markers.add("youth")
            remove.add(i)
            continue

    # Numeric second-team suffix: ``Los Angeles FC 2`` / ``Ha Noi 2 W``.
    # Apply after the first pass so a trailing women marker can be removed
    # before deciding whether ``2`` is effectively at the end.
    for i, word in enumerate(words):
        if word != "2":
            continue
        if i == 0:
            continue
        if all(j in remove for j in range(i + 1, len(words))):
            markers.add("b")
            remove.add(i)

    stem_words = [word for i, word in enumerate(words) if i not in remove]
    return frozenset(markers), " ".join(stem_words)


def squad_markers(name: object) -> frozenset[str]:
    """Distinct-entity markers carried by a raw team name.

    Word-level only: ``Wanderers`` is not ``W``, ``Boca`` is not ``B``.
    Returns a (possibly empty) frozenset of canonical marker tokens.
    """
    return _squad_marker_analysis(name)[0]


def strip_squad_markers(name: object) -> str:
    """Raw team text with explicit squad markers removed.

    This is used only for deterministic identity keys; it does not rewrite
    displayed team names or historical ledgers.
    """
    return _squad_marker_analysis(name)[1]


def squad_marker_suffix(name: object) -> str:
    markers = squad_markers(name)
    return ("_" + "_".join(sorted(markers))) if markers else ""


def markers_conflict(a: object, b: object) -> bool:
    """True when two names denote different squads of (possibly) one club."""
    return squad_markers(a) != squad_markers(b)


# Curated, explicit abbreviation expansions used ONLY when comparing two
# names for same-club linkage (never when building a key). Deterministic
# dictionary, no similarity: "Drogheda Utd" and "Drogheda United" are one
# club; "Launceston City" and "Launceston United" still are not.
TEAM_TOKEN_EXPANSIONS: dict[str, str] = {
    "utd": "united", "unt": "united",
    "cty": "city",
    "ath": "athletic", "athl": "athletic",
    "dep": "deportivo", "depor": "deportivo",
    "spt": "sporting", "sptg": "sporting",
    "rov": "rovers", "rovs": "rovers",
    "wdrs": "wanderers", "wand": "wanderers",
    "cf": "", "fc": "",
    "mgladbach": "monchengladbach", "gladbach": "monchengladbach",
    "utdd": "united",
    "wed": "wednesday",   # Sheffield Wed / Sheffield Wednesday
}


def expand_team_token(token: str) -> str:
    return TEAM_TOKEN_EXPANSIONS.get(token, token)


_SCRIPT_RANGES = (
    ("cyrillic", 0x0400, 0x04FF),
    ("greek", 0x0370, 0x03FF),
)


def script_anomaly(name: object) -> str | None:
    """Flag a predominantly-Latin name carrying homoglyph codepoints.

    ``Sp\u0430rt\u0430k`` (Cyrillic a) is visually identical to ``Spartak``
    but folds to ``sprtk``: one feed emitting it silently reproduces the
    duplicate-fixture incident. Transliteration is deliberately NOT
    attempted here (it would need a dependency and would be a guess) —
    this is a visibility tripwire: the row is flagged, never auto-merged.
    """
    text = str(name or "")
    latin = sum(1 for ch in text if "a" <= ch.lower() <= "z")
    for label, lo, hi in _SCRIPT_RANGES:
        foreign = sum(1 for ch in text if lo <= ord(ch) <= hi)
        if foreign and latin:
            return f"mixed_script_{label}"
    return None


MIN_IDENTITY_KEY_LEN = 3


# Out-of-alphabet sentinel. Keys are built from ``[a-z0-9]`` only, so a
# marker character that can NEVER appear in a normalized name is the only
# safe way to distinguish a sentinel from a real club. A plain "deg"
# string prefix was wrong: the real Swedish club ``Degerfors`` keys to
# ``degerfors`` and was classified as degenerate, which made
# ``Degerfors IF`` refuse to merge with ``Degerfors`` — the original
# duplicate-leg incident, reintroduced by the sentinel itself.
DEGENERATE_KEY_PREFIX = "deg~"

# Sentinels written by earlier builds of this branch used the ambiguous
# bare "deg" + 8 hex digits form. Recognized on read, never written.
_LEGACY_DEGENERATE_RE = re.compile(r"^deg[0-9a-f]{8}$")


def _degenerate_key(name: object) -> str:
    """Stable, unique, NON-EMPTY placeholder for an unusable team key.

    An empty key matches every other empty key, so ``Athletic Club``,
    ``Sporting Club`` and every Cyrillic/Greek name would share one
    identity. Instead each raw spelling gets its own marked key: distinct
    teams stay distinct (fail-closed), and the ``deg`` prefix tells every
    consumer the identity is not trustworthy.
    """
    import hashlib

    seed = re.sub(r"\s+", " ", fold_ascii(name)).strip() or str(name or "")
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return f"{DEGENERATE_KEY_PREFIX}{digest}"


def is_degenerate_team_key(key: object) -> bool:
    """True when a normalized key is too short to identify a team.

    ``Athletic Club`` and ``Sporting Club`` normalize to ``""`` (every word
    is a structure token); non-Latin scripts (Cyrillic, Greek) are deleted
    rather than transliterated and also collapse to ``""`` or a single
    stray character. Such keys match EVERYTHING, so callers must refuse to
    use them for identity. Mirrors the fail-closed guard that
    ``ml_fade_research.event_key`` already applies.
    """
    base = str(key or "").split("_")[0]
    if base.startswith(DEGENERATE_KEY_PREFIX) and len(base) > len(DEGENERATE_KEY_PREFIX):
        return True
    if _LEGACY_DEGENERATE_RE.match(base):  # pre-"deg~" sentinel, read-side only
        return True
    return len(base) < MIN_IDENTITY_KEY_LEN


@lru_cache(maxsize=100_000)
def _canonical_team_key_cached(name: str, width: int) -> str:
    return _canonical_team_key_uncached(name, width)


def canonical_team_key(name: object, width: int = 9) -> str:
    """Cached front door (invalidated by clear_team_alias_cache)."""
    return _canonical_team_key_cached(str(name or ""), width)


def _canonical_team_key_uncached(name: object, width: int = 9) -> str:
    """Canonical operational team key.

    Transliteration + curated explicit aliases, with any distinct-entity
    marker (U21/B/W/Reserves/...) preserved as a suffix so a senior side
    and its youth/reserve/women's squad can never share an identity.
    """
    canonical, _matched = resolve_team_alias(name)
    stem = strip_squad_markers(canonical)
    base = norm_team(stem, width=width)
    if len(base) < MIN_IDENTITY_KEY_LEN:
        # Numeric club names ("B 1903", "FC 08 Homburg") lose their only
        # distinctive token to the [^a-z] filter. Fall back to the
        # alphanumeric compact key BEFORE the sentinel: it is a real,
        # stable identity, so "B 1903" and "B 1903 Copenhagen" can still
        # be linked instead of both being refused as untrustworthy.
        alnum = compact_key(stem)
        if len(alnum) >= MIN_IDENTITY_KEY_LEN and any(c.isdigit() for c in alnum):
            return alnum[:width] + squad_marker_suffix(name)
        # never emit an empty/1-char ledger key component
        return _degenerate_key(name) + squad_marker_suffix(name)
    # markers come from the RAW name: the curated alias canonicalizes the
    # club, never the squad.
    return base + squad_marker_suffix(name)


def explain_team_key(name: object, width: int = 9) -> dict[str, object]:
    """Debug view of the key derivation (alias application is never silent)."""
    canonical, matched = resolve_team_alias(name)
    return {
        "raw": str(name or ""),
        "folded": fold_ascii(name),
        "norm_team": norm_team(str(name or ""), width=width),
        "norm_team_legacy": norm_team_legacy(str(name or ""), width=width),
        "alias_matched_key": matched,
        "alias_canonical_name": canonical if matched else None,
        "canonical_team_key": canonical_team_key(name, width=width),
        "club_stem_without_squad_markers": strip_squad_markers(canonical),
        "alias_source": "Config/entity_overrides.json:teams" if matched else None,
    }


def ledger_team_key(name: object, width: int = 9) -> str:
    """Canonical team key for operational pick-ledger / fixture identity.

    Transliterates (so ``Nordsjælland`` == ``Nordsjaelland``) and applies
    the curated alias layer (so ``Türkiye`` == ``Turkey``). Identical to
    :func:`canonical_team_key`; kept as the historical call name used by
    the ledgers and the shadow fixture identity.
    """
    return canonical_team_key(name, width=width)


def research_ledger_team_key(name: object, width: int = 9) -> str:
    """FROZEN pre-2026-10-05 operational key: transliteration, NO aliases.

    Byte-identical to what ``ledger_team_key`` returned before the curated
    alias layer existed. The ml-fade RESEARCH ledger persists ``event_key``
    strings built from this key and reconciles against them across runs,
    so its identity must never drift (see edgefactory/identity.py rule 4).
    Operational identity seams use ``canonical_team_key`` instead.
    """
    return norm_team_legacy(fold_ascii(name), width=width)


def norm_entity_team(name: object, width: int = 24) -> str:
    """Canonical team context key for purity/reporting/entity registry.

    Unlike norm_team(), this folds accents first so context keys do not lose
    letters: América -> america, Nõmme -> nomme.
    """
    s = fold_ascii(name)
    s = _ENTITY_NOISE.sub(" ", s)
    return re.sub(r"[^a-z0-9]", "", s)[:width]


def norm_league(name: object) -> str:
    """Deterministic league text key used as entity fallback."""
    spaced = re.sub(r"[^a-z0-9]+", " ", fold_ascii(name)).strip()
    spaced = re.sub(r"\s+", " ", spaced)
    return spaced or "unknown"


def strip_retired_top_scores(comment: object) -> str:
    """Remove the retired ``Top Scores`` tail from a statistical comment.

    Historical archives remain byte-unchanged for audit provenance. Human
    renderers call this helper so legacy rows stop displaying the retired
    exact-score surface immediately.
    """
    text = str(comment or "")
    # Retained archived rows can outlive the numeric-profile migration. Hide
    # the retired no-statistics warning in human reports without rewriting
    # the original decision-time archive or inventing replacement evidence.
    if text.strip() == "Exact post-Forebet contract; searched validation is not untouched forward proof.":
        return ""
    return re.sub(r"\s*\|\s*Top Scores:\s*.*$", "", text, flags=re.IGNORECASE).strip()


_NORM_TEAM_SQL_NOISE = (
    r"\b(fc|cf|sc|ac|cd|ca|club|deportivo|atletico|athletic|real|sporting|"
    r"u17|u18|u19|u20|u21|u23|ii|b|w|women|reserves?|res)\b"
)


def norm_team_sql_legacy(col: str, width: int = 9) -> str:
    """SQL mirror of :func:`norm_team_legacy` (diacritics deleted). Frozen."""
    return (
        f"substr(regexp_replace(regexp_replace(lower({col}), '{_NORM_TEAM_SQL_NOISE}', ' ', 'g'),"
        f" '[^a-z]', '', 'g'), 1, {width})"
    )


# Same team normalization expressed as a DuckDB SQL expression. Must stay in
# lockstep with the Python norm_team() — including the 2026-10-05 ASCII fold,
# otherwise warehouse-side and Python-side keys disagree on accented names.
def norm_team_sql(col: str, width: int = 9) -> str:
    folded = _sql_ascii_fold(col)
    return (
        f"substr(regexp_replace(regexp_replace({folded}, '{_NORM_TEAM_SQL_NOISE}', ' ', 'g'),"
        f" '[^a-z]', '', 'g'), 1, {width})"
    )


def _sql_ascii_fold(expr: str) -> str:
    out = expr
    for old, new in (("ß", "ss"), ("ẞ", "SS"), ("Æ", "AE"), ("æ", "ae"), ("Œ", "OE"), ("œ", "oe")):
        out = f"replace({out}, '{old}', '{new}')"
    for old, new in zip(_ACCENT_FROM, _ACCENT_TO):
        out = f"replace({out}, '{old}', '{new}')"
    return f"lower({out})"


def norm_entity_team_sql(col: str, width: int = 24) -> str:
    noise = (
        r"\b(fc|cf|sc|ac|cd|ca|club|deportivo|atletico|athletic|real|sporting)\b"
    )
    folded = _sql_ascii_fold(col)
    return (
        f"substr(regexp_replace(regexp_replace({folded}, '{noise}', ' ', 'g'),"
        f" '[^a-z0-9]', '', 'g'), 1, {width})"
    )


def norm_league_sql(col: str) -> str:
    folded = _sql_ascii_fold(f"COALESCE({col}, '')")
    compact = f"regexp_replace({folded}, '[^a-z0-9]+', ' ', 'g')"
    compact = f"trim(regexp_replace({compact}, '\\s+', ' ', 'g'))"
    return f"CASE WHEN {compact} = '' THEN 'unknown' ELSE {compact} END"


def char_ngram_similarity(s1: str, s2: str, n: int = 2) -> float:
    """Jaccard character n-gram similarity between two strings."""
    def _ngrams(s: str) -> set[str]:
        clean = re.sub(r"[^a-z0-9]", "", s.lower())
        return {clean[i:i+n] for i in range(len(clean) - n + 1)} if len(clean) >= n else set()
    g1 = _ngrams(s1)
    g2 = _ngrams(s2)
    if not g1 or not g2:
        return 0.0
    return len(g1 & g2) / len(g1 | g2)


_KO_ISO_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_KO_DMY_RE = re.compile(
    r"^(\d{1,2})[./\-](\d{1,2})(?:[./\-](\d{2,4}))?(?:[ ,T]+\d{1,2}:\d{2}(?::\d{2})?)?\s*$"
)


def _kickoff_year(fallback_date: str | None) -> int:
    if fallback_date:
        try:
            return int(str(fallback_date)[:4])
        except (TypeError, ValueError):
            pass
    return datetime.now().year


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def kickoff_date(value: object, fallback_date: str | None = None) -> str | None:
    """Resolve the calendar date of a raw source kickoff string, or None.

    Source kickoffs arrive in a format zoo. This resolves ONLY the calendar
    date (the archive/audit layers file rows by date, and must never invent a
    date for a bare time):

      - ISO ``YYYY-MM-DD[ T]HH:MM[:SS][±HH:MM|Z]``  → its date part (searched
        anywhere, matching the legacy archive behaviour)
      - ``DD-MM[, HH:MM]`` / ``DD.MM[.YYYY]`` / ``DD/MM[/YYYY]`` → day+month,
        with the year taken from an explicit 4-digit token or inferred from
        ``fallback_date`` (rollover-aware across Dec/Jan)
      - bare ``HH:MM`` or anything else              → ``None``

    ``fallback_date`` (``YYYY-MM-DD``) anchors year inference for the day-month
    forms. Callers that still need a date after ``None`` fall back to the pick's
    own ``date`` field — a bare time cannot name a calendar day.
    """
    text = str(value or "").strip()
    if not text:
        return None

    iso = _KO_ISO_DATE_RE.search(text)
    if iso:
        return f"{iso.group(1)}-{iso.group(2)}-{iso.group(3)}"

    m = _KO_DMY_RE.match(text)
    if not m:
        return None
    dd, mm = int(m.group(1)), int(m.group(2))
    if not (1 <= dd <= 31 and 1 <= mm <= 12):
        return None

    year_token = m.group(3)
    if year_token:
        year = int(year_token) + (2000 if len(year_token) == 2 else 0)
        return _safe_date(year, mm, dd).isoformat() if _safe_date(year, mm, dd) else None

    year = _kickoff_year(fallback_date)
    cand = _safe_date(year, mm, dd)
    if cand is None:
        return None
    if fallback_date:
        try:
            fb = date.fromisoformat(str(fallback_date)[:10])
            delta = (cand - fb).days
            if delta < -180:
                cand = _safe_date(year + 1, mm, dd) or cand
            elif delta > 180:
                cand = _safe_date(year - 1, mm, dd) or cand
        except (ValueError, TypeError):
            pass
    return cand.isoformat()


# ---------------------------------------------------------------------------
# Honest rule labels (single source for every render path).
#
# Archived ledger rows may carry a display_rule computed by older code (e.g.
# pre-qualifier labels like "2WAY-UNANIMOUS>=60" for the bc-confirms variant).
# The merge layer retains rows exactly, so a stored display can stay stale
# forever. The exact miner rule string is the ground truth — always derive the
# label from it at render time instead of trusting a stored display.
# ---------------------------------------------------------------------------

_RULE_NWAY_RE = re.compile(r"(\d+)\s*way")
_RULE_THR_RE = re.compile(r"avg_p\s*>=?\s*([\d.]+)")


def display_rule_label(market: str, n_way: int, threshold: float, rule: str = "") -> str:
    """Short honest label derived from the exact miner rule.

    Qualifiers (bc-confirms / home-only / away-only / min_p / odds-) are
    shown so a variant can never hide behind the plain unanimous name:
    e.g. rule "2way+bc-confirms avg_p>=60" renders as
    "2WAY-UNANIMOUS+BC-CONFIRMS≥60". Mirrors picks_today.display_rule;
    keep in sync with that wrapper (which delegates here).
    """
    qual = ""
    if rule:
        rl = rule.lower()
        toks = []
        if "bc-confirms" in rl:
            toks.append("BC-CONFIRMS")
        if "home-only" in rl:
            toks.append("HOME-ONLY")
        if "away-only" in rl:
            toks.append("AWAY-ONLY")
        if "min_p" in rl:
            toks.append("MIN-P")
        if "odds-" in rl:
            toks.append("ODDS")
        if toks:
            qual = "+" + "+".join(toks)
    if "ml-fade" in market.lower() or "ml-fade" in rule.lower():
        return f"ML-FADE≥{threshold:.0f}"
    if "ml-meta" in market.lower() or "ml-meta" in rule.lower() or n_way == 0:
        return f"ML-META≥{threshold:.0f}"
    if market == "1x2":
        return f"{n_way}WAY-UNANIMOUS{qual}≥{threshold:.0f}"
    if market == "ou_2.5":
        return f"OU25-UNANIMOUS-{n_way}WAY{qual}≥{threshold:.0f}"
    if market == "btts":
        return f"BTTS-UNANIMOUS-{n_way}WAY{qual}≥{threshold:.0f}"
    return f"{market.upper()}-{n_way}WAY{qual}≥{threshold:.0f}"


def honest_display_label(pick: dict) -> str:
    """Render a pick's rule label from the EXACT rule string.

    Falls back to the stored display/rule for unparseable rules (legacy
    display-string rows) — never worse than the stored label. Model families
    without an N-way token (ml-meta and its derived ml-fade slice) derive
    from their exact threshold the same way: a stored display that disagrees
    with the family's rule string is rewritten by heal_ledger_labels.
    """
    rule = str(pick.get("edge_rule") or pick.get("rule") or "").strip()
    market = pick.get("market") or "1x2"
    if rule:
        mn, mt = _RULE_NWAY_RE.search(rule), _RULE_THR_RE.search(rule)
        if mn and mt:
            try:
                return display_rule_label(market, int(mn.group(1)), float(mt.group(1)), rule)
            except (TypeError, ValueError):
                pass
        rl = rule.lower()
        if rl.startswith(("ml-fade", "ml-meta")):
            mt = _RULE_THR_RE.search(rule)
            if mt:
                try:
                    return display_rule_label(market, 0, float(mt.group(1)), rule)
                except (TypeError, ValueError):
                    pass
    return pick.get("display_rule") or rule or "?"


def heal_ledger_labels(ledger: list) -> int:
    """Rewrite stored display_rule from the exact rule string (self-heal).

    The merge layer retains archived rows exactly, so rows archived by older
    code can carry a stale display_rule forever (e.g. pre-qualifier labels
    like "2WAY-UNANIMOUS>=60" for the bc-confirms variant). This derives the
    honest label from rule/edge_rule and writes it back, making the STORED
    data truthful too — not just the render. It only touches the display
    field; never rule, odds, result, or any performance field. Idempotent:
    rows that already match are left untouched. Returns count healed.
    """
    healed = 0
    for p in ledger:
        if not isinstance(p, dict):
            continue
        stored = p.get("display_rule")
        derived = honest_display_label(p)
        if derived != "?" and derived != stored:
            p["display_rule"] = derived
            healed += 1
    return healed


# Audit receipts live under an already retained/uploaded evidence directory,
# not beside the human-facing daily cards. Legacy root JSON remains readable.
TICKET_RECEIPT_SUBDIR = "phase5_reconciliation/ticket_decisions"


def ticket_receipt_path(localdata, name):
    from pathlib import Path
    return Path(localdata) / TICKET_RECEIPT_SUBDIR / (name.removesuffix(".gz") + ".gz")


def ticket_receipt_files(localdata, prefix, *, conflicts=False):
    from pathlib import Path
    base = Path(localdata)
    pattern = (f"{prefix}_????-??-??_decision_cache_conflict*.json" if conflicts else
               f"{prefix}_????-??-??_decision.json")
    return sorted([*base.glob(pattern),
                   *(base / TICKET_RECEIPT_SUBDIR).glob(pattern + ".gz")])


# Keep headroom below GitHub's 100 MiB blob limit. Parts live beside the
# logical receipt, under the same retained/uploaded audit directory. The
# receipt payload and its signed JSON digest are never rewritten.
TICKET_RECEIPT_MAX_FILE_BYTES = 80 * 1024 * 1024
_TICKET_RECEIPT_PART_BYTES = 32 * 1024 * 1024
TICKET_RECEIPT_MAX_PARTS = 16
_TICKET_RECEIPT_PARTS_MAGIC = b"EDGEFACTORY_TICKET_RECEIPT_PARTS_V1\n"


def _ticket_receipt_stored_bytes(path, raw, *, read_part=None):
    """Resolve a size-bounded envelope to the ORIGINAL compressed bytes.

    read_part lets committed-HEAD restore read parts from the same Git tree,
    rather than accidentally using a different cache/worktree version.
    """
    import hashlib
    import json
    if not raw.startswith(_TICKET_RECEIPT_PARTS_MAGIC):
        return raw
    try:
        if len(raw) > 1024 * 1024:
            raise ValueError("receipt manifest too large")
        manifest = json.loads(raw[len(_TICKET_RECEIPT_PARTS_MAGIC):])
        if (not isinstance(manifest, dict) or type(manifest.get("schema")) is not int
                or manifest.get("schema") != 1
                or manifest.get("encoding") != "gzip" or path.suffix != ".gz"):
            raise ValueError("unsupported receipt manifest")
        parts = manifest["parts"]
        if not isinstance(parts, list) or not 1 <= len(parts) <= 4096:
            raise ValueError("invalid receipt parts")
        sizes = []
        for part in parts:
            digest, size = part["sha256"], part["size"]
            if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or type(size) is not int or not 0 < size <= TICKET_RECEIPT_MAX_FILE_BYTES):
                raise ValueError("invalid receipt part metadata")
            sizes.append(size)
        if type(manifest["size"]) is not int or sum(sizes) != manifest["size"]:
            raise ValueError("receipt size mismatch")
        chunks = []
        for part in parts:
            # Names are derived from validated hashes, NEVER manifest paths.
            name = path.name + ".part-" + part["sha256"]
            chunk = read_part(name) if read_part is not None else path.with_name(name).read_bytes()
            if len(chunk) != part["size"] or hashlib.sha256(chunk).hexdigest() != part["sha256"]:
                raise ValueError("receipt part integrity mismatch")
            chunks.append(chunk)
        stored = b"".join(chunks)
        if hashlib.sha256(stored).hexdigest() != manifest["sha256"]:
            raise ValueError("receipt compressed digest mismatch")
        return stored
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid multipart ticket receipt: {exc}") from exc


def ticket_receipt_bytes(path, *, raw=None, read_part=None):
    import gzip
    import zlib
    raw = path.read_bytes() if raw is None else raw
    raw = _ticket_receipt_stored_bytes(path, raw, read_part=read_part)
    try:
        return gzip.decompress(raw) if path.suffix == ".gz" else raw
    except (OSError, EOFError, zlib.error) as exc:
        raise ValueError("invalid compressed ticket receipt") from exc


def read_ticket_receipt(path):
    import json
    return json.loads(ticket_receipt_bytes(path))


def encode_ticket_receipt(path, raw):
    """Stable gzip header, original JSON bytes intact."""
    import gzip
    import io
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    stored = raw
    if path.suffix == ".gz":
        stream = io.BytesIO()
        with gzip.GzipFile(filename="", mode="wb", fileobj=stream, mtime=0) as handle:
            handle.write(raw)
        stored = stream.getvalue()
        if gzip.decompress(stored) != raw:
            raise ValueError("ticket receipt compression roundtrip failed")
    return stored


def _ticket_receipt_storage(path, stored):
    """Return parts first, logical receipt last; keep small gzip files as-is."""
    import hashlib
    import json
    if len(stored) <= TICKET_RECEIPT_MAX_FILE_BYTES:
        return {path: stored}
    if path.suffix != ".gz":
        raise ValueError("oversized receipts require canonical gzip storage")
    files, parts = {}, []
    width = min(_TICKET_RECEIPT_PART_BYTES, TICKET_RECEIPT_MAX_FILE_BYTES)
    for offset in range(0, len(stored), width):
        chunk = stored[offset:offset + width]
        digest = hashlib.sha256(chunk).hexdigest()
        files[path.with_name(path.name + ".part-" + digest)] = chunk
        parts.append(dict(sha256=digest, size=len(chunk)))
    if len(parts) > TICKET_RECEIPT_MAX_PARTS:
        raise ValueError(f"receipt requires {len(parts)} parts; exceeds maximum storage limit of {TICKET_RECEIPT_MAX_PARTS} parts")
    manifest = dict(schema=1, encoding="gzip", size=len(stored),
                    sha256=hashlib.sha256(stored).hexdigest(), parts=parts)
    envelope = _TICKET_RECEIPT_PARTS_MAGIC + json.dumps(
        manifest, sort_keys=True, separators=(",", ":")).encode()
    if len(envelope) > min(TICKET_RECEIPT_MAX_FILE_BYTES, 1024 * 1024):
        raise ValueError("receipt manifest exceeds storage limit")
    files[path] = envelope
    return files


def encode_ticket_receipt_files(path, raw):
    """Lossless storage bundle, including every part needed by cache restore."""
    return _ticket_receipt_storage(path, encode_ticket_receipt(path, raw))


def _write_ticket_receipt_stored(path, stored):
    import os
    import tempfile
    from pathlib import Path
    files = _ticket_receipt_storage(path, stored)
    path.parent.mkdir(parents=True, exist_ok=True)
    for destination, blob in files.items():
        if destination != path and destination.exists():
            if destination.read_bytes() != blob:
                raise ValueError("existing receipt part integrity mismatch")
            continue
        # Content-addressed parts are installed durably BEFORE the envelope.
        # Interrupted writes leave the old complete receipt readable. Never
        # garbage-collect old parts: they may belong to frozen/cache evidence.
        fd, name = tempfile.mkstemp(prefix=destination.name + ".", suffix=".tmp",
                                    dir=destination.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(blob)
                handle.flush()
                os.fsync(handle.fileno())
            Path(name).replace(destination)
            if hasattr(os, "O_DIRECTORY"):
                directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)


def write_ticket_receipt(path, raw):
    """Atomically install a lossless, Git-sized receipt without editing JSON."""
    _write_ticket_receipt_stored(path, encode_ticket_receipt(path, raw))



def _receipt_may_be_fresh(path):
    """Unknown age stays fatal: only prove age when the name carries a day.

    A manifest written by THIS run must keep failing closed, because a damaged
    fresh write would otherwise be entrenched by the state commit that follows.
    Anything dated before today belongs to a past run and cannot be repaired.
    """
    match = re.search(r"(20\d{2}-\d{2}-\d{2})", path.name)
    if match is None:
        return True
    try:
        return date.fromisoformat(match.group(1)) >= date.today()
    except ValueError:
        return True


def _record_unsharded_receipt(path):
    """Persist WHICH shards are gone beside the manifest, then let the run live.

    A shard set that has already been lost cannot be rebuilt by any later run,
    so failing the restore only converts a forensic fact into an outage: the
    2026-11-30 16:54Z run died here, before settlement, on a cache-only ENH
    manifest. The loss is evidence, not a reason to stop banking -- but it must
    be written down rather than logged, so this returns the missing shard list
    and drops a stable (idempotent) sidecar next to the manifest.
    """
    import hashlib
    import json
    raw = path.read_bytes()
    try:
        manifest = json.loads(raw[len(_TICKET_RECEIPT_PARTS_MAGIC):])
        expected = [part["sha256"] for part in manifest["parts"]]
    except (ValueError, KeyError, TypeError):
        expected = []
    missing = sorted(sha for sha in expected
                     if not path.with_name(path.name + ".part-" + sha).exists())
    record = {
        "schema": 1,
        "receipt": path.name,
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "expected_parts": len(expected),
        "missing_parts": missing,
        "note": "shards are cache-only by contract (*.part-* never re-enters history)",
    }
    target = path.with_name(path.name + ".unsharded.json")
    payload = json.dumps(record, indent=2, sort_keys=True).encode()
    if not target.exists() or target.read_bytes() != payload:
        target.write_bytes(payload)
    return missing


# Cold dated evidence older than this is retired. The cold store was carrying
# four months of June-October backlog: 534 files, 108.4 MB, of which picks and
# picks_morning are 107.5 MB. Files are removed from the tree AND from the
# runner cache, because leaving them only in the cache would make the next
# restore treat 534 committed-then-cached files as drift and quarantine them.
ARCHIVE_RETIRE_MARKER = "archive_retirement.json"
RETIRED_ARCHIVE_LEDGER = "retired_archive.jsonl"


def retire_dated_archive(localdata, *, before=None, ledger=None):
    """Retire a dated-archive backlog ONCE, ledgering each file before deletion.

    Retirement is driven by an explicit marker (`archive_retirement.json` holding
    ``{"before": "YYYY-MM-DD"}``), not by an unconditional date rule. Old dated
    evidence is legitimate input - replay and audit lanes read it - so the only
    safe form is a deliberate, single operation: the marker is consumed when the
    purge completes and every removed file is recorded first.

    Only allowlisted dated families inside archive/<family>/<year>/<month>/ are
    candidates, and only when the name carries a parseable day earlier than the
    cutoff. Financial state, monthly source CSVs and unknown layouts are never
    touched - this retires a backlog, it does not reinterpret the layout.

    A file the dated-claims ledger names is never a candidate: the ledger is a
    promise that the bytes a claim rests on can be resolved, and a backlog purge
    is not entitled to break that promise. When the ledger cannot be read the
    purge fails closed rather than guess.
    """
    import hashlib
    import json
    from datetime import date as _date
    from pathlib import Path
    base = Path(localdata)
    marker = base / ARCHIVE_RETIRE_MARKER
    if before is None:
        if not marker.is_file():
            return {"retired": 0, "bytes": 0}
        try:
            before = json.loads(marker.read_bytes())["before"]
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError("archive retirement marker must hold {\"before\": ISO date}") from None
    try:
        cutoff = _date.fromisoformat(before)
    except ValueError:
        raise ValueError(f"archive retirement cutoff must be an ISO date: {before!r}") from None
    archive = base / "archive"
    if not archive.is_dir():
        return {"retired": 0, "bytes": 0}
    cited = cited_basenames(ledger=resolve_dated_claims_ledger(base))
    if cited is None:
        raise ValueError("archive retirement needs a readable dated-claims ledger")
    victims = []
    for family, extensions in DATED_ARCHIVE_FAMILIES.items():
        for path in sorted((archive / family).glob("*/*/*")):
            if not path.is_file() or path.is_symlink():
                continue
            match = _DATED_ARTIFACT_RE.fullmatch(path.name)
            if match is None or match["family"] != family or match["ext"] not in extensions:
                continue
            if path.name in cited:
                continue  # a claim rests on these bytes; retirement does not own them
            try:
                day = _date.fromisoformat(match["day"])
            except ValueError:
                continue
            if day < cutoff:
                victims.append((day, path))
    if not victims:
        # Nothing left to retire: the backlog is gone, so the marker is spent.
        marker.unlink(missing_ok=True)
        return {"retired": 0, "bytes": 0}
    target = Path(ledger) if ledger is not None else base / RETIRED_ARCHIVE_LEDGER
    target.parent.mkdir(parents=True, exist_ok=True)
    retired, freed = [], 0
    with target.open("a", encoding="utf-8") as handle:
        for day, path in sorted(victims):
            try:
                blob = path.read_bytes()
            except OSError:
                continue
            handle.write(json.dumps(dict(path=path.relative_to(base).as_posix(),
                                         bytes=len(blob),
                                         sha256=hashlib.sha256(blob).hexdigest(),
                                         family=path.parents[2].name,
                                         day=day.isoformat(),
                                         reason=f"cold dated evidence before {before}"),
                                    sort_keys=True) + "\n")
            handle.flush()
            try:
                path.unlink()
            except OSError:
                continue
            retired.append(path)
            freed += len(blob)
    for directory in sorted({path.parent for path in retired}, reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
    marker.unlink(missing_ok=True)
    if retired:
        print(f"::warning::Retired {len(retired)} dated archive files older than {before} "
              f"({freed / 1048576:.1f} MiB); ledger retained at {RETIRED_ARCHIVE_LEDGER}")
    return {"retired": len(retired), "bytes": freed}


# Receipt families whose lane has been retired. Their bytes are decisions
# without outcomes, recorded at ~4000:1 redundancy (one 81-book price board
# copied into every candidate row), so they cannot be graded and cannot be
# re-derived. Retirement is deliberate and one-way: every removed file is
# written to a ledger with its hash and the manifest's own identity first, so
# the fact of the evidence survives even though the bytes do not.
RETIRED_RECEIPT_FAMILIES = ("autobets_enh_tickets_", "autobets_ML_")
RETIRED_RECEIPT_LEDGER = "retired_receipts.jsonl"
# Paper-trade receipts never had a reader in this repository and were written
# once per run rather than once per day: 167 of 187 were intra-day re-snapshots
# of the same portfolio, 86% of the bytes. The family is retired whole.
ML_PAPER_RECEIPT_SUBDIR = "phase5_reconciliation/ml_paper_receipts"


def retire_receipt_families(localdata, *, prefixes=RETIRED_RECEIPT_FAMILIES, today=None):
    """Remove retired-lane receipt families, ledgering each byte first.

    Only the named families are touched: canonical autobets receipts, draft and
    conflict copies of live lanes, and anything dated today are out of scope.
    The ledger records the path, size, SHA256 and - for a manifest - the receipt
    identity it claimed, so a later reader can still say what was retired and
    prove the bytes are gone rather than damaged.
    """
    import hashlib
    import json
    from datetime import date as _date
    from pathlib import Path
    base = Path(localdata)
    stamp = today or _date.today()
    directories = [base, base / TICKET_RECEIPT_SUBDIR, base / ML_PAPER_RECEIPT_SUBDIR]
    candidates = []
    for directory in directories:
        if not directory.is_dir():
            continue
        for prefix in prefixes:
            for path in sorted(directory.glob(f"{prefix}*")):
                if not path.is_file() or path.is_symlink():
                    continue
                match = re.search(r"(20\d{2}-\d{2}-\d{2})", path.name)
                if match is not None:
                    try:
                        if _date.fromisoformat(match.group(1)) >= stamp:
                            continue  # never retire a receipt from today
                    except ValueError:
                        pass
                candidates.append(path)
    if not candidates:
        return {"retired": 0, "bytes": 0}
    ledger = base / "phase5_reconciliation" / RETIRED_RECEIPT_LEDGER
    ledger.parent.mkdir(parents=True, exist_ok=True)
    retired, freed = [], 0
    with ledger.open("a", encoding="utf-8") as handle:
        for path in candidates:
            try:
                blob = path.read_bytes()
            except OSError:
                continue
            record = dict(path=path.relative_to(base).as_posix(), bytes=len(blob),
                          sha256=hashlib.sha256(blob).hexdigest(),
                          family=next(p for p in prefixes if path.name.startswith(p)))
            parts = _receipt_manifest_parts(path)
            if parts is not None:
                record.update(role="manifest", parts=len(parts),
                              part_bytes=sum(size for _, size in parts))
            elif ".part-" in path.name:
                record.update(role="shard")
            else:
                record.update(role="payload")
            # Ledger first, delete second: an interrupted retirement must never
            # lose a file without recording that it existed.
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()
            try:
                path.unlink()
            except OSError:
                continue
            retired.append(record["path"])
            freed += record["bytes"]
    if retired:
        print(f"::warning::Retired {len(retired)} files from retired receipt lanes "
              f"({freed / 1048576:.1f} MiB); ledger retained at {RETIRED_RECEIPT_LEDGER}")
    return {"retired": len(retired), "bytes": freed}


def compact_ticket_receipts(localdata, *, committed=None):
    """Relocate legacy receipts without editing their payloads or hashes.

    Canonical evidence wins on layout collisions. Different legacy evidence
    is retained separately, not silently overwritten. Frozen/invalid collisions
    are visible to parity as conflicts; disposable draft collisions are archived.

    committed: optional predicate path->bool identifying manifests already in
    the current commit. Manifests whose shards are unavailable are historical
    conflict evidence once they are in the commit OR dated before today: they
    are retained (with an .unsharded.json sidecar naming the missing shards) and
    the run continues. A manifest dated today that is not committed may be a
    fresh write from this run, and stays fatal so a damaged write cannot be
    entrenched by the state commit that follows it.
    """
    import hashlib
    import json
    from pathlib import Path
    retire_receipt_families(localdata)
    moved = 0
    for prefix in ("auto_tickets",):
        for source in sorted(Path(localdata).glob(f"{prefix}_????-??-??_decision*.json")):
            raw = source.read_bytes()
            target = ticket_receipt_path(localdata, source.name)
            try:
                current = ticket_receipt_bytes(target) if target.exists() else None
            except ValueError as exc:
                print(f"::warning::Cannot compact {source}: {exc}; both copies retained")
                continue
            if current is not None and current != raw:
                try:
                    same = json.loads(current) == json.loads(raw)
                except (ValueError, TypeError):
                    same = False
                if not same:
                    try:
                        frozen = json.loads(raw).get("status") == "frozen"
                    except (ValueError, AttributeError):
                        frozen = True
                    suffix = "cache_conflict" if frozen else "superseded_draft"
                    target = ticket_receipt_path(localdata,
                        source.stem + f"_{suffix}_{hashlib.sha256(raw).hexdigest()}.json")
                    write_ticket_receipt(target, raw)
            elif not target.exists():
                write_ticket_receipt(target, raw)
            # Only remove the root copy after a successful durable write/read.
            # Semantically identical JSON may differ in whitespace; its payload
            # and internal digest are unchanged, and canonical bytes are retained.
            ticket_receipt_bytes(target)
            source.unlink()
            moved += 1
    # Cached receipts were written by older releases too. Convert oversized
    # canonical gzip files before git add, preserving even their compressed
    # byte stream. Validate existing multipart dependencies before publication.
    directory = Path(localdata) / TICKET_RECEIPT_SUBDIR
    for source in sorted(directory.glob("*_decision*.json.gz")):
        if source.stat().st_size > TICKET_RECEIPT_MAX_FILE_BYTES:
            _write_ticket_receipt_stored(source, source.read_bytes())
            moved += 1
        else:
            with source.open("rb") as handle:
                prefix = handle.read(len(_TICKET_RECEIPT_PARTS_MAGIC))
            if prefix == _TICKET_RECEIPT_PARTS_MAGIC:
                try:
                    _ticket_receipt_stored_bytes(source, source.read_bytes())
                except ValueError as exc:
                    # Shards are cache-only by contract: *.part-* is ignored and
                    # production max_parts=0 keeps them out of history forever.
                    # A manifest whose shards are gone can therefore never be
                    # repaired by this run -- committed or not. Re-raising used
                    # to protect the committed case only, so a cache-only ENH
                    # manifest (autobets_enh_tickets_*_decision.json.gz, never in
                    # git) killed the whole restore before settlement on
                    # 2026-11-30 16:54Z. Retain it as visible conflict evidence
                    # and keep going. A shard that exists but fails its digest is
                    # a different signal (ValueError cause) and stays fatal.
                    if not isinstance(exc.__cause__, FileNotFoundError):
                        raise
                    in_head = committed is not None and committed(source)
                    if _receipt_may_be_fresh(source) and not in_head:
                        raise
                    state = "committed" if in_head else "cache-only"
                    missing = _record_unsharded_receipt(source)
                    print(f"::warning::Ticket decision receipt retained as conflict; "
                          f"{state} shards unavailable ({len(missing)}): {source.name}")
    prune_superseded_receipts(localdata)
    index_orphan_shards(localdata)
    return moved


# Divergent drafts and cache conflicts are retained as evidence, but only a
# bounded number of them. Before 2026-11-30 a conflict copy was fatal (so it
# never accumulated); after it is retained on every restore, the retained set
# would grow with run count rather than with incidents. Canonical receipts are
# never touched here -- only the derived copies, and every prune is ledgered.
# A cache-only shard whose manifest is gone is still evidence: the bytes exist,
# but no path addresses them. Deleting that would destroy something no later run
# can re-derive, so the shard lane only ever NAMES them. A one-part set that
# decodes to JSON is adopted under a fresh manifest and becomes readable again.
TICKET_RECEIPT_ORPHAN_INDEX = "orphan_shards.json"


def _receipt_manifest_parts(path):
    """Shard digests a stored manifest names, or None when it is not a manifest."""
    import json
    try:
        with path.open("rb") as handle:
            if handle.read(len(_TICKET_RECEIPT_PARTS_MAGIC)) != _TICKET_RECEIPT_PARTS_MAGIC:
                return None
            raw = handle.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            return None
        parts = json.loads(raw)["parts"]
        if not isinstance(parts, list):
            return None
        return [(part["sha256"], part["size"]) for part in parts if isinstance(part, dict)]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def index_orphan_shards(localdata, *, index_path=None):
    """Inventory every retained shard, adopt what verifies, delete nothing.

    Shards are content-addressed and unordered, so a shard set without its
    manifest cannot be reassembled: the part order lived only in that manifest.
    Adoption therefore only claims what is provable - a single-part set that
    still decompresses to JSON - and lists everything else as retained. The
    index is deterministic, so an unchanged shard population produces identical
    bytes and no Git churn.
    """
    import gzip
    import hashlib
    import json
    import re
    from pathlib import Path
    base = Path(localdata)
    directories = [base, base / TICKET_RECEIPT_SUBDIR]
    referenced, shards = {}, []
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*_decision*.json.gz")):
            if ".part-" in path.name or not path.is_file():
                continue
            parts = _receipt_manifest_parts(path)
            if parts is not None:
                referenced[(directory, path.name)] = {digest for digest, _ in parts}
        for path in sorted(directory.glob("*_decision*.json.gz.part-*")):
            if path.is_file() and not path.is_symlink():
                shards.append(path)
    if not shards:
        return {"shards": 0, "referenced": 0, "orphans": 0, "adopted": 0, "orphan_bytes": 0}
    pattern = re.compile(r"^(?P<head>.+)\.part-(?P<digest>[0-9a-f]{64})$")
    groups, orphans = {}, []
    for shard in shards:
        match = pattern.match(shard.name)
        if match is None:
            continue
        key = (shard.parent, match["head"])
        if match["digest"] in referenced.get(key, ()):
            continue
        groups.setdefault(key, []).append((shard, match["digest"]))
        orphans.append(shard)
    adopted = []
    for (directory, head), members in sorted(groups.items()):
        if len(members) != 1 or (directory / head).exists():
            continue
        shard, digest = members[0]
        stored = shard.read_bytes()
        if hashlib.sha256(stored).hexdigest() != digest:
            continue  # a corrupt shard is retained and reported, never adopted
        try:
            gzip.decompress(stored)
        except (OSError, EOFError, ValueError):
            continue
        manifest = dict(schema=1, encoding="gzip", size=len(stored),
                        sha256=hashlib.sha256(stored).hexdigest(),
                        parts=[dict(sha256=digest, size=len(stored))])
        envelope = _TICKET_RECEIPT_PARTS_MAGIC + json.dumps(
            manifest, sort_keys=True, separators=(",", ":")).encode()
        destination = directory / head
        if destination.exists():
            continue
        destination.write_bytes(envelope)
        adopted.append(shard)
    remaining = [shard for shard in orphans if shard not in adopted]
    document = dict(schema=1,
                    shards=len(shards),
                    referenced=len(shards) - len(orphans),
                    orphans=len(orphans),
                    adopted=len(adopted),
                    orphan_bytes=sum(shard.stat().st_size for shard in orphans),
                    retained=[dict(path=shard.relative_to(base).as_posix(),
                                   sha256=pattern.match(shard.name)["digest"],
                                   size=shard.stat().st_size,
                                   owner=pattern.match(shard.name)["head"])
                              for shard in remaining])
    target = Path(index_path) if index_path is not None else (
        base / TICKET_RECEIPT_SUBDIR / TICKET_RECEIPT_ORPHAN_INDEX)
    payload = json.dumps(document, indent=2, sort_keys=True).encode()
    changed = not target.exists() or target.read_bytes() != payload
    if changed:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    if orphans and changed:
        print(f"::warning::Receipt shard inventory: {document['orphans']} shard(s) "
              f"({document['orphan_bytes'] / 1048576:.0f} MiB) have no manifest; "
              f"{document['adopted']} adopted, {len(remaining)} retained and indexed "
              f"(nothing deleted)")
    return {"shards": document["shards"], "referenced": document["referenced"],
            "orphans": document["orphans"], "adopted": document["adopted"],
            "orphan_bytes": document["orphan_bytes"]}


SUPERSEDED_RECEIPT_KEEP = 8
SUPERSEDED_RECEIPT_MAX_BYTES = 512 * 1024 * 1024
_SUPERSEDED_RECEIPT_RE = re.compile(
    r"^(?P<base>.+_decision)_(?:cache_conflict|superseded_draft)_(?P<digest>[0-9a-f]{64})"
    r"\.json(?:\.gz)?(?P<part>\.part-[0-9a-f]{64})?$")


def prune_superseded_receipts(localdata, *, keep=SUPERSEDED_RECEIPT_KEEP,
                              max_bytes=SUPERSEDED_RECEIPT_MAX_BYTES, ledger=None):
    """Keep the newest bounded set of conflict/draft receipt copies.

    Copies are grouped by the canonical receipt they diverge from; each group
    keeps its newest ``keep`` members, then a global byte budget trims whole
    groups oldest-first. A pruned copy and its shards go together, and the prune
    itself is appended to a committed ledger so the deletion is auditable.
    """
    import hashlib
    import json
    from pathlib import Path
    base = Path(localdata)
    directories = [base, base / TICKET_RECEIPT_SUBDIR]
    heads, shards = {}, {}
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*_decision_*")):
            match = _SUPERSEDED_RECEIPT_RE.match(path.name)
            if not match or not path.is_file() or path.is_symlink():
                continue
            if match["part"]:
                head = path.name[: -len(match["part"])]
                shards.setdefault((directory, head), []).append(path)
            else:
                heads[(directory, path.name)] = path
    if not heads and not shards:
        return {"pruned": 0, "bytes": 0}
    # Retention counts logical copies, never individual shards, so a kept copy
    # always keeps its shards and a pruned copy never leaves orphan evidence.
    ordered = []
    for key, path in heads.items():
        group = [path, *shards.pop(key, [])]
        stat = path.stat()
        ordered.append((stat.st_mtime, path.name, group))
    ordered.sort(key=lambda item: (-item[0], item[1]))
    pruned, freed = [], 0
    for index, (_, _, group) in enumerate(ordered):
        # Newest copies survive first; the byte budget is spent newest-first so a
        # single fresh conflict copy is never evicted by an old backlog.
        size = sum(item.stat().st_size for item in group)
        if index >= keep or freed + size > max_bytes:
            pruned.extend(group)
        else:
            freed += size
    for group in shards.values():  # shards whose copy is already gone
        pruned.extend(group)
    if not pruned:
        return {"pruned": 0, "bytes": 0}
    total = 0
    ledger_path = Path(ledger) if ledger is not None else base / "phase5_reconciliation" / "superseded_receipts_pruned.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as handle:
        for path in pruned:
            try:
                size = path.stat().st_size
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            handle.write(json.dumps({"path": path.relative_to(base).as_posix(), "bytes": size,
                                     "sha256": digest, "kept": keep,
                                     "budget_bytes": max_bytes}, sort_keys=True) + "\n")
            try:
                path.unlink()
                total += size
            except OSError:
                continue
    if total:
        print(f"::warning::Pruned {len(pruned)} superseded/conflict receipt copies "
              f"({total / 1048576:.1f} MiB) beyond retention (keep {keep}, "
              f"budget {max_bytes / 1048576:.0f} MiB); ledger retained")
    return {"pruned": len(pruned), "bytes": total}


def freeze_timestamp_matches(frozen_at, build_at):
    """Freeze records store seconds; captured build times may retain microseconds.

    Both must be timezone-aware. Never treat a different second (or missing
    timestamp) as the same freeze, and keep fractional legacy locks exact.
    """
    try:
        frozen = datetime.fromisoformat(frozen_at)
        built = datetime.fromisoformat(build_at)
        return (frozen.utcoffset() is not None and built.utcoffset() is not None
                and (frozen == built or (frozen.microsecond == 0
                                        and frozen == built.replace(microsecond=0))))
    except (TypeError, ValueError):
        return False


# Dated evidence has a bounded hot directory and a byte-preserving cold layout.
# Monthly raw source CSVs, decision receipts, resets/reconciliations and all
# financial state are deliberately outside this exact daily-family allowlist.
DATED_ARCHIVE_FAMILIES = {
    "picks": {"json", "txt"}, "picks_morning": {"json"},
    "auto_tickets": {"txt"},
    "source_health": {"json"}, "betminer_probe": {"json"},
    "betexplorer_odds_cache": {"json"},
    "oddspapi_capture": {"json"}, "theoddsapi_capture": {"json"},
    "card_enrich_shadow": {"json"}, "remine_audit": {"jsonl"},
    "ml_fade_research_report": {"md"}, "ml_fade_checkpoint_contexts": {"txt"},
    "ml_fade_checkpoint_price_study": {"txt"},
}
DATED_ARCHIVE_KEEP_DAYS = 30
_DATED_ARTIFACT_RE = re.compile(r"^(?P<family>[A-Za-z_]+)_(?P<day>20\d{2}-\d{2}-\d{2})\.(?P<ext>json|jsonl|txt|md)$")


def dated_archive_path(localdata, name):
    """Canonical cold path, or None for unknown/state/monthly/special files."""
    from pathlib import Path
    if Path(name).name != name:
        raise ValueError("dated artifact name must be a basename")
    match = _DATED_ARTIFACT_RE.fullmatch(name)
    if not match or match["ext"] not in DATED_ARCHIVE_FAMILIES.get(match["family"], set()):
        return None
    try:
        day = date.fromisoformat(match["day"])
    except ValueError:
        return None
    return (Path(localdata) / "archive" / match["family"] / f"{day.year:04d}"
            / f"{day.month:02d}" / name)


def _dated_file_hash(path):
    import hashlib
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"dated evidence is not a regular file: {path}")
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def dated_artifact_path(localdata, name):
    """Read/write compatibility: active root, or existing archive; never guess a revision.

    Equal cache/HEAD copies are one logical artifact. Different bytes fail
    closed; root-first fallback must not silently mask a changed morning/slip.
    Missing outputs still use the original root path, including current days.
    """
    from pathlib import Path
    root = Path(localdata) / name
    archived = dated_archive_path(localdata, name)
    if archived is not None:
        for parent in (archived.parent, archived.parent.parent,
                       archived.parent.parent.parent, Path(localdata) / "archive"):
            if parent.is_symlink():
                raise ValueError(f"archive directory must not be a symlink: {parent}")
        if root.is_symlink() or archived.is_symlink():
            raise ValueError(f"dated evidence must not be a symlink: {name}")
    if archived is not None and archived.exists():
        if root.exists() and _dated_file_hash(root) != _dated_file_hash(archived):
            raise ValueError(f"conflicting root/archive dated evidence: {name}")
        return archived
    return root


def dated_artifact_files(localdata, pattern):
    """The old root glob plus canonical archived files, ordered by basename.

    No recursive scan of raw source/financial trees; duplicates count once.
    The family/year/month sharding keeps every archive directory small.
    """
    from pathlib import Path
    base = Path(localdata)
    names = {p.name for p in base.glob(pattern) if p.is_file()}
    for path in (base / "archive").glob(f"*/*/*/{pattern}"):
        if dated_archive_path(base, path.name) == path:
            names.add(path.name)
    return [dated_artifact_path(base, name) for name in sorted(names)]


DATED_CLAIMS_LEDGER = Path(__file__).resolve().parent.parent.parent / "docs" / "operator" / "DATED-CLAIMS.md"
_CITED_PATH = re.compile(r"localdata/[A-Za-z0-9_./-]+\.(?:json|jsonl|txt|md|csv|gz)")


def resolve_dated_claims_ledger(localdata=None, ledger=None):
    if ledger is not None:
        return Path(ledger)
    if localdata is not None:
        base = Path(localdata)
        cand = base.parent / "docs" / "operator" / "DATED-CLAIMS.md"
        if cand.exists():
            return cand
        cand2 = base / "docs" / "operator" / "DATED-CLAIMS.md"
        if cand2.exists():
            return cand2
    return DATED_CLAIMS_LEDGER


def cited_basenames(ledger=None):
    """Basenames the dated-claims ledger cites as backing evidence.

    Returns None when the ledger exists but cannot be read (fails closed).
    Returns an empty set when the ledger does not exist.
    """
    path = resolve_dated_claims_ledger(ledger=ledger)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()
    except OSError as exc:
        print(f"  citation guard unavailable ({exc}); failing closed")
        return None
    return {Path(match).name for match in _CITED_PATH.findall(text)}


def _ledger_backing_cells(text):
    """Yield the ``backing`` cell of each ledger row.

    A row is ``| file | claim | backing |``.  Only the backing column is a
    demand on disk; the claim column quotes the date and the artifact by name,
    and a purged row's prose ("was ``localdata/...``") must not turn a retired
    artifact into a permanent missing-evidence error.
    """
    for line in text.splitlines():
        if not line.startswith("| `") and not line.startswith("| src"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 3:
            yield cells[2]


def cited_paths(ledger=None):
    """Relative paths the dated-claims ledger names as backing evidence.

    Only the ``backing`` column counts. Prose in the claim column may quote an
    artifact path to say what a claim came from, including rows that record the
    bytes as purged; demanding those exist would make a documented purge
    unsayable.

    Returns None when the ledger exists but cannot be read (fails closed).
    Returns an empty set when the ledger does not exist.
    """
    path = resolve_dated_claims_ledger(ledger=ledger)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()
    except OSError as exc:
        print(f"  citation guard unavailable ({exc}); failing closed")
        return None
    return {match for backing in _ledger_backing_cells(text)
            for match in _CITED_PATH.findall(backing)}


def archive_dated_artifacts(localdata, *, today=None, keep_days=DATED_ARCHIVE_KEEP_DAYS,
                            dry_run=False, ledger=None):
    """Rollover old known daily files, without compression, pruning or replacement.

    Cooperating maintenance calls share a lock. Copy/fsync/link publishes an
    independent, no-clobber archive; verify source and destination before
    unlinking the redundant root copy. Conflicts preserve both inputs and fail.
    Active/future files, symlinks, state and unknown families never move.
    """
    import fcntl
    import os
    import shutil
    import tempfile
    from datetime import timedelta
    from pathlib import Path
    from zoneinfo import ZoneInfo
    base = Path(localdata)
    if keep_days < 1:
        raise ValueError("archive retention must be at least one day")
    today = today or datetime.now(ZoneInfo("Africa/Johannesburg")).date()
    cutoff = today - timedelta(days=keep_days - 1)
    if not base.exists():
        return []
    ledger_path = resolve_dated_claims_ledger(base, ledger)
    cited = cited_basenames(ledger_path)
    if cited is None:
        return []
    latest_cards = {}
    for path in base.iterdir():
        match = _DATED_ARTIFACT_RE.fullmatch(path.name)
        if (match and match["family"] == "auto_tickets"
                and match["ext"] == "txt" and dated_archive_path(base, path.name) is not None):
            family = match["family"]
            latest_cards[family] = max(latest_cards.get(family, ""), path.name)
    planned = []
    for source in sorted(base.iterdir()):
        target = dated_archive_path(base, source.name)
        if (target is not None and source.name not in latest_cards.values()
                and source.name not in cited
                and source.is_file() and not source.is_symlink()
                and date.fromisoformat(_DATED_ARTIFACT_RE.fullmatch(source.name)["day"]) < cutoff):
            planned.append((source, target))
    if dry_run or not planned:
        return planned
    archive = base / "archive"
    if archive.is_symlink():
        raise ValueError("archive directory must not be a symlink")
    archive.mkdir(exist_ok=True)
    with (archive / ".rollover.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for source, target in planned:
            for parent in [target.parent.parent.parent, target.parent.parent, target.parent]:
                if parent.is_symlink():
                    raise ValueError(f"archive directory must not be a symlink: {parent}")
                parent.mkdir(exist_ok=True)
            if not source.exists():
                if target.is_file():
                    continue  # another locked rollover already completed
                raise ValueError(f"dated evidence disappeared during rollover: {source}")
            original = _dated_file_hash(source)
            if target.exists():
                if _dated_file_hash(target) != original:
                    raise ValueError(f"conflicting dated evidence; both copies preserved: {source.name}")
            else:
                fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".rollover-")
                os.close(fd)
                try:
                    shutil.copy2(source, temporary)
                    with open(temporary, "rb") as handle:
                        os.fsync(handle.fileno())
                    if _dated_file_hash(Path(temporary)) != original:
                        raise ValueError(f"dated source changed during copy: {source.name}")
                    try:
                        os.link(temporary, target)
                    except FileExistsError:
                        if _dated_file_hash(target) != original:
                            raise ValueError(f"conflicting concurrent archive: {source.name}")
                finally:
                    Path(temporary).unlink(missing_ok=True)
            for directory in (target.parent, target.parent.parent,
                              target.parent.parent.parent, archive, base):
                descriptor = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            if _dated_file_hash(source) != original or _dated_file_hash(target) != original:
                raise ValueError(f"dated evidence changed before retirement: {source.name}")
            source.unlink()
        descriptor = os.open(base, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return planned
