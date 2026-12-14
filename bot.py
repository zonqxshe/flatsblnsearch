import html
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

URL = "https://www.inberlinwohnen.de/wohnungsfinder"
SEEN_FILE = Path("seen.json")
MAX_RENT = float(os.getenv("MAX_RENT", "650"))  # проверяется по Gesamtmiete
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "de-DE,de;q=0.9",
}
EXPOSE = re.compile("Expose", re.I)
MAX_PAGES = int(os.getenv("MAX_PAGES", "5"))  # сколько страниц (по 10) просматривать за раз
FULL_SCAN = os.getenv("FULL_SCAN") == "1"  # разовый проход по всему сайту

def num(s):
    m = re.search(r"[\d.,]+", s or "")
    if not m:
        return None
    return float(m.group(0).replace(".", "").replace(",", "."))

def field(label, text):
    m = re.search(rf"{label}:\s*([^\n]+)", text)
    return m.group(1).strip() if m else None

def wbs_levels(text):
    """Все уровни WBS из текста объявления: {'100', '140', ...}."""
    levels = set()
    for m in re.finditer(r"WBS[\s:\-]*((?:\d{3}(?!\d)\s*%?\*?\s*(?:/|,|\+|&|oder|bis|und|-|–)?\s*(?:WBS\s*)?)+)", text, re.I):
        levels |= set(re.findall(r"\d{3}", m.group(1)))
    levels |= set(re.findall(r"(?<!\d)(\d{3})\s*%?(?:er)?[ \t\-]*WBS", text, re.I))
    if re.search(r"(bis\s+WBS|WBS\s+bis)\s*\d{3}", text, re.I):
        levels.add("100")
    return levels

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

        levels = wbs_levels(text)

        total = num(field("Gesamtmiete", text))
        if total is None:
            kalt, nk = num(field("Kaltmiete", text)), num(field("Nebenkosten", text))
            total = (kalt + nk) if kalt is not None and nk is not None else None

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
            "area": field("Wohnfläche", text) or "?",
            "total": total,
            "wbs": wbs,
            "levels": levels,
            "warn": bool(re.search(r"Wohnbedarf|ältere|Senior", text, re.I)),
            "image": urljoin(URL, img["src"]) if img and img.get("src") else None,
        })
    return cards

def matches(c):
    if c["total"] is not None and c["total"] > MAX_RENT:
        return False
    # WBS нужен, но указаны только другие уровни (140, 160, 180...) -> мимо
    if c["wbs"] != "no" and c["levels"] and "100" not in c["levels"]:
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
    ]
    if c["warn"]:
        lines.append("⚠️ в описании особые условия (возраст / besonderer Wohnbedarf)")
    lines.append(f'🔗 <a href="{html.escape(c["link"])}">Открыть и подать заявку</a>')
    return "\n".join(lines)

def http(method, url, retries=4, **kw):
    """HTTP-запрос с повторами. URL в логи не пишем (в нём токен бота)."""
    last = None
    for i in range(retries):
        try:
            r = requests.request(method, url, timeout=30, **kw)
            if r.status_code == 429:
                try:
                    wait = r.json().get("parameters", {}).get("retry_after", 5)
                except Exception:
                    wait = 5
                time.sleep(min(wait, 30))
                last = r
                continue
            if r.status_code >= 500:
                time.sleep(2 * (i + 1))
                last = r
                continue
            return r
        except requests.RequestException as e:
            print(f"{urlparse(url).netloc}: {e.__class__.__name__}, retry {i + 1}")
            last = e
            time.sleep(2 * (i + 1))
    return last if isinstance(last, requests.Response) else None

def telegram(method, **data):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    return http("POST", f"https://api.telegram.org/bot{token}/{method}", data=data)

def ok(r):
    return r is not None and r.ok

def send(c):
    chat = os.environ["TELEGRAM_CHAT_ID"]
    cap = caption(c)
    if c["image"]:
        r = telegram("sendPhoto", chat_id=chat, photo=c["image"],
                     caption=cap, parse_mode="HTML")
        if ok(r):
            return True
        print("sendPhoto failed:", r.text[:150] if r is not None else "no response")
    r = telegram("sendMessage", chat_id=chat, text=cap, parse_mode="HTML")
    if ok(r):
        return True
    print("sendMessage failed:", r.text[:150] if r is not None else "no response")
    return False

def find_next(page_html, current_url):
    soup = BeautifulSoup(page_html, "html.parser")
    a = soup.find("a", rel="next")
    if not a:
        a = next((x for x in soup.find_all("a", href=True)
                  if x.get_text(strip=True) == "Vor"), None)
    return urljoin(current_url, a["href"]) if a and a.get("href") else None

def fetch_cards(seen_set):
    """Идём по страницам, пока не дойдём до уже виденных объявлений (FULL_SCAN: по всем)."""
    cards, ids = [], set()
    url = URL
    if FULL_SCAN:
        pages = 70
    else:
        pages = MAX_PAGES if seen_set else 1  # самый первый запуск: только 1 страница
    for page in range(1, pages + 1):
        r = http("GET", url, headers=HEADERS)
        if not ok(r):
            print(f"page {page}: fetch failed")
            break
        page_cards = parse(r.text)
        fresh = [c for c in page_cards if c["id"] not in ids]
        if not fresh:
            break
        for c in fresh:
            ids.add(c["id"])
            cards.append(c)
        if not FULL_SCAN and any(c["id"] in seen_set for c in page_cards):
            break  # дошли до известных объявлений
        url = find_next(r.text, url) or f"{URL}?page={page + 1}"
    return cards

def main():
    seen = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else []
    seen_set = set(seen)

    cards = fetch_cards(seen_set)
    print(f"parsed {len(cards)} cards")
    if not cards:
        print("0 cards parsed - site layout changed, blocked, or content loaded via JS")
        sys.exit(1)  # GitHub пришлёт письмо о падении workflow

    new = [c for c in cards if c["id"] not in seen_set]
    print(f"{len(new)} new")

    def save():
        SEEN_FILE.write_text(json.dumps(seen[-2000:], ensure_ascii=False, indent=0))

    failed = 0
    for c in reversed(new):  # от старых к новым
        if matches(c):
            if not send(c):
                failed += 1
                continue  # не помечаем как виденное: повторим в следующий раз
            time.sleep(3)  # лимит Telegram в группе ~20 сообщений/мин
        seen.append(c["id"])
        save()
    save()
    if failed:
        print(f"{failed} message(s) failed, will retry next run")
        sys.exit(1)

if __name__ == "__main__":
    main()
