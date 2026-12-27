#!/usr/bin/env python3
"""Turn CalDAV calendars into plain .ics feeds. Read-only: it never changes the source calendar.

Put your CalDAV links and the refresh interval in settings.ini, then:

  caldav_ics.py login NAME   sign in to one account (the password is asked at a hidden prompt)
  caldav_ics.py run          refresh every feed now
  caldav_ics.py run --if-due refresh only when refresh_minutes have passed (for a timer that fires every minute)
  caldav_ics.py urls         print the feed addresses

Files are written to public/, which any web server can serve as it is:
  private feed (default)   public/NAME/<48 random characters>.ics
  public feed              public/NAME.ics
"""
import argparse, base64, configparser, getpass, http.client, json, os, re, secrets, ssl, sys, tempfile, time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import icalendar
import recurring_ical_events

ROOT = Path(os.environ.get("CALDAV_ICS_DIR") or Path(__file__).resolve().parent)
DEFAULTS = {
    "refresh_minutes": 1,    # used by: run --if-due
    "base_url": "",          # where public/ is served, e.g. https://calendar.example.com
    "timezone": "UTC",       # for events that carry no time zone of their own
    "back_days": 7,          # days published before today
    "ahead_days": 60,        # days published after today
    "lookback_days": 730,    # some servers match a repeating event only by its first start
}
CHUNK = 365                  # some servers reject long ranges
EMPTY_MINUTES = 60           # how long a feed must stay empty before that is believed
NAME = r"[a-z0-9][a-z0-9-]*"
D, C = "{DAV:}", "{urn:ietf:params:xml:ns:caldav}"


class Fail(Exception):
    def __init__(self, msg, status=None, host=None):
        super().__init__(msg)
        self.status, self.host = status, host


# ---- CalDAV, PROPFIND and REPORT only ----
def check(acc, url):
    """The login goes only to the server you named and to hosts you approved, always over HTTPS."""
    p = urlsplit(url)
    if p.scheme != "https":
        raise Fail("refused to send the login without HTTPS")
    if p.hostname not in {urlsplit(acc["url"]).hostname, *acc.get("hosts", [])}:
        raise Fail(f"refused to send the login to another host ({p.hostname})", host=p.hostname)
    return p


def send(method, url, headers, body):
    p = urlsplit(url)
    con = http.client.HTTPSConnection(p.hostname, p.port or 443, timeout=20,
                                      context=ssl.create_default_context())
    try:
        con.request(method, (p.path or "/") + (f"?{p.query}" if p.query else ""), body.encode(), headers)
        r = con.getresponse()
        return r.status, r.getheader("Location"), r.read()
    finally:
        con.close()


def dav(acc, method, url, body, depth):
    if method not in ("PROPFIND", "REPORT"):
        raise ValueError("read-only")
    auth = base64.b64encode(f"{acc['user']}:{acc['password']}".encode()).decode()
    for _ in range(4):
        check(acc, url)
        try:
            st, loc, data = send(method, url, {
                "Authorization": "Basic " + auth, "Depth": depth,
                "Content-Type": "application/xml; charset=utf-8", "User-Agent": "caldav-ics/1"}, body)
        except (OSError, http.client.HTTPException) as e:
            raise Fail(f"network error ({type(e).__name__})")
        if st in (301, 302, 307, 308) and loc:
            url = urljoin(url, loc)
            continue
        if st != 207:
            raise Fail(f"HTTP {st} on {method}", st)
        try:
            return url, ET.fromstring(data)
        except ET.ParseError:
            raise Fail(f"unreadable reply to {method}")
    raise Fail("too many redirects")


def find(acc, url, ns, prop):
    base, x = dav(acc, "PROPFIND", url, f'<d:propfind xmlns:d="DAV:" xmlns:c="{C[1:-1]}">'
                  f'<d:prop><{ns}:{prop}/></d:prop></d:propfind>', "0")
    e = x.find(f".//{D if ns == 'd' else C}{prop}/{D}href")
    return urljoin(base, e.text.strip()) if e is not None and e.text else None


