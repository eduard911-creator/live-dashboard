"""Live channel poller: reads PUBLIC YouTube pages for each channel every minute (no vidIQ, no login, no API key).
Writes data.js (loaded by dashboard.html) and history.json (view snapshots, used for 'last hour' / '24 h' deltas).
Run: python poll.py        (stop with Ctrl+C or close the window)
Safe by design: only ONE copy can run; if YouTube rate-limits (HTTP 429) it keeps the last good numbers and backs off.
"""
import json, re, time, html, os, sys, socket, urllib.request, urllib.error, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CHANNELS = [
    {"name": "Animal Beat", "id": "UC_lB0FUkHw4FM0AU4eqya4A", "handle": "@AnimalBeatMedia", "color": "#a371f7"},
    {"name": "EZ Tech", "id": "UCWOg7AKmHvDfOnafpa3sWAQ", "handle": "@EZTechHQ", "color": "#4aa3ff"},
]
INTERVAL = 60          # seconds between refreshes
MAX_VIDEOS = 30        # newest videos tracked per channel
KEEP_HOURS = 72
BACKOFF = 300          # seconds to wait after a 429
H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
     "Accept-Language": "en-US,en;q=0.9", "Cookie": "CONSENT=YES+1; SOCS=CAI"}


class RateLimited(Exception):
    pass


def get(url):
    req = urllib.request.Request(url, headers=H)
    try:
        return urllib.request.urlopen(req, timeout=25).read().decode("utf8", "ignore")
    except urllib.error.HTTPError as e:
        if e.code in (429, 403):
            raise RateLimited(str(e))
        raise


def parse_count(s):
    m = re.match(r'([\d.,]+)\s*([KM]?)', s)
    if not m:
        return 0
    return int(float(m.group(1).replace(",", "")) * {"": 1, "K": 1000, "M": 1000000}[m.group(2)])


def parse_subs(text):
    m = re.search(r'([\d.,]+)\s*([KM]?)\s*subscribers', text)
    return parse_count(m.group(1) + m.group(2)) if m else 0


def fetch_channel(ch, prev):
    """returns (subs, videos, failed_count). prev = {video_id: last good video dict}"""
    page = get(f"https://www.youtube.com/channel/{ch['id']}/shorts")
    subs = parse_subs(page)
    ids = list(dict.fromkeys(re.findall(r'"videoId":"([\w-]{11})"', page)))[:MAX_VIDEOS]
    vids, failed = [], 0
    for vid in ids:
        try:
            w = get(f"https://www.youtube.com/watch?v={vid}")
            views = int(re.search(r'"viewCount":"(\d+)"', w).group(1))
            title = html.unescape(re.search(r'<meta name="title" content="([^"]*)"', w).group(1))
            if not title.strip():
                raise ValueError("empty title (blocked/partial page)")
            pub = (re.search(r'"publishDate":"([^"]+)"', w) or [None, ""])[1]
            lk = re.search(r'"likeCount":"?(\d+)"?', w)
            cm = re.search(r'Comments"\}\]\},"contextualInfo":\{"runs":\[\{"text":"([\d.,]+[KM]?)"', w)
            vids.append({"id": vid, "title": title, "views": views, "pub": pub[:10],
                         "likes": int(lk.group(1)) if lk else 0, "comments": parse_count(cm.group(1)) if cm else 0})
        except RateLimited:
            raise
        except Exception as e:
            failed += 1
            if vid in prev:                      # keep the last good numbers instead of dropping the video
                vids.append(dict(prev[vid]))
            print("  skip", vid, e)
        time.sleep(0.4)
    if ids and failed >= len(ids):          # all watch pages blocked/empty: use the RSS feed instead
        print("  watch pages unreadable, using RSS feed for", ch["name"])
        vids = fetch_rss(ch, prev)
    return subs, fix_titles(vids, prev), failed


def fetch_rss(ch, prev):
    """Fallback when watch pages are blocked (e.g. GitHub servers): the public RSS feed has views + likes for the newest ~15 videos."""
    x = get(f"https://www.youtube.com/feeds/videos.xml?channel_id={ch['id']}")
    out = {}
    for e in re.findall(r"<entry>(.*?)</entry>", x, re.S):
        vid = re.search(r"<yt:videoId>([\w-]{11})</yt:videoId>", e)
        v = re.search(r'statistics views="(\d+)"', e)
        if not (vid and v):
            continue
        vid = vid.group(1)
        t = html.unescape(re.search(r"<title>(.*?)</title>", e, re.S).group(1))
        pub = re.search(r"<published>([^<]+)</published>", e)
        lk = re.search(r'starRating count="(\d+)"', e)
        old = prev.get(vid, {})
        out[vid] = {"id": vid, "title": t, "views": max(int(v.group(1)), old.get("views", 0)),
                    "pub": pub.group(1)[:10] if pub else old.get("pub", ""),
                    "likes": max(int(lk.group(1)) if lk else 0, old.get("likes", 0)),
                    "comments": old.get("comments", 0)}
    for vid, old in prev.items():        # videos older than the feed window keep their last known numbers
        out.setdefault(vid, dict(old))
    return list(out.values())


