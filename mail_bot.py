"""Mail-Bot: liest die Wohnungs-Mailbox per IMAP, sortiert Mails (Gemini + Regeln)
und schickt sie in Telegram:
  - Einladung zur Besichtigung      -> Chat "Einladungen"          (laut)
  - Aktion nötig (Formular, WBS-Daten,
    Registrierung, Mail bestätigen) -> Chat "Bestätigung notwendig" (laut)
  - Anfrage bestätigt/abgeschickt   -> Chat "Bestätigt" (still, mit Zähler)
  - Absage / Sonstiges              -> ignoriert (Absagen optional)
(Chat "Angebote" ist der bestehende Wohnungs-Bot.)
"""
import datetime as dt
import email
import hashlib
import html
import imaplib
import json
import os
import re
import sys
import time
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

IMAP_HOST = os.getenv("IMAP_HOST", "imap.gmail.com")
MAIL_USER = os.getenv("MAIL_USER", "")
MAIL_PASSWORD = os.getenv("MAIL_APP_PASSWORD", "")
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_FLATS = os.getenv("TELEGRAM_CHAT_ID", "")
# Ziel pro Kategorie: eigener Chat (oder Chat + Forum-Topic). Fehlt er, geht es in den Hauptchat.
TARGETS = {
    "invitation": (os.getenv("TELEGRAM_CHAT_ID_EINLADUNGEN", "") or CHAT_FLATS,
                   os.getenv("TELEGRAM_THREAD_EINLADUNGEN", "")),
    "action": (os.getenv("TELEGRAM_CHAT_ID_AKTION", "") or CHAT_FLATS,
               os.getenv("TELEGRAM_THREAD_AKTION", "")),
    "confirmation": (os.getenv("TELEGRAM_CHAT_ID_BESTAETIGT", "") or CHAT_FLATS,
                     os.getenv("TELEGRAM_THREAD_BESTAETIGT", "")),
    "rejection": (CHAT_FLATS, ""),
}
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
DEDUPE_DAYS = int(os.getenv("DEDUPE_DAYS", "3"))
LOOKBACK_DAYS = int(os.getenv("LOOKBACK_DAYS", "7"))
SEND_CONFIRMATIONS = os.getenv("SEND_CONFIRMATIONS", "1") == "1"
SEND_REJECTIONS = os.getenv("SEND_REJECTIONS", "0") == "1"
DRY_RUN = os.getenv("DRY_RUN", "0") == "1"
STATE_FILE = Path(os.getenv("STATE_FILE", "state/mail_seen.json"))

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

BAD_LINK = re.compile(
    r"unsubscribe|abmelden|austragen|datenschutz|impressum|privacy|mailto:|tel:|"
    r"facebook\.com|instagram\.com|linkedin\.com|twitter\.com|x\.com/|youtube\.com",
    re.I,
)

# ---------------------------------------------------------------- Regeln (Fallback)
# Betreff-Treffer sind eindeutig und haben Vorrang vor dem Text.
SUBJECT_RULES = [
    ("other", re.compile(r"registrierung auf der easysquare", re.I)),  # Info-Mail, nur Support-Link
    ("confirmation", re.compile(r"formularbestätigung|eingangsbestätigung|anfragebestätigung", re.I)),
    ("action", re.compile(r"wbs-daten|wichtig!|bitte (ergänz|vervollständig|bestätig)|registrier", re.I)),
    ("invitation", re.compile(r"einladung|besichtigungstermin|terminvorschlag", re.I)),
    ("rejection", re.compile(r"\babsage\b|zusage nicht", re.I)),
]
# Textregeln. Reihenfolge = Priorität. "Besichtigungstermin" allein reicht NICHT
# (steht auch in normalen Bestätigungen: "Sofern wir Ihnen einen Besichtigungstermin anbieten...").
BODY_RULES = [
    ("action", re.compile(
        r"bitte füllen sie das (beigefügte )?formular aus|formular ausfüllen|link zur registrierung|"
        r"registrieren sie sich|wbs-daten|meine daten|bitte (geben|tragen) sie|"
        r"bestätigen sie (ihre|die) (e-?mail|anfrage)|selbstauskunft|unterlagen (hoch|einreich|übermitt)", re.I)),
    ("confirmation", re.compile(
        r"vielen dank für das ausfüllen|danke, dass sie das formular ausgefüllt|"
        r"wir danken ihnen für das ausfüllen|ihre anfrage (wird|ist)|anfrage (ist )?(bei uns )?eingegangen", re.I)),
    ("invitation", re.compile(
        r"laden wir sie (herzlich )?(gerne )?(zu|zur|zum)|einladung zur (sammel)?besichtigung|"
        r"besichtigungstermin (am|findet)|ihr termin (am|ist)|sie sind eingeladen", re.I)),
    ("rejection", re.compile(
        r"leider (ist|wurde|haben|können)|bereits vergeben|bereits vermietet|"
        r"nicht (mehr )?verfügbar|nicht berücksichtigen|anderen bewerber", re.I)),
]


