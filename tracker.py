"""Personal automation. All rights reserved.

To add a source, edit feeds.json: {"name": "...", "type": "ics" or "rss", "url": "..."}.
Keywords are in the KEYWORDS list below. A new source is saved silently the first time it is read.
"""
import os, re, json, sys, time, urllib.request, urllib.parse, urllib.error
import xml.etree.ElementTree as ET

KEYWORDS = [
    # big companies and their community programs
    "google", "gdg", "devfest", "gemini", "aws", "amazon", "microsoft", "azure",
    "anthropic", "claude", "openai", "codex", "nvidia", "red hat", "devconf",
    "elastic", "community day",
    # topics
    "agent", "agents", "agentic", "mcp", "rag", "genai", "llm",
    "hackathon", "ideathon", "workshop", "hands-on", "hands on",
]
SEEN_FILE = "seen.json"
FEEDS_FILE = "feeds.json"
DRY_RUN = os.environ.get("DRY_RUN") == "1"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")


def telegram(msg):
    """Send a Telegram message. Retries on network errors. Returns True if delivered."""
    if DRY_RUN:
        print("[telegram]", msg, "\n")
        return True
    data = urllib.parse.urlencode({"chat_id": CHAT, "text": msg}).encode()
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    for attempt in range(4):
        try:
            urllib.request.urlopen(url, data, timeout=30)
            time.sleep(1.1)  # Telegram allows about one message per second to a chat
            return True
        except urllib.error.HTTPError as ex:
            if ex.code == 429:
                time.sleep(int(ex.headers.get("Retry-After", "5")) + 1)
            elif ex.code < 500:
                print(f"Telegram refused the message (HTTP {ex.code}). Check the token and chat ID secrets.")
                return False
        except Exception as ex:
            print(f"Telegram send failed (attempt {attempt + 1}): {type(ex).__name__}")
        time.sleep(2 ** attempt * 2)
    return False


def fetch(url):
    """Read a feed. Retries a few times, since a one-off server error is usually gone a moment later."""
    if url.startswith("file://"):
        return open(url[7:], encoding="utf-8").read()
    req = urllib.request.Request(url, headers={"User-Agent": "pune-event-tracker"})
    for attempt in range(4):
        try:
            return urllib.request.urlopen(req, timeout=30).read().decode("utf-8")
        except urllib.error.HTTPError as ex:
            if ex.code < 500 and ex.code != 429:
                raise  # a real refusal such as 403 or 404, retrying will not help
            if attempt == 3:
                raise
        except Exception:
            if attempt == 3:
                raise
        time.sleep(5 * (attempt + 1))


def parse_ics(raw):
    raw = re.sub(r"\r?\n[ \t]", "", raw)  # unfold wrapped lines
    events = []
    for block in raw.split("BEGIN:VEVENT")[1:]:
        f = {}
        for line in block.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                f[k.split(";")[0]] = v.replace("\\n", " ").replace("\\,", ",").strip()
        if "UID" in f:
            events.append({"id": f["UID"], "title": f.get("SUMMARY", ""),
                           "text": f.get("DESCRIPTION", ""), "date": f.get("DTSTART", "")[:8],
                           "place": f.get("LOCATION", ""), "url": f.get("URL", "")})
    return events


def parse_rss(raw):
    events = []
    for item in ET.fromstring(raw).iter("item"):
        g = lambda t: (item.findtext(t) or "").strip()
        link = g("link")
        events.append({"id": g("guid") or link, "title": g("title"),
                       "text": re.sub(r"<[^>]+>", " ", g("description")),
                       "date": "", "place": "", "url": link})
    return [e for e in events if e["id"]]


