// Runs Code.gs against a pretend Google Calendar: node tests/test_apps_script.js
const assert = require('assert'), crypto = require('crypto'), fs = require('fs'), path = require('path'), vm = require('vm');

const stamp = d => d.toISOString().replace(/[-:]|\.\d+/g, '');
const soon = days => new Date(Math.floor(Date.now() / 1000) * 1000 + days * 864e5);
const event = (uid, start, title, extra = '') => `BEGIN:VEVENT\r\nUID:${uid}\r\n${extra}DTSTART:${stamp(start)}\r\n` +
  `DTEND:${stamp(new Date(+start + 36e5))}\r\nSUMMARY:${title}\r\nEND:VEVENT\r\n`;
const feed = (...ev) => `BEGIN:VCALENDAR\r\nVERSION:2.0\r\n${ev.join('')}END:VCALENDAR\r\n`;

const SECRET = 'https://calendar.example.com/work/secret.ics';
const props = { FEED_Work: SECRET }, calendars = {}, triggers = [], web = { code: 200, text: '' };
let writes = 0;

class Event {
  constructor(cal, title, start, end, allDay, o = {}) { Object.assign(this, { cal, title, start, end, allDay, location: o.location, tags: {} }); writes++; }
  getTag(k) { return this.tags[k] || null; }
  setTag(k, v) { this.tags[k] = v; }
  setTitle(t) { this.title = t; writes++; }
  setLocation(l) { this.location = l; }
  setTime(s, e) { Object.assign(this, { start: s, end: e, allDay: false }); }
  setAllDayDates(s, e) { Object.assign(this, { start: s, end: e, allDay: true }); }
  getEndTime() { return this.end; }
  deleteEvent() { this.cal.events.splice(this.cal.events.indexOf(this), 1); writes++; }
}
class Calendar {
  constructor(name) { this.name = name; this.id = name + Object.keys(calendars).length; this.events = []; calendars[this.id] = this; }
  getId() { return this.id; }
  getEvents(a, b) { return this.events.filter(e => e.end > a && e.start < b); }
  createEvent(t, s, e, o) { const ev = new Event(this, t, s, e, false, o); this.events.push(ev); return ev; }
  createAllDayEvent(t, s, e, o) { const ev = new Event(this, t, s, e, true, o); this.events.push(ev); return ev; }
}
const ctx = vm.createContext({
  console: { log() {} },
  UrlFetchApp: { fetch(url) { if (web.code === 0) throw new Error('DNS error: ' + url); return { getResponseCode: () => web.code, getContentText: () => web.text }; } },
  PropertiesService: { getScriptProperties: () => ({ getProperties: () => ({ ...props }), getProperty: k => props[k] || null, setProperty: (k, v) => { props[k] = v; } }) },
  CalendarApp: { getCalendarById: id => calendars[id] || null, createCalendar: n => new Calendar(n) },
  LockService: { getScriptLock: () => ({ tryLock: () => true, releaseLock() {} }) },
  ScriptApp: {
    getProjectTriggers: () => [...triggers], deleteTrigger: t => triggers.splice(triggers.indexOf(t), 1),
    newTrigger: f => ({ timeBased: () => ({ everyMinutes: n => ({ create: () => triggers.push({ n, getHandlerFunction: () => f }) }) }) }),
  },
  Utilities: {
    DigestAlgorithm: { MD5: 'md5' }, Charset: { UTF_8: 'utf8' },
    computeDigest: (a, s) => crypto.createHash(a).update(s, 'utf8').digest(), base64Encode: b => b.toString('base64'),
  },
});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../examples/google-apps-script/Code.gs'), 'utf8'), ctx);

const mine = new Calendar('Work');      // a calendar the user already has, with the same name
mine.createEvent('Dentist', soon(1), soon(1.1));

const a = event('a', soon(1), 'Plan\\, review 会议'), b = event('b', soon(2), 'Long ti\r\n tle');
const day = 'BEGIN:VEVENT\r\nUID:d\r\nDTSTART;VALUE=DATE:20990101\r\nDTEND;VALUE=DATE:20990103\r\nSUMMARY:Trip\r\nEND:VEVENT\r\n';
web.text = feed(a, b, day);
ctx.setup(); ctx.setup();
assert.deepStrictEqual(triggers.map(t => t.n), [5]);
props.EVERY_MINUTES = '7';
assert.throws(() => ctx.setup(), /EVERY_MINUTES/);
assert.deepStrictEqual(triggers.map(t => t.n), [5]);     // a bad value leaves the working trigger alone
props.EVERY_MINUTES = '1';
ctx.setup();
assert.deepStrictEqual(triggers.map(t => t.n), [1]);
const cal = calendars[props.CALENDAR_Work];
assert.notStrictEqual(cal, mine);
assert.deepStrictEqual(cal.events.map(e => e.title), ['Plan, review 会议', 'Long title', 'Trip']);
assert.ok(cal.events[2].allDay);
assert.strictEqual(cal.events[2].start.getDate(), 1);
assert.strictEqual(cal.events[2].end.getDate(), 3);
cal.events.pop();                        // far beyond the lookup range, only here to check all-day parsing

let before = writes;                     // unchanged feed: no calendar writes
ctx.sync();
assert.strictEqual(writes, before);

cal.createEvent('Added by hand', soon(3), soon(3.1));
const moved = soon(4);
web.text = feed(event('a', moved, 'Moved'));            // a moved, b gone
ctx.sync();
assert.deepStrictEqual(cal.events.map(e => e.title), ['Moved', 'Added by hand']);
assert.strictEqual(+cal.events[0].start, +moved);

for (const [code, text] of [[404, 'no'], [500, ''], [200, '<html>'], [200, 'BEGIN:VCALENDAR\r\nBEGIN:VEVENT'], [0, '']]) {
  Object.assign(web, { code, text });                   // broken feeds change nothing and don't leak the address
  before = writes;
  assert.throws(() => ctx.sync(), e => /^Work: /.test(e.message) && !e.message.includes('secret'));
  assert.strictEqual(writes, before);
}
Object.assign(web, { code: 200, text: feed(event('r', soon(1), 'x', 'RRULE:FREQ=DAILY\r\n')) });
assert.throws(() => ctx.sync(), /not made by caldav-ics/);

cal.events[0].start = soon(-2); cal.events[0].end = soon(-1.9);     // finished events stay as history
web.text = feed();
ctx.sync();
assert.deepStrictEqual(cal.events.map(e => e.title), ['Moved', 'Added by hand']);
assert.deepStrictEqual(mine.events.map(e => e.title), ['Dentist']);
console.log('Apps Script: all checks passed');