def _object_info(body):
    """Objektnummer, Adresse/Preis-Zeile aus den typischen Wohnungs-Kästen der Mails."""
    info = {}
    m = re.search(r"Objektnummer:?\s*([A-Z0-9./-]{6,})", body)
    if m:
        info["object_id"] = m.group(1)
    m = re.search(r"([\d.,]+)\s*€\s*Kaltmiete\s*\|\s*([\d.,]+)\s*m²\s*\|\s*([\d.,]+)\s*Zi", body)
    if m:
        info["rent"] = f"{m.group(1)} € kalt · {m.group(2)} m² · {m.group(3)} Zi."
    m = re.search(r"(?m)^\s*([^\n|]{3,60}\d+[a-z]?,\s*\d{5}\s+Berlin)", body)
    if m:
        info["address"] = m.group(1).strip()
    return info


def classify_rules(subject, body):
    base = {"summary": "", "datetime": "", "address": "", "action_url": "",
            "action_text": "", "source": "rules", "object": ""}
    cat = "other"
    for cat_, rx in SUBJECT_RULES:
        if rx.search(subject):
            cat = cat_
            break
    else:
        for cat_, rx in BODY_RULES:
            if rx.search(body[:5000]):
                cat = cat_
                break
    info = _object_info(body)
    base.update(category=cat, address=info.get("address", ""),
                object=" · ".join(x for x in (info.get("object_id"), info.get("rent")) if x))
    return base


# ---------------------------------------------------------------- Gemini
PROMPT = """Du sortierst Mails einer Wohnungssuchenden in Berlin (Bewerbungen auf Mietwohnungen bei Degewo, Gewobag, HOWOGE, Stadt und Land, Gesobau, WBM, berlinovo u.a.).
Ordne die Mail GENAU einer Kategorie zu:
- invitation: Einladung zu einem Besichtigungs-/Kennenlerntermin (konkreter Termin, Terminwahl oder Aufforderung, den Termin zu bestätigen/zuzusagen).
- action: Die Person muss noch etwas tun, damit die Anfrage zählt: Formular ausfüllen, in der App registrieren, WBS-Daten/"Meine Daten" eintragen, E-Mail-Adresse bestätigen, Unterlagen hochladen.
- confirmation: Die Anfrage bzw. das ausgefüllte Formular ist eingegangen; nichts mehr zu tun. Wichtig: das gilt auch, wenn im Text steht, dass vielleicht später ein Besichtigungstermin angeboten wird.
- rejection: Absage / Wohnung vergeben.
- other: Werbung, Newsletter, Sicherheitsmails, Tipps, reine Info-Mails ohne Aufgabe (z.B. "Registrierung auf der easysquare Plattform" mit nur einem Support-Link).

Achtung, typische Fallen:
- Betreff "Formularbestätigung - Immobilienanfrage ..." (Dank fürs Ausfüllen) = confirmation.
- Betreff "Bestätigung Ihrer Anfrage - Immobilienanfrage ..." MIT Text "Bitte füllen Sie das beigefügte Formular aus" / Button "Formular ausfüllen" = action (obwohl 'Bestätigung' im Betreff steht).
- HOWOGE "Ihre Anfrage zur Immobilie ..." mit "Link zur Registrierung" und "WICHTIG! WBS-Daten angeben!" = action.
- Nur wenn ein konkreter Termin oder eine Terminwahl vorliegt, ist es invitation.
- Betreff "Einladung zum Besichtigungstermin - Immobilienanfrage ..." (Gewobag) mit Button "Termin wählen" = invitation. Der Termin steht oft NICHT in der Mail, sondern wird im Link gewählt: dann datetime leer lassen und in summary schreiben "Termin im Link wählen" plus wichtige Hinweise (z.B. Ausweis mitbringen, Bewerbungsunterlagen nicht nötig).

Antworte NUR mit JSON:
{"category": "...",
 "summary": "1 kurzer deutscher Satz (max 140 Zeichen): was ist zu tun / worum geht es",
 "object": "Wohnung kurz: Titel, Adresse, Kaltmiete, m², Zimmer, Objektnummer, soweit in der Mail, sonst leer",
 "datetime": "Termin als ISO 8601 lokale Berliner Zeit z.B. 2026-12-18T14:30 oder leer",
 "address": "Adresse der Wohnung/Treffpunkt oder leer",
 "action_url": "EINE URL aus der Linkliste, die der Nutzer anklicken muss (Formular / Registrierung / Terminbestätigung) oder leer",
 "action_text": "was der Link macht, max 6 Wörter, oder leer"}
Erfinde nichts. Relative Terminangaben ('nächsten Dienstag') mit dem Mail-Datum umrechnen.

Mail-Datum: {date}
Absender: {sender}
Betreff: {subject}
Linkliste:
{links}

Text:
{body}
"""


