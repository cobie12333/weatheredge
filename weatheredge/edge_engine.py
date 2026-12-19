#!/usr/bin/env python3
"""Edge-testing engine: does any information beat the baseline, and does it beat the MARKET?

Standard library only. Research use only; nothing here places orders.

Method (all chronological, out of sample):
  * For each (station, market date, decision point) build features using only
    information available at the decision time (see edge_features).
  * Target = actual daily max. Baseline = raw forecast (floored by the max
    already observed). Models predict the RESIDUAL (actual - baseline).
  * Walk-forward: a row is predicted by a model trained only on rows whose
    market date is at least `embargo_days` earlier. Refit every `refit_days`.
  * Each feature group is tested alone against the intercept-only ("bias
    correction") model on the SAME rows with the SAME training pool. A group
    "helps" only if the block-bootstrap CI of the loss difference is entirely
    below zero and n >= MIN_N_FOR_VERDICT. Ten groups are tested per decision
    point, so the CI uses a Bonferroni-adjusted alpha (0.05 / 10) as a safeguard.
    (Measured on 30 synthetic pure-noise datasets: 0 false claims with the
    correction and 0 without it, so the correction is precautionary here, not
    shown to be necessary.)
  * Market layer: probabilities from Normal(prediction, sigma), sigma from
    earlier out-of-sample errors only; compared with market prices at the same
    decision time; simulated trades pay an assumed spread and fee. Provisional
    (METAR-derived) outcomes are NEVER used to settle market trades.

Usage:
    python -m weatheredge.edge_engine --db weatheredge.db --stations FACT \
        --out reports/edge_report.json --markdown reports/edge_report.md
"""
import argparse
import json
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import evaluation as ev
from .airports import AIRPORT_BY_ICAO
from .edge_features import (ALL_FEATURES, DECISIONS, FEATURE_GROUPS, build_features,
                            decision_time_utc, iso_z, local_day_bounds_utc)
from .outcomes import is_provisional, parse_utc

MIN_TRAIN = 30
EMBARGO_DAYS = 2
REFIT_DAYS = 7
RIDGE_LAMBDA = 3.0
MIN_SIGMA_HISTORY = 20
GROUP_ALPHA = 0.05 / 10   # Bonferroni over the ten feature groups tested per decision point
MIN_MARKET_DAYS = 60          # settled market days before any market verdict is allowed
DEFAULT_PRIMARY_MODEL = "gfs_seamless"
US_STATIONS = {"KATL", "KSFO", "KSEA", "KBKF"}  # markets assumed to quote whole degrees F; verify per market


# ---------------------------------------------------------------- statistics
def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def summarize_errors(errors):
    """errors = prediction - actual."""
    if not errors:
        return {"n": 0, "mae": None, "rmse": None, "bias": None}
    n = len(errors)
    return {"n": n, "mae": sum(abs(e) for e in errors) / n,
            "rmse": math.sqrt(sum(e * e for e in errors) / n), "bias": sum(errors) / n}


def _mean(v):
    return sum(v) / len(v) if v else None


def _std(v):
    if len(v) < 2:
        return None
    m = _mean(v)
    return math.sqrt(sum((x - m) ** 2 for x in v) / (len(v) - 1))


# ------------------------------------------------------------------- dataset
def load_outcomes(con, icao):
    return {r["market_date"]: {"y": float(r["actual_max_c"]), "settled": not is_provisional(r["source_url"])}
            for r in con.execute("SELECT market_date, actual_max_c, source_url FROM outcome_multi WHERE station_id=?", (icao,))}


def build_dataset(con, icao, decisions, primary_model, include_provisional=True):
    """Rows per decision label, chronological. Each row: date, y, settled, base, feats."""
    outcomes = load_outcomes(con, icao)
    data = {label: [] for label in decisions}
    for ds in sorted(outcomes):
        o = outcomes[ds]
        if not include_provisional and not o["settled"]:
            continue
        d = date.fromisoformat(ds)
        for label in decisions:
            f = build_features(con, icao, d, label, primary_model)
            if f is None:
                continue
            data[label].append({"date": d, "y": o["y"], "settled": o["settled"], "base": f["base"], "T": f["T"], "feats": f})
    return data


