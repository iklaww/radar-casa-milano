"""Pulsanti "⭐ Segui" / "✕ Scarta" nei messaggi Telegram.

Il bot non è sempre acceso: le pressioni dei pulsanti restano in coda su Telegram e questo modulo
le legge (getUpdates) a ogni esecuzione, cioè ogni 30 minuti con il workflow "Sincronizza Telegram"
e ogni mattina con la raccolta. Poi aggiorna il messaggio ("⭐ Seguito ✓") e il file docs/stati.json
che la dashboard legge.

Stati:  segui   → annuncio seguito: avvisi per ogni ribasso, stella nella dashboard
        scarta  → annuncio scartato: niente più avvisi, nascosto nella dashboard
"""
from __future__ import annotations

import json
import os

from .common import ROOT, http_request, log

STATI_JSON = ROOT / "docs" / "stati.json"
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


def _set(con, uid: str, stato: str | None, day: str) -> None:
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
    res = _call("getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": ["callback_query"]})
    if not res or not res.get("ok"):
        return 0
    applied = 0
    last_id = offset - 1
    for upd in res.get("result", []):
        last_id = max(last_id, upd.get("update_id", last_id))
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
    write_states_json(con)
    con.commit()
    if applied:
        log(f"Telegram: {applied} " + ("scelta registrata" if applied == 1 else "scelte registrate") + " dai pulsanti")
    return applied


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