def fix_titles(vids, prev):
    """Never show a blank title: reuse the last good one, else ask YouTube's oEmbed endpoint."""
    for v in vids:
        if v.get("title", "").strip():
            continue
        t = prev.get(v["id"], {}).get("title", "").strip()
        if not t:
            try:
                t = json.loads(get(f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={v['id']}&format=json")).get("title", "")
            except Exception:
                t = ""
        v["title"] = t or "(untitled video)"
    return vids


def load_history():
    p = os.path.join(HERE, "history.json")
    if os.path.exists(p):
        try:
            h = json.load(open(p, encoding="utf8"))
            # drop broken snapshots (a channel with no videos) so deltas stay correct
            return [s for s in h if s.get("ch") and all(c.get("videos") for c in s["ch"].values())]
        except Exception:
            pass
    return []


def load_prev():
    try:
        d = open(os.path.join(HERE, "data.js"), encoding="utf8").read()
        j = json.loads(d[len("window.DASH = "):-1])
        return {c["id"]: {v["id"]: v for v in c["videos"]} for c in j["channels"] if c["videos"]}, j
    except Exception:
        return {}, None


def nearest(history, now, minutes):
    target = now - minutes * 60
    older = [s for s in history if s["t"] <= target]
    return older[-1] if older else (history[0] if history else None)


def write_data(data):
    with open(os.path.join(HERE, "data.js"), "w", encoding="utf8") as f:
        f.write("window.DASH = " + json.dumps(data) + ";")


def cycle(history):
    now = int(time.time())
    prev_all, prev_data = load_prev()
    snap = {"t": now, "ch": {}}
    fetched, warn = [], ""
    for ch in CHANNELS:
        try:
            subs, vids, failed = fetch_channel(ch, prev_all.get(ch["id"], {}))
        except RateLimited as e:
            warn = "YouTube is rate-limiting requests; showing the last good numbers and retrying later."
            print("RATE LIMITED:", e)
            break
        except Exception as e:
            warn = f"Could not read {ch['name']} this round ({e}); showing the last good numbers."
            print("channel failed", ch["name"], e)
            continue
        if not subs and prev_data:                   # blocked channel page: keep last known subscriber count
            subs = next((c["subs"] for c in prev_data["channels"] if c["id"] == ch["id"]), 0)
        if not vids:                                 # never record an empty result as real
            warn = f"No videos read for {ch['name']} this round; showing the last good numbers."
            continue
        snap["ch"][ch["id"]] = {"subs": subs, "videos": {v["id"]: v["views"] for v in vids}}
        fetched.append((ch, subs, vids))

    if warn and prev_data and not fetched:
        prev_data["warn"] = warn
        prev_data["nextAt"] = int(time.time()) + (BACKOFF if "rate" in warn else INTERVAL)
        write_data(prev_data)
        return history, ("rate" in warn)

    if fetched and len(fetched) == len(CHANNELS):
        history.append(snap)
    history[:] = [s for s in history if s["t"] >= now - KEEP_HOURS * 3600]

    result = []
    for ch, subs, vids in fetched:
        total = sum(v["views"] for v in vids)
        h60, h24 = nearest(history, now, 60), nearest(history, now, 1440)

        def delta(base, vid=None):
            if not base or ch["id"] not in base["ch"]:
                return 0
            b = base["ch"][ch["id"]]
            if vid:
                return max(0, vid["views"] - b["videos"].get(vid["id"], vid["views"]))
            return max(0, total - sum(b["videos"].values())) if b["videos"] else 0

        for v in vids:
            v["d60"], v["d24"] = delta(h60, v), delta(h24, v)
        series = [[s["t"], sum(s["ch"][ch["id"]]["videos"].values())] for s in history if ch["id"] in s["ch"]][-180:]
        result.append({"name": ch["name"], "handle": ch["handle"], "id": ch["id"], "color": ch["color"],
                       "subs": subs, "total": total, "d60": delta(h60), "d24": delta(h24),
                       "likes": sum(v["likes"] for v in vids), "comments": sum(v["comments"] for v in vids),
                       "videos": sorted(vids, key=lambda v: -v["views"]), "series": series})
    # channels not fetched this round keep their previous numbers
    if prev_data:
        have = {c["id"] for c in result}
        result += [c for c in prev_data["channels"] if c["id"] not in have and c["videos"]]
        order = {c["id"]: i for i, c in enumerate(CHANNELS)}
        result.sort(key=lambda c: order.get(c["id"], 99))
    if not result:
        return history, False
    data = {"updated": now, "nextAt": int(time.time()) + INTERVAL, "interval": INTERVAL, "warn": warn,
            "baselineMinutes": round((now - history[0]["t"]) / 60) if history else 0, "channels": result}
    write_data(data)
    with open(os.path.join(HERE, "history.json"), "w", encoding="utf8") as f:
        json.dump(history, f)
    print(datetime.datetime.now().strftime("%H:%M:%S"), "updated:", ", ".join(f"{c['name']} {c['total']:,} views" for c in result), "|", warn or "ok")
    return history, False


def single_instance():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 47831))
    except OSError:
        print("The dashboard updater is already running in another window. Close this one.")
        time.sleep(4)
        sys.exit(0)
    return s  # keep a reference so the lock stays held


if __name__ == "__main__":
    if "--once" in sys.argv:                 # cloud mode: one refresh per scheduled run, no loop
        INTERVAL = 600                       # page shows LIVE until nextAt+60s; cron runs can be delayed
        hist = load_history()
        hist, _ = cycle(hist)
        sys.exit(0)
    lock = single_instance()
    hist = load_history()
    while True:
        wait = INTERVAL
        try:
            hist, limited = cycle(hist)
            if limited:
                wait = BACKOFF
        except KeyboardInterrupt:
            sys.exit(0)
        except Exception as e:
            print("cycle error:", e)
        time.sleep(wait)
