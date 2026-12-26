import contextlib, io, json, re, shutil, stat, sys, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import caldav_ics as app
import icalendar

NOW = datetime(2026, 12, 26, 4, 0, tzinfo=timezone.utc)
CFG = {**app.DEFAULTS, "timezone": "Asia/Tokyo"}
TZ = ("BEGIN:VTIMEZONE\nTZID:Asia/Shanghai\nBEGIN:STANDARD\nDTSTART:19700101T000000\nTZOFFSETFROM:+0800\n"
      "TZOFFSETTO:+0800\nEND:STANDARD\nEND:VTIMEZONE\n")
WEEKLY = ("UID:w\nDTSTART;TZID=Asia/Shanghai:20251229T100000\nDTEND;TZID=Asia/Shanghai:20251229T103000\n"
          "RRULE:FREQ=WEEKLY\nEXDATE;TZID=Asia/Shanghai:20270104T100000\nSUMMARY:Weekly\nDESCRIPTION:secret notes\n"
          "ATTENDEE:mailto:boss@example.com\nORGANIZER:mailto:a@example.com\nATTACH:https://x.example/y")
MOVED = ("UID:w\nRECURRENCE-ID;TZID=Asia/Shanghai:20270111T100000\nDTSTART;TZID=Asia/Shanghai:20270112T150000\n"
         "DTEND;TZID=Asia/Shanghai:20270112T153000\nSUMMARY:Weekly moved")
ONE = "UID:o\nDTSTART:20261228T020000Z\nDTEND:20261228T030000Z\nSUMMARY:One\\, off 会议\nLOCATION:Room 1"
DAY = "UID:d\nDTSTART;VALUE=DATE:20261231\nDTEND;VALUE=DATE:20270101\nSUMMARY:Holiday"
FLOAT = "UID:f\nDTSTART:20261229T090000\nDTEND:20261229T100000\nSUMMARY:Floating"
GONE = "UID:g\nDTSTART:20261229T020000Z\nDTEND:20261229T030000Z\nSTATUS:CANCELLED\nSUMMARY:Gone"
MULTI = '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def cal(*events):
    body = "".join(f"BEGIN:VEVENT\n{e}\nEND:VEVENT\n" for e in events)
    return f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:x\n{TZ}{body}END:VCALENDAR\n".replace("\n", "\r\n")


class Build(unittest.TestCase):
    def setUp(self):
        self.raw, self.n, self.bad = app.build(
            [cal(WEEKLY), cal(MOVED), cal(ONE, DAY, FLOAT, GONE), cal(ONE), "garbage"], "T", NOW, CFG)
        self.events = icalendar.Calendar.from_ical(self.raw).walk("VEVENT")

    def test_repeats_become_single_events(self):
        w = {e["RECURRENCE-ID"].dt: e["DTSTART"].dt for e in self.events if e["UID"] == "w"}
        self.assertEqual(w[utc(2026, 12, 28, 2)], utc(2026, 12, 28, 2))
        self.assertNotIn(utc(2027, 1, 4, 2), w)                             # skipped date
        self.assertEqual(w[utc(2027, 1, 11, 2)], utc(2027, 1, 12, 7))       # moved, keeps its original id
        self.assertEqual(len(w), 9)

    def test_duplicates_are_merged(self):
        o = [e for e in self.events if e["UID"] == "o"]
        self.assertEqual(len(o), 1)
        self.assertNotIn("RECURRENCE-ID", o[0])
        self.assertEqual(str(o[0]["SUMMARY"]), "One, off 会议")

    def test_all_day_floating_cancelled(self):
        by = {str(e["UID"]): e for e in self.events}
        self.assertEqual(str(by["d"]["DTSTART"].dt), "2026-12-31")
        self.assertEqual(by["f"]["DTSTART"].dt, utc(2026, 12, 29, 0))        # 09:00 in the configured zone
        self.assertNotIn("g", by)

    def test_private_fields_dropped_and_output_stable(self):
        self.assertEqual({k for e in self.events for k in e},
                         {"UID", "RECURRENCE-ID", "DTSTAMP", "DTSTART", "DTEND", "SUMMARY", "LOCATION"})
        for word in (b"secret", b"boss", b"https://x", b"RRULE"):
            self.assertNotIn(word, self.raw)
        self.assertEqual(self.raw, app.build([cal(WEEKLY), cal(MOVED), cal(ONE, DAY, FLOAT, GONE)], "T", NOW, CFG)[0])


