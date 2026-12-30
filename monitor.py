import html
import json
import os
import re
import smtplib
import time
import urllib.error
import urllib.parse
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from playwright.sync_api import sync_playwright

CONFIG_FILE = "config.json"
SEEN_FILE = "seen_listings.json"


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_seen(seen_list):
    trimmed = seen_list[-5000:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(trimmed, f, indent=2)


def parse_price(price_str):
    if not price_str:
        return None
    if "free" in price_str.lower():
        return 0.0
    match = re.search(r"[\d,]+(?:\.\d+)?", price_str)
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", ""))
    except ValueError:
        return None


def word_matches(phrase, text):
    # Use word boundaries for short terms so "lf" does not block "calfskin" or "self"
    if len(phrase) <= 3:
        return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text) is not None
    return phrase in text


def passes_filters(item, cfg):
    full_text = f"{item['title']} {item.get('raw_text', '')}".lower()

    for bad in cfg.get("exclude_words", []):
        bad_clean = bad.strip().lower()
        if bad_clean and word_matches(bad_clean, full_text):
            return False

    includes = [w.strip().lower() for w in cfg.get("include_words", []) if w.strip()]
    if includes and not any(word_matches(w, full_text) for w in includes):
        return False

    price_val = item.get("price_num")
    min_p = float(cfg.get("min_price") or 0)
    max_p = float(cfg.get("max_price") or 0)
    if price_val is not None:
        if min_p and price_val < min_p:
            return False
        if max_p > 0 and price_val > max_p:
            return False

    allowed_conds = [c.lower() for c in cfg.get("conditions", []) if c.strip()]
    if allowed_conds:
        item_cond = item.get("condition", "").lower()
        if not any(c in item_cond for c in allowed_conds):
            return False

    return True


def esc(text):
    return html.escape(str(text), quote=True)


def post_telegram(endpoint, payload):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    api_url = f"https://api.telegram.org/bot{token}/{endpoint}"
    data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(api_url, data=data)
    urllib.request.urlopen(req, timeout=15)


def send_telegram(item):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram skipped: missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID secret.")
        return

    caption = (
        f"🚨 <b>NEW CAROUSELL LISTING</b>\n\n"
        f"🏷 <b>{esc(item['title'][:300])}</b>\n"
        f"💰 <b>{esc(item['price'])}</b>\n"
        f"📦 Condition: {esc(item.get('condition') or 'N/A')}\n"
        f"👤 Seller: {esc(item.get('seller') or 'N/A')}\n"
        f"🔎 Matched: <i>{esc(item.get('matched_keyword', ''))}</i>\n\n"
        f'👉 <a href="{esc(item["url"])}">Open Listing on Carousell</a>'
    )

    if item.get("image"):
        try:
            post_telegram("sendPhoto", {
                "chat_id": chat_id,
                "photo": item["image"],
                "caption": caption,
                "parse_mode": "HTML"
            })
            return
        except Exception as e:
            print(f"[Telegram sendPhoto fallback] {e}")

    try:
        post_telegram("sendMessage", {
            "chat_id": chat_id,
            "text": caption,
            "parse_mode": "HTML",
            "disable_web_page_preview": "false"
        })
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        print(f"[Telegram HTTP {e.code}] {body}")
    except Exception as e:
        print(f"[Telegram Error] {e}")


