#!/usr/bin/env python3
"""K-pop and J-pop gig alerts for Telegram.

Two modes:
  python kpop_bot.py           weekly digest: new shows since last run + shows in the next N days
  python kpop_bot.py --reply   answer commands people sent the bot (/latest, /sg, /jpop, /fan, /all, /help)

Each show is sent as a photo card: the poster or artist photo with the date, venue, ticket prices and links.
Photos come from the event's `image` field in events.json, else the lead image of its `wiki` Wikipedia article.

No third-party packages needed. Settings come from environment variables:
  TELEGRAM_BOT_TOKEN   token from @BotFather (required)
  TELEGRAM_CHAT_ID     where the weekly digest goes; run `python kpop_bot.py --find-chat-id` after messaging the bot
  ARTISTS              optional, comma-separated list to only alert on (e.g. "BTS,IU,YOASOBI")
  SG_ONLY              optional, "1" to only include Singapore shows
  DAYS_AHEAD           optional, default 30
  EVENTS_FILE          optional, default events.json next to this script
  STATE_FILE           optional, default seen.json next to this script

After adding artists to events.json, run `python kpop_bot.py --build-photos` to refresh photos.json.
"""
import json, os, sys, time, urllib.request, urllib.parse
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
ARTISTS = {a.strip().lower() for a in os.environ.get("ARTISTS", "").split(",") if a.strip()}
SG_ONLY = os.environ.get("SG_ONLY", "") == "1"
DAYS_AHEAD = int(os.environ.get("DAYS_AHEAD", "30"))
EVENTS_FILE = Path(os.environ.get("EVENTS_FILE", HERE / "events.json"))
STATE_FILE = Path(os.environ.get("STATE_FILE", HERE / "seen.json"))
PAGE = "https://claude.ai/artifact/1uS7qvXBYw4TtM8MAHjTH2"
STATUS = {"on_sale": "on sale", "announced": "announced", "tba": "date TBC", "unverified": "unverified"}
CURRENCY = {"SGD": "S$", "USD": "US$", "KRW": "₩", "JPY": "¥", "HKD": "HK$", "MYR": "RM", "THB": "฿",
            "TWD": "NT$", "PHP": "₱", "IDR": "Rp", "AUD": "A$", "GBP": "£", "EUR": "€"}
COMMANDS = ("/latest", "/sg", "/jpop", "/fan", "/all", "/help", "/start")
MAX_CARDS = 25        # beyond this a list is sent as plain text instead of photo cards
MAX_CARDS_GROUP = 15  # groups have tighter Telegram rate limits
HELP = ("Hi! I track K-pop and J-pop concerts, fan meetings and fan events, in Singapore and overseas.\n\n"
        "/latest - shows in the next 30 days\n"
        "/sg - upcoming Singapore shows\n"
        "/jpop - upcoming J-pop shows\n"
        "/fan - fan meetings and fan events\n"
        "/all - every upcoming show (text list)\n"
        "/help - this list\n\n"
        "I check for messages every few minutes, so replies can take a little while.")


def api(method, **params):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(url, data=data, timeout=30) as r:
        return json.load(r)


def key(e):
    return f"{e['artist']}|{e['date']}|{e['city']}"


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


PHOTOS_FILE = HERE / "photos.json"  # Wikipedia title -> image URL, so runs don't depend on live lookups
try:
    _photo_cache = json.loads(PHOTOS_FILE.read_text(encoding="utf-8"))
except (OSError, ValueError):
    _photo_cache = {}


def wiki_photo(title, tries=3):
    q = ("https://en.wikipedia.org/w/api.php?action=query&format=json&prop=pageimages&piprop=thumbnail"
         "&pithumbsize=800&redirects=1&titles=" + urllib.parse.quote(title))
    req = urllib.request.Request(q, headers={"User-Agent": "kpop-gig-alerts/1.0 (personal Telegram bot)"})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                page = next(iter(json.load(r)["query"]["pages"].values()))
            return page.get("thumbnail", {}).get("source")
        except Exception as err:
            if i == tries - 1:
                print(f"No photo for {title}: {err}")
                return None
            time.sleep(5 * (i + 1))


def photo_url(e):
    """Poster or artist photo: `image` in events.json, else the Wikipedia article's lead image."""
    if e.get("image"):
        return e["image"]
    title = e.get("wiki")
    if not title:
        return None
    if title not in _photo_cache:
        _photo_cache[title] = wiki_photo(title)
    return _photo_cache[title]


def build_photos():
    """Refresh photos.json for every artist in events.json (run after adding artists)."""
    titles = sorted({e["wiki"] for e in json.loads(EVENTS_FILE.read_text(encoding="utf-8"))["events"] if e.get("wiki")})
    for t in titles:
        if not _photo_cache.get(t):
            _photo_cache[t] = wiki_photo(t, tries=5)
            time.sleep(2)
            print("ok  " if _photo_cache[t] else "none", t)
    PHOTOS_FILE.write_text(json.dumps(_photo_cache, indent=1, ensure_ascii=False, sort_keys=True), encoding="utf-8")


