#!/usr/bin/env python3
"""WeatherEdge research dashboard (solar / forecast / model / market), on 127.0.0.1:8421.

Read-only. Three kinds of information are kept visibly separate on the page:
  OBSERVED   METAR measurements already received.
  FORECAST   gridded model output (Open-Meteo), not measurements.
  MODEL      our own bias-corrected estimate, produced from the latest edge report.
The edge verdict comes from the out-of-sample report, never from this page.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from . import edge_engine as ee
from .airports import AIRPORT_BY_ICAO, AIRPORTS
from .config.settings import BASE_DIR
from .db import get_connection
from .edge_features import DECISIONS, build_features, iso_z, load_forecasts, load_observations, local_day_bounds_utc
from .outcomes import parse_utc

PORT = 8421
REPORT_PATH = os.path.join(BASE_DIR, "reports", "edge_report.json")
REPORT_STALE_HOURS = 48
DEFAULT_MODEL = "gfs_seamless"

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>WeatherEdge // Research</title>
<style>
:root{color-scheme:dark;--obs:#46d19a;--fc:#58a6ff;--mod:#f2b84b;--mkt:#b08cff;--bad:#ff7b72}
*{box-sizing:border-box}body{margin:0;background:#070b10;color:#dce5ef;font:14px ui-monospace,Menlo,monospace}
header{padding:18px 20px;border-bottom:1px solid #253140;background:#0a111a}h1{font-size:19px;margin:0;color:#fff}.sub{color:#8190a2;font-size:11px;margin-top:6px}
main{max-width:1200px;margin:auto;padding:16px}.toolbar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
select,button{background:#111c28;color:#e3edf7;border:1px solid #34465b;border-radius:6px;padding:8px;font:inherit}button{cursor:pointer}
.status{margin-left:auto;color:#8ea0b5;font-size:11px}
.verdict{border:1px solid #34465b;border-radius:9px;padding:14px;margin-bottom:12px;background:#0d1621}.verdict b{font-size:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px}
.card,.panel{background:#0d1621;border:1px solid #263548;border-radius:9px;padding:14px}.panel{margin-top:12px}
.tag{display:inline-block;font-size:10px;letter-spacing:1px;padding:2px 7px;border-radius:4px;color:#071018;font-weight:700}
.t-obs{background:var(--obs)}.t-fc{background:var(--fc)}.t-mod{background:var(--mod)}.t-mkt{background:var(--mkt)}
.k{font-size:10px;color:#8293a7;letter-spacing:1px;margin-top:8px}.v{font-size:26px;color:#fff;margin-top:6px;font-weight:700}.unit{font-size:11px;color:#9aabba}
h2{font-size:13px;margin:0 0 10px;color:#fff}.chart{width:100%;height:250px;display:block;background:#080e15;border-radius:6px}
table{width:100%;border-collapse:collapse;font-size:11px}td,th{text-align:right;padding:7px;border-bottom:1px solid #1e2a38}td:first-child,th:first-child{text-align:left}th{color:#8394a8}
.note{color:#8c9bae;font-size:11px;line-height:1.6}.legend{display:flex;gap:14px;flex-wrap:wrap;color:#9aabba;font-size:11px;margin-top:8px}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:5px}.warn{color:var(--bad)}
</style></head><body>
<header><h1>WEATHEREDGE // RESEARCH DASHBOARD</h1><div class="sub">OBSERVED vs FORECAST vs MODEL PREDICTION vs MARKET // research only, no orders are placed</div></header>
<main>
<div class="toolbar"><label for="airport">AIRPORT</label><select id="airport"></select><button id="refresh">REFRESH</button><span class="status" id="status">Loading...</span></div>
<div class="verdict" id="verdict">Loading verdict...</div>
<section class="grid">
<div class="card"><span class="tag t-obs">OBSERVED</span><div class="k">TEMPERATURE NOW</div><div class="v" id="obs_temp">-</div><div class="unit" id="obs_trend">trend -</div></div>
<div class="card"><span class="tag t-fc">FORECAST</span><div class="k">SHORTWAVE RADIATION</div><div class="v" id="f_rad">-</div><div class="unit">W/m2 hourly mean, next hour</div></div>
<div class="card"><span class="tag t-fc">FORECAST</span><div class="k">CLOUD / WIND</div><div class="v" id="f_cloud">-</div><div class="unit" id="f_wind">-</div></div>
<div class="card"><span class="tag t-mod">MODEL</span><div class="k">PREDICTED DAILY MAX</div><div class="v" id="m_max">-</div><div class="unit" id="m_unc">-</div></div>
</section>
<section class="panel"><h2>TEMPERATURE: OBSERVED (solid) vs FORECAST (dashed) vs MODEL (marker)</h2><svg id="tchart" class="chart" viewBox="0 0 1000 250" preserveAspectRatio="none"></svg>
<div class="legend"><span><i class="dot" style="background:var(--obs)"></i>METAR observed</span><span><i class="dot" style="background:var(--fc)"></i>Forecast, model A</span><span><i class="dot" style="background:#9ecbff"></i>Forecast, model B</span><span><i class="dot" style="background:var(--mod)"></i>Model predicted max</span></div></section>
<section class="panel"><h2>SOLAR RADIATION AND CLOUD COVER (FORECAST, next 48 h)</h2><svg id="rchart" class="chart" viewBox="0 0 1000 250" preserveAspectRatio="none"></svg>
<div class="legend"><span><i class="dot" style="background:#f2b84b"></i>Shortwave W/m2</span><span><i class="dot" style="background:#8190a2"></i>Cloud cover % (line)</span></div></section>
<section class="panel"><h2>WIND (FORECAST, next 24 h; arrow points where the wind blows TO)</h2><svg id="wchart" class="chart" viewBox="0 0 1000 120" preserveAspectRatio="none"></svg></section>
<section class="panel"><h2>FORECAST MODEL COMPARISON (today's local day)</h2><div style="overflow:auto"><table><thead><tr><th>MODEL</th><th>DAILY MAX</th><th>LATEST VINTAGE (UTC)</th></tr></thead><tbody id="models"></tbody></table></div><div class="note" id="disagree"></div></section>
<section class="panel"><h2><span class="tag t-mkt">MARKET</span> PRICE vs MODEL PROBABILITY (today)</h2><div style="overflow:auto"><table><thead><tr><th>BUCKET</th><th>MARKET YES</th><th>MODEL P</th><th>DIFF</th><th>VOLUME</th></tr></thead><tbody id="market"></tbody></table></div><div class="note" id="mnote"></div></section>
<section class="panel"><h2>HISTORICAL FORECAST ACCURACY (out of sample, from the edge report)</h2><div style="overflow:auto"><table><thead><tr><th>DECISION POINT</th><th>SCORED N</th><th>RAW MAE</th><th>BIAS-CORR MAE</th><th>HELPFUL FEATURES</th></tr></thead><tbody id="acc"></tbody></table></div><div class="note" id="hourly"></div></section>
<section class="panel note"><b>How to read this:</b> OBSERVED values are measurements. FORECAST values are gridded model output, not local sensors. The MODEL value is our estimate: forecast baseline plus a learned bias correction, and it only uses a feature if the walk-forward test showed it helps. The verdict at the top comes from the out-of-sample edge report, not from this page. Spread and fees in the report are assumptions.</section>
</main>
<script>
const $=id=>document.getElementById(id),esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const fmt=(v,d=1,s="")=>v==null?"-":Number(v).toFixed(d)+s,sel=$("airport");
function line(pts,fx,fy,stroke,dash,w){const p=pts.filter(q=>q.y!=null);if(p.length<2)return"";return'<polyline fill="none" stroke="'+stroke+'" stroke-width="'+(w||2.5)+'"'+(dash?' stroke-dasharray="6 4"':'')+' points="'+p.map(q=>fx(q.x)+","+fy(q.y)).join(" ")+'"/>'}
function axes(W,H,L,R,T,B,lo,hi,fy,unit){let o="";for(let i=0;i<=4;i++){const v=lo+(hi-lo)*i/4,y=fy(v);o+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y+'" y2="'+y+'" stroke="#1d2a38"/><text x="4" y="'+(y+4)+'" fill="#8494a8" font-size="11">'+v.toFixed(0)+unit+'</text>'}return o}
function drawTemp(d){const svg=$("tchart"),W=1000,H=250,L=44,R=14,T=14,B=26,all=[];
const obs=(d.observations||[]).map(o=>({x:Date.parse(o.t),y:o.temp})),fcs=Object.entries(d.forecast_series||{}).map(([m,a])=>[m,a.map(p=>({x:Date.parse(p.t),y:p.temp}))]);
obs.forEach(p=>all.push(p));fcs.forEach(([m,a])=>a.forEach(p=>all.push(p)));const pts=all.filter(p=>p.y!=null);
if(!pts.length){svg.innerHTML='<text x="20" y="40" fill="#8494a8">NO TEMPERATURE DATA YET</text>';return}
const xs=pts.map(p=>p.x),x0=Math.min(...xs),x1=Math.max(...xs),ys=pts.map(p=>p.y);if(d.prediction&&d.prediction.max!=null)ys.push(d.prediction.max);
const lo=Math.floor(Math.min(...ys)-1),hi=Math.ceil(Math.max(...ys)+1),fx=x=>L+(x-x0)/Math.max(1,x1-x0)*(W-L-R),fy=v=>H-B-(v-lo)/Math.max(1,hi-lo)*(H-T-B);
let o=axes(W,H,L,R,T,B,lo,hi,fy,"");const cols=["#58a6ff","#9ecbff","#7aa5d6"];fcs.forEach(([m,a],i)=>{o+=line(a,fx,fy,cols[i%3],true,2)});
o+=line(obs,fx,fy,"#46d19a",false,3);const now=Date.parse(d.now);if(now>=x0&&now<=x1)o+='<line x1="'+fx(now)+'" x2="'+fx(now)+'" y1="'+T+'" y2="'+(H-B)+'" stroke="#8494a8" stroke-dasharray="2 4"/>';
if(d.prediction&&d.prediction.max!=null){const y=fy(d.prediction.max);o+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y+'" y2="'+y+'" stroke="#f2b84b" stroke-dasharray="3 5"/>';if(d.prediction.low!=null){const a=fy(d.prediction.high),b=fy(d.prediction.low);o+='<rect x="'+(W-R-34)+'" y="'+a+'" width="22" height="'+Math.max(2,b-a)+'" fill="#f2b84b" opacity=".35"/>'}}
svg.innerHTML=o}
function drawRad(d){const svg=$("rchart"),W=1000,H=250,L=44,R=40,T=14,B=26,p=(d.forecast_primary||[]);if(!p.length){svg.innerHTML='<text x="20" y="40" fill="#8494a8">NO SOLAR FORECAST CAPTURED YET</text>';return}
const maxR=Math.max(100,...p.map(q=>q.rad||0)),n=p.length,bw=Math.max(2,(W-L-R)/n*.7),fx=i=>L+i*(W-L-R)/Math.max(1,n-1),fr=v=>H-B-v/maxR*(H-T-B),fc=v=>H-B-v/100*(H-T-B);
let o=axes(W,H,L,R,T,B,0,maxR,fr,"");o+=p.map((q,i)=>'<rect x="'+(fx(i)-bw/2)+'" y="'+fr(q.rad||0)+'" width="'+bw+'" height="'+(H-B-fr(q.rad||0))+'" fill="#f2b84b" opacity=".75"/>').join("");
o+=line(p.map((q,i)=>({x:i,y:q.cloud})),fx,fc,"#8190a2",false,2);svg.innerHTML=o}
function drawWind(d){const svg=$("wchart"),p=(d.forecast_primary||[]).slice(0,24);if(!p.length){svg.innerHTML='<text x="20" y="40" fill="#8494a8">NO WIND FORECAST YET</text>';return}
const W=1000,H=120,L=30,step=(W-L-10)/p.length;svg.innerHTML=p.map((q,i)=>{if(q.wspd==null||q.wdir==null)return"";const x=L+i*step+step/2,len=6+Math.min(36,q.wspd*1.2),a=(q.wdir+180)%360;
return'<g transform="translate('+x+',52) rotate('+a+')"><line x1="0" y1="'+len/2+'" x2="0" y2="'+(-len/2)+'" stroke="#58a6ff" stroke-width="2"/><polygon points="0,'+(-len/2-5)+' -4,'+(-len/2+2)+' 4,'+(-len/2+2)+'" fill="#58a6ff"/></g><text x="'+(x-8)+'" y="112" fill="#8494a8" font-size="9">'+Math.round(q.wspd)+'</text>'}).join("")}
function verdict(d){const v=d.verdict||{},el=$("verdict");const c={POTENTIAL_EDGE_RESEARCH_ONLY:"#f2b84b",NO_EDGE_DETECTED:"#8494a8",INSUFFICIENT_DATA:"#8494a8"}[v.status]||"#8494a8";
let h='<b style="color:'+c+'">'+esc((v.status||"NO REPORT").replaceAll("_"," "))+'</b><div class="note" style="margin-top:6px">'+esc(v.message||"")+"</div>";
if(d.report_age_hours!=null)h+='<div class="note'+(d.report_age_hours>48?" warn":"")+'">Edge report age: '+d.report_age_hours.toFixed(1)+" h"+(d.report_age_hours>48?" (STALE)":"")+"</div>";el.innerHTML=h}
async function load(){const id=sel.value;$("status").textContent="Loading "+id+"...";try{const r=await fetch("/api/research?icao="+encodeURIComponent(id),{cache:"no-store"}),d=await r.json();if(d.error)throw new Error(d.error);
const o=(d.observations||[]).slice(-1)[0],f=(d.forecast_primary||[])[0];$("obs_temp").textContent=o?fmt(o.temp,0," C"):"-";$("obs_trend").textContent="trend "+(d.trend_3h==null?"-":(d.trend_3h>=0?"+":"")+d.trend_3h.toFixed(2)+" C/h (3 h)")+(o?" | wind "+(o.wdir==null?"-":Math.round(o.wdir)+"deg")+" "+fmt(o.wspd,0," kt"):"");
$("f_rad").textContent=f?fmt(f.rad,0):"-";$("f_cloud").textContent=f?fmt(f.cloud,0," %"):"-";$("f_wind").textContent=f?"wind "+fmt(f.wspd,0," km/h")+" from "+(f.wdir==null?"-":Math.round(f.wdir)+"deg"):"no forecast";
const p=d.prediction||{};$("m_max").textContent=p.max==null?"-":fmt(p.max,1," C");$("m_unc").textContent=p.max==null?"no prediction":(p.sigma==null?"uncertainty unknown (insufficient out-of-sample data)":"80% range "+fmt(p.low,1)+" to "+fmt(p.high,1)+" C | "+p.basis);
verdict(d);drawTemp(d);drawRad(d);drawWind(d);
$("models").innerHTML=(d.model_comparison||[]).map(m=>"<tr><td>"+esc(m.model)+"</td><td>"+fmt(m.max,1," C")+"</td><td>"+esc(m.latest_vintage||"-")+"</td></tr>").join("")||'<tr><td colspan="3">No forecast vintages yet.</td></tr>';
$("disagree").textContent=d.model_spread==null?"Model disagreement needs at least two models with data.":"Model spread (max-min of daily max): "+d.model_spread.toFixed(1)+" C";
$("market").innerHTML=(d.market&&d.market.buckets||[]).map(b=>"<tr><td>"+esc(b.label)+"</td><td>"+fmt(b.yes,1," c")+"</td><td>"+(b.model_p==null?"-":(b.model_p*100).toFixed(1)+" c")+"</td><td>"+(b.diff==null?"-":(b.diff*100>=0?"+":"")+(b.diff*100).toFixed(1))+"</td><td>$"+fmt(b.volume,0)+"</td></tr>").join("")||'<tr><td colspan="5">No market snapshot for today.</td></tr>';
$("mnote").textContent=(d.market&&d.market.note)||"";
$("acc").innerHTML=(d.accuracy||[]).map(a=>"<tr><td>"+esc(a.label)+"</td><td>"+a.scored+"</td><td>"+fmt(a.raw_mae,2)+"</td><td>"+fmt(a.corrected_mae,2)+"</td><td>"+esc((a.helpful||[]).join(", ")||"none proven")+"</td></tr>").join("")||'<tr><td colspan="5">No report yet. Run: python -m weatheredge.edge_engine</td></tr>';
$("hourly").textContent=d.hourly_note||"";$("status").textContent="updated "+new Date().toLocaleTimeString()+" | "+(d.models||[]).join(", ")}catch(e){$("status").textContent="ERROR: "+e.message}}
fetch("/api/airports").then(r=>r.json()).then(a=>{a.forEach(x=>{const o=document.createElement("option");o.value=x.icao;o.textContent=x.icao+" - "+x.city;sel.appendChild(o)});load()});
$("refresh").onclick=load;sel.onchange=load;setInterval(load,60000);
</script></body></html>"""