# -------------------------------------------------------------- walk-forward
def _standardize(train_x):
    k = len(train_x[0])
    means = [_mean([r[j] for r in train_x]) for j in range(k)]
    stds = [(_std([r[j] for r in train_x]) or 1.0) or 1.0 for j in range(k)]
    return means, stds


def fit_residual_model(train, feat_names, lam=RIDGE_LAMBDA):
    resid = [r["y"] - r["base"] for r in train]
    if not feat_names:
        return {"feats": [], "means": [], "stds": [], "coef": [_mean(resid)]}
    xs = [[r["feats"][f] for f in feat_names] for r in train]
    means, stds = _standardize(xs)
    design = [[1.0] + [(x[j] - means[j]) / stds[j] for j in range(len(feat_names))] for x in xs]
    return {"feats": list(feat_names), "means": means, "stds": stds, "coef": ev.fit_ridge(design, resid, lam=lam)}


def predict_residual(model, feats):
    if not model["feats"]:
        return model["coef"][0]
    row = [1.0] + [(feats[f] - model["means"][j]) / model["stds"][j] for j, f in enumerate(model["feats"])]
    return ev.predict(model["coef"], row)


def walk_forward(rows, feat_names, min_train=MIN_TRAIN, embargo_days=EMBARGO_DAYS, refit_days=REFIT_DAYS):
    """Out-of-sample predictions. `rows` must be chronological and (if feat_names) have every feature."""
    out, model, fit_date, n_train = [], None, None, None
    for i, row in enumerate(rows):
        cutoff = row["date"] - timedelta(days=embargo_days)
        if model is None or (row["date"] - fit_date).days >= refit_days:
            train = [r for r in rows[:i] if r["date"] <= cutoff]
            if len(train) < min_train:
                model = None
                continue
            try:
                model = fit_residual_model(train, feat_names)
            except ValueError:  # singular design: skip this refit rather than fabricate coefficients
                model = None
                continue
            fit_date, n_train = row["date"], len(train)
        pred = row["base"] + predict_residual(model, row["feats"])
        out.append({"date": row["date"], "y": row["y"], "base": row["base"], "pred": pred,
                    "settled": row["settled"], "T": row["T"], "n_train": n_train})
    return out


def _complete(rows, feat_names):
    return [r for r in rows if all(r["feats"].get(f) is not None for f in feat_names)]


def compare_alpha(loss_model, loss_ref, alpha=0.05, block=7, n_boot=4000, seed=0):
    """Like evaluation.compare, but with an explicit alpha (used for multiple-comparison control)."""
    n = len(loss_model)
    if n < ev.MIN_N_FOR_VERDICT:
        return {"n": n, "verdict": "insufficient_data", "mean_diff": None, "ci_lo": None, "ci_hi": None, "alpha": alpha}
    diffs = [a - b for a, b in zip(loss_model, loss_ref)]
    m, lo, hi = ev.block_bootstrap_ci(diffs, block=block, n_boot=n_boot, alpha=alpha, seed=seed)
    verdict = "model_better" if hi < 0 else ("baseline_better" if lo > 0 else "no_difference_detected")
    return {"n": n, "mean_diff": m, "ci_lo": lo, "ci_hi": hi, "verdict": verdict, "alpha": alpha,
            "mean_loss_model": sum(loss_model) / n, "mean_loss_reference": sum(loss_ref) / n}


def _verdicts(model_preds, ref_preds, alpha=0.05):
    """Paired comparison on identical rows. Lower loss is better."""
    by_date = {p["date"]: p for p in ref_preds}
    pairs = [(m, by_date[m["date"]]) for m in model_preds if m["date"] in by_date]
    abs_m = [abs(m["pred"] - m["y"]) for m, _ in pairs]
    abs_r = [abs(r["pred"] - r["y"]) for _, r in pairs]
    sq_m = [(m["pred"] - m["y"]) ** 2 for m, _ in pairs]
    sq_r = [(r["pred"] - r["y"]) ** 2 for _, r in pairs]
    return {"abs_error": compare_alpha(abs_m, abs_r, alpha), "sq_error": compare_alpha(sq_m, sq_r, alpha)}


