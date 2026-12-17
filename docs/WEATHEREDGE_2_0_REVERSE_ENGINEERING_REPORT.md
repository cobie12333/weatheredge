# WeatherEdge 2.0 — Reverse-Engineering Research Report

**Research baseline:** 2026-12-17  
**Repository baseline:** `main` at `c61e8d1ab381ca081f0e03eddd690ae7374b0c48`  
**Working branch:** `research/reverse-engineering-baseline`  
**Scope:** FACT (Cape Town International Airport) daily-high temperature markets on Polymarket.  
**Status:** Desk research and source-code inspection. No live API calls, database audit, wallet reconstruction, or profitability claim has been completed in this report.

## Executive conclusion

WeatherEdge already has a useful collection and research foundation. It is not yet a demonstrated trading system and it does not yet capture enough market microstructure or trader-level data to reverse-engineer how profitable participants make money.

The highest-value next step is **not a Rust rewrite or a prediction model**. It is to make the existing records trustworthy and joinable across four clocks:

1. when the weather was observed;
2. when the source published/received the observation;
3. when WeatherEdge collected it;
4. when the market book and trades changed.

We also need a fifth clock for trader activity: when a wallet's trade executed. If those clocks are not recorded with consistent UTC timestamps and source identifiers, claims about information latency or trader advantage will be unreliable.

The initial research hypothesis is:

> Some FACT weather-market opportunities may arise when a market's executable prices lag settlement-relevant weather information, or when traders interpret local meteorology better than the market. We must distinguish this from apparent edge caused by stale snapshots, non-settlement sensors, rule changes, thin liquidity, or hindsight.

**Recommendation:** preserve the existing Python/SQLite pipeline; first add a versioned contract/rules ledger, CLOB book/trade capture, public wallet activity capture, and an auditable station-geometry research layer. Keep all strategy output paper-only.

---

## A. Existing Polymarket weather-market mechanics

### A1. Settlement is contract-specific, not a generic weather observation

The Polymarket Cape Town market page for 16 December 2026 states that the outcome is determined by the highest temperature in the hourly temperature remark of a routine FACT METAR on the local observation date. It specifies tenths of a degree Celsius, rounds to the nearest whole degree with exact halves rounded upward, excludes SPECI reports, and describes a Weather Underground Daily Observations fallback if the Aviation Weather Center has no qualifying routine report by the stated deadline. It also specifies a correction/revision cutoff tied to publication of the first following-date observation or a deadline read.

