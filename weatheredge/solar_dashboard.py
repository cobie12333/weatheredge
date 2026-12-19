#!/usr/bin/env python3
"""Local Solar Heating Intelligence dashboard, served on 127.0.0.1:8421."""
import json
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from .airports import AIRPORTS
from .db import get_connection

PORT = 8421
PAGE = "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">\n<title>WeatherEdge // Solar Heating Intelligence</title>\n<style>\n:root{color-scheme:dark}*{box-sizing:border-box}body{margin:0;background:#070b10;color:#dce5ef;font:14px ui-monospace,Menlo,monospace}\nheader{padding:20px;border-bottom:1px solid #253140;background:#0a111a}h1{font-size:20px;margin:0;color:#fff}.sub{color:#8190a2;font-size:11px;margin-top:7px}\nmain{max-width:1200px;margin:auto;padding:18px}.toolbar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:14px}\nselect,button{background:#111c28;color:#e3edf7;border:1px solid #34465b;border-radius:6px;padding:9px;font:inherit}button{cursor:pointer}\n.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px}.card,.panel{background:#0d1621;border:1px solid #263548;border-radius:9px;padding:16px}\n.k{font-size:10px;color:#8293a7;letter-spacing:1px}.v{font-size:29px;color:#fff;margin-top:10px;font-weight:700}.unit{font-size:12px;color:#9aabba}\n.panel{margin-top:14px}.panel h2{font-size:13px;margin:0 0 12px;color:#fff}.chart{width:100%;height:260px;display:block;background:#080e15;border-radius:6px}\n.legend{display:flex;gap:16px;flex-wrap:wrap;color:#9aabba;font-size:11px;margin-top:10px}.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}\ntable{width:100%;border-collapse:collapse;font-size:11px}td,th{text-align:right;padding:9px;border-bottom:1px solid #1e2a38}td:first-child,th:first-child{text-align:left}th{color:#8394a8}\n.note{color:#8c9bae;font-size:11px;line-height:1.6}.status{margin-left:auto;color:#8ea0b5;font-size:11px}\n@media(max-width:600px){.v{font-size:24px}main{padding:12px}header{padding:16px}}\n</style></head><body>\n<header><h1>WEATHEREDGE // SOLAR HEATING INTELLIGENCE</h1><div class=\"sub\">SHORTWAVE RADIATION · CLOUDS · TEMPERATURE · WIND // FORECAST VINTAGES</div></header>\n<main><div class=\"toolbar\"><label for=\"airport\">AIRPORT</label><select id=\"airport\"></select><button id=\"refresh\">REFRESH DATA</button><span class=\"status\" id=\"status\">Waiting for data…</span></div>\n<section class=\"grid\">\n<div class=\"card\"><div class=\"k\">SHORTWAVE RADIATION</div><div class=\"v\" id=\"rad\">—</div><div class=\"unit\">W/m² · hourly mean forecast</div></div>\n<div class=\"card\"><div class=\"k\">AIR TEMPERATURE</div><div class=\"v\" id=\"temp\">—</div><div class=\"unit\">°C · 2 m forecast</div></div>\n<div class=\"card\"><div class=\"k\">CLOUD COVER</div><div class=\"v\" id=\"cloud\">—</div><div class=\"unit\">% · total cloud cover</div></div>\n<div class=\"card\"><div class=\"k\">WIND</div><div class=\"v\" id=\"wind\">—</div><div class=\"unit\" id=\"winddir\">10 m forecast</div></div></section>\n<section class=\"panel\"><h2>48-HOUR SOLAR HEATING PROFILE</h2><svg id=\"chart\" class=\"chart\" viewBox=\"0 0 1000 260\" preserveAspectRatio=\"none\"></svg>\n<div class=\"legend\"><span><i class=\"dot\" style=\"background:#f2b84b\"></i>Solar radiation (W/m²)</span><span><i class=\"dot\" style=\"background:#58a6ff\"></i>Temperature (°C, right axis)</span></div></section>\n<section class=\"panel\"><h2>HOURLY FORECAST VINTAGES</h2><div style=\"overflow:auto\"><table><thead><tr><th>VALID UTC</th><th>RADIATION</th><th>CLOUD</th><th>TEMP</th><th>WIND</th><th>LEAD</th></tr></thead><tbody id=\"rows\"><tr><td colspan=\"6\">No solar forecast captured yet.</td></tr></tbody></table></div></section>\n<section class=\"panel note\"><b>Interpretation:</b> Higher incoming shortwave radiation generally means more daytime surface-heating potential, but it does not directly predict the airport's daily maximum. Cloud timing, wind/advection, soil moisture and atmospheric mixing matter too. This panel displays model forecast data, not a local radiation sensor. Open-Meteo shortwave radiation is an hourly mean in W/m². No trades are placed.</section>\n</main>\n<script>\nconst airports=[[\"FACT\",\"Cape Town\"],[\"SAEZ\",\"Buenos Aires\"],[\"LEMD\",\"Madrid\"],[\"KATL\",\"Atlanta\"],[\"KSFO\",\"San Francisco\"],[\"KSEA\",\"Seattle\"],[\"EGLC\",\"London\"],[\"KBKF\",\"Buckley\"],[\"RJTT\",\"Tokyo\"]];\nconst sel=document.getElementById(\"airport\");airports.forEach(([id,name])=>{const o=document.createElement(\"option\");o.value=id;o.textContent=id+\" — \"+name;sel.appendChild(o)});\nfunction fmt(v,s=\"\"){return v==null?\"—\":Number(v).toFixed(1)+s}\nfunction draw(points){const svg=document.getElementById(\"chart\"),W=1000,H=260,L=48,R=48,T=18,B=30;if(!points.length){svg.innerHTML='<text x=\"30\" y=\"45\" fill=\"#8494a8\">NO SOLAR FORECAST DATA YET</text>';return}\nconst maxRad=Math.max(100,...points.map(p=>p.radiation??0)),temps=points.map(p=>p.temp).filter(v=>v!=null),minT=Math.min(...temps,0),maxT=Math.max(...temps,35);\nconst x=i=>L+i*Math.max(1,(W-L-R)/(points.length-1)),yr=v=>H-B-(v/maxRad)*(H-T-B),yt=v=>H-B-((v-minT)/Math.max(1,maxT-minT))*(H-T-B);\nlet out=\"\";for(let i=0;i<=4;i++){const y=T+i*(H-T-B)/4;out+='<line x1=\"'+L+'\" x2=\"'+(W-R)+'\" y1=\"'+y+'\" y2=\"'+y+'\" stroke=\"#1d2a38\"/>'}\nout+=points.map((p,i)=>{const xx=x(i),yy=yr(p.radiation??0);return '<rect x=\"'+(xx-3)+'\" y=\"'+yy+'\" width=\"6\" height=\"'+(H-B-yy)+'\" fill=\"#f2b84b\" opacity=\".72\"/>'}).join(\"\");\nconst line=points.filter(p=>p.temp!=null).map(p=>x(points.indexOf(p))+\",\"+yt(p.temp)).join(\" \");out+='<polyline fill=\"none\" stroke=\"#58a6ff\" stroke-width=\"3\" points=\"'+line+'\"/>';svg.innerHTML=out}\nasync function load(){const id=sel.value;document.getElementById(\"status\").textContent=\"Loading \"+id+\"…\";try{const r=await fetch(\"/api/solar?icao=\"+id+\"&hours=48\",{cache:\"no-store\"}),d=await r.json();if(d.error)throw new Error(d.error);const p=d.points||[],latest=p[0];\ndocument.getElementById(\"rad\").textContent=fmt(latest?.radiation);document.getElementById(\"temp\").textContent=fmt(latest?.temp,\"°C\");document.getElementById(\"cloud\").textContent=fmt(latest?.cloud,\" %\");document.getElementById(\"wind\").textContent=fmt(latest?.wind,\" km/h\");document.getElementById(\"winddir\").textContent=latest?.wind_dir==null?\"Wind direction unavailable\":\"Direction \"+Math.round(latest.wind_dir)+\"° · 10 m\";\ndocument.getElementById(\"status\").textContent=p.length+\" forecast hours · \"+(d.model||\"model unknown\")+\" · fetched \"+(d.fetched_at||\"—\");draw(p);\ndocument.getElementById(\"rows\").innerHTML=p.slice(0,24).map(x=>'<tr><td>'+x.valid_time+'</td><td>'+fmt(x.radiation)+'</td><td>'+fmt(x.cloud,\"%\")+'</td><td>'+fmt(x.temp,\"°C\")+'</td><td>'+fmt(x.wind,\" km/h\")+'</td><td>'+x.lead_hours+'h</td></tr>').join(\"\")||'<tr><td colspan=\"6\">No solar forecast captured yet. Start the updated WeatherEdge service and wait for its first collector run.</td></tr>'}catch(e){document.getElementById(\"status\").textContent=\"ERROR: \"+e.message}}\ndocument.getElementById(\"refresh\").onclick=load;sel.onchange=load;load();setInterval(load,60000);\n</script></body></html>"