def money(p, amount):
    sym = CURRENCY.get(p.get("currency", "SGD"), p.get("currency", "") + " ")
    return f"{sym}{amount:,}" if isinstance(amount, int) else f"{sym}{amount}"


def price_lines(e):
    p = e.get("prices")
    if not p:
        return ["💰 Prices not announced yet"]
    out = []
    tiers = p.get("tiers") or []
    if tiers:
        out.append("💰 " + " · ".join(f"{esc(t['name'])} {money(p, t['price'])}" for t in tiers))
    elif p.get("min") is not None and p.get("max") not in (None, p["min"]):
        out.append(f"💰 {money(p, p['min'])} – {money(p, p['max'])} (tier breakdown not published)")
    elif p.get("min") is not None:
        out.append(f"💰 From {money(p, p['min'])}")
    else:
        out.append("💰 Prices shown at checkout")
    if p.get("note") and p["note"].lower() not in ("from price",):
        out.append(f"<i>{esc(p['note'])}</i>")
    return out


def fmt(e, new=False):
    d = date.fromisoformat(e["date"]).strftime("%a %d %b %Y")
    if e.get("endDate") and e["endDate"] != e["date"]:
        d += " – " + date.fromisoformat(e["endDate"]).strftime("%a %d %b")
    place = e["city"] if e["country"] == "Singapore" else f"{e['city']}, {e['country']}"
    flag = "🇸🇬 " if e["country"] == "Singapore" else ""
    tags = [t for t in (e.get("genre"), e.get("type") if e.get("type") != "Concert" else None) if t]
    lines = [("🆕 " if new else "") + f"{flag}<b>{esc(e['artist'])}</b>" + (f"  [{esc(' · '.join(tags))}]" if tags else "")]
    if e.get("tour"):
        lines.append(esc(e["tour"]))
    lines.append(f"📅 {d}")
    lines.append(f"📍 {esc(e['venue'])}, {esc(place)}")
    lines += price_lines(e)
    status = STATUS.get(e["status"], e["status"])
    links = f'<a href="{e["tickets"]}">Tickets</a> · ' if e.get("tickets") else ""
    lines.append(f"🎟 {links}{status}")
    if e.get("note"):
        lines.append(f"<i>{esc(e['note'])}</i>")
    return "\n".join(lines)


def send_text(chat_id, text):
    """Send text, split on blank lines to stay under Telegram's 4096-char cap."""
    chunks, cur = [], ""
    for block in text.split("\n\n"):
        if cur and len(cur) + len(block) + 2 > 4000:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{block}" if cur else block
    chunks.append(cur)
    for c in chunks:
        api("sendMessage", chat_id=chat_id, text=c, parse_mode="HTML", disable_web_page_preview="true")
    return len(chunks)


def send_card(chat_id, e, new=False, pause=1.1):
    """One show = one photo with its details as the caption; falls back to text if there's no usable photo."""
    caption = fmt(e, new)
    url = photo_url(e)
    if url and len(caption) <= 1024:
        try:
            api("sendPhoto", chat_id=chat_id, photo=url, caption=caption, parse_mode="HTML")
            time.sleep(pause)
            return
        except Exception as err:
            print(f"Photo failed for {e['artist']}, sending text: {err}")
    api("sendMessage", chat_id=chat_id, text=caption, parse_mode="HTML", disable_web_page_preview="true")
    time.sleep(pause)


def send_cards(chat_id, header, events, new_keys=(), group=False):
    """Header text, then a photo card per show. Long lists go as one text message instead."""
    if len(events) > (MAX_CARDS_GROUP if group else MAX_CARDS):
        body = "\n\n".join(fmt(e, key(e) in new_keys) for e in events) or "Nothing listed right now."
        return send_text(chat_id, f"{header}\n\n{body}\n\n<a href=\"{PAGE}\">Open the gig guide</a>")
    api("sendMessage", chat_id=chat_id, text=f"{header}\n<a href=\"{PAGE}\">Open the gig guide</a>"
        + ("" if events else "\n\nNothing listed right now."), parse_mode="HTML", disable_web_page_preview="true")
    for e in events:
        # Telegram allows ~20 messages a minute in groups, ~1 a second in private chats.
        send_card(chat_id, e, key(e) in new_keys, pause=3.2 if group else 1.1)
    return 1 + len(events)


def find_chat_id():
    res = api("getUpdates")
    chats = {u["message"]["chat"]["id"]: u["message"]["chat"].get("first_name") or u["message"]["chat"].get("title")
             for u in res.get("result", []) if "message" in u}
    if not chats:
        print("No messages found. Open your bot in Telegram, press Start or send it any message, then run this again.")
    for cid, name in chats.items():
        print(f"chat id {cid}  ({name})")


