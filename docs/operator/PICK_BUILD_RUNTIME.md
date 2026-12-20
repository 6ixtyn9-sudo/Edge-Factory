# Pick build runtime investigation

## Production evidence

Completed Actions run 50583365089 (#1629) spent 6,954.2 seconds in the
pipeline. Two `picks_today.py` builds consumed 1,606.5 + 3,253.4 seconds:
about 81 minutes, or 70% of pipeline time. Provider capture alone did not
explain this: TheOddsAPI 0.2s, OddsPAPI 74.7s, BetExplorer 126.4s.
Mining (794.9s) and restore (449.48s) are other substantial costs; this patch
does not claim to eliminate them or guarantee a particular total duration.

The final slate had 569 enrichment inputs and 43,439 raw OddsPAPI rows,
with many quotes drawn from just five newly captured fixtures. CAUTION
serving expanded the slate; no serving policy is changed by this patch.

## Profile and repair

A local cProfile test with 100 quotes / 100 picks spent 4.93s in donor join
diagnostics. Repeated matcher calls and team normalization dominated.
Diagnostics did a row-by-pick scan, followed by another row-by-pick fixture
scan. Board collection separately normalized an entire day's quotes for
every pick.

Changes:
- Deduplicate matcher-equivalent rule copies within each diagnostic call.
- Partition diagnostic candidates by the existing day/market/selection
  predicates; precompute exact/alias fixture census sets.
- Reuse one-row join verdicts only AFTER canonicalization and coherence
  gating, keyed by the resulting matcher's exact/time keys and raw-row
  names, market, selection and kickoff. All raw rows still count individually.
- Index price-board evidence by fixture, preserving ordering and refused
  quotes; retain fallback for hand-built legacy bundles.
- Partition fuzzy candidates by the existing market/selection predicates,
  retaining insertion order and historical cross-date fallback behaviour.
- Log enrichment elapsed time and per-provider diagnostic elapsed time,
  raw row count and distinct join states, with immediate flushing.

No global verdict cache, network change, disabled diagnostics, relaxed gate,
extra rebuild, selection-policy change or workflow YAML edit.

## Local measurements (synthetic, not a production rerun)

Comparing the committed baseline implementation with the patch on this
sandbox, using 569 rule copies across 100 fixtures and quotes from five
uncovered fixtures:

| Work | Baseline | Patched |
|---|---:|---:|
| Diagnostics: 100 quotes / 569 picks | 8.81s | 0.114s |
| Diagnostics: 43,439 quotes / 569 picks | not run | 14.26s |
| Board collection: 43,439 quotes / 10 unmatched picks | 9.86s | 0.00027s |

The full patched bundle construction took an additional 9.59s. Index build
cost is real and paid once per bundle; the board lookup figure excludes it.
Miss reports and board outputs compared equal. Do not extrapolate these
ratios into a promised end-to-end workflow duration. Actual benefits depend
on unique fixtures, markets and picks; a fully unique slate has less reuse.

Regression tests cover indexed/legacy lookup parity, brute-force diagnostic
parity across mixed states, per-call cache isolation and a deterministic
matcher-call bound for 569 repeated rule copies. The next deployed run must
confirm timing and slate parity at production scale. Existing in-flight runs
continue using the code checked out when they started.
