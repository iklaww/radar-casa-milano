"""Confini di Milano e dei comuni dell'hinterland scelti in config.toml ([ricerca] comuni).

I confini vengono da OpenStreetMap (Overpass) e si salvano in docs/comuni.geojson: servono per
 - capire se un annuncio è dentro l'area di ricerca (Milano + comuni scelti),
 - dare agli annunci fuori Milano il nome del comune al posto del quartiere,
 - disegnare i comuni sulla mappa della dashboard, insieme ai quartieri di Milano.
Il file si scarica una volta sola e di nuovo solo quando cambi l'elenco dei comuni.
"""
from __future__ import annotations

import json
import re

from .common import ROOT, http_request, log, strip_accents
from .geo import Areas
from .metro import ENDPOINTS

OUT = ROOT / "docs" / "comuni.geojson"
TIMEOUT = 90
# Riquadro largo attorno a Milano (sud, ovest, nord, est): basta che il confine del comune lo tocchi
AREA = "45.25,8.85,45.70,9.65"


def key(name: str) -> str:
    """'Cassina de’ Pecchi' e 'CASSINA DE PECCHI' diventano uguali: 'cassinadepecchi'."""
    return re.sub(r"[^a-z0-9]", "", strip_accents(name or "").lower())


def wanted(cfg: dict) -> list[str]:
    """Comuni dell'hinterland scelti in config.toml (Milano esclusa: c'è sempre)."""
    out = []
    for n in cfg.get("ricerca", {}).get("comuni", []) or []:
        n = str(n).strip()
        if n and key(n) != "milano" and key(n) not in {key(x) for x in out}:
            out.append(n)
    return out


def _regex(names: list[str]) -> str:
    """Espressione regolare per Overpass: lettere e numeri come sono, tutto il resto (apostrofi, spazi) libero."""
    def one(n):
        return "".join(c if c.isalnum() else ".?" for c in strip_accents(n))
    return "^(" + "|".join(one(n) for n in names) + ")$"


def query(names: list[str]) -> str:
    return (f'[out:json][timeout:{TIMEOUT - 10}];\n'
            f'relation["boundary"="administrative"]["admin_level"="8"]["name"~"{_regex(["Milano", *names])}",i]({AREA});\n'
            f'out geom;')


# ── Dai pezzi di confine (vie) agli anelli chiusi ─────────────
def assemble_rings(ways: list[list[tuple[float, float]]]) -> list[list[tuple[float, float]]]:
    """Unisce i tratti di confine (liste di punti lon, lat) in anelli chiusi."""
    r = lambda p: (round(p[0], 7), round(p[1], 7))
    pool = [list(w) for w in ways if len(w) >= 2]
    rings = []
    while pool:
        ring = pool.pop(0)
        while r(ring[0]) != r(ring[-1]):
            end = r(ring[-1])
            for i, w in enumerate(pool):
                if r(w[0]) == end:
                    ring += w[1:]
                    break
                if r(w[-1]) == end:
                    ring += w[-2::-1]
                    break
            else:
                break  # anello che non si chiude: dati incompleti, lo si scarta
            pool.pop(i)
        if len(ring) >= 4 and r(ring[0]) == r(ring[-1]):
            rings.append(ring)
    return rings


def _thin(ring: list, min_m: float = 12) -> list:
    """Arrotonda a 5 decimali (~1 m) e toglie i punti a meno di ~12 m dal precedente."""
    out = []
    for lon, lat in ring:
        lon, lat = round(lon, 5), round(lat, 5)
        if out and abs(lat - out[-1][1]) * 111_000 < min_m and abs(lon - out[-1][0]) * 78_000 < min_m:
            continue
        out.append([lon, lat])
    if len(out) >= 3 and out[0] != out[-1]:
        out.append(out[0])
    return out if len(out) >= 4 else []


def parse(osm: dict, names: list[str]) -> dict:
    """Dal risultato di Overpass a un GeoJSON {features: [{properties: {n: 'SESTO SAN GIOVANNI'}, geometry}]}"""
    want = {key(n): n for n in ["Milano", *names]}
    feats = {}
    for el in osm.get("elements", []):
        tags = el.get("tags") or {}
        k = key(tags.get("name", ""))
        if el.get("type") != "relation" or k not in want or k in feats:
            continue
        outer = [[(p["lon"], p["lat"]) for p in m.get("geometry") or []]
                 for m in el.get("members", []) if m.get("type") == "way" and m.get("role", "outer") in ("outer", "")]
        rings = [t for t in (_thin(ring) for ring in assemble_rings(outer)) if t]
        if rings:
            feats[k] = {"type": "Feature", "properties": {"n": tags["name"].strip().upper()},
                        "geometry": {"type": "MultiPolygon", "coordinates": [[ring] for ring in rings]}}
    return {"type": "FeatureCollection", "richiesti": sorted(key(n) for n in names), "features": list(feats.values())}


def _saved() -> dict | None:
    try:
        return json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else None
    except (OSError, ValueError):
        return None


def refresh(cfg: dict) -> None:
    """Scarica i confini se mancano o se è cambiato l'elenco dei comuni in config.toml."""
    names = wanted(cfg)
    old = _saved()
    if not names:
        if old:
            OUT.unlink(missing_ok=True)  # solo Milano: niente comuni da disegnare
        return
    if old and old.get("richiesti") == sorted(key(n) for n in names):
        return
    for url in ENDPOINTS:
        try:
            raw = http_request(url, data={"data": query(names)}, timeout=TIMEOUT, retries=0)
            gj = parse(json.loads(raw.decode("utf-8")), names)
        except (RuntimeError, ValueError) as exc:
            log("Comuni:", url.split("/")[2], "non disponibile ora →", str(exc)[-60:])
            continue
        found = {key(f["properties"]["n"]) for f in gj["features"]}
        if "milano" not in found:
            log("Comuni: risultato incompleto (manca Milano), riprovo")
            continue
        missing = [n for n in names if key(n) not in found]
        if missing:  # nome scritto male in config.toml, o comune non trovato
            log("Comuni: non trovo su OpenStreetMap", ", ".join(missing), "→ controlla come sono scritti in config.toml")
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(gj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        log(f"Comuni: confini salvati per Milano e {len(found) - 1} comuni dell'hinterland")
        return
    log("Comuni: nessun server disponibile, uso i nomi dei comuni scritti negli annunci; riprovo alla prossima raccolta")


def load(cfg: dict) -> Areas | None:
    """Confini di Milano e dei comuni scelti (nomi in maiuscolo), se il file c'è ed è aggiornato."""
    gj = _saved()
    if not gj or not wanted(cfg):
        return None
    allowed = {key(n) for n in ["Milano", *wanted(cfg)]}
    areas = [(f["properties"]["n"], f["geometry"]["coordinates"]) for f in gj.get("features", [])
             if key(f["properties"]["n"]) in allowed]
    return Areas(areas) if any(key(n) == "milano" for n, _ in areas) else None