def load_events(today):
    events = json.loads(EVENTS_FILE.read_text(encoding="utf-8"))["events"]
    events = [e for e in events if (e.get("endDate") or e["date"]) >= today.isoformat()]
    if ARTISTS:
        events = [e for e in events if e["artist"].lower() in ARTISTS]
    if SG_ONLY:
        events = [e for e in events if e["country"] == "Singapore"]
    return sorted(events, key=lambda e: e["date"])


def upcoming(events, today):
    cut = (today + timedelta(days=DAYS_AHEAD)).isoformat()
    return [e for e in events if e["date"] <= cut]


def answer(chat_id, cmd, today, group):
    if cmd in ("/help", "/start"):
        return send_text(chat_id, HELP)
    events = load_events(today)
    if cmd == "/sg":
        pick, title = [e for e in events if e["country"] == "Singapore"], "🇸🇬 <b>Upcoming Singapore shows</b>"
    elif cmd == "/jpop":
        pick, title = [e for e in events if e.get("genre") == "J-pop"], "🎌 <b>Upcoming J-pop shows</b>"
    elif cmd == "/fan":
        pick, title = [e for e in events if e.get("type", "Concert") != "Concert"], "💖 <b>Fan meetings and fan events</b>"
    elif cmd == "/all":
        pick, title = events, "🎤 <b>All upcoming shows</b>"
    else:
        pick, title = upcoming(events, today), f"📅 <b>Coming up in the next {DAYS_AHEAD} days</b>"
    return send_cards(chat_id, f"{title} ({len(pick)})", pick, group=group)


def reply_mode():
    """Answer messages sent to the bot since the last check, then mark them handled."""
    today = date.today()
    ups = api("getUpdates", timeout=0).get("result", [])
    if not ups:
        print("No new messages.")
        return
    # Mark them handled first, so a slow reply can't make the next check answer the same message twice.
    api("getUpdates", offset=ups[-1]["update_id"] + 1, timeout=0)
    handled = 0
    for u in ups:
        m = u.get("message")
        if not m or "text" not in m:
            continue
        text = m["text"].strip()
        in_group = m["chat"].get("type") in ("group", "supergroup")
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        if in_group:
            # In groups only answer the bot's own commands, so it doesn't reply to every chat message.
            if cmd not in COMMANDS:
                continue
        elif cmd not in COMMANDS:
            # Private chat: plain text gets the latest list, unknown commands get the help text.
            cmd = "/help" if cmd else "/latest"
        try:
            answer(m["chat"]["id"], cmd, today, in_group)
            handled += 1
        except Exception as err:  # one bad chat (e.g. bot removed from a group) shouldn't block the rest
            print(f"Could not reply in chat {m['chat']['id']}: {err}")
    print(f"Answered {handled} message(s).")


def weekly():
    global CHAT_ID
    chat_file = STATE_FILE.with_name("chat_id.txt")
    if not CHAT_ID and chat_file.exists():
        CHAT_ID = chat_file.read_text().strip()
    if not CHAT_ID:
        # No chat id set: use whoever pressed Start on the bot most recently (private chats only).
        ups = [u["message"]["chat"] for u in api("getUpdates").get("result", [])
               if "message" in u and u["message"]["chat"].get("type") == "private"]
        if not ups:
            me = api("getMe").get("result", {})
            sys.exit(f"No messages yet. Open https://t.me/{me.get('username')} in Telegram, press Start, then run again.")
        CHAT_ID = str(ups[-1]["id"])
        chat_file.write_text(CHAT_ID)
        print(f"Using chat id {CHAT_ID} (saved to chat_id.txt).")

    today = date.today()
    events = load_events(today)
    seen = set(json.loads(STATE_FILE.read_text())) if STATE_FILE.exists() else set()
    first_run = not STATE_FILE.exists()
    new = [] if first_run else [e for e in events if key(e) not in seen]
    soon = upcoming(events, today)
    new_keys = {key(e) for e in new}
    show = new + [e for e in soon if key(e) not in new_keys]  # new shows first, then the rest of the next N days

    head = []
    if first_run:
        head.append(f"👋 K-pop and J-pop gig alerts are on. You're tracking {len(events)} upcoming shows.")
    head.append(f"🗓 <b>This week's gig alert</b>\n🆕 {len(new)} new show(s) · 📅 {len(soon)} in the next {DAYS_AHEAD} days")
    n = send_cards(CHAT_ID, "\n\n".join(head), show, new_keys)
    STATE_FILE.write_text(json.dumps(sorted(seen | {key(e) for e in events})))
    print(f"Sent {n} message(s): {len(new)} new, {len(soon)} coming up.")


def main():
    if "--build-photos" in sys.argv:
        return build_photos()
    if not TOKEN:
        sys.exit("Set TELEGRAM_BOT_TOKEN first.")
    if "--find-chat-id" in sys.argv:
        return find_chat_id()
    if "--reply" in sys.argv:
        return reply_mode()
    weekly()


if __name__ == "__main__":
    main()
