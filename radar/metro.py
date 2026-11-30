"""Stazioni della metropolitana di Milano (M1–M5) da OpenStreetMap, salvate in docs/metro.json.

Si scaricano una volta e si aggiornano ogni 60 giorni: le stazioni cambiano raramente.
Se OpenStreetMap non risponde, si tiene il file esistente (o la mappa resta senza metro).
"""
from __future__ import annotations

import datetime as dt
import json
import re

from .common import ROOT, http_request, log

OUT = ROOT / "docs" / "metro.json"
ENDPOINTS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter",
             "https://overpass.kumi.systems/api/interpreter"]
TIMEOUT = 45  # secondi per server: se non risponde si passa al successivo (al massimo ~2,5 minuti in tutto)
BBOX = "45.36,9.00,45.60,9.34"  # Milano e primi comuni serviti (Sesto, Assago, Cologno, ...)
COLORI = {"M1": "#e3001b", "M2": "#2e9e3e", "M3": "#f7b500", "M4": "#0067b1", "M5": "#8a4fa0"}

QUERY = f"""
[out:json][timeout:40];
relation["route"="subway"]({BBOX})->.r;
.r out body;
node(r.r)["name"];
out body;
"""


def _line_ref(tags: dict) -> str | None:
    for key in ("ref", "name"):
        m = re.search(r"\bM\s?([1-5])\b", tags.get(key, ""))
        if m:
            return f"M{m.group(1)}"
    return None


def _clean_name(name: str) -> str:
    n = re.sub(r"\(.*?\)", "", name)
    n = re.sub(r"\b(?:M\s?[1-5]|metro(?:politana)?|stazione|fermata|banchina|binario\s*\d*)\b", "", n, flags=re.I)
    n = re.sub(r"\s*[-–/]\s*(?:direzione|dir\.).*$", "", n, flags=re.I)
    return re.sub(r"\s{2,}", " ", n).strip(" -–,")


def parse(osm: dict) -> dict:
    """Dal risultato di Overpass a {linee, stazioni:[{n, l:[M1..], lat, lon}]}"""
    elements = osm.get("elements", [])
    nodes = {e["id"]: e for e in elements if e.get("type") == "node" and "lat" in e}
    stations: dict[str, dict] = {}
    colori = dict(COLORI)
    for rel in (e for e in elements if e.get("type") == "relation"):
        tags = rel.get("tags", {})
        ref = _line_ref(tags)
        if not ref:
            continue
        if re.fullmatch(r"#[0-9a-fA-F]{6}", tags.get("colour", "")):
            colori[ref] = tags["colour"]
        for m in rel.get("members", []):
            if m.get("type") != "node" or not str(m.get("role", "")).startswith(("stop", "platform")):
                continue
            node = nodes.get(m.get("ref"))
            name = _clean_name((node or {}).get("tags", {}).get("name", ""))
            if not node or len(name) < 2:
                continue
            st = stations.setdefault(name.lower(), {"n": name, "l": set(), "pts": []})
            st["l"].add(ref)
            st["pts"].append((node["lat"], node["lon"]))
    out = []
    for st in stations.values():
        lat = sum(p[0] for p in st["pts"]) / len(st["pts"])
        lon = sum(p[1] for p in st["pts"]) / len(st["pts"])
        out.append({"n": st["n"], "l": sorted(st["l"]), "lat": round(lat, 6), "lon": round(lon, 6)})
    out.sort(key=lambda s: (s["l"][0], s["n"]))
    return {"linee": colori, "stazioni": out}


def refresh(day: str, max_age_days: int = 60) -> None:
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text(encoding="utf-8"))
            age = (dt.date.fromisoformat(day) - dt.date.fromisoformat(old.get("generato", "2000-01-01"))).days
            if age < max_age_days and old.get("stazioni"):
                return
        except (ValueError, OSError):
            pass
    for url in ENDPOINTS:
        try:
            raw = http_request(url, data={"data": QUERY}, timeout=TIMEOUT, retries=0)
            data = parse(json.loads(raw.decode("utf-8")))
        except (RuntimeError, ValueError) as exc:
            log("Metro:", url.split("/")[2], "non disponibile ora →", str(exc)[-60:])
            continue
        if len(data["stazioni"]) < 50:  # Milano ne ha più di 100: un risultato così piccolo è sospetto
            log(f"Metro: risultato incompleto ({len(data['stazioni'])} stazioni), tengo il file precedente")
            continue
        data["generato"] = day
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        per_linea = {k: sum(1 for s in data["stazioni"] if k in s["l"]) for k in sorted(data["linee"])}
        log("Metro: stazioni aggiornate", ", ".join(f"{k} {v}" for k, v in per_linea.items() if v))
        return
    log("Metro: nessun server disponibile, riprovo alla prossima raccolta")