def classify_gemini(subject, sender, date, body, links):
    prompt = (PROMPT.replace("{date}", date).replace("{sender}", sender)
              .replace("{subject}", subject)
              .replace("{links}", "\n".join(links[:15]) or "(keine)")
              .replace("{body}", body[:6000]))
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    payload = {"contents": [{"parts": [{"text": prompt}]}],
               "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    for attempt in range(3):
        r = requests.post(url, headers={"x-goog-api-key": GEMINI_KEY}, json=payload, timeout=60)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(5 * (attempt + 1))
            continue
        r.raise_for_status()
        break
    else:
        raise RuntimeError(f"Gemini nicht erreichbar ({r.status_code})")
    text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
    data = json.loads(text)
    if data.get("category") not in {"invitation", "action", "confirmation", "rejection", "other"}:
        raise ValueError("unbekannte Kategorie")
    if data.get("action_url") and data["action_url"] not in links:
        data["action_url"] = ""  # nur echte Links aus der Mail zulassen
    data["source"] = "gemini"
    return data


def classify(subject, sender, date, body, links):
    if GEMINI_KEY:
        try:
            return classify_gemini(subject, sender, date, body, links)
        except Exception as e:  # Fallback auf Regeln
            print(f"  Gemini-Fehler ({e}) -> Regeln", file=sys.stderr)
    res = classify_rules(subject, body)
    if res["category"] in ("invitation", "action"):
        res["action_url"] = pick_action_link(links)
        res["action_text"] = ANCHORS.get(res["action_url"], "")
    return res


# ---------------------------------------------------------------- Mail lesen
def dec(value):
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def html_to_text(src):
    src = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", src)
    src = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", src)
    src = re.sub(r"(?s)<[^>]+>", " ", src)
    src = html.unescape(src)
    return re.sub(r"[ \t\xa0]+", " ", re.sub(r"\n\s*\n+", "\n", src)).strip()


ANCHORS = {}  # url -> sichtbarer Linktext der zuletzt gelesenen Mail
ACTION_ANCHORS = [  # höchste Priorität zuerst
    re.compile(r"formular ausfüllen|zum formular", re.I),
    re.compile(r"registrier|meine daten|anfrage bestätigen|termin|zusag", re.I),
    re.compile(r"formular|bestätig|wbs", re.I),
]


def pick_action_link(links):
    for rx in ACTION_ANCHORS:
        for l in links:
            if rx.search(ANCHORS.get(l, "")):
                return l
    return ""


def extract(msg):
    texts, htmls = [], []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        if part.get_filename():
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True) or b""
        charset = part.get_content_charset() or "utf-8"
        try:
            s = payload.decode(charset, errors="replace")
        except LookupError:
            s = payload.decode("utf-8", errors="replace")
        (texts if ctype == "text/plain" else htmls).append(s)
    links = []
    ANCHORS.clear()
    for h in htmls:
        for href, txt in re.findall(r'(?is)<a\s[^>]*href=["\'](https?://[^"\'\s>]+)["\'][^>]*>(.*?)</a>', h):
            ANCHORS.setdefault(html.unescape(href), re.sub(r"<[^>]+>", "", html.unescape(txt)).strip())
        links += re.findall(r'(?i)href=["\'](https?://[^"\'\s>]+)', html.unescape(h))
    for t in texts:
        links += re.findall(r"https?://[^\s<>\")\]]+", t)
    body = "\n".join(texts) if texts else "\n".join(html_to_text(h) for h in htmls)
    clean, seen = [], set()
    for l in links:
        l = l.rstrip(".,;")
        if l in seen or BAD_LINK.search(l):
            continue
        seen.add(l)
        clean.append(l)
    return body.strip(), clean