def parse_json(raw):
    """Techsnap open API. Accepts a bare list or an object that wraps the list."""
    data = json.loads(raw)
    items = data
    if isinstance(data, dict):
        items = next((data[k] for k in ("events", "hackathons", "items", "data", "results")
                      if isinstance(data.get(k), list)), None)
        if items is None:
            items = next((v for v in data.values() if isinstance(v, list)), [])
    events = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or it.get("name") or "").strip()
        link = it.get("register_url") or it.get("url") or ""
        date = str(it.get("start_date") or it.get("date") or it.get("deadline") or "").replace("-", "")[:8]
        ident = it.get("url") or it.get("register_url") or (title + date)
        if not title or not ident:
            continue
        topics = it.get("topics") or []
        topics = " ".join(topics) if isinstance(topics, list) else str(topics)
        text = " ".join(str(x) for x in (it.get("type"), topics, it.get("organiser"),
                                         it.get("description")) if x)
        place = ", ".join(str(x) for x in (it.get("venue"), it.get("city")) if x)
        if it.get("mode") == "online":
            place = "Online"
        free = it.get("free")
        events.append({"id": str(ident), "title": title, "text": text, "date": date,
                       "place": place, "url": link,
                       "time": it.get("start_time_ist") or "",
                       "cost": "Free" if free is True else ("Paid" if free is False else "")})
    return events


def matches(e):
    text = (e["title"] + " " + e["text"]).lower()
    return any(re.search(r"\b" + re.escape(k) + r"\b", text) for k in KEYWORDS)


def fmt_date(s):
    return f"{s[6:8]}/{s[4:6]}/{s[:4]}" if len(s) >= 8 and s.isdigit() else s


def load_state():
    if not os.path.exists(SEEN_FILE):
        return {"uids": [], "feeds": [], "failing": []}, True
    data = json.load(open(SEEN_FILE))
    if isinstance(data, list):  # old format
        return {"uids": data, "feeds": ["Techsnap Pune"], "failing": []}, False
    data.setdefault("failing", [])
    return data, False


def main():
    feeds = json.load(open(FEEDS_FILE))["feeds"]
    state, first_run = load_state()
    seen, initialised = set(state["uids"]), set(state["feeds"])
    failing = set(state["failing"])
    alerts, total, newly_failed = [], 0, []

    for feed in feeds:
        name = feed["name"]
        try:
            raw = fetch(feed["url"])
            kind = feed.get("type")
            events = parse_rss(raw) if kind == "rss" else parse_json(raw) if kind == "json" else parse_ics(raw)
            if not events:
                raise ValueError("feed had 0 events, the format may have changed")
        except Exception as ex:
            if name not in failing:
                newly_failed.append(f"{name}: {ex}")
            failing.add(name)
            continue
        failing.discard(name)
        total += len(events)
        # a feed seen for the first time is recorded silently, so adding a feed never floods you
        if name in initialised:
            to_alert = [e for e in events if e["id"] not in seen and (feed.get("always_match") or matches(e))]
        else:
            to_alert = []
        alert_ids = {e["id"] for e in to_alert}
        alerts += [(feed, e) for e in to_alert]
        initialised.add(name)
        # everything except pending alerts is marked seen now; alerts are marked once delivered
        seen |= {e["id"] for e in events} - alert_ids

    save = lambda: json.dump({"uids": sorted(seen), "feeds": sorted(initialised), "failing": sorted(failing)},
                             open(SEEN_FILE, "w"), indent=0)
    send_failed = 0
    if first_run and not telegram(f"Pune event tracker is on. Watching {total} events from {len(feeds)} feed(s)."):
        send_failed += 1
    for feed, e in alerts:
        when = " ".join(x for x in (fmt_date(e["date"]), e.get("time", "")) if x)
        lines = [f"New event: {e['title']}", when,
                 " | ".join(x for x in (e.get("cost", ""), e["place"]) if x), e["url"],
                 feed.get("credit") or f"(via {feed['name']})"]
        if telegram("\n".join(l for l in lines if l)):
            seen.add(e["id"])
        else:
            send_failed += 1  # left unseen, so the next run tries again
    for msg in newly_failed:
        if not telegram(f"Pune tracker could not read a feed. {msg}"):
            failing.discard(msg.split(":")[0])  # not delivered, so report it again next run
    save()
    if send_failed:
        print(f"{send_failed} Telegram message(s) could not be delivered and will be retried next run.")
        sys.exit(1)
    if not total and feeds:
        sys.exit(1)


main()
