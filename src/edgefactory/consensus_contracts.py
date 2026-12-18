"""Exact post-Forebet predicates shared by the existing miner and consumers.

This module does not mine, fetch, certify or persist a registry. Source/result
provenance and observation quarantine are identical offline and in selection.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import date

from edgefactory.identity import source_team_key, squad_markers
from edgefactory.market_registry import get_bettable_markets
from edgefactory.settlement import terminal_event_disposition


SCHEMA = "post_forebet_v1"
POST_FOREBET_START = "2026-06-13"
REMINE_SOURCES = (
    "zulubet", "statarea", "vitibet", "scoutingstats", "prosoccer",
    "betclan", "bzzoiro", "predictz", "windrawwin", "soccervista",
    "bettingclosed", "freesupertips", "afootballreport", "soccerpredictions",
    "feedinco",
)
REMINE_MARKETS = tuple(dict.fromkeys(
    get_bettable_markets() + ["ou_1.5", "ou_3.5", "ou_4.5"]))
REMINE_THRESHOLDS = (0, 35, 40, 45, 50, 55, 60, 65, 70, 75, 80, 85, 90)
# Fixed-odds soccer sides this pipeline prices never legitimately exceed ~51
# (longshots included). Donor rows occasionally carry percent-scale values
# (133 for 1.33); admitting them turned one contract's validation ROI into
# +46.2 and let it pass the profitability gates on fabricated prices.
REMINE_ODDS_MAX = 51.0


def _table_exists(con, name: str) -> bool:
    try:
        con.execute(f"SELECT 1 FROM {name} LIMIT 0")
        return True
    except Exception:
        return False


def _table_columns(con, name: str) -> set[str]:
    try:
        return {str(row[1]) for row in con.execute(f"PRAGMA table_info('{name}')").fetchall()}
    except Exception:
        return set()


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def _score_pair(row, prefix=""):
    pair = [_number(row.get(prefix + field)) for field in ("hs", "gs")]
    return tuple(int(v) for v in pair) if all(
        v is not None and v >= 0 and v.is_integer() for v in pair) else None


def _remine_key(row):
    home, away = source_team_key(row.get("home")), source_team_key(row.get("away"))
    if min(len(home), len(away)) < 4 or home == away:
        return None
    return str(row["date"])[:10], home, away


def _remine_signal(row, market):
    """Observed probabilities or categorical tips; never turn streaks into p.

    Warehouse sources have different units, so infer one scale from the full
    1X2 vector (when available), otherwise from the probability field itself.
    A full vector must be finite, bounded and sum approximately to one.
    """
    triple = [_number(row.get(c)) for c in ("p1", "px", "p2")]
    scale = 100.0 if any(v is not None and v > 1.5 for v in triple) else 1.0
    if market in ("1x2", "ht_1x2"):
        fields = ("p1", "px", "p2") if market == "1x2" else ("p1_ht", "px_ht", "p2_ht")
        values = [_number(row.get(c)) for c in fields]
        if market == "ht_1x2":
            scale = 100.0 if any(v is not None and v > 1.5 for v in values) else 1.0
        if all(v is not None and 0 <= v <= scale for v in values):
            probs = dict(zip(("home", "draw", "away"), (v / scale for v in values)))
            if abs(sum(probs.values()) - 1) > 0.05:
                return None
            best = max(probs.values())
            leaders = [side for side, prob in probs.items() if prob == best]
            return (leaders[0], probs) if len(leaders) == 1 else None
        if market != "1x2":
            return None
        # A categorical tip is eligible for the no-probability-floor test.
        # Feedinco has one confidence for its selected tip, not a normalized
        # triple; preserve that as a sparse selected-side probability only.
        tip_class = str(row.get("tip_class") or "").casefold()
        if tip_class and tip_class != "1x2":
            return None
        raw = str(row.get("pick") or row.get("pick_1x2") or row.get("tip") or "").lower()
        side = {"1": "home", "x": "draw", "2": "away"}.get(raw, raw)
        if side not in ("home", "draw", "away"):
            return None
        pick_probability = _number(row.get("p_pick"))
        if pick_probability is not None:
            if tip_class == "1x2":
                # Feedinco Chance is explicitly stored on the 0–100 scale.
                return (side, {side: pick_probability / 100.0}) if 0 <= pick_probability <= 100 else None
            if 0 <= pick_probability <= scale:
                return side, {side: pick_probability / scale}
        return side, None
    field = {"ou_1.5": "p_o15", "ou_2.5": "p_o25", "ou_3.5": "p_o35",
             "ou_4.5": "p_o45", "btts": "p_gg", "ht_ou_1.5": "p_o15_ht",
             "ht_ou_2.5": "p_o25_ht"}[market]
    value = _number(row.get(field))
    yes, no = ("yes", "no") if market == "btts" else ("over", "under")
    if value is not None:
        if all(v is None for v in triple):
            scale = 100.0 if value > 1.5 else 1.0
        value /= scale
        if not 0 <= value <= 1 or value == 0.5:
            return None
        return (yes if value > 0.5 else no, {yes: value, no: 1 - value})
    # Categorical provider tips (feedinco): one tip plus its published
    # Chance% for that tip's own side. Vote for the tip's side at the tip's
    # own line only, carrying the chance as a sparse selected-side
    # probability - the same treatment as its 1X2 tip. Never a complement,
    # never an inferred number; a tip for another line never votes here.
    tip_class = str(row.get("tip_class") or "").casefold()
    if tip_class in ("totals", "btts"):
        named = _tip_market_side(row)
        if named is None or named[0] != market:
            return None
        side = named[1]
        chance = _number(row.get("p_pick"))
        if chance is not None and 0 <= chance <= 100:
            return side, {side: chance / 100.0}
        return side, None
    raw = str(row.get("pick_btts") if market == "btts" else
              row.get("pick_ou") if market == "ou_2.5" else "").lower()
    raw = {"gol": "yes", "nogol": "no", "over 2.5": "over", "under 2.5": "under"}.get(raw, raw)
    return (raw, None) if raw in (yes, no) else None


def _remine_outcome(scores, market):
    pair = scores.get("ht" if market.startswith("ht_") else "ft")
    if pair is None:
        return None
    hs, gs = pair
    if market.endswith("1x2"):
        return "home" if hs > gs else "away" if hs < gs else "draw"
    if market == "btts":
        return "yes" if hs > 0 and gs > 0 else "no"
    line = float(market.rsplit("_", 1)[1])
    return "over" if hs + gs > line else "under"


_TIP_SIDE_ALIASES = {"1": "home", "x": "draw", "2": "away",
                     "home win": "home", "draw": "draw", "away win": "away"}


def _tip_side(row):
    """Normalized 1X2 side that a row's own tip quote refers to, else None.

    soccerpredictions.net writes "Home win"/"Away win"; feedinco writes
    "1"/"X"/"2" on tip_class=1x2 rows. tip_odds quotes THAT side only, so it
    is a same-side donor quote by construction and may only ever price the
    side it names. Anything else (BTTS, totals, double chance, unknown) is
    never priced through this path.
    """
    raw = str(row.get("tip") or row.get("pick") or "").strip().lower()
    return _TIP_SIDE_ALIASES.get(raw)


def _tip_market_side(row):
    """(market, side) that a row's own full-time totals/BTTS tip names.

    Strict vocabulary only: totals tips are the feedinco spellings
    ``o2.5``/``u3.5`` (letter + line) and BTTS tips are ``btts``/``btts_No``.
    Chance and tip_odds quote THAT side only, so - like ``_tip_side`` - this
    is a same-side donor path by construction: another line, double chance
    or an unknown token names nothing and never votes or prices here. The
    vocabulary is full-time only and can never name an ht_* market.
    """
    tip = str(row.get("tip") or "").strip().casefold()
    match = re.fullmatch(r"([ou])(\d+(?:\.5)?)", tip)
    if match:
        return (f"ou_{match.group(2)}",
                "over" if match.group(1) == "o" else "under")
    if tip in ("btts", "btts_yes", "gg"):
        return ("btts", "yes")
    if tip in ("btts_no", "bttsno", "nogol", "ng"):
        return ("btts", "no")
    return None


def _remine_odds(rows, market, side):
    fields = {"1x2": {"home": ("odd1",), "draw": ("oddx",), "away": ("odd2",)},
              "ou_2.5": {"over": ("odd_over", "odd_o25"), "under": ("odd_under", "odd_u25")},
              "btts": {"yes": ("odd_gg",), "no": ("odd_ng",)},
              "ht_1x2": {"home": ("odd1_ht",), "draw": ("oddx_ht",), "away": ("odd2_ht",)}}.get(market, {})
    if market.startswith("ou_") or market.startswith("ht_ou_"):
        line = market.rsplit("_", 1)[1].replace(".", "")
        suffix = "_ht" if market.startswith("ht_") else ""
        explicit = {"over": (f"odd_o{line}{suffix}",), "under": (f"odd_u{line}{suffix}",)}
        fields = {s: tuple(dict.fromkeys((*fields.get(s, ()), *cols))) for s, cols in explicit.items()}
    # Conservative minimum for the SAME side/market only. Never use an
    # opposing vote's odds, fair odds or an invented complement price. A
    # row's tip_odds joins the same-side pool only when that row's tip names
    # exactly this market and side: the full-time 1x2 side (wiring fix
    # 2026-12-11) or - for feedinco's categorical grid - the exact totals
    # line / BTTS side its own tip names (a U2.5 tip never prices the over,
    # an O2.5 tip never prices another line). tip_odds is a full-time
    # quote, so it must never price ht_1x2/ht_ou_* or any other market.
    # soccerpredictions and feedinco capture tip_odds but no odd1/oddx/odd2;
    # the quote existed and was simply never read. No gate, threshold or
    # verdict rule changes.
    prices = []
    for row in rows:
        prices.extend(_number(row.get(field)) for field in fields.get(side, ()))
        if market == "1x2" and _tip_side(row) == side:
            prices.append(_number(row.get("tip_odds")))
        named = _tip_market_side(row)
        if named is not None and named == (market, side):
            prices.append(_number(row.get("tip_odds")))
    prices = [v for v in prices if v is not None and 1 < v <= REMINE_ODDS_MAX]
    return min(prices) if prices else None


def collect_observations(con, *, start, as_of, include_snapshot=False,
                         regulation_only=False, include_form_names=False):
    """Collect once; a disputed event status/score period can be excluded.

    Known non-regulation aggregates are excluded for every caller alike.
    Missing legacy status is not invented as proof of a period or disposition.
    """
    coverage, source_rows = {}, {}
    for source in (*REMINE_SOURCES, "betexplorer"):
        # Raw predictions must win over a pre-settled convenience view:
        # another independent donor may settle rows absent from that view.
        table = next((t for t in (source, source + "_raw", source + "_settled")
                      if _table_exists(con, t)), None)
        if table is None:
            coverage[source] = {"status": "missing_table", "rows": 0}
            continue
        columns = _table_columns(con, table)
        if not {"date", "home", "away"}.issubset(columns):
            coverage[source] = {"status": "missing_identity_columns", "rows": 0}
            continue
        cursor = con.execute(f"SELECT * FROM {table} WHERE TRY_CAST(date AS DATE) >= ? "
                             "AND TRY_CAST(date AS DATE) < ?", [start, as_of])
        names = [col[0] for col in cursor.description]
        rows = [dict(zip(names, values)) for values in cursor.fetchall()]
        source_rows[source] = rows
        coverage[source] = {"status": "present" if rows else "no_rows_in_era", "table": table,
                            "rows": len(rows), "market_votes": {m: 0 for m in REMINE_MARKETS}}
        if include_snapshot:
            coverage[source].update(
                first_date=min((str(r["date"])[:10] for r in rows), default=None),
                last_date=max((str(r["date"])[:10] for r in rows), default=None),
                observation_sha256=hashlib.sha256("\n".join(sorted(
                    json.dumps(r, sort_keys=True, default=str) for r in rows
                )).encode()).hexdigest(),
                hash_basis="sorted_query_rows_in_exclusive_mining_window")


    from edgefactory.settlement import load_verified_results, non_regulation_status
    reviewed = [v for v in load_verified_results()
                if str(start) <= v["date"] < str(as_of)
                and str(v.get("verified_at") or v["date"])[:10] <= str(as_of)[:10]]
    reviewed_keys = {_remine_key(v) for v in reviewed}
    observed_squads = defaultdict(set)
    scores = defaultdict(lambda: defaultdict(set))
    score_sources = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    form_names = defaultdict(set)
    # Only self-scoring donors. In particular do NOT use results_donor or
    # categorical *_settled scores which may have been inherited from Forebet.
    donors = {"zulubet", "statarea", "vitibet", "scoutingstats", "prosoccer",
              "bettingclosed", "betexplorer"}
    blocked = set()
    for source in donors:
        for row in source_rows.get(source, []):
            key = _remine_key(row)
            if key is None or str(row.get("result_source") or source) == "forebet":
                continue
            if key in reviewed_keys:
                observed_squads[key].add((squad_markers(row.get("home")), squad_markers(row.get("away"))))
            status = str(row.get("status") or "").strip().upper()
            if (non_regulation_status(status) or non_regulation_status(row.get("score_period"))
                    or (regulation_only and terminal_event_disposition(status))):
                blocked.add(key)
            for period, prefix in (("ft", ""), ("ht", "ht_")):
                if regulation_only and any(isinstance(row.get(prefix + f), bool)
                                           for f in ("hs", "gs")):
                    continue
                pair = _score_pair(row, prefix)
                if pair is not None:
                    scores[key][period].add(pair)
                    score_sources[key][period][pair].add(source)
                    if include_form_names and period == 'ft':
                        form_names[key].add((str(row['home']), str(row['away'])))
    resolved = {key: {period: next(iter(values)) for period, values in periods.items()
                      if len(values) == 1} for key, periods in scores.items()
                if key not in blocked}
    # Keep provenance alongside (not in place of) the resolved score so
    # research-only single-source audits can require an outcome witness other
    # than the predictor being evaluated. Consumers of _remine_outcome continue
    # to read only the ft/ht score fields.
    for key, periods in resolved.items():
        periods["_score_sources"] = {
            period: sorted(score_sources[key][period].get(pair, set()))
            for period, pair in list(periods.items()) if period in ("ft", "ht")
        }
    # Reviewed regulation facts fix training labels too, without manufacturing
    # votes or making a correction known before its review/as-of date.
    for verified in reviewed:
        key = _remine_key(verified)
        if (key is not None and observed_squads.get(key) == {
                (squad_markers(verified["home"]), squad_markers(verified["away"]))}):
            resolved.setdefault(key, {})["ft"] = (verified["hs"], verified["gs"])
            resolved[key].setdefault("_score_sources", {})["ft"] = ["verified_results"]
            form_names[key].add((verified["home"], verified["away"]))
    if include_form_names:
        for key, result in resolved.items():
            names = sorted(form_names[key])
            classes = {(squad_markers(h), squad_markers(a)) for h, a in names}
            # Preserve donor spellings: compact keys erase marker word boundaries.
            # A canonical collision across squad classes is not usable form.
            result['_form_names'] = names[0] if names and len(classes) == 1 else None
    observations = defaultdict(dict)
    ambiguous = set()
    for source in REMINE_SOURCES:
        for row in source_rows.get(source, []):
            key = _remine_key(row)
            if key is None:
                continue
            for market in REMINE_MARKETS:
                signal = _remine_signal(row, market)
                if signal is None:
                    continue
                identity = (key, market, source)
                bucket = observations[(key, market)]
                vote = {"side": signal[0], "probs": signal[1], "row": row}
                previous = bucket.get(source)
                if previous:
                    before = (previous["side"], previous["probs"],
                              previous["row"].get("kickoff") or previous["row"].get("time"))
                    after = (vote["side"], vote["probs"], row.get("kickoff") or row.get("time"))
                    if before != after:
                        ambiguous.add(identity)
                    else:
                        # Identical predictions still count once. Quote updates
                        # may not make historical ROI depend on input row order:
                        # retain the conservative explicit price for each field.
                        vote["row"] = dict(row)
                        for field, old in previous["row"].items():
                            if not field.startswith("odd"):
                                continue
                            prices = [_number(old), _number(row.get(field))]
                            prices = [p for p in prices if p is not None and p > 1]
                            if prices:
                                vote["row"][field] = min(prices)
                bucket[source] = vote
    return coverage, observations, ambiguous, resolved, scores


def project_votes(votes, sources, strategy, follow=None):
    """Return (selected side, actual selected-side mean percent), or no signal.

    Extra sources cannot veto a validated subset. Missing/ambiguous members
    cannot be replaced. Strict majorities require disagreement; dissent-follow
    requires disagreement, but need not follow a numerically minority voter.
    """
    if not sources or any(s not in votes for s in sources):
        return None
    electorate = [votes[s] for s in sources]
    counts = Counter(v["side"] for v in electorate)
    if strategy == "single":
        if len(sources) != 1 or follow is not None:
            return None
        side = electorate[0]["side"]
    elif strategy == "unanimous":
        if len(sources) < 2 or len(counts) != 1 or follow is not None:
            return None
        side = electorate[0]["side"]
    elif strategy == "majority":
        side, n = counts.most_common(1)[0]
        if len(counts) == 1 or n <= len(sources) / 2 or follow is not None:
            return None
    elif strategy == "disagree_follow":
        if len(counts) == 1 or follow not in sources:
            return None
        side = votes[follow]["side"]
    else:
        return None
    contributing = [votes[follow]] if follow else electorate
    side_probabilities = [
        v["probs"].get(side) if isinstance(v["probs"], dict) else None
        for v in contributing
    ]
    probability = (100 * sum(side_probabilities) / len(side_probabilities)
                   if side_probabilities and all(p is not None for p in side_probabilities)
                   else None)
    return side, probability


def contract_spec(edge):
    """Validate an explicit recipe; never infer certification from a label."""
    sources = edge.get("sources")
    threshold = edge.get("threshold")
    strategy, follow = edge.get("strategy"), edge.get("follow_source")
    if (not isinstance(sources, list) or not sources
            or any(s not in REMINE_SOURCES for s in sources)
            or sources != sorted(set(sources))
            or edge.get("market") not in REMINE_MARKETS
            or type(threshold) is not int or threshold not in REMINE_THRESHOLDS
            or strategy not in ("single", "unanimous", "majority", "disagree_follow")
            or (strategy == "single" and len(sources) != 1)
            or (strategy != "single" and len(sources) < 2)
            or (strategy == "disagree_follow" and follow not in sources)
            or (strategy != "disagree_follow" and follow is not None)):
        raise ValueError("invalid post-Forebet recipe")
    return {"schema": SCHEMA, "market": edge["market"], "sources": sources,
            "strategy": strategy, "follow_source": follow, "threshold": threshold}


def contract_identity(edge):
    spec = contract_spec(edge)
    encoded = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    return "pfc_" + hashlib.sha256(encoded).hexdigest()[:24]


def validate_contract(edge):
    identity = contract_identity(edge)
    if (edge.get("contract_schema") != SCHEMA or edge.get("contract_id") != identity
            or edge.get("rule") != identity or edge.get("view") != identity
            or edge.get("where") != "1=1"):
        raise ValueError("post-Forebet contract identity mismatch")
    window = edge.get("mining_window", {})
    start, split, end = (window.get(k, "") for k in ("start", "split", "as_of_exclusive"))
    for value in (start, split, end):
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError("invalid contract chronology")
    if not POST_FOREBET_START <= start < split < end:
        raise ValueError("invalid contract chronology")
    activated = edge.get("activated_as_of", "")
    if date.fromisoformat(activated).isoformat() != activated or activated < end:
        raise ValueError("activation must follow the exclusive validation boundary")
    return identity


def contract_rows(observations, ambiguous, resolved, edge, *, settled=True, stats=None):
    """Project an exact recipe; never substitute votes, sides, lines or prices.

    ``stats`` is an optional diagnostics accumulator (dict). When provided, the
    per-fixture rejection stage is counted so an operator can see WHERE a day's
    slate died - fixture/market window, electorate completeness, strategy
    satisfaction, probability threshold, completed-fixture exclusion or
    emission - without changing a single acceptance decision. Counts are
    aggregated across the whole call; they never leak fixtures, prices or
    payloads.
    """
    sources, market = edge["sources"], edge["market"]

    def _count(stage: str) -> None:
        if stats is not None:
            stats[stage] = stats.get(stage, 0) + 1

    for (key, observed_market), all_votes in observations.items():
        if key[0] < edge.get("mining_window", {}).get("start", POST_FOREBET_START):
            continue
        if observed_market != market:
            continue
        _count("fixtures_in_market_window")
        votes = {s: v for s, v in all_votes.items() if (key, market, s) not in ambiguous}
        missing = [s for s in sources if s not in votes]
        projected = project_votes(votes, sources, edge["strategy"], edge.get("follow_source"))
        if projected is None:
            # Missing/ambiguous members cannot be replaced; a complete
            # electorate that fails the strategy predicate is a disagreement.
            if missing:
                _count("electorate_incomplete")
            else:
                _count("strategy_not_satisfied")
            continue
        side, probability = projected
        if edge["threshold"] and (probability is None or probability < edge["threshold"]):
            _count("threshold_failed")
            continue
        outcome = _remine_outcome(resolved.get(key, {}), market)
        if settled and outcome is None:
            _count("outcome_missing")
            continue
        rows = [votes[s]["row"] for s in sources]
        # Live emission may not resurface completed fixtures, even if the
        # market outcome is missing (e.g. no separate half-time scores).
        if not settled and any(_score_pair(r) is not None or
                               str(r.get("status", "")).upper() in ("FT", "FINISHED", "AET", "PEN")
                               for r in rows):
            _count("completed_fixture_skipped")
            continue
        _count("emitted")
        anchor = rows[0]
        emitted = {"date": key[0], "home": anchor["home"], "away": anchor["away"],
               "league": anchor.get("league"), "kickoff": anchor.get("kickoff") or anchor.get("time"),
               "pick": side, "outcome": outcome, "avg_p": probability,
               "pick_odds": _remine_odds(rows, market, side), "source_rows": rows}
        yield emitted


def recreate_contract_views(con, edges, *, as_of=None):
    """Recreate only well-formed operational contracts in this connection.

    Consumers use current completed history, exclusive of today; their stored
    validation baseline remains immutable. One scan, no subset/threshold search.
    Missing inputs produce empty relations, never legacy substitutes.
    """
    import pandas as pd
    as_of = as_of or date.today().isoformat()
    valid = []
    for edge in edges:
        if edge.get("contract_schema") != SCHEMA:
            continue
        try:
            validate_contract(edge)
            valid.append(edge)
        except (TypeError, ValueError):
            continue
    if not valid:
        return set()
    _, observations, ambiguous, resolved, _ = collect_observations(
        con, start=min(e["mining_window"]["start"] for e in valid), as_of=as_of)
    columns = ["date", "home", "away", "league", "kickoff", "pick", "outcome", "avg_p", "pick_odds"]
    available = set()
    for edge in valid:
        rows = [{k: r[k] for k in columns}
                for r in contract_rows(observations, ambiguous, resolved, edge)]
        frame = pd.DataFrame(rows, columns=columns)
        # Empty frames need typed numeric columns for SUM/CASE consumers.
        for col in ("avg_p", "pick_odds"):
            frame[col] = pd.to_numeric(frame[col], errors="coerce").astype(float)
        for col in columns:
            if col not in ("avg_p", "pick_odds"):
                frame[col] = frame[col].astype("string")
        con.register(edge["view"], frame)
        available.add(edge["view"])
    return available



# Feature allowlist: predictions, not realized scores, HT results, prices or
# inherited Main/Forebet model inputs. Same units and builder in fit and serve.
