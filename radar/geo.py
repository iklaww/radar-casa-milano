"""Coordinate degli indirizzi (OpenStreetMap) e assegnazione del quartiere (NIL) e della zona OMI."""
from __future__ import annotations

import json
import math
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET

from .common import ROOT, http_json, http_request, log, norm_text, strip_accents

# Riquadro del comune di Milano e riquadro largo che comprende i comuni dell'hinterland serviti dalla metro
BBOX_MILANO = (9.04, 45.39, 9.28, 45.54)  # lon_min, lat_min, lon_max, lat_max
BBOX_LARGO = (8.98, 45.36, 9.48, 45.59)
BBOX = BBOX_MILANO
NOMINATIM = "https://nominatim.openstreetmap.org/search"
FUORI_ZONA = "FUORI ZONA"   # annunci che il portale colloca fuori da Milano e dai comuni scelti

# Area di ricerca corrente, impostata da enrich_locations: confini di Milano + comuni (se scaricati)
_AREA: dict = {"comuni": None, "nomi": [], "bbox": BBOX_MILANO}


def set_area(comuni_areas, nomi: list[str]) -> None:
    """comuni_areas: confini (Areas) di Milano e dei comuni scelti, o None; nomi: comuni dell'hinterland."""
    _AREA.update(comuni=comuni_areas, nomi=list(nomi), bbox=BBOX_LARGO if nomi else BBOX_MILANO)


def comune_of(lat, lon) -> str | None:
    """'MILANO', 'SESTO SAN GIOVANNI', … oppure None se il punto è fuori dall'area di ricerca.
    Senza confini scaricati si usa un riquadro: dentro Milano → 'MILANO', nel riquadro largo → '?' (comune da capire)."""
    if lat is None or lon is None:
        return None
    if _AREA["comuni"] is not None:
        return _AREA["comuni"].find(lat, lon)
    b = BBOX_MILANO
    if b[1] <= lat <= b[3] and b[0] <= lon <= b[2]:
        return "MILANO"
    b = _AREA["bbox"]
    return "?" if b[1] <= lat <= b[3] and b[0] <= lon <= b[2] else None


def in_milano(lat, lon) -> bool:
    """Dentro l'area di ricerca (Milano e, se scelti, i comuni dell'hinterland)."""
    return comune_of(lat, lon) is not None