def discover(acc):
    """Return [(calendar name, address)]."""
    u, errors = quote(acc["user"], safe=""), []
    for path in ("", "/.well-known/caldav", f"/dav/users/{u}/", f"/dav/{u}/", "/dav/"):
        start = urljoin(acc["url"], path)
        try:
            who = find(acc, start, "d", "current-user-principal") or start
            home = find(acc, who, "c", "calendar-home-set") or who
            base, x = dav(acc, "PROPFIND", home, '<d:propfind xmlns:d="DAV:"><d:prop><d:displayname/>'
                          '<d:resourcetype/></d:prop></d:propfind>', "1")
            cals = [(r.findtext(f".//{D}displayname") or "(no name)", urljoin(base, r.findtext(D + "href").strip()))
                    for r in x.iter(D + "response") if r.find(f".//{D}resourcetype/{C}calendar") is not None]
            for _, url in cals:
                check(acc, url)
            if cals:
                return cals
            errors.append("no calendars listed")
        except Fail as e:
            if e.host:
                raise
            if e.status == 401:
                raise Fail("the server rejected the username or password", 401)
            errors.append(str(e))
    raise Fail("couldn't find a calendar: " + "; ".join(dict.fromkeys(errors)))


def query(acc, url, a, b):
    f = "%Y%m%dT%H%M%SZ"
    try:
        _, x = dav(acc, "REPORT", url, f'<c:calendar-query xmlns:d="DAV:" xmlns:c="{C[1:-1]}"><d:prop><d:getetag/>'
                   f'<c:calendar-data/></d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
                   f'<c:time-range start="{a.strftime(f)}" end="{b.strftime(f)}"/></c:comp-filter></c:comp-filter>'
                   f'</c:filter></c:calendar-query>', "1")
    except Fail as e:
        if e.status == 400 and b - a > timedelta(days=31):    # range too long: halve it
            mid = a + (b - a) / 2
            return query(acc, url, a, mid) + query(acc, url, mid, b)
        raise
    texts, missing = contents(x)
    for i in range(0, len(missing), 50):        # some servers list matches without contents: fetch those by address
        batch = missing[i:i + 50]
        _, x = dav(acc, "REPORT", url, f'<c:calendar-multiget xmlns:d="DAV:" xmlns:c="{C[1:-1]}"><d:prop><d:getetag/>'
                   '<c:calendar-data/></d:prop>' + "".join(f"<d:href>{escape(h)}</d:href>" for h in batch)
                   + '</c:calendar-multiget>', "1")
        got, still = contents(x)
        if still or len(list(x.iter(D + "response"))) < len(batch):
            raise Fail("the server listed events but didn't send their contents")
        texts += got
    return texts


def contents(x):
    """Split a reply into event texts and the addresses of events that came without one."""
    texts, missing = [], []
    for r in x.iter(D + "response"):
        text = r.findtext(f".//{C}calendar-data")
        if text and text.strip():
            texts.append(text)
        elif " 404" not in (r.findtext(D + "status") or ""):    # 404 on the item itself: deleted meanwhile
            missing.append(r.findtext(D + "href").strip())
    return texts, missing


