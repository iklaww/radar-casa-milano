"""Pulsanti "⭐ Segui" / "✕ Scarta" nei messaggi Telegram.

Il bot non è sempre acceso: le pressioni dei pulsanti restano in coda su Telegram e questo modulo
le legge (getUpdates) a ogni esecuzione, cioè ogni 30 minuti con il workflow "Sincronizza Telegram"
e ogni mattina con la raccolta. Poi aggiorna il messaggio ("⭐ Seguito ✓") e il file docs/stati.json
che la dashboard legge.

Stati:  segui   → annuncio seguito: avvisi per ogni ribasso, stella nella dashboard
        scarta  → annuncio scartato: niente più avvisi, nascosto nella dashboard
        rimosso → segnato dalla dashboard come "non più online": l'annuncio viene disattivato
                  (sparisce dagli annunci attivi e dagli avvisi) finché non lo ripristini

Il pulsante "Non più online" della dashboard apre il bot con un link t.me/<bot>?start=r_<codice>:
premendo "Avvia" su Telegram arriva al bot il messaggio "/start r_<codice>", che questo modulo
legge insieme ai pulsanti. Il codice sono i primi 12 caratteri dello SHA-1 dell'identificativo
dell'annuncio (Telegram accetta solo lettere, numeri, _ e - nel link).
"""
from __future__ import annotations

import hashlib
import json
import os
import re

from .common import ROOT, http_request, log

STATI_JSON = ROOT / "docs" / "stati.json"
BOT_JSON = ROOT / "docs" / "telegram.json"   # nome del bot, per i link della dashboard
START_RX = re.compile(r"^/start\s+(r|ri)_([0-9a-f]{12})\s*$")
API = "https://api.telegram.org/bot{token}/{method}"

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_state (uid TEXT PRIMARY KEY, stato TEXT NOT NULL, date TEXT);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""


def _call(method: str, payload: dict) -> dict | None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        return None
    try:
        raw = http_request(API.format(token=token, method=method), data=json.dumps(payload).encode(),
                           headers={"Content-Type": "application/json"}, method="POST", retries=1)
        return json.loads(raw.decode("utf-8"))
    except (RuntimeError, ValueError) as exc:
        log(f"Telegram {method}: non riuscito", exc)
        return None


# ── Pulsanti ──────────────────────────────────────────────────
def buttons_for(uid: str, label: str = "") -> list[list[dict]]:
    """Una riga di pulsanti per un annuncio. callback_data: massimo 64 byte."""
    sfx = f" {label}" if label else ""
    return [[{"text": f"⭐ Segui{sfx}", "callback_data": f"s|{uid}"[:64]},
             {"text": f"✕ Scarta{sfx}", "callback_data": f"x|{uid}"[:64]}]]


def _done_markup(uid: str, stato: str) -> dict:
    label = "⭐ Seguito ✓" if stato == "segui" else "✕ Scartato ✓"
    return {"inline_keyboard": [[{"text": label, "callback_data": f"n|{uid}"[:64]},
                                 {"text": "↩︎ Annulla", "callback_data": f"u|{uid}"[:64]}]]}


# ── Stati ─────────────────────────────────────────────────────
def ensure(con) -> None:
    con.executescript(SCHEMA)


def states(con) -> dict[str, str]:
    ensure(con)
    return {r[0]: r[1] for r in con.execute("SELECT uid, stato FROM user_state")}


