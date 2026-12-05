"""Test offline: python -m unittest discover tests"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from radar import db, score
from radar.common import parse_price, parse_sqm, parse_rooms, to_int
from radar.sources.email_alerts import parse_alert_html

ALERT = """<html><body>
<table><tr><td><a href="https://www.immobiliare.it/annunci/123456789/?utm_source=alert"><img src="https://pwm.im-cdn.it/image/1.jpg"></a></td>
<td><a href="https://www.immobiliare.it/annunci/123456789/">Trilocale via Paolo Sarpi, Milano</a>
<p>€ 450.000</p><p>3 locali · 85 m² · 2 bagni</p></td></tr>
<tr><td><a href="https://www.idealista.it/immobile/987654/">Bilocale in viale Monza 120, NoLo, Milano</a>
<p>320.000 €</p><p>62 m2</p></td></tr>
<tr><td><a href="https://www.immobiliare.it/cerca/">Vedi tutti</a></td></tr></table></body></html>"""


class TestParsing(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(parse_price("Prezzo € 1.250.000 trattabili"), 1250000)
        self.assertEqual(parse_price("350.000 €"), 350000)
        self.assertEqual(parse_sqm("superficie 85 m²"), 85)
        self.assertEqual(parse_rooms("Trilocale luminoso"), 3)
        self.assertEqual(to_int("350.000"), 350000)

    def test_email_alert(self):
        items = {i["source_id"]: i for i in parse_alert_html(ALERT, resolve=False)}
        self.assertEqual(set(items), {"123456789", "987654"})
        a = items["123456789"]
        self.assertEqual((a["source"], a["price"], a["sqm"], a["rooms"]), ("immobiliare", 450000, 85, 3))
        self.assertIn("Sarpi", a["title"])
        b = items["987654"]
        self.assertEqual((b["source"], b["price"], b["sqm"]), ("idealista", 320000, 62))


class TestScoring(unittest.TestCase):
    def test_cheap_listing_scores_high(self):
        con = db.connect(Path(tempfile.mkdtemp()) / "t.sqlite")
        cfg = {"punteggio": {"parole_motivato": ["urgente"], "parole_rischio": ["nuda proprietà"], "parole_info": []}}
        for i in range(10):
            db.upsert(con, {"source": "x", "source_id": str(i), "price": 600000 + i * 5000, "sqm": 100.0,
                            "quartiere_fonte": "ISOLA"}, "2026-01-01")
        db.upsert(con, {"source": "x", "source_id": "cheap", "price": 450000, "sqm": 100.0}, "2026-01-01")
        db.upsert(con, {"source": "x", "source_id": "np", "price": 300000, "sqm": 100.0,
                        "description": "nuda proprietà"}, "2026-01-01")
        con.execute("UPDATE listings SET quartiere='ISOLA'")
        score.compute(con, cfg, "2026-01-01", {})
        s = {r["uid"]: r["score"] for r in con.execute("SELECT uid, score FROM listings")}
        self.assertGreater(s["x:cheap"], 50)
        self.assertLess(s["x:0"], 20)
        self.assertLess(s["x:np"], s["x:cheap"])  # nuda proprietà: prezzo basso ma penalizzato

    def test_price_history_only_on_change(self):
        con = db.connect(Path(tempfile.mkdtemp()) / "t.sqlite")
        item = {"source": "x", "source_id": "1", "price": 100000, "sqm": 50.0}
        self.assertEqual(db.upsert(con, item, "2026-01-01"), "new")
        self.assertEqual(db.upsert(con, item, "2026-01-02"), "seen")
        self.assertEqual(db.upsert(con, {**item, "price": 95000}, "2026-01-03"), "price_change")
        self.assertEqual(db.history(con, "x:1"), [("2026-01-01", 100000), ("2026-01-03", 95000)])


if __name__ == "__main__":
    unittest.main()


class TestHinterland(unittest.TestCase):
    CFG = {"ricerca": {"comuni": ["Sesto San Giovanni", "Cassina de' Pecchi", "Rho"]}}

    def setUp(self):
        from radar import geo
        geo.set_area(None, self.CFG["ricerca"]["comuni"])

    def tearDown(self):
        from radar import geo
        geo.set_area(None, [])

    def test_city_in_text(self):
        from radar.geo import city_in_text
        self.assertEqual(city_in_text("Trilocale in Via Roma, 5, Centro, Sesto San Giovanni"), "Sesto San Giovanni")
        self.assertEqual(city_in_text("Bilocale in vendita in Via Verdi 3, Cassina de Pecchi (MI)"), "Cassina de' Pecchi")
        self.assertIsNone(city_in_text("Bilocale in Via Gorgonzola 3, Lambrate, Milano"))
        self.assertIsNone(city_in_text("Bilocale in Via Rho 3, Milano"))   # via di Milano con il nome di un comune
        self.assertIsNone(city_in_text("Monolocale in Corso Rhodes, Milano"))

    def test_address_queries_city(self):
        from radar.geo import address_queries
        q = address_queries("Trilocale in Via Roma, 5, Centro, Sesto San Giovanni (MI)", "Sesto San Giovanni")
        self.assertEqual(q[0], "Via Roma 5, Sesto San Giovanni")
        self.assertNotIn("Sesto San Giovanni, Sesto San Giovanni", q)
        self.assertEqual(address_queries("Via Rembrandt, 63, Milano")[0], "Via Rembrandt 63, Milano")

    def test_rings_and_parse(self):
        from radar import comuni
        a, b, c, d = (9.20, 45.53), (9.25, 45.53), (9.25, 45.56), (9.20, 45.56)
        rings = comuni.assemble_rings([[a, b], [c, b], [c, d, a]])  # tratti in ordine sparso, uno al contrario
        self.assertEqual(len(rings), 1)
        self.assertEqual(rings[0][0], rings[0][-1])
        osm = {"elements": [
            {"type": "relation", "tags": {"name": "Sesto San Giovanni"},
             "members": [{"type": "way", "role": "outer", "geometry": [{"lon": x, "lat": y} for x, y in w]}
                         for w in ([a, b], [c, b], [c, d, a])]},
            {"type": "relation", "tags": {"name": "Milano"},
             "members": [{"type": "way", "role": "outer", "geometry": [{"lon": x, "lat": y} for x, y in
                                                                      [(9.1, 45.4), (9.2, 45.4), (9.2, 45.5), (9.1, 45.5), (9.1, 45.4)]]}]},
            {"type": "relation", "tags": {"name": "Bresso"}, "members": []}]}
        gj = comuni.parse(osm, ["Sesto San Giovanni"])
        self.assertEqual(sorted(f["properties"]["n"] for f in gj["features"]), ["MILANO", "SESTO SAN GIOVANNI"])
        from radar.geo import Areas
        areas = Areas([(f["properties"]["n"], f["geometry"]["coordinates"]) for f in gj["features"]])
        self.assertEqual(areas.find(45.545, 9.22), "SESTO SAN GIOVANNI")
        self.assertEqual(areas.find(45.45, 9.15), "MILANO")
        self.assertIsNone(areas.find(45.58, 9.10))
        self.assertIn("Cassina.?de.?.?Pecchi", comuni.query(["Cassina de' Pecchi"]))

    def test_enrich_assigns_comune(self):
        from radar import geo
        con = db.connect(Path(tempfile.mkdtemp()) / "t.sqlite")
        areas = geo.Areas([("MILANO", [[[(9.1, 45.4), (9.2, 45.4), (9.2, 45.5), (9.1, 45.5), (9.1, 45.4)]]]),
                           ("SESTO SAN GIOVANNI", [[[(9.2, 45.53), (9.25, 45.53), (9.25, 45.56), (9.2, 45.56), (9.2, 45.53)]]])])
        orig_load = geo.load_quartieri
        import radar.comuni as cm
        orig = cm.load
        cm.load = lambda cfg: areas
        geo.load_quartieri = lambda cfg: None
        try:
            db.upsert(con, {"source": "x", "source_id": "1", "price": 200000, "sqm": 60.0, "lat": 45.54, "lon": 9.22,
                            "address": "Via Roma, Sesto San Giovanni"}, "2026-01-01")
            db.upsert(con, {"source": "x", "source_id": "2", "price": 200000, "sqm": 60.0, "lat": 45.60, "lon": 9.30,
                            "address": "Via Roma, Monza"}, "2026-01-01")
            con.execute("INSERT INTO geocache (query, lat, lon) VALUES (?,?,?)", (norm("Via Roma, Milano"), 45.60, 9.30))
            con.execute("INSERT INTO geocache (query, lat, lon) VALUES (?,?,?)", (norm("Monza, Milano"), None, None))
            geo.enrich_locations(con, self.CFG)
            r = {x["uid"]: x for x in con.execute("SELECT * FROM listings")}
            self.assertEqual((r["x:1"]["quartiere"], r["x:1"]["active"]), ("SESTO SAN GIOVANNI", 1))
            self.assertEqual((r["x:2"]["quartiere"], r["x:2"]["active"]), (geo.FUORI_ZONA, 0))
        finally:
            cm.load, geo.load_quartieri = orig, orig_load

    def test_score_pools_separate(self):
        con = db.connect(Path(tempfile.mkdtemp()) / "t.sqlite")
        cfg = {**self.CFG, "punteggio": {}}
        for i in range(12):  # Milano cara
            db.upsert(con, {"source": "m", "source_id": str(i), "price": 500000 + i * 1000, "sqm": 100.0}, "2026-01-01")
        for i in range(12):  # hinterland più economico, sparso in comuni con pochi annunci
            db.upsert(con, {"source": "h", "source_id": str(i), "price": 300000 + i * 1000, "sqm": 100.0}, "2026-01-01")
        con.execute("UPDATE listings SET quartiere = CASE WHEN source='m' THEN 'Q' || uid "
                    "WHEN uid IN ('h:0','h:1','h:2') THEN 'SESTO SAN GIOVANNI' ELSE 'RHO' END")
        score.compute(con, cfg, "2026-01-01", {})
        import json
        d = json.loads(con.execute("SELECT score_detail FROM listings WHERE uid='m:0'").fetchone()[0])
        self.assertIn("Milano", d["ref_scope"])
        self.assertGreater(d["ref_ppsqm"], 4500)  # confrontata solo con Milano
        d = json.loads(con.execute("SELECT score_detail FROM listings WHERE uid='h:0'").fetchone()[0])
        self.assertIn("hinterland", d["ref_scope"])
        self.assertLess(d["ref_ppsqm"], 3200)  # confrontata solo con l'hinterland


def norm(s):
    from radar.common import norm_text
    return norm_text(s)