# --------------------------------------------------------------------- data
def _now(now):
    return now or datetime.now(timezone.utc)


def _point(row, t):
    return {"t": iso_z(t), "temp": row["temp"], "rad": row["rad"], "cloud": row["cloud"],
            "wspd": row["wspd"], "wdir": row["wdir"], "fetched": iso_z(row["avail"])}


def solar_data(icao, hours=48, model=None, now=None):
    """Forecast points for the next `hours`, ascending, latest vintage per hour. Never raises for missing data."""
    if icao not in AIRPORT_BY_ICAO:
        return {"error": "unknown airport"}
    hours = max(1, min(int(hours), 168))
    now = _now(now)
    start = now.replace(minute=0, second=0, microsecond=0)
    con = get_connection(readonly=True)
    try:
        fc = load_forecasts(con, icao, start, start + timedelta(hours=hours), now)
    finally:
        con.close()
    models = sorted(fc)
    chosen = model if model in fc else (DEFAULT_MODEL if DEFAULT_MODEL in fc else (models[0] if models else None))
    points = []
    if chosen:
        for t in sorted(fc[chosen]):
            row = fc[chosen][t]
            points.append({"valid_time": iso_z(t), "fetched_at": iso_z(row["avail"]), "lead_hours": int((t - row["avail"]).total_seconds() // 3600),
                           "model": chosen, "temp": row["temp"], "radiation": row["rad"], "cloud": row["cloud"],
                           "wind": row["wspd"], "wind_dir": row["wdir"]})
    out = {"icao": icao, "model": chosen, "models": models, "points": points,
           "fetched_at": max((p["fetched_at"] for p in points), default=None)}
    if not points:
        out["message"] = "No forecast captured yet for this airport."
    return out


_REPORT_CACHE = {"mtime": None, "data": None}


def load_report(path=None):
    """The latest edge report (all stations) or None. Cached by file mtime."""
    path = path or REPORT_PATH
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if _REPORT_CACHE.get("path") != path or _REPORT_CACHE["mtime"] != mtime:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                _REPORT_CACHE.update(path=path, mtime=mtime, data=json.load(fh))
        except (OSError, ValueError):
            return None
    return _REPORT_CACHE["data"]


def _decision_label_now(tz_name, now):
    """The decision point whose information set best matches 'now' (latest one already passed)."""
    local = now.astimezone(ZoneInfo(tz_name))
    passed = [lab for lab, (off, hour) in DECISIONS.items() if off == 0 and local.hour >= hour]
    return max(passed, key=lambda l: DECISIONS[l][1]) if passed else "D-1_18h"


def _predict_now(con, icao, now, report):
    tz = AIRPORT_BY_ICAO[icao]["tz"]
    today = now.astimezone(ZoneInfo(tz)).date()
    label = _decision_label_now(tz, now)
    feats = build_features(con, icao, today, label, DEFAULT_MODEL, at=now)
    if feats is None:
        return {"max": None, "basis": "no forecast coverage for today"}, None, None
    base = feats["base"]
    entry = ((report or {}).get(icao) or {})
    fm = (entry.get("final_model") or {}).get(label) or {}
    model = fm.get("model")
    dec = (entry.get("decisions") or {}).get(label) or {}
    sigma = None
    if dec.get("scored_rows", 0) >= ee.MIN_TRAIN:
        sigma = (dec.get("bias_corrected") or {}).get("rmse")
    if not model:
        return {"max": base, "sigma": None, "low": None, "high": None,
                "basis": "raw forecast only (no fitted correction yet)", "label": label}, feats, None
    usable = all(feats.get(f) is not None for f in model["feats"])
    use = model if usable else {"feats": [], "coef": [model["coef"][0]], "means": [], "stds": []}
    mu = base + ee.predict_residual(use, feats)
    used = fm.get("groups") if usable else []
    basis = "forecast + learned bias" + (" + " + ", ".join(used) if used else "") + " | decision point " + label
    out = {"max": mu, "sigma": sigma, "basis": basis, "label": label}
    if sigma:
        out["low"], out["high"] = mu - 1.2816 * sigma, mu + 1.2816 * sigma
    return out, feats, sigma


def _market_rows(con, icao, today, now, mu, sigma, report_entry):
    snap = con.execute("SELECT MAX(fetched_at) AS f FROM market_price_multi WHERE station_id=? AND market_date=?",
                       (icao, today.isoformat())).fetchone()
    if not snap or not snap["f"]:
        return {"buckets": [], "note": "No market snapshot for today."}
    rows = con.execute("""SELECT bucket_label, yes_price_cents, volume_usd FROM market_price_multi
                          WHERE station_id=? AND market_date=? AND fetched_at=?""", (icao, today.isoformat(), snap["f"])).fetchall()
    out = []
    for r in rows:
        b = ee.parse_bucket(r["bucket_label"], icao)
        p = ee.bucket_probability(b, mu, sigma) if (b and mu is not None and sigma) else None
        q = r["yes_price_cents"] / 100.0 if r["yes_price_cents"] is not None else None
        out.append({"label": r["bucket_label"], "yes": r["yes_price_cents"], "model_p": p,
                    "diff": (p - q) if (p is not None and q is not None) else None, "volume": r["volume_usd"]})
    out.sort(key=lambda x: -(x["yes"] or 0))
    status = ((report_entry or {}).get("overall_verdict") or {}).get("status")
    note = "Snapshot " + snap["f"] + ". Prices are Gamma mid/last prices, not an order book; spread is unknown. "
    note += ("Report status: " + status + ". A positive DIFF is not a trade signal unless the report shows an edge."
             if status else "No edge report yet, so DIFF is informational only.")
    return {"buckets": out[:14], "note": note}


def research_data(icao, now=None, report=None):
    if icao not in AIRPORT_BY_ICAO:
        return {"error": "unknown airport"}
    now = _now(now)
    report = report if report is not None else load_report()
    tz = AIRPORT_BY_ICAO[icao]["tz"]
    today = now.astimezone(ZoneInfo(tz)).date()
    day_lo, day_hi = local_day_bounds_utc(tz, today)
    con = get_connection(readonly=True)
    try:
        obs = load_observations(con, icao, now - timedelta(hours=24), now + timedelta(seconds=1), now)
        start = now.replace(minute=0, second=0, microsecond=0)
        fc48 = load_forecasts(con, icao, start - timedelta(hours=24), start + timedelta(hours=48), now)
        fc_day = load_forecasts(con, icao, day_lo, day_hi, now)
        prediction, feats, sigma = _predict_now(con, icao, now, report)
        market = _market_rows(con, icao, today, now, prediction.get("max"), sigma, (report or {}).get(icao))
    finally:
        con.close()

    models = sorted(fc48)
    primary = DEFAULT_MODEL if DEFAULT_MODEL in fc48 else (models[0] if models else None)
    series = {m: [_point(fc48[m][t], t) for t in sorted(fc48[m])] for m in models}
    primary_future = [p for p in series.get(primary, []) if parse_utc(p["t"]) >= start]
    comparison, maxes = [], []
    for m in sorted(fc_day):
        temps = [(r["temp"], r["avail"]) for r in fc_day[m].values() if r["temp"] is not None]
        if temps:
            mx = max(t for t, _ in temps)
            maxes.append(mx)
            comparison.append({"model": m, "max": mx, "latest_vintage": iso_z(max(a for _, a in temps))})
    entry = (report or {}).get(icao) or {}
    verdict = dict(entry.get("overall_verdict") or {})
    if not entry:
        verdict = {"status": "INSUFFICIENT_DATA", "message": "No edge report found. Run: python -m weatheredge.edge_engine --stations " + icao}
    else:
        verdict["message"] = ("Out-of-sample evidence, " + str(verdict.get("max_scored_rows", 0)) + " scored days at the best decision point. "
                              + verdict.get("note", ""))
    age = None
    gen = parse_utc(entry.get("generated_at"))
    if gen:
        age = (now - gen).total_seconds() / 3600.0
    accuracy = [{"label": lab, "scored": d.get("scored_rows", 0), "raw_mae": (d.get("raw_forecast") or {}).get("mae"),
                 "corrected_mae": (d.get("bias_corrected") or {}).get("mae"), "helpful": d.get("groups_with_evidence", [])}
                for lab, d in (entry.get("decisions") or {}).items() if d.get("n_rows")]
    hourly = entry.get("hourly_forecast_error") or {}
    hn = ""
    if hourly.get("by_lead"):
        hn = "Hourly forecast MAE vs METAR by lead: " + "; ".join(k + " = " + format(v["mae"], ".2f") + " C (n=" + str(v["n"]) + ")"
                                                                   for k, v in hourly["by_lead"].items() if v.get("mae") is not None)
    return {"icao": icao, "now": iso_z(now), "models": models,
            "observations": [{"t": iso_z(o["t"]), "temp": o["temp"], "dew": o["dew"], "wdir": o["wdir"], "wspd": o["wspd"]} for o in obs],
            "trend_3h": (feats or {}).get("trend_3h"), "forecast_series": series, "forecast_primary": primary_future[:48],
            "model_comparison": comparison, "model_spread": (max(maxes) - min(maxes)) if len(maxes) >= 2 else None,
            "prediction": prediction, "market": market, "accuracy": accuracy, "hourly_note": hn,
            "verdict": verdict, "report_age_hours": age}


# ------------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, code=200):
        self._send(code, json.dumps(payload, separators=(",", ":"), default=str).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path == "/":
                return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            if parsed.path == "/api/airports":
                return self._json([{"icao": a["icao"], "city": a["city"]} for a in AIRPORTS])
            if parsed.path == "/api/solar":
                try:
                    hours = int(query.get("hours", ["48"])[0])
                except ValueError:
                    return self._json({"error": "hours must be an integer"}, 400)
                payload = solar_data(query.get("icao", ["FACT"])[0], hours, query.get("model", [None])[0])
                return self._json(payload, 400 if "error" in payload else 200)
            if parsed.path == "/api/research":
                payload = research_data(query.get("icao", ["FACT"])[0])
                return self._json(payload, 400 if "error" in payload else 200)
            self.send_error(404)
        except FileNotFoundError:
            self._json({"error": "database not created yet; start the collectors first"}, 503)
        except Exception as exc:  # a bad request must never kill the dashboard thread
            self._json({"error": "internal error: " + type(exc).__name__}, 500)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    print("WeatherEdge research dashboard: http://127.0.0.1:{}".format(PORT))
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