Source: [Polymarket — Highest temperature in Cape Town on December 16, 2026](https://polymarket.com/event/highest-temperature-in-cape-town-on-december-16-2026).

A different historical Cape Town market page (27 September 2026) names NOAA's weather.gov time-series page as its primary resolution source and Weather Underground as fallback.

Source: [Polymarket — Highest temperature in Cape Town on September 27, 2026](https://polymarket.com/event/highest-temperature-in-cape-town-on-september-27-2026).

This establishes a critical research requirement: **do not assume one settlement regime applies to every historical date**. Save the exact rules text, source URL, market/event identifiers, retrieval time, and a content hash for every market-day. A transition date may be a useful hypothesis, but it must be verified against each market's own rules before historical labels are classified.

### A2. T-group parsing must be implemented separately from ordinary METAR temperature

For the current example rules, the qualifying temperature is the highest value in the METAR hourly temperature remark (the T-group), not simply the body temperature field. The rules exclude reports beginning with SPECI. A correction marked COR is still eligible if it is the report shown by the resolution source within the rules' allowed window.

The Aviation Weather Center API provides METAR data in raw, JSON, GeoJSON, CSV, XML and IWXXM formats, with up to the previous 30 days available through its data API. It asks users to limit request scope/frequency.

Source: [Aviation Weather Center Data API](https://aviationweather.gov/data/api/).

### A3. Important current code gap

`weatheredge/outcomes.py` creates explicitly labelled **provisional** daily highs from `metar_multi.temp_c`. That is useful for broad data QA, but it is not an authoritative settlement label. The current helper does not parse the T-group tenths field and does not filter out SPECI rows before computing its provisional maximum. Its documentation correctly says provisional rows must not be treated as settlement truth.

**Required fix before scoring:** create a settlement parser that stores, for each raw report:
- report type and correction marker;
- local observation date under the market's timezone;
- T-group temperature in tenths °C, if present;
- fallback body temperature only where the exact market rules permit it;
- whether the report qualifies under the exact market rules;
- source snapshot/retrieval time;
- rule version/hash used to classify it.

Keep provisional METAR labels, official settlement labels, and manually adjudicated labels in separate fields or tables. Never silently overwrite one with another.

### A4. Market mechanics to capture

Polymarket separates market discovery/metadata from its Central Limit Order Book (CLOB) and public user data:
- Gamma: event and market discovery, rules/metadata, outcome token IDs.
- CLOB: order books, executable prices, spreads, price history, and market WebSocket events.
- Data API: public user trades, activity, positions and closed positions.

Useful sources:
- [Polymarket Institute — exchange data for research](https://institute.polymarket.com/data)
- [Polymarket CLOB client endpoint definitions](https://github.com/Polymarket/py-clob-client/blob/main/py_clob_client/endpoints.py)

The current `market_collector.py` polls Gamma event metadata and records `outcomePrices` plus volume. This is a useful market-price snapshot, **not an order-book record** and not proof that a displayed price could be executed at meaningful size. `backfill_polymarket.py` uses CLOB `prices-history` for YES-token history, which is also not a substitute for historical bid/ask depth or fills.

**Required CLOB fields:** condition ID, event slug, market slug, outcome label, YES and NO token IDs, tick size, fee rate, best bid/ask, spread, midpoint, depth by price level, book hash, last trade, trade size, trade timestamp, source receipt timestamp, and connection/sequence health where supplied.

Do not treat midpoint or last trade as executable. For a YES purchase, model the ask-side depth consumed by the order; for a YES sale, model bid-side depth. Account for fees, tick size, partial fills and market impact.

---

## B. Public trader intelligence and wallet reconstruction

### B1. Initial target

Start with [Saburur's public Polymarket activity profile](https://polymarket.com/@saburur?tab=activity). No verified trade-level reconstruction is included here yet. A profile headline PnL or screenshot is insufficient to infer strategy, skill, or weather specialisation.

### B2. Data collection plan

Use the public Polymarket Data API for wallet activity/trades/positions and Gamma/CLOB metadata to resolve market and token IDs. The Polymarket Institute research page documents public trade queries and wallet-level closed-position/value lookups.

For every returned trade retain the raw JSON and record:
- proxy wallet/address;
- transaction/trade ID and timestamp;
- market condition ID, event slug, market slug;
- asset/token ID and outcome;
- BUY/SELL;
- price, size, notional, fee if exposed;
- transaction hash and related identifiers if exposed;
- collection timestamp and pagination cursor.

Join trades to the exact market rule snapshot and the weather/market data available **at that trade timestamp**. Do not join only by date or market title.

### B3. Reconstruct positions carefully

A trade tape is not automatically a position ledger. Rebuild inventory by wallet + token using signed share changes, account for buys/sells, redemptions/settlement, and preserve unmatched or ambiguous events. Cross-check reconstructed open/closed positions against the Data API's position endpoints where possible.

Report:
- realised and unrealised PnL separately;
- average entry and exit price;
- net shares and exposure by bucket;
- holding time;
- turnover and concentration;
- results by market category and time-to-resolution;
- performance after fees where fee data is available;
- worst drawdown and losing streaks;
- trade count and sample size.

### B4. Inference limits

Public wallet data cannot reveal off-platform hedges, other wallets under common control, private information, funding constraints, or the trader's full portfolio. Wallet clustering is probabilistic and must not be presented as identity proof. Distinguish:
- **Observed:** a wallet bought token X at price P and time T.
- **Inferred:** the trade may have been forecast-driven or information-driven.
- **Unknown:** the trader's actual thesis or complete risk exposure.

Do not rank wallets by raw PnL alone. Survivorship bias, market selection, capital size and unresolved positions can make headline leaderboards misleading.

---

## C. FACT information sources and update characteristics

### C1. Existing integrations found in the repository

| Source | Current repository state | Research use | Limitation to record |
|---|---|---|---|
| AviationWeather METAR | Multi-airport live collector exists; stores obs time, receipt time, fetch time, raw report | Primary current settlement-relevant observation feed where rules specify it | API publication/receipt timing is not the same as our poll timing |
| FACT legacy METAR | Legacy collector and lag analysis exist | Historical lag study | Legacy import convention and table mirror require care |
| Weather Company PWS | Current and rapid collectors exist; require API key and enabled, verified, live-verified stations | Local microclimate and lead/lag research | PWS is not the settlement sensor; API quota and station uptime matter |
| SAWS | Schema/tables and a separate `src/weatheredge` collector exist | Local forecast/observation comparison | The active flat-package `live_runner` does not import the `src` SAWS collector |
| Open-Meteo | Live forecast-vintage capture and historical backfill modules exist | Forecast baseline and vintage comparison | Default live model is GFS; response shape/API call still needs live verification |
| Polymarket Gamma | Live event/market snapshot collector exists | Market discovery and coarse price snapshots | Not executable order-book data |
| Polymarket CLOB history | Backfill script exists | Historical YES token price series | Not historical depth or fills |
| Windy | Mentioned in project narrative/research context | Potential spatial context | No Windy collector/module was found in the current main tree inspected |
| Solar/cloud/radiation | No corresponding live time-series collector found in inspected main tree | Important drivers of Tmax | Missing dataset, not a feature we can assume is available |

### C2. Latency must be decomposed

For each weather observation preserve:
1. observation timestamp;
2. provider receipt/publication timestamp (when available);
3. first time our collector could retrieve it;
4. time it was stored;
5. first market-book/trade reaction;
6. time of our next poll/stream event.

The existing FACT lag analysis correctly warns that `receipt_time → fetched_at` is only an upper bound because it conflates API availability with our poll interval. Keep that distinction. Do not claim that a public API is slow merely because our collector polls slowly.

### C3. Forecast vintages

The current `forecast_capture.py` stores hourly Open-Meteo forecasts every six hours through `live_runner`, by airport/model/valid time/lead. The default is GFS seamless only. This is valuable because it preserves a forecast before the outcome is known.

Next:
- capture at least two independent forecast models if API access/quotas allow;
- preserve model run/issue time and retrieval time separately;
- record forecast source and raw response/version;
- do not overwrite old vintages;
- compare like-for-like lead times;
- verify live responses and timezone semantics on the laptop.

---

## D. FACT geography and directional sensor research

### D1. Existing station metadata

The canonical airport registry currently records FACT at `(-33.97403, 18.60433)`. The PWS registry lists several FACT-area candidates, including IMATRO4, IMATRO5 and IBELLV58, but the checked-in notes mark these candidates offline/disabled. The 65-entry watchlist is seeded as unverified and disabled until a live API probe succeeds.

This is **repository metadata**, not a statement about the current contents of the user's ignored local SQLite database. The runtime database is not in Git and was not available during this source inspection. Run the local database audit and inspect current station status before concluding which sensors are live.

### D2. Correct upstream/downstream definition

Wind direction is conventionally the direction **from which** the wind originates. For a station to be a candidate upstream sensor for FACT, its bearing from FACT should be reasonably aligned with the wind's source direction, subject to local terrain/coastline effects. Do not classify a station as upstream by distance alone.

For each station:
- verify provider identity and coordinates;
- calculate great-circle distance and initial bearing from FACT;
- record elevation and siting if available;
- calculate angular difference between station bearing and observed wind-from direction;
- calculate a continuous directional relevance score (for example, cosine of angular difference), not a brittle binary label;
- retain wind speed and calm/variable flags;
- test multiple wind layers/sources where possible.

A simple directional score is a **candidate feature**, not proof of air-mass transport. Local terrain, sea breezes, boundary-layer mixing and station exposure can break the simple geometry.

### D3. Research experiment

For each eligible PWS observation and FACT target:
- align timestamps in UTC;
- calculate temperature anomaly relative to FACT and recent local baseline;
- calculate warming/cooling rates over fixed windows;
- calculate upstream alignment under contemporaneous wind;
- test whether station changes precede FACT changes by 5/10/15/30/60 minutes;
- compare against a persistence-only FACT baseline and METAR-only baseline;
- stratify by wind regime (offshore, onshore/sea-breeze, weak/variable, frontal);
- evaluate only periods with verified station identity, freshness, QC and adequate coverage.

Use chronological day-level train/test splits. Avoid using a station's future observation or a later wind direction to classify an earlier signal.

The result we want is a measured out-of-sample reduction in FACT temperature/Tmax error or improved bucket calibration, with confidence intervals. If no improvement appears, reject the feature.

---

## E. Market microstructure and candidate inefficiencies

The current repository captures Gamma outcome prices and periodic price history, but not a live CLOB book. This prevents reliable measurement of executable edge, spread, depth, queue position, or short-lived repricing.

Candidate hypotheses to test (not established edges):

1. **Observation repricing lag:** a qualifying routine METAR arrives, but one or more bucket books remain stale.
2. **Forecast-vintage lag:** a new model run changes the distribution, while market prices adjust slowly.
3. **Directional sensor lead:** an independently verified upstream station predicts a later FACT temperature change.
4. **Settlement-rule misunderstanding:** participants price using ordinary METAR temperature, SPECI, a different station, or the wrong date boundary.
5. **Bucket coherence failure:** bucket prices imply an incoherent distribution after accounting for mutually exclusive outcomes and spread.
6. **Thin-book illusion:** a bucket appears cheap at the top level but cannot be bought at the displayed price for meaningful size.
7. **Trader timing pattern:** a wallet repeatedly enters before a measurable information event.
8. **Cross-date/cross-city inconsistency:** related markets diverge beyond what shared weather drivers justify.

For every signal, store the exact input timestamps, rule version, model version, estimated probability, book snapshot, executable average price for fixed sizes, fees and simulated fill assumptions.

A displayed 19¢ quote is not automatically a 19¢ executable entry. The ask size at 19¢ may be tiny or absent by the time an order arrives.

---

## F. Strategy reconstruction matrix

| Strategy hypothesis | Required data | Entry/exit reconstruction | Main falsification test |
|---|---|---|---|
| Early forecast positioning | Archived model vintages, wallet trades, books | Entry after forecast issue; exit/settlement | Does it beat same-lead model baseline after costs? |
| Intraday observation positioning | Raw METAR/T-group, receipt/fetch times, books/trades | First eligible report and subsequent book response | Was the report already priced before it was observable to us? |
| Upstream sensor positioning | Verified PWS history, geometry, wind, FACT observations | Sensor anomaly and subsequent market trade | Does upstream feature beat FACT-only model out of sample? |
| Forecast revision | Model issue/run history and market books | Revision timestamp vs first executable price change | Is the apparent lag just our poll interval? |
| Bucket mispricing | Full outcome distribution and depth | Buy/sell each outcome at executable size | Does net edge survive fees, spread and depth? |
| Liquidity provision | Book updates, cancellations, trades, fee/reward data | Quote placement, inventory and adverse selection | Are fills profitable after inventory markout and adverse selection? |
| Wallet replication | Public trades, positions, market/rule snapshots | Reconstruct signals and delay our hypothetical entry | Does delayed replication retain positive net expectancy? |
| Cross-market relative value | Related market prices and weather covariates | Simultaneous or sequential paired entries | Are apparent discrepancies just different settlement rules/basis? |

Do not implement all strategies at once. Start with the hypotheses that can be falsified using existing historical data.

---

## G. Required datasets and minimum event schema

### G1. Preserve raw evidence

The database should be append-only for source observations and market events. Corrections should be represented as new source versions, not silent edits.

Minimum common fields:
- `source`, `source_record_id`, `entity_id`;
- `event_time_utc`, `source_published_at_utc` (nullable), `received_at_utc`, `stored_at_utc`;
- `raw_payload` or immutable payload reference;
- parser/schema version;
- quality flags and failure reason.

### G2. Additional tables recommended

Do not alter existing tables until a migration plan and local DB backup exist. Proposed logical tables:

- `market_rule_snapshot`: event/market IDs, market date, rule text, resolution URL(s), captured time, rule hash, parser version.
- `market_token`: condition ID, token ID, outcome label, YES/NO mapping, tick size, fee metadata.
- `clob_book_snapshot`: token ID, timestamp, bids/asks as normalized levels or compact raw JSON, hash, source.
- `clob_trade`: trade ID, token ID, price, size, side, timestamp, maker/taker fields if exposed, raw payload.
- `wallet_trade`: wallet, trade ID, market/token, side, price, size, timestamp, raw payload.
- `wallet_position_snapshot`: wallet, token, shares, average price/value, capture time, source.
- `station_metadata_version`: station ID, provider, coordinates, elevation, verified status, validity dates, metadata source.
- `station_feature_snapshot`: FACT target time, station, distance, bearing, wind-relative angle, directional score, temperature anomaly/trend, freshness/QC.
- `settlement_observation`: market/rule ID, raw METAR, T-group value, qualifying flag, local date, source retrieval time.
- `research_signal`: strategy/version, market, estimated probability, executable price/size, expected value, decision timestamp, reasons and evidence references.
- `paper_order` / `paper_fill`: simulated order intent, book state, partial fills, fees, slippage and cancellation reason.

Use integer epoch milliseconds or ISO-8601 UTC consistently. Keep local market date and timezone as explicit fields; never derive a market day from UTC date alone.

---

## H. Data collection architecture

### Keep the existing foundation

- Python remains the orchestration and research layer.
- SQLite remains the local operational database.
- Parquet can be added for compact immutable research exports if the data volume warrants it.
- Rust is optional for a measured bottleneck, not a starting requirement.

### Proposed collection path

1. **Gamma discovery:** resolve market-day event and exact outcome tokens/rules.
2. **CLOB REST bootstrap:** obtain initial books, tick sizes, fee rates and metadata.
3. **CLOB market WebSocket:** capture book changes/trades with reconnect and resubscription logic; periodically reconcile against REST snapshots.
4. **Data API wallet collector:** collect public wallet trades/activity/positions with pagination and raw payload retention.
5. **Weather collectors:** retain current METAR/PWS/forecast collectors; add rule-aware T-group parsing and source timestamp QA.
6. **Feature builder:** derive station geometry and lag features from immutable raw observations.
7. **Research engine:** independent probability estimates and strategy replay.
8. **Paper execution simulator:** consume historical/live books and model fills conservatively.

### Rust decision

Do not rewrite the Python collectors now. First benchmark event rates, CPU, memory, dropped messages and reconnect behaviour on the actual antiX laptop. If the WebSocket collector is demonstrably the bottleneck, prototype that one component in Rust (Tokio + tungstenite/appropriate maintained client + serde), keeping the same event schema. Python remains the modelling layer.

---

## I. Research experiments ranked by information value

| Rank | Experiment | Why first | Pass criterion |
|---:|---|---|---|
| 1 | Local DB audit and coverage map | We do not know what usable data actually exists | Exact counts, date coverage, gaps and source health for FACT, PWS, markets, forecasts and outcomes |
| 2 | Per-market rule archive + T-group settlement parser | Prevents target-label contamination | Reproduce a sample of resolved market outcomes from archived rule text and source reports |
| 3 | CLOB book capture for all FACT buckets | Establishes executable prices, spread and depth | Reconciled snapshots and measured capture gaps/reconnects |
| 4 | Forecast-vintage scoring | Determines baseline skill | Walk-forward scores by lead/model against correct settlement labels |
| 5 | FACT directional sensor study | Tests the user's upstream-sensor hypothesis | Out-of-sample improvement over FACT-only baseline |
| 6 | Saburur wallet reconstruction | Tests whether public behaviour is informative | Reconciled trade/position ledger with strategy-level performance and limitations |
| 7 | Event-time repricing study | Measures actual market reaction speed | Distribution of time from source availability to executable book repricing |
| 8 | Strategy replay | Converts findings into paper PnL | Positive net expectancy with conservative fills on unseen dates |

A null result is useful. No strategy is promoted because it produces a compelling chart or a handful of correct calls.

---

## J. Risks, unknowns and falsification discipline

### Known risks
- Market rules can change between dates; historical outcomes need date-specific rule snapshots.
- Nearby PWS sensors are not settlement sensors and may be offline, poorly sited, stale or QC-failed.
- Wind direction alone does not prove air-mass transport.
- Public API timestamps do not necessarily reveal when data first became available to all traders.
- Gamma snapshots and CLOB prices-history do not reconstruct historical order-book depth.
- Thin liquidity can make theoretical edge untradeable.
- Wallet PnL may omit hedges, other wallets and unresolved risk.
- Forecast archives may have sparse lead-time coverage and model changes.
- Provisional METAR highs are not settlement truth.
- Multiple testing across many buckets, stations and time windows creates false discoveries.

### Required falsification questions
For every proposed edge, ask:
1. Does it survive a later, unseen time period?
2. Does it beat a simple baseline?
3. Does it survive fees, spread, slippage and conservative fills?
4. Does it remain after removing stale/low-quality observations?
5. Does it survive rule-regime stratification?
6. Does it persist across wind regimes and station subsets?
7. Is the signal available before the executable price moves?
8. Can another researcher reproduce it from stored raw data?

No live orders. No private keys. No automatic wallet copying.

---

## K. Repository-specific implementation plan

### What exists on `main` at the inspected commit

- `weatheredge/schema.sql`: raw and multi-airport METAR, PWS, market price, outcome, forecast history and collection log tables.
- `multi_metar_collector.py`: multi-airport METAR capture with observation and receipt times.
- `pws_discovery.py`, `pws_live_activation.py`, `pws_multi_collector.py`, `pws_rapid_collector.py`: PWS watchlist, live verification and collection.
- `market_collector.py`: Gamma event/bucket snapshot collection.
- `backfill_polymarket.py`: historical CLOB YES-token price history.
- `forecast_capture.py`: live Open-Meteo forecast vintages; default GFS model, scheduled every six hours by `live_runner.py`.
- `outcomes.py`: provisional METAR-derived labels, manual settlement labels and FACT METAR mirroring.
- `analysis/lag_analysis.py`: FACT legacy-table lag analysis with explicit limitations.
- `evaluation.py` and `demand_experiment.py`: scoring/bootstrap/walk-forward utilities for the separate demand experiment.
- `go_live.py` and `live_runner.py`: supervised launcher and resilient periodic collectors.
- `tests/`: tests for evaluation, forecast capture, outcomes and resilience.

### Gaps found by source inspection

1. No CLOB live order-book snapshot or market-WebSocket collector found in the inspected `main` tree.
2. No public wallet trade/position collector or wallet reconstruction module found.
3. No independent bucket probability model or trading signal engine found in the inspected `main` tree.
4. Gamma market snapshots are periodic and not executable depth.
5. Current provisional outcome calculation uses parsed `temp_c`, not the current market's T-group/qualifying-report settlement logic.
6. The `src/weatheredge` package contains a separate SAWS collector implementation, while the active flat-package `live_runner` imports the top-level `weatheredge.*` collectors. Decide and document one canonical import/package path before integrating SAWS.
7. The current `pws_registry.py` checked into Git marks the small set of named FACT candidates offline/disabled. The 65 watchlist candidates are seeded unverified/disabled. Local DB state may differ and must be audited.
8. `airports.py` provides one canonical FACT coordinate, but historical/other code paths should be checked for duplicated coordinates before using distances or station bearings.

### Work sequence

**Step 0 — inspect real data (no schema changes).**
Run:
`python tools/db_audit.py weatheredge/weatheredge.db`

Export counts and coverage for:
- METAR by station/day/report type;
- PWS by station/day/QC/freshness;
- forecast vintages by model/lead/date;
- market snapshots by date/bucket/source;
- provisional versus manual settlement labels;
- collection success/failure and time gaps.

**Step 1 — settlement truth.**
Archive exact rules for a sample of old and current FACT markets. Implement a pure parser for the rule-relevant METAR T-group and report eligibility. Add tests for negative temperatures, exact half rounding, missing T-group, SPECI exclusion, COR handling, local date boundaries, fallback source and revision cutoff. Do not migrate historical labels until they can be re-derived and audited.

**Step 2 — CLOB observability.**
Add read-only CLOB bootstrap + market WebSocket collector. Start with FACT only. Store all buckets/token IDs, book levels, trades, source timestamps and connection health. Reconcile stream state with periodic REST snapshots. Add a test fixture for reconnect, duplicate/out-of-order event handling and malformed messages.

**Step 3 — wallet reconstruction.**
Add Data API collector for Saburur, with pagination, rate-limit handling and raw payload storage. Reconstruct token inventory and realised/unrealised PnL. Cross-check against public position/closed-position endpoints. Expand to additional wallets only after the pipeline is correct.

**Step 4 — directional sensor features.**
Build bearing/distance and wind-relative features from verified station metadata. Do not activate unverified candidates or infer station coordinates from station names. Compare station leads against FACT-only baselines.

**Step 5 — probability and replay.**
Implement bucket probability estimates only after correct labels and market books exist. Evaluate calibration and executable returns chronologically, with fees and conservative fill assumptions.

**Step 6 — Rust benchmark.**
Benchmark the Python WebSocket collector on the laptop. Port only the measured bottleneck, if any, to Rust. Keep the storage contract stable.

### Immediate next command on the user's antiX machine

```bash
python tools/db_audit.py weatheredge/weatheredge.db
```

Share the resulting report before any database migration or collector rewrite. The Git repository excludes the SQLite database, so source inspection alone cannot tell us how many clean historical days or live-verified sensors are actually available.

---

## Source references

- [Polymarket FACT daily-high market example, 16 Dec 2026](https://polymarket.com/event/highest-temperature-in-cape-town-on-december-16-2026)
- [Polymarket FACT daily-high market example, 27 Sep 2026](https://polymarket.com/event/highest-temperature-in-cape-town-on-september-27-2026)
- [Polymarket Institute — public exchange data research guide](https://institute.polymarket.com/data)
- [Polymarket CLOB client endpoint definitions](https://github.com/Polymarket/py-clob-client/blob/main/py_clob_client/endpoints.py)
- [Aviation Weather Center Data API](https://aviationweather.gov/data/api/)
- [WeatherEdge source repository](https://github.com/cobie12333/weatheredge)

**Evidence status:** Repository statements above were derived from source files on the inspected `main` commit. External market-rule statements are examples from the linked dated market pages, not a claim that every historical market used the same rules. No local SQLite data, live endpoints, wallet history, or strategy returns were inspected for this report.