class Server(unittest.TestCase):
    """A pretend CalDAV server with the quirks seen in real ones."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        for name, value in (("ROOT", self.dir), ("send", self.send)):
            p = mock.patch.object(app, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.mode, self.calls = "ok", []
        self.acc = {"url": "https://dav.example.com", "user": "u", "password": "p",
                    "calendars": ["https://dav.example.com/cal/"]}
        self.file = self.dir / "work.ics"

    def send(self, method, url, headers, body):
        self.calls.append((method, url))
        if self.mode == "down":
            raise OSError("x")
        if self.mode == "redirect":
            return 302, "https://other.example/", b""
        if self.mode == "401":
            return 401, None, b""
        if "multiget" in body:
            hrefs = re.findall(r"<d:href>(.*?)</d:href>", body)
            data = lambda h: self.prop(cal(WEEKLY if h == "/w.ics" else ONE)) if self.mode == "listed" else ""
            return self.reply((h, data(h)) for h in hrefs)
        a, b = (datetime.strptime(t, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
                for t in re.search(r'start="(\S+)" end="(\S+)"', body).groups())
        if b - a > timedelta(days=100):
            return 400, None, b""
        found = [] if self.mode == "empty" else [
            e for s, e in ((utc(2025, 12, 29, 2), WEEKLY), (utc(2026, 12, 28, 2), ONE)) if a <= s < b]
        missing = ("<d:propstat><d:prop><c:calendar-data/></d:prop>"
                   "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>")
        return self.reply((f"/{e[4]}.ics", missing if self.mode in ("listed", "hollow") else self.prop(cal(e)))
                          for e in found)

    @staticmethod
    def prop(text):
        return f"<d:propstat><d:prop><c:calendar-data>{text}</c:calendar-data></d:prop></d:propstat>"

    @staticmethod
    def reply(items):
        rows = "".join(f"<d:response><d:href>{h}</d:href>{data}</d:response>" for h, data in items)
        return 207, None, f"{MULTI}{rows}</d:multistatus>".encode()

    def refresh(self):
        return app.refresh("work", self.acc, self.file, NOW)

    def test_long_ranges_are_split(self):
        ok, msg = self.refresh()
        self.assertTrue(ok, msg)
        self.assertIn("10 events", msg)
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o644)
        self.assertEqual({m for m, _ in self.calls}, {"REPORT"})

    def test_contents_sent_separately(self):
        self.mode = "listed"
        self.assertEqual(self.refresh(), (True, "work: 10 events"))
        good, self.mode = self.file.read_bytes(), "hollow"
        ok, msg = self.refresh()
        self.assertFalse(ok)
        self.assertIn("contents", msg)
        self.assertEqual(self.file.read_bytes(), good)

    def test_failures_keep_the_last_good_file(self):
        self.refresh()
        good = self.file.read_bytes()
        for self.mode in ("down", "401", "redirect"):
            self.calls.clear()
            self.assertFalse(self.refresh()[0])
            self.assertEqual(self.file.read_bytes(), good)
            self.assertFalse([u for _, u in self.calls if "other" in u])     # login never sent elsewhere
        self.mode = "empty"
        for _ in range(app.EMPTY_LIMIT - 1):
            self.assertFalse(self.refresh()[0])
            self.assertEqual(self.file.read_bytes(), good)
        self.assertTrue(self.refresh()[0])
        self.assertNotIn(b"VEVENT", self.file.read_bytes())
        self.assertFalse(list(self.dir.glob(".tmp-*")))

    def test_hosts_need_approval_and_https(self):
        with self.assertRaises(app.Fail) as e:
            app.check(self.acc, "https://other.example/")
        self.assertEqual(e.exception.host, "other.example")
        app.check({**self.acc, "hosts": ["other.example"]}, "https://other.example/")
        with self.assertRaises(app.Fail):
            app.check(self.acc, "http://dav.example.com/")

    def test_only_reads(self):
        with self.assertRaises(ValueError):
            app.dav(self.acc, "PUT", self.acc["url"], "", "0")

    def test_addresses(self):
        def run():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(app.run(), 0)
                app.urls()
            return out.getvalue(), sorted(str(p.relative_to(self.dir / "public")) for p in self.dir.rglob("*.ics"))
        path = self.dir / "config.json"
        path.write_text(json.dumps({"base_url": "https://calendar.example.com/", "accounts": {
            "team": {**self.acc, "public": True}, "work": self.acc}}))
        out, files = run()
        self.assertEqual(files[0], "team.ics")
        self.assertRegex(files[1], r"^work/[0-9a-f]{48}\.ics$")
        for f in files:
            self.assertIn("https://calendar.example.com/" + f, out)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        cfg = json.loads(path.read_text())                   # new secret, and public turned private
        del cfg["accounts"]["work"]["secret"]
        cfg["accounts"]["team"]["public"] = False
        path.write_text(json.dumps(cfg))
        _, after = run()
        self.assertEqual(len(after), 2)
        self.assertFalse(set(files) & set(after))            # the old addresses stop working


if __name__ == "__main__":
    unittest.main()