def mail_key(msg, uid):
    mid = (msg.get("Message-ID") or "").strip() or f"{uid}|{msg.get('Subject')}|{msg.get('Date')}"
    return hashlib.sha256(mid.encode()).hexdigest()[:16]


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text("utf-8"))
        except Exception:
            pass
    return {"seen": [], "stats": {"total": 0, "days": {}}}


def dedupe_key(sender, subject):
    """Gleicher Absender + gleicher Betreff = dieselbe Mail (z.B. HOWOGE schickt sie mehrfach)."""
    dom = re.search(r"@([\w.-]+)", sender or "")
    norm = re.sub(r"\s+", " ", subject.lower()).strip()
    return hashlib.sha256(f"{dom.group(1) if dom else sender}|{norm}".encode()).hexdigest()[:12]


def save_state(state):
    rec = state.setdefault("recent", {})
    for k in [k for k, d in rec.items() if (dt.date.today() - dt.date.fromisoformat(d)).days > 10]:
        del rec[k]
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state["seen"] = state["seen"][-3000:]
    days = state.setdefault("stats", {"total": 0, "days": {}})["days"]
    for d in sorted(days)[:-60]:
        del days[d]
    STATE_FILE.write_text(json.dumps(state, indent=0), "utf-8")


def fetch_messages():
    since = dt.date.today() - dt.timedelta(days=LOOKBACK_DAYS)
    since_s = f"{since.day:02d}-{MONTHS[since.month - 1]}-{since.year}"
    M = imaplib.IMAP4_SSL(IMAP_HOST)
    M.login(MAIL_USER, MAIL_PASSWORD)
    M.select("INBOX", readonly=True)  # readonly: nichts wird als gelesen markiert
    typ, data = M.uid("search", None, "SINCE", since_s)
    out = []
    for uid in (data[0].split() if data and data[0] else []):
        typ, d = M.uid("fetch", uid, "(BODY.PEEK[])")
        if typ == "OK" and d and isinstance(d[0], tuple):
            out.append((uid.decode(), email.message_from_bytes(d[0][1])))
    M.logout()
    return out


# ---------------------------------------------------------------- Telegram
def esc(s):
    return html.escape(s or "", quote=False)


WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def fmt_dt(s):
    try:
        d = dt.datetime.fromisoformat(s)
        return f"{WEEKDAYS[d.weekday()]} {d:%d.%m.%Y %H:%M}"
    except Exception:
        return s