def send_email(item):
    sender = os.environ.get("GMAIL_SENDER", "").strip()
    app_pass = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    recipient = os.environ.get("EMAIL_RECIPIENT", "").strip() or sender
    if not sender or not app_pass:
        print("Email skipped: missing GMAIL_SENDER or GMAIL_APP_PASSWORD secret.")
        return

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"[Carousell Alert] {item['title']} - {item['price']}"
    msg["From"] = sender
    msg["To"] = recipient

    img_html = (
        f'<img src="{esc(item["image"])}" style="max-width:260px;border-radius:8px;margin-bottom:12px;"/><br>'
        if item.get("image") else ""
    )
    body_html = f"""
    <div style="font-family:Arial,sans-serif;max-width:500px;padding:16px;border:1px solid #e0e0e0;border-radius:10px;">
      <h2 style="color:#d92b2b;margin-top:0;">New Carousell Listing Found</h2>
      {img_html}
      <p style="font-size:16px;margin:6px 0;"><strong>{esc(item['title'])}</strong></p>
      <p style="font-size:18px;color:#111;margin:6px 0;"><strong>{esc(item['price'])}</strong></p>
      <p style="color:#555;margin:4px 0;">Condition: {esc(item.get('condition') or 'N/A')}</p>
      <p style="color:#555;margin:4px 0;">Seller: {esc(item.get('seller') or 'N/A')}</p>
      <p style="color:#777;font-size:12px;">Search Keyword: {esc(item.get('matched_keyword', ''))}</p>
      <a href="{esc(item['url'])}" style="display:inline-block;margin-top:12px;padding:10px 18px;background:#d92b2b;color:#fff;text-decoration:none;border-radius:6px;font-weight:bold;">
        View &amp; Chat on Carousell
      </a>
    </div>
    """
    msg.attach(MIMEText(body_html, "html"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as server:
            server.login(sender, app_pass)
            server.sendmail(sender, recipient, msg.as_string())
    except Exception as e:
        print(f"[Email Error] {e}")


def notify_all(item, cfg):
    if cfg.get("telegram_enabled"):
        send_telegram(item)
    if cfg.get("email_enabled"):
        send_email(item)


def scrape_keyword(page, keyword):
    encoded = urllib.parse.quote(keyword.strip())
    url = f"https://www.carousell.ph/search/{encoded}?sort_by=3"
    page.goto(url, wait_until="domcontentloaded", timeout=35000)
    try:
        page.wait_for_selector('a[href*="/p/"]', timeout=10000)
    except Exception:
        pass
    page.wait_for_timeout(2000)

    listings = page.evaluate(r"""() => {
        const results = [];
        const seenIds = new Set();
        const anchors = document.querySelectorAll('a[href*="/p/"]');

        anchors.forEach(a => {
            const href = a.getAttribute('href') || '';
            const idMatch = href.match(/-(\d+)(?:\/|\?|$)/);
            if (!idMatch) return;
            const id = idMatch[1];
            if (seenIds.has(id)) return;

            let card = a;
            for (let i = 0; i < 4; i++) {
                if (card.parentElement && card.parentElement.innerText.length < 400) {
                    card = card.parentElement;
                }
            }

            const lines = (card.innerText || '')
                .split('\n')
                .map(s => s.trim())
                .filter(Boolean);

            if (lines.length < 2) return;
            seenIds.add(id);

            const imgEl = card.querySelector('img[src*="carousell"]') || card.querySelector('img');
            const image = imgEl ? imgEl.src : '';

            let price = 'N/A';
            let priceIdx = -1;
            for (let i = 0; i < lines.length; i++) {
                if (/^(PHP|₱)\s*[\d,]+/i.test(lines[i]) || /^FREE$/i.test(lines[i])) {
                    price = lines[i];
                    priceIdx = i;
                    break;
                }
            }

            let title = '';
            if (priceIdx > 0) {
                title = lines[priceIdx - 1];
            } else {
                title = lines.find(l => l.length > 8 && !/ago|just now|min|hour|day/i.test(l)) || lines[0];
            }

            const conditions = ['Brand new', 'Like new', 'Lightly used', 'Well used', 'Heavily used'];
            const condition = lines.find(l => conditions.some(c => l.toLowerCase() === c.toLowerCase())) || '';
            const seller = lines[0] && lines[0] !== title ? lines[0] : '';

            results.push({
                id: id,
                url: href.startsWith('http') ? href.split('?')[0] : 'https://www.carousell.ph' + href.split('?')[0],
                title: title,
                price: price,
                condition: condition,
                seller: seller,
                image: image,
                raw_text: lines.join(' | ')
            });
        });

        return results;
    }""")

    for item in listings:
        item["price_num"] = parse_price(item["price"])
        item["matched_keyword"] = keyword
    return listings


def main():
    cfg = load_json(CONFIG_FILE, {})
    seen_list = load_json(SEEN_FILE, [])
    first_run = len(seen_list) == 0
    seen_set = set(seen_list)

    if os.environ.get("SEND_TEST", "").lower() == "true":
        notify_all({
            "title": "Test Alert: Dolce & Gabbana Devotion Bag",
            "price": "PHP 18,500",
            "condition": "Like new",
            "seller": "test_seller_ph",
            "matched_keyword": "dolce gabbana",
            "url": "https://www.carousell.ph/search/dolce%20gabbana?sort_by=3",
            "image": ""
        }, cfg)
        print("Test notification triggered.")

    keywords = [k for k in cfg.get("keywords", []) if k.strip()]
    if not keywords:
        print("No keywords configured in config.json.")
        return

    alerts_sent = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1366, "height": 900}
        )
        page = context.new_page()

        for kw in keywords:
            try:
                items = scrape_keyword(page, kw)
                print(f"Scanned '{kw}' (page title: '{page.title()}'): found {len(items)} listings.")
                for item in items:
                    if item["id"] not in seen_set:
                        seen_set.add(item["id"])
                        seen_list.append(item["id"])
                        if not first_run and passes_filters(item, cfg):
                            alerts_sent += 1
                            notify_all(item, cfg)
                            print(f"[ALERT SENT] {item['title']} | {item['price']}")
            except Exception as e:
                print(f"[Error scanning '{kw}'] {e}")
            time.sleep(2)

        browser.close()

    save_seen(seen_list)
    if first_run:
        print(f"Baseline indexed {len(seen_list)} existing listings. Future runs will alert on new posts.")
    else:
        print(f"Done. Sent {alerts_sent} new alert(s).")


if __name__ == "__main__":
    main()
