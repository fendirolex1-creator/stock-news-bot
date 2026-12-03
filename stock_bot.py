"""
Stock news alert bot
Sources:
  1. Finnhub market news (headlines from big outlets)   -> FINNHUB_KEY
  2. SEC EDGAR 8-K filings (official company reports)    -> SEC_EMAIL
Features:
  - Filters to market-moving news, only companies >= MIN_MARKET_CAP_B
  - "Expected" direction tag per news type
  - Learns: checks the price 1 day after each alert and keeps stats per news type
  - Answers your messages: send "NVDA" or "info NVDA", or reply to an alert
  - Optional AI summary in answers if ANTHROPIC_API_KEY is set
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

# ---------------- SETTINGS (safe to change) ----------------
MIN_MARKET_CAP_B = 10      # only companies worth at least this many billion USD
NEWS_MAX_AGE_MIN = 60      # ignore headlines older than this
FINNHUB_CATEGORIES = ["general", "merger"]
# Europe/Asia news via Marketaux (optional, free plan = 100 requests/day)
MARKETAUX_EVERY_MIN = 15   # 96 requests/day, fits the free plan
MARKETAUX_REGIONS = {
    "🇪🇺 Europe": "gb,de,fr,se,nl,ch,es,it,dk,no,fi,be,ie",
    "🌏 Asia": "jp,cn,hk,kr,tw,in,sg,au",
}
LEARN_AFTER_H = 24         # check the price this many hours after an alert
MIN_SAMPLES = 5            # show learned stats once a news type has this many results

# (category, expected direction, keywords) - matched in the HEADLINE only
KEYWORDS = [
    ("📈 Earnings – good", "⬆️ usually positive",
     ["earnings beat", "beats estimates", "tops estimates", "raises guidance",
      "raises forecast", "raises outlook", "record revenue", "record profit"]),
    ("📉 Earnings – bad", "⬇️ usually negative",
     ["misses estimates", "earnings miss", "cuts guidance", "lowers guidance",
      "cuts forecast", "lowers forecast", "profit warning", "revenue warning",
      "slashes outlook", "outlook cut", "weak guidance"]),
    ("🤝 Deal / takeover", "⬆️ usually positive for the company being bought (buyer often slightly down)",
     ["acquire", "acquisition", "merger", "takeover", "buyout", "tender offer",
      "spin-off", "spinoff", "strategic review", "bid for", "to buy"]),
    ("💊 FDA approval", "⬆️ usually positive",
     ["fda approval", "fda approves", "fda clears"]),
    ("⚖️ Legal / government", "⬇️ usually negative",
     ["lawsuit", "sues", "sued", "sec investigation", "doj", "justice department",
      "antitrust", "probe", "subpoena", "fined", "fine of", "export ban",
      "export controls", "export restrictions", "sanctions", "tariff",
      "fda rejects", "complete response letter"]),
    ("👔 Leadership change", "⬇️ often negative if sudden",
     ["ceo resigns", "ceo steps down", "ceo to step down", "cfo resigns",
      "cfo steps down", "ousted", "fired", "names new ceo", "appoints ceo",
      "new chief executive"]),
    ("🚨 Trouble", "⬇️ usually negative",
     ["bankruptcy", "chapter 11", "default", "restatement", "restate",
      "accounting irregularities", "delisting", "delisted", "trading halt",
      "halted", "short seller", "short report", "fraud", "cyberattack",
      "data breach", "hack", "recall", "layoffs", "job cuts"]),
    ("💰 Buyback / split", "⬆️ usually positive",
     ["buyback", "share repurchase", "stock split"]),
    ("💸 Dilution / dividend cut", "⬇️ usually negative",
     ["dividend cut", "suspends dividend", "share offering", "secondary offering",
      "dilution", "stock offering"]),
    ("🏛️ Contract / partnership", "⬆️ usually positive",
     ["billion contract", "billion deal", "government contract", "pentagon contract",
      "partnership with", "strategic partnership"]),
]

# Routine notices that contain scary words but are NOT big news -> never alert
IGNORE_PHRASES = [
    "acquisition or disposal of voting rights", "notification of major holdings",
    "major shareholding", "holding(s) in company", "holdings in company",
    "transaction in own shares", "transactions in own shares", "total voting rights",
    "director/pdmr shareholding", "pdmr", "persons discharging managerial",
    "form 8.3", "form 8.5", "disclosure under rule 2.10", "block listing",
    "net asset value", "notice of agm", "result of agm", "annual general meeting",
    "monthly operating revenue", "director declaration", "change of address",
]

# SEC 8-K items worth an alert: code -> (label, expected direction)
SEC_ITEMS = {
    "1.01": ("🤝 Major agreement signed", "↔️ depends on the deal"),
    "1.03": ("🚨 Bankruptcy", "⬇️ strongly negative"),
    "1.05": ("🚨 Cybersecurity incident", "⬇️ usually negative"),
    "2.01": ("🤝 Acquisition/sale completed", "⬆️ usually positive for the company being bought"),
    "2.02": ("📊 Earnings results", "↔️ depends on beat or miss"),
    "2.05": ("✂️ Restructuring / layoffs", "↔️ mixed – cost cuts can lift the stock"),
    "2.06": ("🚨 Big write-down (impairment)", "⬇️ usually negative"),
    "3.01": ("🚨 Delisting notice", "⬇️ usually negative"),
    "4.01": ("⚠️ Auditor changed", "⬇️ slightly negative"),
    "4.02": ("🚨 Past financials can't be relied on", "⬇️ strongly negative"),
    "5.02": ("👔 CEO/CFO/director change", "⬇️ often negative if sudden"),
}
# -----------------------------------------------------------

FINNHUB_KEY = os.environ.get("FINNHUB_KEY", "")
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
SEC_EMAIL = os.environ.get("SEC_EMAIL", "")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MARKETAUX_KEY = os.environ.get("MARKETAUX_KEY", "")
TEST_MODE = os.environ.get("TEST_MODE", "false").lower() == "true"

STATE_FILE = "state.json"   # everything the bot remembers
SEC_FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type={form}"
            "&company=&dateb=&owner=include&start=0&count=100&output=atom")
ATOM = "{http://www.w3.org/2005/Atom}"


# ================= helpers =================
def get(url, headers=None, as_json=True):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "stock-news-bot/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read().decode("utf-8", errors="replace")
    return json.loads(data) if as_json else data


def sec_headers():
    return {"User-Agent": f"StockNewsBot {SEC_EMAIL}", "Accept-Encoding": "identity"}


def finnhub(path, **params):
    params["token"] = FINNHUB_KEY
    time.sleep(1.1)  # stay far below 60 calls/minute
    return get(f"https://finnhub.io/api/v1{path}?{urllib.parse.urlencode(params)}")


def telegram(method, **params):
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def send_telegram(text, reply_to=None):
    params = {"chat_id": TG_CHAT, "text": text[:4000], "parse_mode": "HTML",
              "disable_web_page_preview": "true"}
    if reply_to:
        params["reply_to_message_id"] = reply_to
    telegram("sendMessage", **params)


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        s = {}
    for k, d in [("sent", {}), ("caps", {}), ("pending", []), ("stats", {}),
                 ("alerts", []), ("tg_offset", 0), ("mx_last", 0), ("mx_turn", 0)]:
        s.setdefault(k, d)
    return s


def save_state(s):
    cutoff = time.time() - 3 * 86400
    s["sent"] = {k: v for k, v in s["sent"].items() if v > cutoff}
    s["alerts"] = s["alerts"][-300:]
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=1)


# ================= company data =================
def company(ticker, s):
    """Company profile (name, exchange, country, size) - cached for 7 days."""
    if not ticker:
        return {}
    c = s["caps"].get(ticker)
    if c and "name" in c and time.time() - c["t"] < 7 * 86400:
        return c
    try:
        p = finnhub("/stock/profile2", symbol=ticker)
        c = {"cap": (p.get("marketCapitalization") or 0) / 1000 if p else None,  # Finnhub gives millions
             "name": p.get("name") or "", "exchange": p.get("exchange") or "",
             "country": p.get("country") or "", "industry": p.get("finnhubIndustry") or ""}
    except Exception:
        c = {"cap": None, "name": "", "exchange": "", "country": "", "industry": ""}
    c["t"] = time.time()
    s["caps"][ticker] = c
    return c


def market_cap_b(ticker, s):
    return company(ticker, s).get("cap") if ticker else None


def short_exchange(ex):
    ex = (ex or "").upper()
    for k, v in [("NASDAQ", "NASDAQ"), ("NEW YORK", "NYSE"), ("NYSE", "NYSE"),
                 ("LONDON", "LSE"), ("TOKYO", "Tokyo"), ("HONG KONG", "HKEX"),
                 ("XETRA", "XETRA"), ("FRANKFURT", "Frankfurt"), ("STOCKHOLM", "Stockholm")]:
        if k in ex:
            return v
    return ex.title() if ex else ""


def company_block(ticker, s, fallback_name=""):
    """Clear company + stock lines shown at the top of every alert."""
    c = company(ticker, s)
    name = c.get("name") or fallback_name.title() or ticker
    ex = short_exchange(c.get("exchange"))
    lines = [f"🏢 <b>{esc(name)}</b>",
             f"🎫 Stock: <b>{ticker}</b>" + (f" on {esc(ex)}" if ex else "")]
    extra = " · ".join(x for x in [esc(c.get("industry") or ""),
                                   f"worth ~${c['cap']:.0f}B" if c.get("cap") else "",
                                   esc(c.get("country") or "")] if x)
    if extra:
        lines.append(f"ℹ️ {extra}")
    return lines


def quote(ticker):
    try:
        q = finnhub("/quote", symbol=ticker)
        return q if q.get("c") else None
    except Exception:
        return None


def price_line(ticker, q):
    if not q:
        return ticker
    return f"{ticker} ${q['c']:.2f} ({q.get('dp') or 0:+.1f}% today)"


# ================= learning =================
def remember_alert(s, ticker, cat_key, q, headline):
    s["alerts"].append({"ticker": ticker, "cat": cat_key, "t": time.time(), "headline": headline})
    if q:
        s["pending"].append({"ticker": ticker, "cat": cat_key, "price": q["c"], "t": time.time()})


def learn(s):
    """Check prices for alerts older than LEARN_AFTER_H and update stats."""
    still = []
    for p in s["pending"]:
        if time.time() - p["t"] < LEARN_AFTER_H * 3600:
            still.append(p)
            continue
        q = quote(p["ticker"])
        if not q or not p["price"]:
            continue
        change = (q["c"] / p["price"] - 1) * 100
        st = s["stats"].setdefault(p["cat"], {"n": 0, "sum": 0.0, "up": 0})
        st["n"] += 1
        st["sum"] += change
        st["up"] += 1 if change > 0 else 0
    s["pending"] = still


def stats_line(s, cat_key):
    st = s["stats"].get(cat_key)
    if not st or st["n"] < MIN_SAMPLES:
        n = st["n"] if st else 0
        return f"📈 Past alerts like this: not enough data yet ({n} so far)"
    avg = st["sum"] / st["n"]
    up = st["up"]
    word = f"rising {up} of {st['n']} times" if avg >= 0 else f"falling {st['n'] - up} of {st['n']} times"
    return f"📈 Past alerts like this: avg {avg:+.1f}% next day ({word})"


# ================= source 1: news =================
def match_keywords(headline):
    h = html.unescape(headline).lower()
    if any(p in h for p in IGNORE_PHRASES):
        return []
    hits = []
    for cat, direction, words in KEYWORDS:
        if any(re.search(r"\b" + re.escape(w) + r"\b", h) for w in words):
            hits.append((cat, direction))
    return hits


def check_news(s, first_run):
    count, now = 0, time.time()
    for category in FINNHUB_CATEGORIES:
        for item in finnhub("/news", category=category) or []:
            key = f"news-{item.get('id') or item.get('url')}"
            if key in s["sent"]:
                continue
            s["sent"][key] = now
            if first_run or now - item.get("datetime", 0) > NEWS_MAX_AGE_MIN * 60:
                continue
            headline = item.get("headline", "")
            hits = match_keywords(headline)
            if not hits:
                continue
            tickers = [t.strip() for t in (item.get("related") or "").split(",") if t.strip()]
            ticker = tickers[0] if tickers else None
            if ticker:
                cap = market_cap_b(ticker, s)
                if cap is not None and cap < MIN_MARKET_CAP_B:
                    continue

            cat, direction = hits[0]
            q = quote(ticker) if ticker else None
            lines = [f"📰 <b>STOCK NEWS</b>", ""]
            if ticker:
                lines += company_block(ticker, s) + [f"📊 {price_line(ticker, q)}", ""]
            else:
                lines += ["🏢 Company: not tagged by the source – see headline", ""]
            lines += [" · ".join(c for c, _ in hits), f"Expected: {direction}", "",
                      f"<b>{esc(headline)}</b>"]
            if ticker:
                lines.append(stats_line(s, cat))
                remember_alert(s, ticker, cat, q, headline)
            lines += ["", f"Source: {esc(item.get('source'))}", item.get("url", "")]
            if ticker:
                lines.append(f"\n💬 Reply to this message for more info on {ticker}")
            send_telegram("\n".join(lines))
            count += 1
    return count


# ================= source 2: SEC filings =================
def filing_text(index_url):
    """Read the start of a filing's main documents (used for 6-K, which has no item codes)."""
    try:
        page = get(index_url, headers=sec_headers(), as_json=False)
    except Exception:
        return ""
    docs = []
    for href in re.findall(r'href="(?:/ix\?doc=)?(/Archives/edgar/data/[^"]+?\.htm)"', page):
        if "-index" not in href and href not in docs:
            docs.append(href)
    text = ""
    for href in docs[:2]:
        time.sleep(0.3)
        try:
            raw = get("https://www.sec.gov" + href, headers=sec_headers(), as_json=False)
        except Exception:
            continue
        raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
        doc = html.unescape(re.sub(r"<[^>]+>", " ", raw)).replace("\xa0", " ")
        doc = re.sub(r"\s+", " ", doc)
        # skip the standard 6-K cover page, keep the real news part
        cut = doc.lower().rfind("form 40-f")
        if cut != -1:
            doc = doc[cut + 9:]
        text += " " + doc[:2500]  # only the start: avoids legal small print at the end
    return text


