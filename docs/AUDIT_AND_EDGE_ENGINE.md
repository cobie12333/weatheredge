# WeatherEdge audit, repairs and edge-testing engine

Branch `audit/weatheredge-repair`, built on top of PR #13 (`solar-heating-intelligence`).
Research and paper trading only. Nothing here places orders.

## What is and is not established

- **Established:** the software passes its tests (75 tests, standard library `unittest`), and the edge engine
  correctly detects a planted signal and stays quiet on pure noise in SYNTHETIC data.
- **NOT established:** that any feature improves real temperature prediction, or that any market is mispriced.
  The repository contains no real data and the sandbox that did this work could not reach Open-Meteo, so the
  engine has **not been run on your real `weatheredge.db`**. Run it there (below) before believing anything.
- **Open-Meteo parsing is untested against the live API.** It is tested against fixtures shaped like the documented
  responses. Check the first rows written on your machine.

## Audit findings (PR #13 and surrounding code)

| # | Finding | Status |
|---|---|---|
| 1 | Dashboard read `solar_forecast_multi`, which only the collector created, so a fresh database crashed it; it also referenced an undefined name | Fixed: table now in `schema.sql`; dashboard rewritten; regression tests |
| 2 | `go_live.py` printed a literal `\n` on shutdown (doubled escape) | Fixed; regression test |
| 3 | `forecast_capture` and `solar_capture` each called Open-Meteo for the same temperature series (two calls per airport) and used unrelated schedules | Fixed: one multi-model request per airport; temperature mirrored into `forecast_history_multi` with `INSERT OR IGNORE`, so earlier rows are never altered |
| 4 | Solar capture cadence was "every N seconds since process start", so a restart shifted the sampling phase | Fixed: fixed UTC six-hour slots; an empty run retries after 30 minutes |
| 5 | One failing model or airport could abort the whole capture | Fixed: per-airport isolation, per-model retry, partial failures logged |
| 6 | `market_collector` polls only the current local date, so the final resolved prices of a market were never captured after local midnight | Fixed in `live_runner`: hourly poll of yesterday's market |
| 7 | Backfilled forecast rows store the backfill run time in `fetched_at`; used naively this leaks the future into any evaluation | Handled in `edge_features`: such rows count as available at `valid_time - lead_hours`; leakage test |
| 8 | Unused `POLYMARKET_WALLET_PRIVATE_KEY` setting in `src/weatheredge/config.py` | Removed (it was read from an env var and used nowhere); guard test against order-placing code |
| 9 | A second, nested package tree at `weatheredge/src/weatheredge/` duplicates collectors | **Not changed.** Listed for your decision; I did not delete anything |

Not audited in depth: performance on the 3.5 GB laptop was not measured. The engine is standard library only and
the full test suite (including 30-seed false-positive checks) runs in about 25 s here, but that is not your hardware.

## Edge engine

`python -m weatheredge.edge_engine --db weatheredge.db --stations FACT`
writes `reports/edge_report.json` and `reports/edge_report.md` (the live runner also does this daily, read-only).

Design rules, each covered by a test:

- **Point-in-time features.** A METAR counts only once received; a forecast vintage only if issued at or before the
  decision time. Tests add future data and check the features do not change.
- **Walk-forward, embargoed.** A row is predicted by a model fitted only on rows at least 2 days earlier.
  Corrupting the last outcome must not change any earlier prediction (tested).
- **Simple models first.** Target is the residual of (raw forecast floored by the max already observed); the
  reference is an intercept-only bias correction. Each of ten feature groups is added alone (ridge regression)
  and compared on identical rows with a block bootstrap. A group counts as helpful only if the CI is entirely below
  zero, n is large enough, and a Bonferroni-adjusted alpha (0.05/10) is met.
- **Market layer.** Normal(prediction, sigma) bucket probabilities, sigma from earlier out-of-sample errors only,
  compared with market prices at the same decision time. Simulated trades pay an ASSUMED half spread (1 c) and an
  ASSUMED 2% fee on winnings; both are parameters, not measurements. Prices are Gamma mid/last prices, not an
  order book. A market verdict needs at least 60 usable settled days; provisional (METAR-derived) outcomes are never
  used to settle a market.
- **Verdict values:** `INSUFFICIENT_DATA`, `NO_EDGE_DETECTED`, `POTENTIAL_EDGE_RESEARCH_ONLY`. There is no
  "profitable" verdict.

Synthetic checks (`tests/synth.py`, not real weather):
a planted solar effect is detected and irrelevant groups are not flagged; 0 of 30 pure-noise datasets produced a
false feature claim (with and without the multiple-comparison correction, so the correction is precautionary);
an efficient synthetic market is not reported as an edge; a mispriced one yields positive simulated P&L.

## Dashboard (`python -m weatheredge.solar_dashboard`, port 8421)

Observed (METAR), forecast (Open-Meteo, per model), model prediction and market are tagged separately. Shows
current temperature and 3 h trend, solar and cloud profile, wind arrows, model comparison and spread, predicted daily
maximum with an 80% range (only when out-of-sample sigma exists), market price versus model probability, historical
accuracy, and the report verdict with its age. A stale report is flagged.

## Remaining limitations

1. No real-data evidence yet (see top). The engine needs weeks to months of vintage data; the market verdict needs 60+ settled days.
2. `parse_bucket` is written against assumed Polymarket label formats and is unverified; unparseable labels are counted, not guessed.
3. Forecast vintages: Open-Meteo returns the latest model run, and `fetched_at` is when we asked, so true model-run times are approximated by fetch time.
4. METAR temperatures are whole degrees C; the settlement source may differ from METAR. Outcomes from METAR are marked provisional.
5. Feature groups are selected on the same history used to report them; forward performance is unproven.
6. No order-book depth, so spread and slippage are assumptions.
7. Nearby-station features only work if PWS collection is enabled and valid.

## Next steps, in priority order

1. Run the engine on the real database and read `reports/edge_report.md`; check the first `solar_forecast_multi` rows against Open-Meteo.
2. Verify `parse_bucket` against a few real stored bucket labels.
3. Decide what to do with the nested `weatheredge/src/weatheredge/` tree.
4. Let data accumulate; re-run weekly; do not act on any market verdict before 60 settled days.
5. Add order-book snapshots (not only Gamma prices) so spread is measured, then replace the assumed spread/fee.
