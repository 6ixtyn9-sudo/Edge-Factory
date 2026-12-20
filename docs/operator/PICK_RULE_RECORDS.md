# Rule evidence alongside picks

This is presentation wiring for existing machinery, not another ROI calculator.
`scripts/audit_recent_picks.py` already writes
`localdata/picks_audit_rolling.json -> rule_performance_windows.rules`.
The daily text report and operational notifier now read that output once and
join by exact `contract_id`, falling back to the exact `edge_rule`/`rule` key
only when no contract ID is present. Display labels, teams and bucket records
are never used as substitute joins.

Per-pick detail shows:
- Stored rule key, current registry status and audit end date.
- Historical validation ROI/hit rate, settled/priced sample sizes, validation
  interval `[split, as_of_exclusive)` and the recorded historical price basis.
- Existing since-activation and last-30-day recorded-pick metrics, with dates
  and archive coverage counts.

Historical validation is explicitly NOT live performance. Operational windows
are recorded PICK ROWS (including skipped/watchlist rows), not ticket returns;
priced ROI may include quarantined/fallback quotes, as in the full audit.
Missing values remain unavailable; older audit end dates are labelled STALE.
Future audit windows are refused. Legacy picks without an exact record are
not assigned another rule's history.

The join is an in-memory display overlay only. No new ledger, retrospective
rule replay, additional warehouse/settlement query, archive backfill, changed
pick identity, selection/sizing change, or workflow YAML change is involved.
Daily reports are re-rendered after the existing audit step finishes, without
running a second audit. Intraday notifications sent before that step can use
the previous audit and show its end date (and STALE if on an earlier date).
Existing frozen archives and sent-message dedupe keys remain unchanged.
