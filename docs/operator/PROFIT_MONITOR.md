# Recurring profit-lever monitor

The existing replay harness now supports `--profit-monitor PATH.json`.
Both daily ticket-generation/grading paths run it, read-only, after grading.
Reports use date-stamped `localdata/profit_monitor_YYYY-MM-DD.json`; intraday
runs refresh that day's report. No workflow file changes or policy promotion.

The fixed probes are live, odds floors 1.35/1.45, EV ranking, consecutive
pairing and one ticket. Each uses the production planner, faithful morning
inputs and kickoff/execution guards. Reports include ticket odds/hit rate,
one-win/one-loss days and their losses, growth, drawdown, pending coverage,
card-change counts, and chronological earlier/later windows.

These are exploratory comparisons, not proof of an edge. The median split
moves with available data and is repeatedly observed, so is NOT a fresh blind
holdout. Thirty tickets is only a noise warning threshold, not proof of
sufficiency. Use existing `--parity`, paired `--ab`, concentration analysis,
CLV and `--holdout` before proposing changes; prospective evidence is required.
Missing outcomes are not losses or replacement opportunities. Non-finite
complete-return metrics are JSON null; resolved-only metrics remain labelled.
Higher odds can lower accuracy. No monitor changes stakes, gates or frozen cards.

Local checkout smoke test: only 17 faithful candidate-days were available.
That coverage is not the full production ledger or evidence about the newly
recovered CAUTION cohort. Do not promote the largest retrospective return.