def _words(s: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", strip_accents(s or "").lower()).strip() + " "


def city_in_text(text: str | None) -> str | None:
    """Il comune dell'hinterland scritto nell'indirizzo ('…, Centro, Sesto San Giovanni (MI)'), se è tra quelli scelti.
    I portali mettono il comune in fondo: si guarda prima l'ultima parte; il resto del testo solo se non c'è 'Milano'
    (a Milano ci sono vie con il nome dei comuni vicini, es. 'Via Gorgonzola')."""
    if not text or not _AREA["nomi"]:
        return None
    t = re.sub(r"\.\.\.|…", "", text)
    t = re.sub(r"\((?:MI|MB)\)", "", t, flags=re.I)
    last = _words(t.split(",")[-1])
    names = sorted(_AREA["nomi"], key=lambda n: -len(n))  # il nome più lungo prima
    for n in names:
        if last.strip() == _words(n).strip():
            return n
    if " milano " in _words(t) or " milan " in _words(t):
        return None
    full = _words(t)
    return next((n for n in names if _words(n) in full), None)


# ── Poligoni ──────────────────────────────────────────────────
def _point_in_ring(x, y, ring) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def _point_in_polygon(x, y, polygon) -> bool:
    """polygon = [outer_ring, hole1, ...]"""
    if not polygon or not _point_in_ring(x, y, polygon[0]):
        return False
    return not any(_point_in_ring(x, y, hole) for hole in polygon[1:])


class Areas:
    """Insieme di aree con nome; trova l'area che contiene un punto."""

    def __init__(self, areas: list[tuple[str, list]]):
        self.areas = []  # (nome, [polygons], bbox)
        for name, polys in areas:
            xs = [p[0] for poly in polys for p in poly[0]]
            ys = [p[1] for poly in polys for p in poly[0]]
            if xs:
                self.areas.append((name, polys, (min(xs), min(ys), max(xs), max(ys))))

    def __len__(self):
        return len(self.areas)

    def find(self, lat, lon) -> str | None:
        if lat is None or lon is None:
            return None
        for name, polys, bb in self.areas:
            if bb[0] <= lon <= bb[2] and bb[1] <= lat <= bb[3]:
                if any(_point_in_polygon(lon, lat, p) for p in polys):
                    return name
        return None

    def names(self):
        return [a[0] for a in self.areas]


def load_geojson_areas(path, name_field: str) -> Areas:
    gj = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for feat in gj.get("features", []):
        props = feat.get("properties") or {}
        name = props.get(name_field)
        if name is None:  # prova nomi di campo comuni
            for alt in ("NIL", "nil", "NOME_NIL", "nome", "name", "quartiere", "QUARTIERE"):
                if props.get(alt):
                    name = props[alt]
                    break
        geom = feat.get("geometry") or {}
        if not name or not geom:
            continue
        if geom["type"] == "Polygon":
            polys = [geom["coordinates"]]
        elif geom["type"] == "MultiPolygon":
            polys = geom["coordinates"]
        else:
            continue
        out.append((str(name).strip().upper(), polys))
    return Areas(out)


def load_kml_areas(path) -> Areas:
    """Zone OMI esportate da GEOPOI (KML). Il nome della zona è nel tag <name> del Placemark."""
    tree = ET.parse(path)
    ns = {"k": tree.getroot().tag.split("}")[0].strip("{")} if "}" in tree.getroot().tag else {}
    q = (lambda t: f"k:{t}") if ns else (lambda t: t)
    pre = ("{%s}" % ns["k"]) if ns else ""
    out = []
    for pm in tree.getroot().iter(pre + "Placemark"):
        name_el = pm.find(q("name"), ns)
        name = (name_el.text or "").strip() if name_el is not None else ""
        m = re.search(r"\b([A-Z]\d{1,2})\b", name)
        zona = m.group(1) if m else name
        polys = []
        for poly in pm.iter(pre + "Polygon"):
            rings = []
            for coords in poly.iter(pre + "coordinates"):
                ring = [tuple(map(float, c.split(",")[:2])) for c in coords.text.split()]
                rings.append(ring)
            if rings:
                polys.append(rings)
        if zona and polys:
            out.append((zona, polys))
    return Areas(out)


def load_quartieri(cfg: dict) -> Areas | None:
    gcfg = cfg.get("geo", {})
    path = ROOT / gcfg.get("file_quartieri", "data/quartieri.geojson")
    if not path.exists() and gcfg.get("url_quartieri"):
        try:
            path.write_bytes(http_request(gcfg["url_quartieri"], timeout=60))
            log("Quartieri: file scaricato")
        except RuntimeError as exc:
            log("Quartieri: download non riuscito", exc)
    if not path.exists():
        log("Quartieri: file GeoJSON assente, uso i quartieri indicati dai portali")
        return None
    areas = load_geojson_areas(path, gcfg.get("campo_nome_quartiere", "NIL"))
    log(f"Quartieri: {len(areas)} aree caricate")
    return areas


def load_omi_zones() -> Areas | None:
    files = sorted((ROOT / "data" / "omi").glob("*.kml"))
    if not files:
        return None
    areas = []
    for f in files:
        areas.extend((n, p) for n, p, _ in load_kml_areas(f).areas)
    return Areas(areas)


# ── Dall'indirizzo dell'annuncio alle ricerche su OpenStreetMap ──
_TYPE_WORDS = (r"(?:monolocale|bilocale|trilocale|quadrilocale|pentalocale|plurilocale|appartamento|attico|"
               r"mansarda|loft|villa|villetta|villa a schiera|casa indipendente|casa semindipendente|"
               r"terratetto|rustico|open space|duplex|stanza|camera|in vendita|vendita|in|a)")
_STREET = (r"(?:via|viale|v\.le|corso|c\.so|piazza|p\.za|p\.zza|piazzale|p\.le|largo|vicolo|alzaia|ripa|"
           r"strada|bastioni|galleria|foro|passaggio|vico|corte|cascina|ponte|lungo|rotonda|scalo)")
_SKIP = {"milano", "mi", "milano (mi)", "italia", ""}


def address_queries(text: str | None, city: str | None = None) -> list[str]:
    """'Trilocale in Via Rembrandt, 63, Bande Nere - Gambara, Milano' ->
    ['Via Rembrandt 63, Milano', 'Via Rembrandt, Milano', 'Bande Nere, Milano', 'Gambara, Milano']
    Con city='Sesto San Giovanni' le ricerche finiscono con ', Sesto San Giovanni'."""
    if not text:
        return []
    from .comuni import key
    city = city or "Milano"
    t = re.sub(r"\.\.\.|…", "", text)
    t = re.sub(r"\((?:MI|MB|Milano)\)", "", t, flags=re.I)
    parts = [p.strip(" .-|") for p in t.split(",")]
    if parts:
        parts[0] = re.sub(rf"^(?:{_TYPE_WORDS}\b\s*)+", "", parts[0], flags=re.I).strip()
    parts = [p for p in parts if p.lower() not in _SKIP and not p.lower().startswith("milan") and key(p) != key(city)]

    street = number = None
    zones: list[str] = []
    for p in parts:
        if street is None and re.match(rf"{_STREET}\b", p, re.I):
            p = re.sub(r"\s+s\.?\s?n\.?\s?c?\.?$", "", p, flags=re.I)  # "Via Busseto s.n.c"
            m = re.match(r"(.+?)\s+(\d+[a-zA-Z]?)(?:/\w+)?$", p)
            street, number = (m.group(1), m.group(2)) if m else (p, None)
            continue
        if street and number is None and re.fullmatch(r"\d+[a-zA-Z]?(?:/\w+)?", p):
            number = re.match(r"\d+[a-zA-Z]?", p).group(0)
            continue
        if re.fullmatch(r"s\.?\s?n\.?\s?c?\.?|snc|sn", p, re.I) or len(p) < 3:
            continue
        zones.append(p)

    # Nessuna via riconosciuta (es. Casa.it "Pomponio Leto"): la prima parte è il nome della via
    if street is None and zones:
        first = zones.pop(0)
        m = re.match(r"(.+?)\s+(\d+[a-zA-Z]?)$", first)
        street, number = (m.group(1), m.group(2)) if m else (first, None)

    queries: list[str] = []
    if street:
        variants = [street]
        no_priv = re.sub(r"\b(?:privata|priv\.)\s+", "", street, flags=re.I)
        if no_priv != street:
            variants.append(no_priv)
        for v in variants:
            if number:
                queries.append(f"{v} {number}, {city}")
            queries.append(f"{v}, {city}")
    for z in zones:  # ultima possibilità: il centro della zona indicata dal portale
        for piece in re.split(r"\s+-\s+|-(?=[A-Z])", z):
            piece = piece.strip()
            if len(piece) >= 3 and piece.lower() not in _SKIP:
                queries.append(f"{piece}, {city}")
    seen, out = set(), []
    for q in queries:
        if q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)
    return out[:6]


