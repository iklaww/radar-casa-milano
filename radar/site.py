"""Esporta i dati per la dashboard (docs/data.json)."""
from __future__ import annotations

import json
import statistics

from .common import ROOT, days_between
from .comuni import wanted
from .db import history
from .geo import FUORI_ZONA

OUT = ROOT / "docs" / "data.json"
OUT_QUARTIERI = ROOT / "docs" / "quartieri.geojson"


def _thin_ring(ring: list, min_m: float = 12) -> list:
    """Arrotonda a 5 decimali (~1 m) e toglie i punti a meno di ~12 m dal precedente: stessa forma, file più leggero."""
    out = []
    for pt in ring:
        lon, lat = round(pt[0], 5), round(pt[1], 5)
        if out and abs(lat - out[-1][1]) * 111_000 < min_m and abs(lon - out[-1][0]) * 78_000 < min_m:
            continue
        out.append([lon, lat])
    if len(out) >= 3 and out[0] != out[-1]:
        out.append(out[0])  # anello chiuso
    return out if len(out) >= 4 else []


def export_quartieri(cfg: dict) -> None:
    """Copia i confini dei quartieri (NIL) in docs/, alleggeriti, perché la dashboard li possa mostrare.
    Si rigenera solo quando il file originale cambia."""
    gcfg = cfg.get("geo", {})
    src = ROOT / gcfg.get("file_quartieri", "data/quartieri.geojson")
    if not src.exists():
        return
    if OUT_QUARTIERI.exists() and OUT_QUARTIERI.stat().st_mtime >= src.stat().st_mtime:
        return
    field = gcfg.get("campo_nome_quartiere", "NIL")
    gj = json.loads(src.read_text(encoding="utf-8"))
    feats = []
    for f in gj.get("features", []):
        props, geom = f.get("properties") or {}, f.get("geometry") or {}
        name = props.get(field) or next((props[k] for k in ("NIL", "nil", "NOME_NIL", "nome", "name", "quartiere") if props.get(k)), None)
        if not name or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
        polys = [[r for r in (_thin_ring(ring) for ring in poly) if r] for poly in polys]
        polys = [p for p in polys if p]
        if polys:
            feats.append({"type": "Feature", "properties": {"n": str(name).strip().upper()},
                          "geometry": {"type": "MultiPolygon", "coordinates": polys}})
    OUT_QUARTIERI.write_text(json.dumps({"type": "FeatureCollection", "features": feats}, ensure_ascii=False,
                                        separators=(",", ":")), encoding="utf-8")


def export(con, cfg: dict, day: str, omi_values: dict, demo: bool = False) -> dict:
    listings = []
    for r in con.execute("SELECT * FROM listings ORDER BY score DESC NULLS LAST").fetchall():
        if not r["active"] and days_between(r["last_seen"], day) > 30:
            continue
        if r["quartiere"] == FUORI_ZONA:  # fuori da Milano e dai comuni scelti
            continue
        d = json.loads(r["score_detail"] or "{}")
        listings.append({
            "uid": r["uid"], "src": r["source"], "url": r["url"], "t": r["title"], "addr": r["address"],
            "p": r["price"], "mq": r["sqm"], "loc": r["rooms"], "bagni": r["bathrooms"], "piano": r["floor"],
            "stato": r["condition"], "asc": r["has_lift"], "lat": r["lat"], "lon": r["lon"],
            "q": r["quartiere"], "zona": r["omi_zona"], "img": r["thumbnail"],
            "desc": (r["description"] or "")[:700], "asta": r["is_auction"],
            "first": r["first_seen"], "last": r["last_seen"], "att": r["active"], "dup": r["dup_of"],
            "s": r["score"], "d": d, "h": history(con, r["uid"]),
        })

    # Statistiche per quartiere: solo compravendite normali (le aste hanno prezzi base non confrontabili)
    soglia = cfg.get("telegram", {}).get("soglia_nuovi", 70)
    stats: dict[str, dict] = {}
    for s in con.execute("SELECT * FROM quartiere_stats ORDER BY date").fetchall():
        q = stats.setdefault(s["quartiere"], {"serie": []})
        q["serie"].append([s["date"], s["median_ppsqm"], s["n"]])
    for q, v in stats.items():
        active = [l for l in listings if l["q"] == q and l["att"] and not l["dup"] and not l["asta"] and l["p"] and l["mq"]]
        v["n"] = len(active)
        v["mediana"] = round(statistics.median([l["p"] / l["mq"] for l in active])) if active else None
        v["occasioni"] = sum(1 for l in active if (l["s"] or 0) >= soglia)
        v["nuovi_7g"] = sum(1 for l in active if days_between(l["first"], day) <= 7)
        v["aste"] = sum(1 for l in listings if l["q"] == q and l["att"] and not l["dup"] and l["asta"])
        serie = v["serie"]
        old = next((x for x in serie if days_between(x[0], day) <= 90 and x[2] >= 8), None)
        v["trend_pct"] = round(100 * (serie[-1][1] / old[1] - 1), 1) if old and old[1] and old is not serie[-1] else None

    data = {
        "generato": day, "demo": demo, "listings": listings, "quartieri": stats,
        "omi": omi_values, "soglia": soglia, "comuni": [n.upper() for n in wanted(cfg)],
        "fonti": sorted({l["src"] for l in listings}),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    try:
        export_quartieri(cfg)
    except (OSError, ValueError, KeyError, TypeError) as exc:  # i confini sono un extra: non bloccano la dashboard
        print("[radar] Quartieri per la mappa: non esportati →", exc)
    return data
