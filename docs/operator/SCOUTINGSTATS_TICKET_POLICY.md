# ScoutingStats ticket-price approval

Operator decision: accept ScoutingStats prices for live autotickets.

The existing source registry now marks `scoutingstats_odds` execution-eligible.
Enrichment uses the existing `APPROVED_DONOR_PRICE` path, clears obsolete
per-build quarantine fields, and discloses an aggregate price, **not a
named-book execution quote**. Named-book quotes retain their existing ranking
advantage. ScoutingStats cannot corroborate another source.

No changes to source fetching, freshness cutoffs, fuzzy-join quarantine,
source-conflict quarantine, ticket odds floors, stake sizing, certification,
or optional corroboration policy. No workflow changes or operator setup.

This applies to newly enriched cards after deployment. Existing frozen cards
and slips are not rewritten or automatically re-staked. Admission alone does
not guarantee a ticket: the remaining ticket-selection gates still apply.

Historical `SCOUTINGSTATS_SOLE` evidence remains readable and quarantined;
it is not retroactively relabelled as approved evidence.