def snippet_around(text, words):
    low = text.lower()
    for w in words:
        i = low.find(w)
        if i >= 0:
            return "…" + text[max(0, i - 120): i + 180].strip() + "…"
    return ""


def check_sec(s, first_run):
    tickers = get("https://www.sec.gov/files/company_tickers.json", headers=sec_headers())
    cik_to_ticker = {}
    for row in tickers.values():
        cik_to_ticker.setdefault(int(row["cik_str"]), row["ticker"])

    count, now = 0, time.time()
    for form in ["8-K", "6-K"]:
        root = ET.fromstring(get(SEC_FEED.format(form=form), headers=sec_headers(), as_json=False))
        for entry in root.findall(f"{ATOM}entry"):
            title = entry.findtext(f"{ATOM}title") or ""
            summary = entry.findtext(f"{ATOM}summary") or ""
            link_el = entry.find(f"{ATOM}link")
            link = link_el.get("href") if link_el is not None else ""
            acc = re.search(r"AccNo:</b>\s*([\d-]+)", summary)
            key = f"sec-{acc.group(1) if acc else link}"
            if key in s["sent"]:
                continue
            s["sent"][key] = now
            if first_run:
                continue

            items = []
            if form == "8-K":
                items = list(dict.fromkeys(i for i in re.findall(r"Item (\d\.\d\d)", summary) if i in SEC_ITEMS))
                if not items:
                    continue
            cik = re.search(r"\((\d{10})\)", title)
            ticker = cik_to_ticker.get(int(cik.group(1))) if cik else None
            if not ticker:
                continue
            cap = market_cap_b(ticker, s)
            if cap is None or cap < MIN_MARKET_CAP_B:
                continue

            company_name = re.sub(r"^[86]-K(/A)?\s*-\s*", "", title).split(" (")[0]

            if form == "6-K":
                # foreign company: read the document and look for big-news keywords
                text = filing_text(link)
                low = text.lower()
                if any(p in low for p in IGNORE_PHRASES):
                    continue
                hits = match_keywords(text)
                if not hits:
                    continue
                cat, direction = hits[0]
                words = next(w for c, _, w in KEYWORDS if c == cat)
                q = quote(ticker)
                cat_key = f"6-K {cat}"
                lines = ["🌍 <b>FOREIGN COMPANY FILING (6-K)</b>", ""] + \
                        company_block(ticker, s, company_name) + \
                        [f"📊 {price_line(ticker, q)}", "",
                         " · ".join(c for c, _ in hits), f"Expected: {direction}", "",
                         f"<i>{esc(snippet_around(text, words))}</i>", "",
                         stats_line(s, cat_key), "", link,
                         f"\n💬 Reply to this message for more info on {ticker}"]
                send_telegram("\n".join(lines))
                remember_alert(s, ticker, cat_key, q, f"6-K: {cat}")
                count += 1
                continue

            q = quote(ticker)
            main_item = items[0]
            cat_key = f"SEC {main_item}"
            lines = [f"🏛️ <b>SEC FILING (8-K)</b>", ""] + \
                company_block(ticker, s, company_name) + \
                [f"📊 {price_line(ticker, q)}", ""]
            for i in items:
                label, direction = SEC_ITEMS[i]
                lines.append(f"• {label} (Item {i})\n   Expected: {direction}")
            lines += ["", stats_line(s, cat_key), "", link,
                      f"\n💬 Reply to this message for more info on {ticker}"]
            send_telegram("\n".join(lines))
            remember_alert(s, ticker, cat_key, q, f"8-K: {SEC_ITEMS[main_item][0]}")
            count += 1
    return count


