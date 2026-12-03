"""Notifiche Telegram. Secret: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.

Le aste non generano avvisi né compaiono nel riepilogo (si consultano nella sezione Aste della dashboard),
a meno di impostare `aste = true` nella sezione [telegram] di config.toml.
"""
from __future__ import annotations

import html
import json
import os

from .common import http_request, log
from .telegram_sync import buttons_for, states


def fmt_eur(v) -> str:
    return "€ " + f"{int(v):,}".replace(",", ".") if v else "—"


def send(text: str, buttons: list | None = None) -> bool:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        log("Telegram non configurato. Messaggio:\n" + text)
        return False
    msg = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": False}
    if buttons:
        msg["reply_markup"] = {"inline_keyboard": buttons}
    payload = json.dumps(msg).encode()
    try:
        http_request(f"https://api.telegram.org/bot{token}/sendMessage", data=payload,
                     headers={"Content-Type": "application/json"}, method="POST")
        return True
    except RuntimeError as exc:
        log("Telegram: invio non riuscito", exc)
        return False


def _card(r, d, dash: str, headline: str) -> str:
    e = html.escape
    lines = [f"<b>{headline}</b>",
             f"{e(r['title'] or r['address'] or 'Annuncio')}",
             f"📍 {e(r['quartiere'] or 'quartiere n.d.')} · {int(r['sqm']) if r['sqm'] else '?'} m²"
             + (f" · {r['rooms']} locali" if r['rooms'] else ""),
             f"💶 {fmt_eur(r['price'])}" + (f" ({fmt_eur(d.get('ppsqm'))}/m²)" if d.get("ppsqm") else "")]
    if d.get("sconto_zona_pct") is not None:
        word = "sotto" if d["sconto_zona_pct"] >= 0 else "sopra"
        lines.append(f"📊 {abs(d['sconto_zona_pct'])}% {word} la mediana di zona ({fmt_eur(d['ref_ppsqm'])}/m²)")
    if d.get("ribasso_pct"):
        lines.append(f"📉 Ribassato del {d['ribasso_pct']}% (era {fmt_eur(d['prezzo_max'])})")
    flags = d.get("flags", {})
    if flags.get("rischio"):
        lines.append("⚠️ " + e(", ".join(flags["rischio"])))
    if flags.get("motivato"):
        lines.append("🔥 " + e(", ".join(flags["motivato"])))
    lines.append(f"⭐ Punteggio {r['score']:.0f}/100" if r["score"] is not None else "")
    links = []
    if r["url"]:
        links.append(f'<a href="{e(r["url"])}">Apri annuncio</a>')
    if dash:
        links.append(f'<a href="{e(dash)}#{e(r["uid"])}">Dashboard</a>')
    lines.append(" · ".join(links))
    return "\n".join(l for l in lines if l)


def _matches(r, cfg) -> bool:
    ric, tg = cfg.get("ricerca", {}), cfg.get("telegram", {})
    if r["dup_of"]:
        return False
    if r["is_auction"] and not tg.get("aste", False):
        return False
    if ric.get("prezzo_max") and r["price"] and r["price"] > ric["prezzo_max"]:
        return False
    if ric.get("prezzo_min") and r["price"] and r["price"] < ric["prezzo_min"]:
        return False
    if ric.get("mq_min") and r["sqm"] and r["sqm"] < ric["mq_min"]:
        return False
    if ric.get("mq_max") and r["sqm"] and r["sqm"] > ric["mq_max"]:
        return False
    if ric.get("locali_min") and r["rooms"] and r["rooms"] < ric["locali_min"]:
        return False
    qs = [q.upper() for q in tg.get("quartieri", [])]
    if qs and (r["quartiere"] or "").upper() not in qs:
        return False
    return True


def _already(con, uid, kind, key) -> bool:
    return con.execute("SELECT 1 FROM notified WHERE uid=? AND kind=? AND key=?", (uid, kind, key)).fetchone() is not None


def _mark(con, uid, kind, key, day) -> None:
    con.execute("INSERT OR IGNORE INTO notified (uid, kind, key, date) VALUES (?,?,?,?)", (uid, kind, key, day))