def build_message(res, sender, subject):
    cat = res["category"]
    head = {"invitation": "📅 <b>EINLADUNG / TERMIN</b>",
            "action": "⚠️ <b>BESTÄTIGUNG NOTWENDIG</b>",
            "confirmation": "✅ Anfrage abgeschickt und bestätigt",
            "rejection": "❌ Absage"}[cat]
    lines = [head, f"<b>{esc(subject)}</b>", f"👤 {esc(sender)}"]
    if res.get("object"):
        lines.append(f"🏠 {esc(res['object'])}")
    if res.get("datetime"):
        lines.append(f"🕒 <b>{esc(fmt_dt(res['datetime']))}</b>")
    elif cat == "invitation":
        lines.append("🕒 <b>Termin noch nicht festgelegt: im Link auswählen/bestätigen</b>")
    if res.get("address"):
        lines.append(f"📍 {esc(res['address'])}")
    if res.get("summary") and res["summary"] != subject:
        lines.append(f"📝 {esc(res['summary'])}")
    if res.get("_count"):
        lines.append(f"📊 Heute: {res['_count'][1]} · Gesamt: {res['_count'][0]}")
    if res.get("action_url"):
        label = res.get("action_text") or "Link öffnen"
        lines.append(f'🔗 <a href="{html.escape(res["action_url"])}">{esc(label)}</a>')
    return "\n".join(lines)


def send_telegram(chat_id, text, silent, thread_id=""):
    if DRY_RUN:
        print(f"--- [{'silent' if silent else 'LOUD'}] chat={chat_id}\n{text}\n")
        return
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True, "disable_notification": silent}
    if thread_id:
        payload["message_thread_id"] = int(thread_id)
    r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", json=payload, timeout=30)
    r.raise_for_status()


def route(res):
    """-> (chat_id, silent, thread) oder None"""
    cat = res["category"]
    if cat == "other" or not TARGETS[cat][0]:
        return None
    if cat == "confirmation" and not SEND_CONFIRMATIONS:
        return None
    if cat == "rejection" and not SEND_REJECTIONS:
        return None
    chat, thread = TARGETS[cat]
    return chat, cat in ("confirmation", "rejection"), thread


# ---------------------------------------------------------------- main
def main():
    missing = [n for n, v in [("MAIL_USER", MAIL_USER), ("MAIL_APP_PASSWORD", MAIL_PASSWORD),
                              ("TELEGRAM_BOT_TOKEN", TG_TOKEN), ("TELEGRAM_CHAT_ID", CHAT_FLATS)] if not v]
    if missing and not DRY_RUN:
        sys.exit(f"Fehlende Secrets: {', '.join(missing)}")

    state = load_state()
    seen = set(state["seen"])
    msgs = fetch_messages()
    print(f"{len(msgs)} Mails in den letzten {LOOKBACK_DAYS} Tagen, {len(seen)} schon bekannt")

    sent = 0
    for uid, msg in msgs:
        key = mail_key(msg, uid)
        if key in seen:
            continue
        subject = dec(msg.get("Subject")) or "(kein Betreff)"
        sender = dec(msg.get("From"))
        try:
            date = parsedate_to_datetime(msg.get("Date")).strftime("%Y-%m-%d %H:%M")
        except Exception:
            date = "unbekannt"
        body, links = extract(msg)
        res = classify(subject, sender, date, body, links)
        print(f"- [{res['category']:<12}] ({res['source']}) {subject[:70]}")
        r = route(res)
        if res["category"] == "action":
            rec = state.setdefault("recent", {})
            dk = dedupe_key(sender, subject)
            last = rec.get(dk)
            if last and (dt.date.today() - dt.date.fromisoformat(last)).days < DEDUPE_DAYS:
                print("  Duplikat -> übersprungen")
                seen.add(key)
                state["seen"].append(key)
                continue
            rec[dk] = dt.date.today().isoformat()
        try:
            if res["category"] == "confirmation":
                st = state.setdefault("stats", {"total": 0, "days": {}})
                today = dt.date.today().isoformat()
                st["total"] += 1
                st["days"][today] = st["days"].get(today, 0) + 1
                res["_count"] = (st["total"], st["days"][today])
            if r:
                send_telegram(r[0], build_message(res, sender, subject), r[1], r[2])
                sent += 1
            seen.add(key)
            state["seen"].append(key)
        except Exception as e:
            # nicht als gesehen markieren -> nächster Lauf versucht es erneut
            print(f"  Telegram-Fehler: {e}", file=sys.stderr)
    save_state(state)
    print(f"Fertig: {sent} Nachrichten gesendet")


if __name__ == "__main__":
    main()