# ---- turning events into a small feed ----
def build(texts, name, now, cfg=DEFAULTS):
    """Return (ics bytes, event count, unreadable count). Repeats become single events, times become UTC."""
    local = ZoneInfo(cfg["timezone"])

    def utc(v):
        if not isinstance(v, datetime):
            return v                                   # all-day
        return (v if v.tzinfo else v.replace(tzinfo=local)).astimezone(timezone.utc)

    merged, seen, repeats, bad = icalendar.Calendar(), {}, set(), 0
    for text in dict.fromkeys(texts):
        try:
            events = icalendar.Calendar.from_ical(text).walk("VEVENT")
        except ValueError:
            bad += 1
            continue
        for ev in events:
            try:
                uid, _ = str(ev["UID"]), ev["DTSTART"].dt
                rid = utc(ev["RECURRENCE-ID"].dt) if "RECURRENCE-ID" in ev else None
            except (KeyError, AttributeError, ValueError):
                bad += 1
                continue
            if rid is not None or "RRULE" in ev or "RDATE" in ev:
                repeats.add(uid)
            old = seen.get((uid, rid))
            if old is None or int(ev.get("SEQUENCE", 0)) >= int(old.get("SEQUENCE", 0)):
                seen[uid, rid] = ev
    for ev in seen.values():
        merged.add_component(ev)

    out = icalendar.Calendar()
    out.add("PRODID", "-//caldav-ics//EN")
    out.add("VERSION", "2.0")
    out.add("X-WR-CALNAME", name)
    rows = {}
    window = (now - timedelta(days=cfg["back_days"]), now + timedelta(days=cfg["ahead_days"]))
    for ev in recurring_ical_events.of(merged, skip_bad_series=True).between(*window):
        if str(ev.get("STATUS", "")).upper() == "CANCELLED":
            continue
        uid, start = str(ev["UID"]), utc(ev.start)
        e = icalendar.Event()
        e.add("UID", uid)
        rid = None
        if uid in repeats:
            rid = utc(ev["RECURRENCE-ID"].dt) if "RECURRENCE-ID" in ev else start
            e.add("RECURRENCE-ID", rid)
        e.add("DTSTAMP", datetime(2000, 1, 1, tzinfo=timezone.utc))   # fixed, so an unchanged feed stays identical
        e.add("DTSTART", start)
        e.add("DTEND", utc(ev.end))
        e.add("SUMMARY", str(ev.get("SUMMARY", "")) or "(no title)")
        if ev.get("LOCATION"):
            e.add("LOCATION", str(ev["LOCATION"]))
        rows[uid, str(rid)] = (str(start), e)
    for _, e in sorted(rows.values(), key=lambda r: (r[0], str(r[1]["UID"]))):
        out.add_component(e)
    return out.to_ical(), len(rows), bad