def evaluate_label(rows):
    """Baselines, bias correction and every feature group for one decision label."""
    res = {"n_rows": len(rows), "n_settled": sum(r["settled"] for r in rows),
           "n_provisional": sum(not r["settled"] for r in rows)}
    raw = [r["base"] - r["y"] for r in rows]
    res["raw_forecast_all_rows"] = summarize_errors(raw)

    bias_pool = walk_forward(rows, [])
    res["scored_rows"] = len(bias_pool)
    res["raw_forecast"] = summarize_errors([p["base"] - p["y"] for p in bias_pool])
    res["bias_corrected"] = summarize_errors([p["pred"] - p["y"] for p in bias_pool])
    res["bias_corrected_vs_raw"] = _verdicts(bias_pool, [{**p, "pred": p["base"]} for p in bias_pool]) if bias_pool else None

    clim = []
    for p in bias_pool:  # trailing 30-day mean of earlier outcomes (embargoed)
        past = [r["y"] for r in rows if p["date"] - timedelta(days=30) <= r["date"] <= p["date"] - timedelta(days=EMBARGO_DAYS)]
        if len(past) >= 10:
            clim.append(_mean(past) - p["y"])
    res["climatology_30d"] = summarize_errors(clim)

    res["groups"] = {}
    for name, feats in FEATURE_GROUPS.items():
        sub = _complete(rows, feats)
        if len(sub) < MIN_TRAIN + 1:
            res["groups"][name] = {"status": "insufficient_data", "rows_with_feature": len(sub), "features": feats}
            continue
        model_p, ref_p = walk_forward(sub, feats), walk_forward(sub, [])
        if not model_p:
            res["groups"][name] = {"status": "insufficient_data", "rows_with_feature": len(sub), "features": feats}
            continue
        v = _verdicts(model_p, ref_p, alpha=GROUP_ALPHA)
        res["groups"][name] = {
            "status": "tested", "features": feats, "rows_with_feature": len(sub), "scored_rows": len(model_p),
            "with_feature": summarize_errors([p["pred"] - p["y"] for p in model_p]),
            "bias_only_same_rows": summarize_errors([p["pred"] - p["y"] for p in ref_p]),
            "verdict_abs_error": v["abs_error"]["verdict"], "verdict_sq_error": v["sq_error"]["verdict"],
            "compare_abs_error": v["abs_error"], "compare_sq_error": v["sq_error"],
        }
    all_sub = _complete(rows, ALL_FEATURES)
    if len(all_sub) >= MIN_TRAIN + 1:
        mp, rp = walk_forward(all_sub, ALL_FEATURES), walk_forward(all_sub, [])
        if mp:
            res["all_features"] = {"status": "tested", "rows_with_all_features": len(all_sub), "scored_rows": len(mp),
                                   "with_features": summarize_errors([p["pred"] - p["y"] for p in mp]),
                                   "bias_only_same_rows": summarize_errors([p["pred"] - p["y"] for p in rp]),
                                   "compare_abs_error": _verdicts(mp, rp)["abs_error"]}
    res.setdefault("all_features", {"status": "insufficient_data", "rows_with_all_features": len(all_sub)})
    res["by_temperature_bucket"] = by_bucket(bias_pool)
    res["_bias_pool"] = bias_pool
    return res


def by_bucket(preds, width=5.0):
    bins = {}
    for p in preds:
        lo = math.floor(p["y"] / width) * width
        bins.setdefault(lo, []).append(p)
    return [{"actual_range_c": [lo, lo + width],
             "raw": summarize_errors([p["base"] - p["y"] for p in ps]),
             "bias_corrected": summarize_errors([p["pred"] - p["y"] for p in ps])} for lo, ps in sorted(bins.items())]