def write_states_json(con) -> None:
    STATI_JSON.parent.mkdir(parents=True, exist_ok=True)
    STATI_JSON.write_text(json.dumps(states(con), ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    bot = _bot_username(con)
    if bot:
        txt = json.dumps({"bot": bot})
        if not BOT_JSON.exists() or BOT_JSON.read_text(encoding="utf-8") != txt:
            BOT_JSON.write_text(txt, encoding="utf-8")


def _bot_username(con) -> str | None:
    """Il nome del bot (es. RadarCasaBot), chiesto a Telegram una volta sola e poi tenuto in memoria."""
    name = _kv_get(con, "bot_username")
    if not name and os.environ.get("TELEGRAM_BOT_TOKEN"):
        res = _call("getMe", {})
        name = ((res or {}).get("result") or {}).get("username")
        if name:
            _kv_set(con, "bot_username", name)
    return name


def short_code(uid: str) -> str:
    """Codice corto dell'annuncio usato nei link t.me (la dashboard calcola lo stesso)."""
    return hashlib.sha1(uid.encode("utf-8")).hexdigest()[:12]


def apply_removed(con) -> int:
    """Gli annunci segnati "non più online" restano disattivati, anche se una mail li ripropone.
    Gli eventuali doppioni su altri portali tornano visibili. Ritorna quanti ne ha disattivati ora."""
    ensure(con)
    n = con.execute("UPDATE listings SET active=0 WHERE active=1 AND uid IN "
                    "(SELECT uid FROM user_state WHERE stato='rimosso')").rowcount
    con.execute("UPDATE listings SET dup_of=NULL WHERE dup_of IN (SELECT uid FROM user_state WHERE stato='rimosso')")
    return n


def _set(con, uid: str, stato: str | None, day: str) -> None:
    prev = con.execute("SELECT stato FROM user_state WHERE uid=?", (uid,)).fetchone()
    if prev and prev[0] == "rimosso" and stato != "rimosso":
        # ripristinato: torna attivo (se è davvero vecchio, la scadenza normale lo toglierà di nuovo)
        con.execute("UPDATE listings SET active=1 WHERE uid=?", (uid,))
    if stato:
        con.execute("INSERT OR REPLACE INTO user_state (uid, stato, date) VALUES (?,?,?)", (uid, stato, day))
    else:
        con.execute("DELETE FROM user_state WHERE uid=?", (uid,))


def _kv_get(con, k, default=None):
    r = con.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def _kv_set(con, k, v):
    con.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (k, json.dumps(v)))


def sync(con, day: str) -> int:
    """Legge le pressioni dei pulsanti arrivate da Telegram e le applica. Ritorna quante ne ha applicate."""
    ensure(con)
    chat = str(os.environ.get("TELEGRAM_CHAT_ID") or "")
    if not os.environ.get("TELEGRAM_BOT_TOKEN") or not chat:
        log("Telegram non configurato: niente da sincronizzare")
        return 0
    offset = _kv_get(con, "telegram_offset", 0)
    res = _call("getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": ["callback_query", "message"]})
    if not res or not res.get("ok"):
        return 0
    applied = 0
    last_id = offset - 1
    for upd in res.get("result", []):
        last_id = max(last_id, upd.get("update_id", last_id))
        if upd.get("message"):
            applied += _handle_start(con, upd["message"], chat, day)
            continue
        cq = upd.get("callback_query")
        if not cq:
            continue
        msg = cq.get("message") or {}
        # solo pulsanti premuti nella tua chat con il bot
        if str((msg.get("chat") or {}).get("id")) != chat:
            continue
        action, _, uid = (cq.get("data") or "").partition("|")
        if not uid or action not in "sxun":
            continue
        if action == "n":  # pulsante di conferma: non fa nulla
            _call("answerCallbackQuery", {"callback_query_id": cq["id"]})
            continue
        stato = {"s": "segui", "x": "scarta", "u": None}[action]
        _set(con, uid, stato, day)
        applied += 1
        _call("answerCallbackQuery", {"callback_query_id": cq["id"],
                                      "text": {"segui": "Annuncio seguito", "scarta": "Annuncio scartato"}.get(stato, "Annullato")})
        if msg.get("message_id"):
            if stato:
                markup = _done_markup(uid, stato)
            else:  # annullato: torna ai pulsanti originali
                markup = {"inline_keyboard": buttons_for(uid)}
            if _riepilogo(msg):  # nel riepilogo ci sono più annunci: aggiorna solo la riga di quello premuto
                markup = _update_summary_markup(msg, uid, stato)
            _call("editMessageReplyMarkup", {"chat_id": chat, "message_id": msg["message_id"], "reply_markup": markup})
    if last_id >= offset:
        _kv_set(con, "telegram_offset", last_id + 1)
    apply_removed(con)
    write_states_json(con)
    con.commit()
    if applied:
        log(f"Telegram: {applied} " + ("scelta registrata" if applied == 1 else "scelte registrate") + " dai pulsanti")
    return applied


def _handle_start(con, msg: dict, chat: str, day: str) -> int:
    """Messaggio "/start r_<codice>" (non più online) o "/start ri_<codice>" (ripristina) dalla dashboard."""
    if str((msg.get("chat") or {}).get("id")) != chat:
        return 0
    m = START_RX.match((msg.get("text") or "").strip())
    if not m:
        return 0
    kind, code = m.groups()
    row = next((r for r in con.execute("SELECT uid, title, address FROM listings") if short_code(r[0]) == code), None)
    if msg.get("message_id"):  # toglie il "/start …" dalla chat, per tenerla pulita
        _call("deleteMessage", {"chat_id": chat, "message_id": msg["message_id"]})
    if not row:
        _call("sendMessage", {"chat_id": chat, "text": "Non trovo questo annuncio nel radar: forse è già stato tolto."})
        return 0
    uid, title = row[0], (row[1] or row[2] or "Annuncio")[:70]
    if kind == "r":
        _set(con, uid, "rimosso", day)
        con.execute("UPDATE listings SET active=0 WHERE uid=?", (uid,))
        text = f"🚫 Segnato come non più online: {title}\nSparisce dalla dashboard entro mezz'ora e non riceverai più avvisi."
        markup = {"inline_keyboard": [[{"text": "↩︎ Annulla", "callback_data": f"u|{uid}"[:64]}]]}
    else:
        if states(con).get(uid) == "rimosso":
            _set(con, uid, None, day)
        text = f"↩︎ Ripristinato: {title}\nTorna tra gli annunci attivi entro mezz'ora."
        markup = {"inline_keyboard": buttons_for(uid)}
    _call("sendMessage", {"chat_id": chat, "text": text, "reply_markup": markup})
    log(f"Telegram: annuncio {'segnato non più online' if kind == 'r' else 'ripristinato'} dalla dashboard")
    return 1


def _riepilogo(msg: dict) -> bool:
    rows = ((msg.get("reply_markup") or {}).get("inline_keyboard")) or []
    return len(rows) > 1


def _update_summary_markup(msg: dict, uid: str, stato: str | None) -> dict:
    rows = (msg.get("reply_markup") or {}).get("inline_keyboard") or []
    out = []
    for row in rows:
        ids = {(b.get("callback_data") or "").partition("|")[2] for b in row}
        if uid in ids:
            n = next((b["text"].split()[-1] for b in row if b.get("text", "").split()[-1].isdigit()), "")
            if stato:
                out.append([{"text": ("⭐ Seguito ✓ " if stato == "segui" else "✕ Scartato ✓ ") + n, "callback_data": f"n|{uid}"[:64]},
                            {"text": f"↩︎ Annulla {n}".strip(), "callback_data": f"u|{uid}"[:64]}])
            else:
                out.extend(buttons_for(uid, n))
        else:
            out.append(row)
    return {"inline_keyboard": out}