def run(con, cfg: dict, day: str, changes: dict[str, str]) -> int:
    tg = cfg.get("telegram", {})
    if not tg.get("attiva", True):
        return 0
    dash = cfg.get("generale", {}).get("dashboard_url", "")
    if "TUO-UTENTE" in dash:
        dash = ""
    user = states(con)  # scelte fatte con i pulsanti Telegram
    preferiti = set(tg.get("preferiti", [])) | {u for u, st in user.items() if st == "segui"}
    scartati = {u for u, st in user.items() if st in ("scarta", "rimosso")}
    soglia = float(tg.get("soglia_nuovi", 70))
    soglia_rib = float(tg.get("soglia_ribasso_pct", 3))
    first_run = con.execute("SELECT COUNT(*) FROM notified").fetchone()[0] == 0 and \
        con.execute("SELECT COUNT(DISTINCT first_seen) FROM listings").fetchone()[0] <= 1
    messages: list[tuple[float, str, tuple]] = []

    for uid, status in changes.items():
        r = con.execute("SELECT * FROM listings WHERE uid=?", (uid,)).fetchone()
        if r is None or r["score"] is None or uid in scartati:
            continue
        d = json.loads(r["score_detail"] or "{}")
        watched = uid in preferiti
        if not (watched or _matches(r, cfg)):
            continue
        if status == "new" and r["score"] >= soglia and not first_run and not _already(con, uid, "nuovo", "1"):
            messages.append((r["score"], _card(r, d, dash, "🏠 Nuova occasione"), (uid, "nuovo", "1"), uid))
        elif status == "price_change":
            hist = con.execute("SELECT price FROM price_history WHERE uid=? ORDER BY date DESC LIMIT 2", (uid,)).fetchall()
            if len(hist) == 2 and hist[0]["price"] < hist[1]["price"]:
                pct = 100 * (1 - hist[0]["price"] / hist[1]["price"])
                key = str(hist[0]["price"])
                if (pct >= soglia_rib or watched) and not _already(con, uid, "ribasso", key):
                    head = f"📉 Ribasso del {pct:.1f}%" + (" (preferito)" if watched else "")
                    messages.append((100 + r["score"], _card(r, d, dash, head), (uid, "ribasso", key), uid))

    messages.sort(key=lambda m: -m[0])
    sent = 0
    for _, text, mark, uid in messages[:int(tg.get("max_messaggi", 15))]:
        if send(text, buttons_for(uid)):  # segna come inviato solo se Telegram l'ha ricevuto
            _mark(con, *mark, day)
            sent += 1

    # "Rimanda il riepilogo" dal pulsante Run workflow: lo invia anche se oggi risulta già inviato
    forza = os.environ.get("RADAR_FORZA_RIEPILOGO") == "1"
    if forza:
        log("Riepilogo: invio forzato dal pulsante Run workflow")
    if tg.get("riepilogo_giornaliero", True) and (forza or not _already(con, "*", "riepilogo", day)):
        # Solo gli annunci comparsi per la prima volta oggi: il radar gira la mattina, quindi sono
        # quelli arrivati nelle ultime 24 ore circa. Prima si filtra (aste, budget, metratura,
        # scartati), poi si prendono i migliori per punteggio (riepilogo_quanti, 5 di base).
        quanti = max(1, min(int(tg.get("riepilogo_quanti", 5)), 20))
        top = []
        for r in con.execute("SELECT * FROM listings WHERE active=1 AND dup_of IS NULL AND score IS NOT NULL "
                             "AND first_seen >= ? ORDER BY score DESC", (day,)):
            if _matches(r, cfg) and r["uid"] not in scartati:
                top.append(r)
                if len(top) == quanti:
                    break
        if not top:
            log("Riepilogo: nessun annuncio nuovo nei tuoi criteri, invio solo i numeri del giorno")
        if True:  # il riepilogo parte ogni mattina: se non arriva, qualcosa non va
            e = html.escape
            n_new = sum(1 for s in changes.values() if s == "new")
            n_drop = sum(1 for s in changes.values() if s == "price_change")
            n_aste = con.execute("SELECT COUNT(*) FROM listings WHERE active=1 AND is_auction=1 AND dup_of IS NULL"
                                 ).fetchone()[0]
            lines = [f"<b>☀️ Radar casa · {day}</b>", f"{n_new} nuovi annunci · {n_drop} variazioni di prezzo", ""]
            lines.append(f"<b>{'I ' + str(len(top)) + ' migliori nuovi' if len(top) > 1 else 'Il nuovo'} annunc{'i' if len(top) > 1 else 'io'} delle ultime 24 ore</b>" if top else
                         "Nessun nuovo annuncio nelle ultime 24 ore nei tuoi criteri (budget, metratura e quartieri in config.toml).")
            for i, r in enumerate(top, 1):
                label = e((r["title"] or r["address"] or "Annuncio")[:60])
                link = f'<a href="{e(r["url"])}">{label}</a>' if r["url"] else label
                lines.append(f"{i}. {link}\n   {e(r['quartiere'] or '')} · {fmt_eur(r['price'])} · ⭐ {r['score']:.0f}")
            if dash:
                lines += ["", f'<a href="{e(dash)}">Apri la dashboard</a>']
                if n_aste and not tg.get("aste", False):
                    lines.append(f'<a href="{e(dash)}#aste">' + ("1 asta in corso" if n_aste == 1 else f"{n_aste} aste in corso") + "</a>")
            rows = [row for i, r in enumerate(top, 1) for row in buttons_for(r["uid"], str(i))]
            if send("\n".join(lines), rows or None):
                _mark(con, "*", "riepilogo", day, day)
                sent += 1
                log(f"Riepilogo inviato ({len(top)} annunci)")
    elif tg.get("riepilogo_giornaliero", True):
        log("Riepilogo di oggi già inviato")
    if first_run and changes:
        log("Primo avvio: non invio un messaggio per ogni annuncio, solo il riepilogo")
    return sent
