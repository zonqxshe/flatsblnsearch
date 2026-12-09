import html
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

URL = "https://www.inberlinwohnen.de/wohnungsfinder"
SEEN_FILE = Path("seen.json")
MAX_RENT = float(os.getenv("MAX_RENT", "620"))  # проверяется по Gesamtmiete
MAX_AREA = float(os.getenv("MAX_AREA", "51"))    # макс. площадь в м²
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "de-DE,de;q=0.9",
}
EXPOSE = re.compile("Expose", re.I)
AGE_OR_SPECIAL_RE = re.compile(
    r"\b(?:alt|alte|ältere|senioren?)\b|Wohnbedarf", re.I
)


def num(s):
    m = re.search(r"[\d.,]+", s or "")
    if not m:
        return None
    return float(m.group(0).replace(".", "").replace(",", "."))


def field(label, text):
    m = re.search(rf"{label}:\s*([^\n]+)", text)
    return m.group(1).strip() if m else None


def parse(page_html):
    soup = BeautifulSoup(page_html, "html.parser")
    cards = []
    for a in soup.find_all("a", title=EXPOSE):
        card = a
        while card.parent is not None:
            if len(card.parent.find_all("a", title=EXPOSE)) > 1:
                break
            card = card.parent
        text = card.get_text("\n", strip=True)

        link = urljoin(URL, a["href"])
        wbs_raw = (field("WBS", text) or "unbekannt").lower()
        if wbs_raw.startswith("nicht"):
            wbs = "no"
        elif wbs_raw.startswith("erforderlich"):
            wbs = "yes"
        else:
            wbs = "unknown"

        # уровни WBS из описания (например "WBS 100/ 140")
        desc = " ".join(
            l for l in text.split("\n") if "WBS" in l and not l.startswith("WBS:")
        )
        levels = set(re.findall(r"\b(\d{3})\b", desc))

        total = num(field("Gesamtmiete", text))
        if total is None:
            kalt, nk = num(field("Kaltmiete", text)), num(field("Nebenkosten", text))
            total = (kalt + nk) if kalt is not None and nk is not None else None

        area_raw = field("Wohnfläche", text)
        area_val = num(area_raw)

        img = card.find("img", src=re.compile("apartments"))
        host = urlparse(link).netloc.lower()
        company = next(
            (n for k, n in [("degewo", "degewo"), ("gewobag", "Gewobag"),
                            ("howoge", "HOWOGE"), ("stadtundland", "Stadt und Land"),
                            ("gesobau", "Gesobau"), ("wbm", "WBM"),
                            ("berlinovo", "berlinovo")] if k in host), host)

        cards.append({
            "id": link,
            "link": link,
            "company": company,
            "address": field("Adresse", text) or "?",
            "rooms": field("Zimmeranzahl", text) or "?",
            "area": area_raw or "?",
            "area_val": area_val,
            "total": total,
            "wbs": wbs,
            "levels": levels,
            "age_or_special": bool(AGE_OR_SPECIAL_RE.search(text)),
            "image": urljoin(URL, img["src"]) if img and img.get("src") else None,
        })
    return cards


def matches(c):
    if c["age_or_special"]:
        return False
    if c["area_val"] is not None and c["area_val"] > MAX_AREA:
        return False
    if c["total"] is not None and c["total"] > MAX_RENT:
        return False
    # WBS нужен, но в описании указаны только другие уровни (140, 160...) -> мимо
    if c["wbs"] == "yes" and c["levels"] and "100" not in c["levels"]:
        return False
    return True


def caption(c):
    wbs = {"yes": "✅ нужен", "no": "❌ не нужен", "unknown": "❓ неизвестно"}[c["wbs"]]
    total = f"{c['total']:.2f} €" if c["total"] is not None else "?"
    lines = [
        f"🏠 <b>{html.escape(str(c['rooms']))} комн. · {html.escape(c['area'])} · {total} (Gesamtmiete)</b>",
        f"📍 {html.escape(c['address'])}",
        f"📄 WBS: {wbs}" + (f" ({'/'.join(sorted(c['levels']))})" if c["levels"] else ""),
        f"🏢 {html.escape(c['company'])}",
        f'🔗 <a href="{html.escape(c["link"])}">Открыть и подать заявку</a>',
    ]
    return "\n".join(lines)


def telegram(method, **data):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    return requests.post(
        f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=30
    )


def send(c):
    chat = os.environ["TELEGRAM_CHAT_ID"]
    cap = caption(c)
    if c["image"]:
        r = telegram("sendPhoto", chat_id=chat, photo=c["image"],
                     caption=cap, parse_mode="HTML")
        if r.ok:
            return
        print("sendPhoto failed, fallback:", r.text[:200])
    r = telegram("sendMessage", chat_id=chat, text=cap, parse_mode="HTML")
    if not r.ok:
        print("sendMessage failed:", r.text[:200])


def main():
    r = requests.get(URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    cards = parse(r.text)
    print(f"parsed {len(cards)} cards")
    if not cards:
        print("0 cards parsed - site layout changed or content loaded via JS")
        sys.exit(1)

    seen = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else []
    seen_set = set(seen)
    new = [c for c in cards if c["id"] not in seen_set]
    print(f"{len(new)} new")

    for c in reversed(new):  # от старых к новым
        if matches(c):
            send(c)
        seen.append(c["id"])

    SEEN_FILE.write_text(json.dumps(seen[-1000:], ensure_ascii=False, indent=0))


if __name__ == "__main__":
    main()