# ================= source 3: Europe/Asia news (Marketaux, optional) =================
def check_marketaux(s, first_run):
    if not MARKETAUX_KEY or time.time() - s["mx_last"] < MARKETAUX_EVERY_MIN * 60 - 30:
        return 0
    s["mx_last"] = time.time()
    regions = list(MARKETAUX_REGIONS.items())
    region, countries = regions[s["mx_turn"] % len(regions)]
    s["mx_turn"] += 1
    since = (datetime.now(timezone.utc) - timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M")
    params = {"api_token": MARKETAUX_KEY, "countries": countries, "language": "en",
              "must_have_entities": "true", "filter_entities": "true",
              "entity_types": "equity", "published_after": since, "limit": 3}
    data = get("https://api.marketaux.com/v1/news/all?" + urllib.parse.urlencode(params))
    count = 0
    for a in data.get("data", []):
        key = f"mx-{a.get('uuid')}"
        if key in s["sent"]:
            continue
        s["sent"][key] = time.time()
        if first_run:
            continue
        hits = match_keywords(a.get("title", ""))
        if not hits:
            continue
        cat, direction = hits[0]
        ents = a.get("entities") or []
        ent_lines = []
        for e in ents[:3]:
            senti = e.get("sentiment_score")
            mood = "" if senti is None else (" 🟢" if senti > 0.2 else " 🔴" if senti < -0.2 else " ⚪")
            ex = esc(e.get('exchange_long') or e.get('exchange') or '')
            ent_lines.append(f"🏢 <b>{esc(e.get('name'))}</b>{mood}\n"
                             f"🎫 Stock: <b>{esc(e.get('symbol'))}</b>"
                             + (f" on {ex}" if ex else "")
                             + (f" ({(e.get('country') or '').upper()})" if e.get('country') else ""))
        eu = set(MARKETAUX_REGIONS["🇪🇺 Europe"].split(","))
        first_country = ((ents[0].get("country") if ents else "") or "").lower()
        label = "🇪🇺 Europe" if first_country in eu else ("🌏 Asia" if first_country else region)
        lines = [f"🌍 <b>STOCK NEWS – {label}</b>", ""] + ent_lines + \
                ["", " · ".join(c for c, _ in hits), f"Expected: {direction}", "",
                 f"<b>{esc(a.get('title'))}</b>"]
        lines += ["", f"Source: {esc(a.get('source'))}", a.get("url", "")]
        send_telegram("\n".join(lines))
        count += 1
    return count


# ================= answering your messages =================
def ai_summary(ticker, name, headlines):
    if not ANTHROPIC_KEY or not headlines:
        return None
    prompt = (f"In 4-6 short sentences in simple English, explain what is currently going on "
              f"with {name} ({ticker}) based only on these recent headlines. Say which news "
              f"is most likely moving the stock and why. No investment advice.\n\n"
              + "\n".join(f"- {h}" for h in headlines[:10]))
    body = json.dumps({"model": "claude-haiku-5-5", "max_tokens": 400,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, headers={
        "x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
        "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode())
        return "".join(b.get("text", "") for b in data.get("content", []))
    except Exception:
        return None


def info_message(ticker, s):
    try:
        p = finnhub("/stock/profile2", symbol=ticker)
    except Exception:
        p = {}
    if not p.get("name"):
        return f"❓ I couldn't find a stock called <b>{esc(ticker)}</b>. Try a ticker like NVDA or AAPL."
    q = quote(ticker)
    today = datetime.now(timezone.utc).date()
    try:
        news = finnhub("/company-news", symbol=ticker,
                       **{"from": (today - timedelta(days=3)).isoformat(), "to": today.isoformat()})
    except Exception:
        news = []
    news = sorted(news or [], key=lambda n: n.get("datetime", 0), reverse=True)

    lines = [f"🔎 <b>{esc(p['name'])} ({ticker})</b>",
             f"{esc(p.get('finnhubIndustry') or '')} · worth ~${(p.get('marketCapitalization') or 0)/1000:.0f}B"]
    if q:
        lines.append(f"📊 ${q['c']:.2f} ({q.get('dp') or 0:+.1f}% today) · "
                     f"day range ${q.get('l', 0):.2f}–${q.get('h', 0):.2f}")

    summary = ai_summary(ticker, p["name"], [n.get("headline", "") for n in news])
    if summary:
        lines += ["", "🧠 <b>What's going on</b>", esc(summary)]

    if news:
        lines += ["", "📰 <b>Latest news (3 days)</b>"]
        for n in news[:6]:
            when = datetime.fromtimestamp(n.get("datetime", 0), timezone.utc).strftime("%d %b %H:%M")
            lines.append(f"• {esc(n.get('headline'))}\n  {esc(n.get('source'))}, {when} UTC – {n.get('url', '')}")
    else:
        lines += ["", "📰 No news in the last 3 days."]

    mine = [a for a in s["alerts"] if a["ticker"] == ticker][-3:]
    if mine:
        lines += ["", "🔔 <b>My recent alerts for this stock</b>"]
        for a in mine:
            when = datetime.fromtimestamp(a["t"], timezone.utc).strftime("%d %b")
            lines.append(f"• {when}: {esc(a['headline'])}\n  {stats_line(s, a['cat'])}")
    lines.append("\n(Information only – not investment advice.)")
    return "\n".join(lines)


def find_ticker(text, reply_text):
    m = re.match(r"^/?(?:info\s+)?\$?([A-Za-z]{1,5}(?:\.[A-Za-z])?)\s*$", text.strip())
    if m and m.group(1).lower() not in {"hi", "hello", "hej", "help", "start"}:
        return m.group(1).upper()
    if reply_text:
        m = re.search(r"📊 ([A-Z.]{1,6}) \$", reply_text) or re.search(r"more info on ([A-Z.]{1,6})", reply_text)
        if m:
            return m.group(1)
    return None


HELP = ("👋 Send me a stock ticker to get more info, e.g. <b>NVDA</b> or <b>info AAPL</b>.\n"
        "Or reply to one of my alerts.\n"
        "I check messages every ~5 minutes, so answers can take a few minutes.")


def answer_messages(s):
    count = 0
    try:
        res = telegram("getUpdates", offset=s["tg_offset"], timeout=0)
    except Exception:
        return 0
    for upd in res.get("result", []):
        s["tg_offset"] = upd["update_id"] + 1
        msg = upd.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != str(TG_CHAT):
            continue  # ignore strangers
        text = msg.get("text") or ""
        reply_text = (msg.get("reply_to_message") or {}).get("text") or ""
        ticker = find_ticker(text, reply_text)
        try:
            send_telegram(info_message(ticker, s) if ticker else HELP, reply_to=msg.get("message_id"))
            count += 1
        except Exception as e:
            print("answer failed:", e)
    return count


# ================= main =================
def main():
    if not (FINNHUB_KEY and TG_TOKEN and TG_CHAT and SEC_EMAIL):
        sys.exit("Missing a secret: FINNHUB_KEY, TELEGRAM_TOKEN, TELEGRAM_CHAT_ID or SEC_EMAIL")

    s = load_state()
    first_run = not s["sent"]   # first run: remember everything, alert nothing (no flood)
    errors = []
    news = sec = answers = world = 0

    try:
        answers = answer_messages(s)
    except Exception as e:
        errors.append(f"Telegram: {e}")
    try:
        news = check_news(s, first_run)
    except Exception as e:
        errors.append(f"Finnhub: {e}")
    try:
        sec = check_sec(s, first_run)
    except Exception as e:
        errors.append(f"SEC: {e}")
    try:
        world = check_marketaux(s, first_run)
    except Exception as e:
        errors.append(f"Marketaux: {e}")
    try:
        learn(s)
    except Exception as e:
        errors.append(f"Learning: {e}")

    save_state(s)

    if TEST_MODE:
        learned = sum(v["n"] for v in s["stats"].values())
        send_telegram(
            ("✅ Stock bot test OK\n" if not errors else "⚠️ Stock bot test – problems\n")
            + f"First run (learning, no alerts): {'yes' if first_run else 'no'}\n"
            + f"News alerts sent: {news}\nSEC alerts sent (8-K + 6-K): {sec}\n"
            + f"Europe/Asia news: {'on' if MARKETAUX_KEY else 'off'} ({world} sent)\n"
            + f"Questions answered: {answers}\n"
            + f"Results learned so far: {learned}\n"
            + f"AI summaries: {'on' if ANTHROPIC_KEY else 'off'}\n"
            + ("\n".join(errors) if errors else "All sources working.")
        )
    print(f"news={news} sec={sec} answers={answers} errors={errors}")
    if errors and not TEST_MODE:
        sys.exit("; ".join(errors))


if __name__ == "__main__":
    main()