def _nominatim(con, cfg: dict, query: str, budget: list[int], city: str | None = None):
    """Una ricerca su OpenStreetMap, con cache. Ritorna (lat, lon), None se non trovato, 'skip' se finito il budget."""
    key = norm_text(query)
    hit = con.execute("SELECT lat, lon FROM geocache WHERE query=?", (key,)).fetchone()
    if hit:
        return _check(hit["lat"], hit["lon"], city)
    if budget[0] <= 0:
        return "skip"
    budget[0] -= 1
    bb = _AREA["bbox"]
    params = {"q": query, "format": "json", "limit": "1", "countrycodes": "it",
              "viewbox": f"{bb[0]},{bb[3]},{bb[2]},{bb[1]}", "bounded": "1"}
    email = cfg.get("generale", {}).get("contatto_email")
    if email and "example.com" not in email:
        params["email"] = email
    try:
        time.sleep(1.1)  # regole d'uso di Nominatim: massimo 1 richiesta al secondo
        res = http_json(f"{NOMINATIM}?{urllib.parse.urlencode(params)}", timeout=20)
    except RuntimeError as exc:
        log("Geocoding non riuscito:", exc)
        return "skip"  # errore temporaneo: non salvare in cache, riprova domani
    lat = lon = None
    if res:
        lat, lon = float(res[0]["lat"]), float(res[0]["lon"])
    con.execute("INSERT OR REPLACE INTO geocache (query, lat, lon) VALUES (?,?,?)", (key, lat, lon))
    return _check(lat, lon, city)


def _check(lat, lon, city: str | None):
    """Tiene il punto trovato solo se cade nell'area di ricerca e, se l'annuncio indica il comune, proprio in quel comune."""
    if lat is None:
        return None
    from .comuni import key
    c = comune_of(lat, lon)
    if c is None or (c != "?" and key(c) != key(city or "Milano")):
        return None
    return (lat, lon)