def solar_data(icao, hours=48):
    if icao not in {a["icao"] for a in AIRPORTS}:
        return {"error": "unknown airport"}
    hours = max(1, min(int(hours), 168))
    now = datetime.now(timezone.utc)
    start = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (now + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    con = get_connection(readonly=True)
    try:
        rows = con.execute(
            """SELECT valid_time, fetched_at, lead_hours, model, temp_c,
                      shortwave_radiation_wm2, cloud_cover_pct,
                      wind_speed_10m_kmh, wind_direction_10m_deg
               FROM solar_forecast_multi WHERE station_id=? AND valid_time>=?
               ORDER BY valid_time DESC, fetched_at DESC""", (icao, cutoff)
        ).fetchall()
        latest = {}
        for row in rows:
            item = dict(row)
            latest.setdefault(item["valid_time"], item)
        points = [{"valid_time": x["valid_time"], "fetched_at": x["fetched_at"],
                   "lead_hours": x["lead_hours"], "model": x["model"],
                   "temp": x["temp_c"], "radiation": x["shortwave_radiation_wm2"],
                   "cloud": x["cloud_cover_pct"], "wind": x["wind_speed_10m_kmh"],
                   "wind_dir": x["wind_direction_10m_deg"]} for x in latest.values()]
        return {"icao": icao, "model": points[0]["model"] if points else None,
                "fetched_at": points[0]["fetched_at"] if points else None, "points": points}
    finally:
        con.close()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/solar":
            query = parse_qs(parsed.query)
            try:
                payload = solar_data(query.get("icao", ["FACT"])[0], int(query.get("hours", ["48"])[0]))
                body = json.dumps(payload, separators=(",", ":")).encode()
                self.send_response(200 if "error" not in payload else 400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except ValueError:
                self.send_error(400, "hours must be an integer")
            return
        if parsed.path != "/":
            self.send_error(404)
            return
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    print("WeatherEdge Solar Heating Intelligence: http://127.0.0.1:8421")
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