def groups_with_evidence(label_result):
    return [g for g, r in label_result["groups"].items()
            if r.get("status") == "tested" and r.get("verdict_abs_error") == "model_better"]


def final_model(rows, feat_names):
    """Model fitted on ALL available settled/provisional rows, for live use. Evidence-gated by the caller."""
    sub = _complete(rows, feat_names) if feat_names else rows
    if len(sub) < MIN_TRAIN:
        return None
    m = fit_residual_model(sub, feat_names)
    sigma = _std([r["y"] - (r["base"] + predict_residual(m, r["feats"])) for r in sub])
    return {**m, "n_train": len(sub), "in_sample_sigma": sigma}


# -------------------------------------------------------- hourly error study
LEAD_BINS = [(0, 5), (6, 11), (12, 23), (24, 47), (48, 200)]


def hourly_error_by_lead(con, icao, model=DEFAULT_PRIMARY_MODEL, days=90, now=None):
    """Forecast 2 m temperature error against METAR, by lead-time bin and local hour of day."""
    now = now or datetime.now(timezone.utc)
    lo = now - timedelta(days=days)
    tz = ZoneInfo(AIRPORT_BY_ICAO[icao]["tz"])
    obs = {}
    for r in con.execute("SELECT obs_time, temp_c FROM metar_multi WHERE station_id=? AND obs_time>=? AND temp_c IS NOT NULL",
                         (icao, iso_z(lo))):
        t = parse_utc(r["obs_time"])
        if t is None:
            continue
        nearest = (t + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
        gap = abs((t - nearest).total_seconds())
        if nearest not in obs or gap < obs[nearest][1]:
            obs[nearest] = (float(r["temp_c"]), gap)
    rows = list(con.execute(
        "SELECT valid_time, lead_hours, temp_c FROM forecast_history_multi WHERE station_id=? AND model=? AND valid_time>=? AND temp_c IS NOT NULL",
        (icao, model, iso_z(lo)))) + list(con.execute(
        "SELECT valid_time, lead_hours, temp_c FROM solar_forecast_multi WHERE station_id=? AND model=? AND valid_time>=? AND temp_c IS NOT NULL",
        (icao, model, iso_z(lo))))
    seen, by_lead, by_hour = set(), {}, {}
    for r in rows:
        valid = parse_utc(r["valid_time"])
        key = (valid, r["lead_hours"])
        if valid not in obs or r["lead_hours"] is None or key in seen:
            continue
        seen.add(key)  # the same vintage can appear in both tables
        err = float(r["temp_c"]) - obs[valid][0]
        for a, b in LEAD_BINS:
            if a <= r["lead_hours"] <= b:
                by_lead.setdefault(f"{a}-{b}h", []).append(err)
        by_hour.setdefault(valid.astimezone(tz).hour, []).append(err)
    return {"model": model, "days": days, "n_pairs": len(seen),
            "by_lead": {k: summarize_errors(v) for k, v in sorted(by_lead.items(), key=lambda kv: int(kv[0].split('-')[0]))},
            "by_local_hour": {h: summarize_errors(v) for h, v in sorted(by_hour.items())}}


# ----------------------------------------------------------- market layer
_NUM = r"(-?\d+(?:\.\d+)?)"


def parse_bucket(label, icao="FACT"):
    """Parse a market bucket label into (kind, lo, hi, unit). kind in eq/le/ge/range. None if unparseable.

    NOT VERIFIED against live Polymarket labels (none are stored in the repo's docs); every label that
    fails to parse is counted in the report instead of being guessed.
    """
    s = (label or "").strip().lower().replace("°", "").replace("º", "").replace(" ", "")
    m_unit = re.search(r"\d\s*([cf])", s)
    unit = (m_unit.group(1).upper() if m_unit else None) or ("F" if icao in US_STATIONS else "C")
    s = re.sub(r"(?<=\d)[cf]", "", s)
    pats = [
        (rf"^{_NUM}(orbelow|orlower|orless|andbelow|orunder)$", "le"),
        (rf"^{_NUM}(orhigher|orabove|ormore|andabove|orover|\+)$", "ge"),
        (rf"^(?:≤|<=){_NUM}$", "le"), (rf"^(?:≥|>=){_NUM}$", "ge"),
        (rf"^<{_NUM}$", "lt"), (rf"^>{_NUM}$", "gt"),
        (rf"^{_NUM}(?:-|to|–){_NUM}$", "range"), (rf"^{_NUM}$", "eq"),
    ]
    for pat, kind in pats:
        m = re.match(pat, s)
        if not m:
            continue
        if kind == "range":
            a, b = float(m.group(1)), float(m.group(2))
            return ("range", min(a, b), max(a, b), unit)
        x = float(m.group(1))
        if kind == "lt":
            return ("le", x - 1, x - 1, unit)
        if kind == "gt":
            return ("ge", x + 1, x + 1, unit)
        return (kind, x, x, unit)
    return None


def bucket_probability(bucket, mu_c, sigma_c):
    """P(settled whole-degree max falls in the bucket) under Normal(mu, sigma), in the bucket's own unit."""
    kind, lo, hi, unit = bucket
    mu, sigma = (mu_c * 9 / 5 + 32, sigma_c * 9 / 5) if unit == "F" else (mu_c, sigma_c)
    s = max(sigma, 1e-6)
    if kind == "eq":
        return norm_cdf((lo + .5 - mu) / s) - norm_cdf((lo - .5 - mu) / s)
    if kind == "le":
        return norm_cdf((hi + .5 - mu) / s)
    if kind == "ge":
        return 1.0 - norm_cdf((lo - .5 - mu) / s)
    return norm_cdf((hi + .5 - mu) / s) - norm_cdf((lo - .5 - mu) / s)


def bucket_contains(bucket, value_in_unit):
    kind, lo, hi, _ = bucket
    v = round(value_in_unit)
    return {"eq": v == lo, "le": v <= hi, "ge": v >= lo}.get(kind, lo <= v <= hi)


def snapshot_at(con, icao, market_date, T, max_age_min=90):
    """Latest complete market snapshot at or before T, or None if absent/stale."""
    row = con.execute("SELECT MAX(fetched_at) AS f FROM market_price_multi WHERE station_id=? AND market_date=? AND fetched_at<=?",
                      (icao, market_date, iso_z(T))).fetchone()
    if not row or not row["f"]:
        return None
    age = (T - parse_utc(row["f"])).total_seconds() / 60.0
    if age > max_age_min:
        return None
    rows = con.execute("""SELECT bucket_label, yes_price_cents, no_price_cents, volume_usd FROM market_price_multi
                          WHERE station_id=? AND market_date=? AND fetched_at=?""", (icao, market_date, row["f"])).fetchall()
    return {"fetched_at": row["f"], "age_min": age, "buckets": [dict(r) for r in rows]}


def market_resolution(con, icao, market_date, outcome):
    """Which bucket won? From a settled outcome (never a provisional one); else from converged final prices."""
    snap = con.execute("SELECT MAX(fetched_at) AS f FROM market_price_multi WHERE station_id=? AND market_date=?",
                       (icao, market_date)).fetchone()
    labels = []
    if snap and snap["f"]:
        rows = con.execute("SELECT bucket_label, yes_price_cents FROM market_price_multi WHERE station_id=? AND market_date=? AND fetched_at=?",
                           (icao, market_date, snap["f"])).fetchall()
        winners = [r["bucket_label"] for r in rows if (r["yes_price_cents"] or 0) >= 97]
        if len(winners) == 1:
            return winners[0], "converged_final_price"
        labels = [r["bucket_label"] for r in rows]
    if outcome and outcome["settled"] and labels:
        for lab in labels:
            b = parse_bucket(lab, icao)
            if b:
                v = outcome["y"] * 9 / 5 + 32 if b[3] == "F" else outcome["y"]
                if bucket_contains(b, v):
                    return lab, "settled_outcome"
    return None, None


def expanding_sigma(preds):
    """sigma for each row from EARLIER rows' out-of-sample errors only."""
    errs, out = [], []
    for p in preds:
        prior = [e for d, e in errs if d <= p["date"] - timedelta(days=EMBARGO_DAYS)]
        out.append(max(0.5, _std(prior)) if len(prior) >= MIN_SIGMA_HISTORY else None)
        errs.append((p["date"], p["pred"] - p["y"]))
    return out


def evaluate_market(con, icao, preds, outcomes, half_spread=0.01, fee_rate=0.02, min_edge=0.05,
                    min_volume=500.0, price_bounds=(0.03, 0.97)):
    """Simulated paper trades from model probabilities vs market prices. ASSUMPTIONS ARE PARAMETERS."""
    sigmas = expanding_sigma(preds)
    per_date_pnl, trades, unparsed, evaluated_days = [], [], 0, 0
    brier_m, brier_k, cal_p, cal_o, cal_q = [], [], [], [], []
    stake = 0.0
    for p, sigma in zip(preds, sigmas):
        if sigma is None:
            continue
        md = p["date"].isoformat()
        snap = snapshot_at(con, icao, md, p["T"])
        winner, how = market_resolution(con, icao, md, outcomes.get(md))
        if not snap or winner is None:
            continue
        parsed = [(b, parse_bucket(b["bucket_label"], icao)) for b in snap["buckets"]]
        unparsed += sum(1 for _, pb in parsed if pb is None)
        parsed = [(b, pb) for b, pb in parsed if pb is not None and b["yes_price_cents"] is not None]
        if len(parsed) < 3:
            continue
        evaluated_days += 1
        qsum = sum(b["yes_price_cents"] for b, _ in parsed) / 100.0 or 1.0
        day_pnl, day_bs_m, day_bs_k = 0.0, [], []
        for b, pb in parsed:
            q, prob = b["yes_price_cents"] / 100.0, bucket_probability(pb, p["pred"], sigma)
            hit = 1.0 if b["bucket_label"] == winner else 0.0
            day_bs_m.append((prob - hit) ** 2)
            day_bs_k.append((q / qsum - hit) ** 2)
            cal_p.append(prob); cal_o.append(hit); cal_q.append(q / qsum)
            if not (price_bounds[0] <= q <= price_bounds[1]) or (b["volume_usd"] or 0) < min_volume:
                continue
            for side, cost, win_prob in (("YES", q + half_spread, prob), ("NO", (1 - q) + half_spread, 1 - prob)):
                if win_prob - cost >= min_edge and cost < 1.0:
                    payoff = hit if side == "YES" else 1.0 - hit
                    pnl = payoff - cost - fee_rate * max(0.0, payoff - cost)
                    day_pnl += pnl
                    stake += cost
                    trades.append({"date": md, "bucket": b["bucket_label"], "side": side, "model_p": win_prob, "cost": cost, "pnl": pnl})
        per_date_pnl.append(day_pnl)
        brier_m.append(_mean(day_bs_m)); brier_k.append(_mean(day_bs_k))
    out = {"assumptions": {"half_spread": half_spread, "fee_rate_on_profit": fee_rate, "min_edge": min_edge,
                           "min_volume_usd": min_volume, "price_bounds": price_bounds,
                           "note": "Prices are Gamma mid/last prices, not an order book. Spread and fee are ASSUMED, not measured."},
           "evaluated_days": evaluated_days, "unparsed_bucket_labels": unparsed, "n_trades": len(trades)}
    if evaluated_days < MIN_MARKET_DAYS:
        out["verdict"] = "insufficient_data"
        out["reason"] = f"{evaluated_days} settled market days with usable snapshots; at least {MIN_MARKET_DAYS} required before any market verdict"
    else:
        m, lo, hi = ev.block_bootstrap_ci(per_date_pnl, block=5)
        cmp_ = ev.compare(brier_m, brier_k)
        out.update({"mean_pnl_per_day": m, "pnl_ci95": [lo, hi], "total_pnl": sum(t["pnl"] for t in trades),
                    "roi_on_stake": (sum(t["pnl"] for t in trades) / stake) if stake else None,
                    "brier_model_vs_market": cmp_})
        out["verdict"] = "potential_edge" if (lo > 0 and cmp_["verdict"] == "model_better") else "no_edge_detected"
    if cal_p:
        out["brier_model"], out["brier_market"] = ev.brier(cal_p, cal_o), ev.brier(cal_q, cal_o)
        out["reliability_model"] = ev.reliability(cal_p, cal_o, bins=10)
    return out


# ------------------------------------------------------------------- report
def evaluate_station(con, icao, decisions=None, primary_model=DEFAULT_PRIMARY_MODEL, include_provisional=True,
                     hourly_days=90, market_kwargs=None):
    decisions = decisions or list(DECISIONS)
    data = build_dataset(con, icao, decisions, primary_model, include_provisional)
    outcomes = load_outcomes(con, icao)
    report = {"station": icao, "primary_model": primary_model, "generated_at": iso_z(datetime.now(timezone.utc)),
              "params": {"min_train": MIN_TRAIN, "embargo_days": EMBARGO_DAYS, "refit_days": REFIT_DAYS,
                         "ridge_lambda": RIDGE_LAMBDA, "min_n_for_verdict": ev.MIN_N_FOR_VERDICT,
                         "include_provisional": include_provisional},
              "n_outcomes": len(outcomes), "n_settled_outcomes": sum(o["settled"] for o in outcomes.values()),
              "decisions": {}, "market": {}, "final_model": {}}
    for label, rows in data.items():
        if not rows:
            report["decisions"][label] = {"n_rows": 0, "status": "no_rows_with_forecast_coverage"}
            continue
        res = evaluate_label(rows)
        pool = res.pop("_bias_pool")
        res["groups_with_evidence"] = groups_with_evidence(res)
        report["decisions"][label] = res
        report["market"][label] = {"bias_only": evaluate_market(con, icao, pool, outcomes, **(market_kwargs or {}))}
        all_rows = _complete(rows, ALL_FEATURES)
        if len(all_rows) >= MIN_TRAIN + 1:
            allp = walk_forward(all_rows, ALL_FEATURES)
            if allp:
                report["market"][label]["all_features"] = evaluate_market(con, icao, allp, outcomes, **(market_kwargs or {}))
        gated = [f for g in res["groups_with_evidence"] for f in FEATURE_GROUPS[g]]
        report["final_model"][label] = {
            "features": gated, "groups": res["groups_with_evidence"],
            "model": final_model(rows, gated) or final_model(rows, []),
            "caveat": "Feature groups were selected using the full history; forward performance is unproven until new data accumulates."}
    report["hourly_forecast_error"] = hourly_error_by_lead(con, icao, primary_model, days=hourly_days)
    report["overall_verdict"] = overall_verdict(report)
    return report


def overall_verdict(report):
    scored = max((d.get("scored_rows", 0) for d in report["decisions"].values()), default=0)
    helped = sorted({g for d in report["decisions"].values() for g in d.get("groups_with_evidence", [])})
    mk = [m["verdict"] for lab in report["market"].values() for m in lab.values()]
    if "potential_edge" in mk:
        status = "POTENTIAL_EDGE_RESEARCH_ONLY"
    elif not mk or all(v == "insufficient_data" for v in mk):
        status = "INSUFFICIENT_DATA"
    else:
        status = "NO_EDGE_DETECTED"
    return {"status": status, "max_scored_rows": scored, "feature_groups_with_evidence": helped,
            "note": "A backtest is not proof of profitability. Spread and fee are assumptions. Re-verify out of sample on newly collected data."}


def render_markdown(report):
    L = [f"# Edge report: {report['station']}", f"Generated {report['generated_at']}  |  primary model `{report['primary_model']}`",
         f"Outcomes: {report['n_outcomes']} ({report['n_settled_outcomes']} settled, rest provisional METAR-derived)", "",
         f"**Overall: {report['overall_verdict']['status']}**  (max scored rows: {report['overall_verdict']['max_scored_rows']})", ""]
    f = lambda x: "-" if x is None else f"{x:.2f}"
    for label, d in report["decisions"].items():
        L += [f"## Decision point {label}", ""]
        if not d.get("n_rows"):
            L += ["No rows with enough forecast coverage.", ""]
            continue
        L += [f"rows {d['n_rows']} (settled {d['n_settled']}, provisional {d['n_provisional']}), scored out of sample {d['scored_rows']}", "",
              "| model | n | MAE | RMSE | bias |", "|---|---|---|---|---|"]
        for name, key in (("raw forecast", "raw_forecast"), ("bias-corrected", "bias_corrected"), ("climatology 30d", "climatology_30d")):
            s = d[key]
            L.append(f"| {name} | {s['n']} | {f(s['mae'])} | {f(s['rmse'])} | {f(s['bias'])} |")
        L += ["", "| feature group | scored n | MAE with | MAE bias-only | verdict (abs error) |", "|---|---|---|---|---|"]
        for g, r in d["groups"].items():
            if r["status"] != "tested":
                L.append(f"| {g} | {r.get('rows_with_feature', 0)} | - | - | insufficient data |")
            else:
                L.append(f"| {g} | {r['scored_rows']} | {f(r['with_feature']['mae'])} | {f(r['bias_only_same_rows']['mae'])} | {r['verdict_abs_error']} |")
        m = report["market"].get(label, {})
        for name, r in m.items():
            L.append(f"\nMarket test ({name}): **{r['verdict']}**, {r['evaluated_days']} usable days, {r['n_trades']} simulated trades. {r.get('reason', '')}")
        L.append("")
    h = report.get("hourly_forecast_error", {})
    L += ["## Hourly forecast error vs METAR", f"{h.get('n_pairs', 0)} forecast/observation pairs", "", "| lead | n | MAE | bias |", "|---|---|---|---|"]
    for k, s in h.get("by_lead", {}).items():
        L.append(f"| {k} | {s['n']} | {f(s['mae'])} | {f(s['bias'])} |")
    L += ["", "> " + report["overall_verdict"]["note"]]
    return "\n".join(L) + "\n"


def run(db_path=None, stations=("FACT",), out=None, markdown=None, include_provisional=True, **kwargs):
    from . import db as dbm
    if db_path:
        dbm.DB_PATH = db_path
    con = dbm.get_connection(readonly=True)
    try:
        reports = {s: evaluate_station(con, s, include_provisional=include_provisional, **kwargs) for s in stations}
    finally:
        con.close()
    if out:
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        tmp = out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(reports, fh, indent=1, default=str)
        os.replace(tmp, out)  # readers (dashboard) never see a half-written report
    if markdown:
        os.makedirs(os.path.dirname(os.path.abspath(markdown)), exist_ok=True)
        with open(markdown, "w", encoding="utf-8") as fh:
            fh.write("\n".join(render_markdown(r) for r in reports.values()))
    return reports


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db")
    p.add_argument("--stations", default="FACT")
    p.add_argument("--out", default="reports/edge_report.json")
    p.add_argument("--markdown", default="reports/edge_report.md")
    p.add_argument("--settled-only", action="store_true", help="drop provisional (METAR-derived) outcomes")
    p.add_argument("--half-spread", type=float, default=0.01)
    p.add_argument("--fee-rate", type=float, default=0.02, help="ASSUMED fee on winnings; check Polymarket's actual schedule")
    p.add_argument("--min-edge", type=float, default=0.05)
    a = p.parse_args(argv)
    reports = run(a.db, tuple(s.strip().upper() for s in a.stations.split(",")), a.out, a.markdown, not a.settled_only,
                  market_kwargs={"half_spread": a.half_spread, "fee_rate": a.fee_rate, "min_edge": a.min_edge})
    for s, r in reports.items():
        print(s, r["overall_verdict"]["status"], "scored rows:", r["overall_verdict"]["max_scored_rows"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