def write(path, data, mode):
    """Replace a file in one step, so readers never see half of it."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), mode)
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def empty_limit(cfg):
    """Empty runs in a row before an empty feed is believed: about an hour, and never fewer than 3."""
    return max(3, -(-EMPTY_MINUTES // cfg["refresh_minutes"]))


def refresh(name, acc, target, now, cfg=DEFAULTS):
    """Update one feed. Any failed read leaves the last good file alone. Returns (ok, message)."""
    empties = ROOT / f".{name}-empty"
    try:
        texts, a, end = [], now - timedelta(days=cfg["lookback_days"]), now + timedelta(days=cfg["ahead_days"])
        while a < end:
            b = min(a + timedelta(days=CHUNK), end)
            for url in acc["calendars"]:
                texts += query(acc, url, a, b)
            a = b
        data, n, bad = build(texts, acc.get("title") or name, now, cfg)
        if n == 0 and target.exists() and b"BEGIN:VEVENT" in target.read_bytes():
            runs = int(empties.read_text() if empties.exists() else 0) + 1
            if runs < empty_limit(cfg):
                write(empties, str(runs).encode(), 0o600)
                return False, f"{name}: no events returned ({runs}/{empty_limit(cfg)}), kept the last good file"
        empties.unlink(missing_ok=True)
        write(target, data, 0o644)
        return True, f"{name}: {n} events" + (f", {bad} unreadable skipped" if bad else "")
    except Fail as e:
        return False, f"{name}: {e}, kept the last good file"
    except Exception as e:      # type only: the text could contain event details
        return False, f"{name}: unexpected {type(e).__name__}, kept the last good file"


# ---- settings and commands ----
def https(url):
    return (url if "://" in url else "https://" + url).rstrip("/")


def settings():
    """Read settings.ini, which you edit. Returns (general settings, {account name: {url, user, title, public}})."""
    ini = configparser.ConfigParser(interpolation=None)
    try:
        ini.read(ROOT / "settings.ini", encoding="utf-8-sig")
        general, accounts = {}, {}
        for key, value in (ini["settings"] if "settings" in ini else {}).items():
            if key not in DEFAULTS:
                raise ValueError(f"unknown setting '{key}'")
            if isinstance(DEFAULTS[key], int):
                if not value.isdecimal() or (key == "refresh_minutes" and int(value) < 1):
                    raise ValueError(f"{key} must be a whole number" + (", 1 or more" if key == "refresh_minutes" else ""))
                value = int(value)
            general[key] = value
        try:
            ZoneInfo(general.get("timezone", "UTC"))
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise ValueError("unknown timezone, use a name like Asia/Tokyo")
        for name in ini.sections():
            if name == "settings":
                continue
            if not re.fullmatch(NAME, name):
                raise ValueError(f"[{name}] becomes part of the address: use a-z, 0-9 and - only")
            acc = dict(ini[name])
            for key in acc:
                if key not in ("url", "user", "title", "public"):
                    raise ValueError(f"unknown setting '{key}' in [{name}]"
                                     + (". Passwords don't go here, use: login " + name if key == "password" else ""))
            if not acc.get("url") or not acc.get("user"):
                raise ValueError(f"[{name}] needs url and user")
            acc["url"] = https(acc["url"])
            if "public" in acc:
                acc["public"] = ini.getboolean(name, "public")
            accounts[name] = acc
        return general, accounts
    except configparser.Error as e:       # its own message can span lines and repeat file contents
        sys.exit(f"settings.ini: can't read it ({type(e).__name__}" + (f", line {e.lineno})" if hasattr(e, "lineno") else ")"))
    except ValueError as e:
        sys.exit(f"settings.ini: {e}")


def saved():
    """config.json: passwords, chosen calendars and secret addresses. Written by login."""
    path = ROOT / "config.json"
    cfg = {"accounts": {}, **(json.loads(path.read_text()) if path.exists() else {})}
    new = [a for a in cfg["accounts"].values() if "secret" not in a]
    for acc in new:
        acc["secret"] = secrets.token_hex(24)
    if new:
        save(cfg)
    return cfg


def load():
    """Everything together. settings.ini wins over older values in config.json."""
    general, wanted = settings()
    cfg = {**DEFAULTS, **saved(), **general}
    for name, want in wanted.items():
        acc = cfg["accounts"].get(name)
        if acc is None:
            cfg["accounts"][name] = {**want, "login": "not signed in yet"}
            continue
        # A saved password is never sent to a new server or used for a new user: that needs a new login.
        if (want["url"], want["user"]) != (https(acc["url"]), acc["user"]):
            acc["login"] = "the url or user changed"
        acc.update(want)
    return cfg


def save(cfg):
    write(ROOT / "config.json", json.dumps(cfg, indent=2, ensure_ascii=False).encode(), 0o600)


def feed_path(name, acc):
    return f"{name}.ics" if acc.get("public") else f"{name}/{acc['secret']}.ics"


def due(cfg, now):
    """True once per interval, counted from midnight UTC on 1970-01-01, and right after settings.ini changes."""
    stamp, ini, step = ROOT / ".last-run", ROOT / "settings.ini", cfg["refresh_minutes"] * 60
    if not stamp.exists():
        return True
    last = stamp.stat().st_mtime
    return int(now // step) != int(last // step) or (ini.exists() and ini.stat().st_mtime > last)


def run(if_due=False):
    cfg, now, public = load(), datetime.now(timezone.utc), ROOT / "public"
    if not cfg["accounts"]:
        sys.exit("No accounts yet. Add one to settings.ini, then: caldav_ics.py login NAME")
    if if_due and not due(cfg, time.time()):
        return 0
    write(ROOT / ".last-run", b"", 0o600)      # before the work, so a failing server isn't asked again every minute

    def one(item):
        name, acc = item
        if "login" in acc:
            return False, f"{name}: {acc['login']}, run: caldav_ics.py login {name}"
        target = public / feed_path(name, acc)
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        result = refresh(name, acc, target, now, cfg)
        for old in (public / f"{name}.ics", *(public / name).glob("*.ics")):
            if old != target:           # an address this feed no longer uses
                old.unlink(missing_ok=True)
        return result
    with ThreadPoolExecutor(4) as ex:
        results = list(ex.map(one, cfg["accounts"].items()))
    for _, msg in results:
        print(msg)
    return 0 if all(ok for ok, _ in results) else 1


def urls():
    cfg = load()
    for name, acc in cfg["accounts"].items():
        if "secret" not in acc and not acc.get("public"):
            print(f"{name}: {acc['login']}, run: caldav_ics.py login {name}")
            continue
        print(f"{name}: {(cfg['base_url'] or 'public').rstrip('/')}/{feed_path(name, acc)}")


def login(name, server=None, user=None, public=False):
    if not re.fullmatch(NAME, name) or name == "settings":
        sys.exit("NAME becomes part of the address: use a-z, 0-9 and - only (and not 'settings').")
    if not sys.stdin.isatty():
        sys.exit("Needs a real terminal so the password stays hidden.")
    cfg, want = saved(), settings()[1].get(name)
    if want:
        if server or user or public:
            sys.exit(f"[{name}] is in settings.ini: change it there and leave out --server, --user and --public.")
        server, user, public = want["url"], want["user"], want.get("public", False)
        print(f"Signing in to {server} as {user} (from settings.ini)")
    old = cfg["accounts"].get(name, {})
    acc = {"url": https(server or input("Server address: ").strip()), "user": user or input("Username: ").strip(),
           "hosts": [], "public": public}
    acc["password"] = getpass.getpass("Password (hidden): ").strip()
    while True:
        try:
            cals = discover(acc)
            break
        except Fail as e:
            if e.host and input(f"The server points to {e.host}. Send your login there too? [y/N] ").strip().lower() == "y":
                acc["hosts"].append(e.host)
            elif e.status == 401:
                print("Not accepted. Try again, or press Ctrl-C to stop.")
                acc["password"] = getpass.getpass("Password (hidden): ").strip()
            else:
                sys.exit(f"Didn't work: {e}")
    for i, (title, _) in enumerate(cals, 1):
        print(f"  {i}. {title}")
    while True:
        pick = re.findall(r"\d+", input("Which to publish? Numbers, e.g. 1 or 1,3 [1]: ") or "1")
        if pick and all(1 <= int(i) <= len(cals) for i in pick):
            break
    acc["calendars"] = [cals[int(i) - 1][1] for i in dict.fromkeys(pick)]
    acc["secret"] = old.get("secret") or secrets.token_hex(24)
    if old.get("title"):
        acc["title"] = old["title"]
    cfg["accounts"][name] = acc
    save(cfg)
    print("Saved. Now run: caldav_ics.py run")


def main():
    os.umask(0o022)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    one = sub.add_parser("login", help="save one account")
    one.add_argument("name")
    one.add_argument("--server")
    one.add_argument("--user")
    one.add_argument("--public", action="store_true", help="publish at NAME.ics, without a secret address")
    sub.add_parser("run", help="refresh every feed").add_argument(
        "--if-due", action="store_true", help="only when refresh_minutes from settings.ini have passed")
    sub.add_parser("urls", help="print the feed addresses")
    a = p.parse_args()
    try:
        if a.cmd == "login":
            return login(a.name, a.server, a.user, a.public)
        return run(a.if_due) if a.cmd == "run" else urls()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nStopped.")


if __name__ == "__main__":
    sys.exit(main())