def geocode(con, cfg: dict, text: str, budget: list[int], stats: dict | None = None, city: str | None = None):
    """Prova le ricerche dalla più precisa (via e civico) alla più generica (zona)."""
    for i, query in enumerate(address_queries(text, city)):
        found = _nominatim(con, cfg, query, budget, city)
        if found == "skip":
            return None
        if found:
            if stats is not None:
                stats["civico" if i == 0 and re.search(r"\d", query) else "via/zona"] += 1
            return found
    return None


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def enrich_locations(con, cfg: dict) -> None:
    """Completa coordinate, quartiere e zona OMI per gli annunci attivi."""
    from . import comuni
    nomi = comuni.wanted(cfg)
    set_area(comuni.load(cfg), nomi)
    quartieri = load_quartieri(cfg)
    omi = load_omi_zones()
    budget = [int(cfg.get("geo", {}).get("max_geocoding", 150))]
    stats = {"civico": 0, "via/zona": 0, "non trovati": 0, "fuori": 0}
    rows = con.execute("SELECT * FROM listings WHERE active=1").fetchall()
    for r in rows:
        lat, lon = r["lat"], r["lon"]
        city = city_in_text(r["address"]) or city_in_text(r["title"])
        text_all = f"{r['address'] or ''} {r['title'] or ''}"
        # posizione già nota ma il testo non dice né Milano né un comune scelto (es. API Idealista con raggio ampio)
        from_source = lat is not None and lon is not None and not city and " milano " not in _words(text_all) \
            and " milan " not in _words(text_all)
        if not in_milano(lat, lon):
            lat = lon = None
            for text in dict.fromkeys(t for t in (r["address"], r["title"]) if t):
                found = geocode(con, cfg, text, budget, stats, city)
                if found:
                    lat, lon = found
                    break
            else:
                if from_source and not budget[0] <= 0:
                    # il portale lo colloca fuori da Milano e dai comuni scelti: non fa parte della ricerca
                    con.execute("UPDATE listings SET active=0, quartiere=? WHERE uid=?", (FUORI_ZONA, r["uid"]))
                    stats["fuori"] += 1
                    continue
                if budget[0] > 0:
                    stats["non trovati"] += 1
        c = comune_of(lat, lon)
        if c == "?":  # confini non disponibili: il comune è quello scritto nell'annuncio
            c = city.upper() if city else None
        if c and c != "MILANO":
            q = c  # fuori Milano il "quartiere" è il comune
        else:
            q = quartieri.find(lat, lon) if quartieri else None
            q = q or (r["quartiere_fonte"].strip().upper() if r["quartiere_fonte"] and not city else None)
            if q is None and city and lat is None:
                q = city.upper()  # posizione non trovata, ma il comune è scritto nell'annuncio
        z = omi.find(lat, lon) if omi else None
        con.execute("UPDATE listings SET lat=?, lon=?, quartiere=COALESCE(?, quartiere), omi_zona=COALESCE(?, omi_zona) "
                    "WHERE uid=?", (lat, lon, q, z, r["uid"]))

    # Annunci senza quartiere: prendi quello dell'annuncio localizzato più vicino (entro 400 m)
    known = con.execute("SELECT lat, lon, quartiere FROM listings WHERE quartiere IS NOT NULL AND lat IS NOT NULL "
                        "AND quartiere != ?", (FUORI_ZONA,)).fetchall()
    for r in con.execute("SELECT uid, lat, lon FROM listings WHERE active=1 AND quartiere IS NULL AND lat IS NOT NULL").fetchall():
        best = min(known, key=lambda k: haversine_m(r["lat"], r["lon"], k["lat"], k["lon"]), default=None)
        if best and haversine_m(r["lat"], r["lon"], best["lat"], best["lon"]) < 400:
            con.execute("UPDATE listings SET quartiere=? WHERE uid=?", (best["quartiere"], r["uid"]))
    log(f"Posizioni trovate: {stats['civico']} al civico, {stats['via/zona']} per via o zona, "
        f"{stats['non trovati']} non trovate" + (f", {stats['fuori']} fuori dai comuni scelti" if stats["fuori"] else ""))
    if budget[0] <= 0:
        log("Geocoding: limite giornaliero raggiunto, il resto domani")


def mark_duplicates(con) -> int:
    """Lo stesso immobile su più portali: stessa zona (≤150 m), superficie ±4%, prezzo ±6%."""
    rows = con.execute("SELECT uid, source, lat, lon, sqm, price, first_seen FROM listings "
                       "WHERE active=1 AND lat IS NOT NULL AND sqm IS NOT NULL AND price IS NOT NULL "
                       "ORDER BY first_seen, uid").fetchall()
    con.execute("UPDATE listings SET dup_of=NULL WHERE active=1")
    n = 0
    primaries: list = []
    for r in rows:
        dup = None
        for p in primaries:
            if p["source"] == r["source"]:
                continue
            if (abs(p["sqm"] - r["sqm"]) <= 0.04 * p["sqm"] and abs(p["price"] - r["price"]) <= 0.06 * p["price"]
                    and haversine_m(p["lat"], p["lon"], r["lat"], r["lon"]) <= 150):
                dup = p["uid"]
                break
        if dup:
            con.execute("UPDATE listings SET dup_of=? WHERE uid=?", (dup, r["uid"]))
            n += 1
        else:
            primaries.append(r)
    return n
