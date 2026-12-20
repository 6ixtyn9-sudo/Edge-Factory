# Revalidation CAUTION serving

Operator decision: restore picks from previously activated contracts held only
for failed current revalidation. This deliberately relaxes the serving policy;
it is not renewed certification or proof of positive expected returns.

A candidate qualifies only with the exact `current_revalidation_not_passed`
hold, a prior activation date, `reproduced_at_activation` verification and a
stored statistical pass. Normal contract identity and chronology validation
still runs. A bench, bench history, DEAD/DECAYING verdict, retired status, shadow
status, or unverified/new research candidate does not qualify.

Emitted rows retain `contract_status=candidate`, `contract_holds` and
`revalidation_caution=true`. Their bucket is capped at CAUTION even when the
stored decay verdict is HEALTHY. Context vetoes, missing/suspect prices,
prematch timing, exact electorate/threshold, ticket-selection rules and sizing
remain unchanged. Registry status and frozen slips are not rewritten.

The existing official and intraday two-pass build/capture flow supplies new
cards after deployment. No workflow edits or manual setup are required. Picks
and tickets are not guaranteed if no upcoming fixtures pass the remaining gates.

Diagnostics now read source observations even with no serving contracts, and
activation output separates statistical passers from actually certified
operational contracts.
