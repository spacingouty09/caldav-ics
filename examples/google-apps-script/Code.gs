/**
 * Copy caldav-ics feeds into Google Calendar, one way.
 *
 * Project Settings > Script properties, one per feed:
 *   FEED_<calendar name>   the feed's address      e.g. FEED_Work
 *   EVERY_MINUTES          optional: 1, 5, 10, 15 or 30 (default 5)
 * Then run setup() once, and again after changing EVERY_MINUTES.
 *
 * Each feed gets its own new calendar. The script only changes events it made there.
 * It expects feeds from caldav-ics (times in UTC, repeats already expanded).
 */
const DAY = 24 * 60 * 60 * 1000;

function setup() {
  const minutes = Number(PropertiesService.getScriptProperties().getProperty('EVERY_MINUTES') || 5);
  if (![1, 5, 10, 15, 30].includes(minutes)) throw new Error('EVERY_MINUTES must be 1, 5, 10, 15 or 30.');
  ScriptApp.getProjectTriggers()
    .filter(t => t.getHandlerFunction() === 'sync')
    .forEach(t => ScriptApp.deleteTrigger(t));
  sync();
  ScriptApp.newTrigger('sync').timeBased().everyMinutes(minutes).create();
}

function sync() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(1000)) return;      // the previous run is still going
  try {
    const props = PropertiesService.getScriptProperties();
    const all = props.getProperties();
    const names = Object.keys(all).filter(k => k.startsWith('FEED_')).map(k => k.slice(5));
    if (!names.length) throw new Error('Add a script property named FEED_<calendar name> first.');
    const errors = [];
    names.forEach(name => {
      try {
        syncFeed_(name, all['FEED_' + name].trim(), props);
      } catch (e) {
        errors.push(name + ': ' + e.message);
      }
    });
    if (errors.length) throw new Error(errors.join('; '));     // Google emails you about failed runs
  } finally {
    lock.releaseLock();
  }
}

function syncFeed_(name, url, props) {
  const text = download_(url);
  const calendar = calendarFor_(name, props);
  const state = md5_(calendar.getId() + url + text);
  if (props.getProperty('STATE_' + name) === state) return;    // nothing changed

  const wanted = parse_(text);
  const now = Date.now();
  const existing = {};
  calendar.getEvents(new Date(now - 30 * DAY), new Date(now + 730 * DAY)).forEach(ev => {
    const key = ev.getTag('caldavIcsKey');
    if (!key) return;                                          // not ours
    if (existing[key]) ev.deleteEvent();                       // left over from an interrupted run
    else existing[key] = ev;
  });

  let added = 0, changed = 0, removed = 0;
  Object.keys(wanted).forEach(key => {
    const w = wanted[key];
    const ev = existing[key];
    if (!ev) {
      const made = w.allDay
        ? calendar.createAllDayEvent(w.title, w.start, w.end, { location: w.location })
        : calendar.createEvent(w.title, w.start, w.end, { location: w.location });
      made.setTag('caldavIcsKey', key);
      made.setTag('caldavIcsHash', w.hash);
      added++;
    } else if (ev.getTag('caldavIcsHash') !== w.hash) {
      if (w.allDay) ev.setAllDayDates(w.start, w.end);
      else ev.setTime(w.start, w.end);
      ev.setTitle(w.title);
      ev.setLocation(w.location);
      ev.setTag('caldavIcsHash', w.hash);
      changed++;
    }
  });
  Object.keys(existing).forEach(key => {
    // Past events drop out of the feed by age, so they stay as history.
    if (!wanted[key] && existing[key].getEndTime().getTime() > now) {
      existing[key].deleteEvent();
      removed++;
    }
  });
  props.setProperty('STATE_' + name, state);
  console.log(name + ': ' + added + ' added, ' + changed + ' changed, ' + removed + ' removed');
}

/** Errors here never include the address, because it works like a password. */
function download_(url) {
  let res;
  try {
    res = UrlFetchApp.fetch(url, { muteHttpExceptions: true });
  } catch (e) {
    throw new Error('could not reach the feed');
  }
  if (res.getResponseCode() !== 200) throw new Error('the feed answered HTTP ' + res.getResponseCode());
  const text = res.getContentText('UTF-8');
  if (!/^BEGIN:VCALENDAR/.test(text) || !/END:VCALENDAR\s*$/.test(text)) throw new Error('that is not a complete calendar file');
  return text;
}

/** The calendar made for this feed. Found by its saved id, never by name, so your own calendars are safe. */
function calendarFor_(name, props) {
  const id = props.getProperty('CALENDAR_' + name);
  const found = id && CalendarApp.getCalendarById(id);
  if (found) return found;
  const made = CalendarApp.createCalendar(name);
  props.setProperty('CALENDAR_' + name, made.getId());
  return made;
}

/** Returns { key: {title, location, start, end, allDay, hash} }. */
function parse_(text) {
  const events = {};
  let ev = null;
  text.replace(/\r?\n[ \t]/g, '').split(/\r?\n/).forEach(line => {
    if (line === 'BEGIN:VEVENT') { ev = {}; return; }
    if (line === 'END:VEVENT') {
      const start = date_(ev.DTSTART), end = date_(ev.DTEND || ev.DTSTART);
      const allDay = ev.DTSTART.length === 8;
      if (allDay && end <= start) end.setDate(start.getDate() + 1);
      const title = plain_(ev.SUMMARY || ''), location = plain_(ev.LOCATION || '');
      events[md5_(ev.UID + '|' + (ev['RECURRENCE-ID'] || ''))] = {
        title: title, location: location, start: start, end: end, allDay: allDay,
        hash: md5_([ev.DTSTART, ev.DTEND, title, location].join('|')),
      };
      ev = null;
      return;
    }
    if (!ev) return;
    const m = line.match(/^([A-Z-]+)((?:;[^:]*)?):(.*)$/);
    if (!m) return;
    if (m[1] === 'RRULE' || /TZID=/.test(m[2])) throw new Error('this feed was not made by caldav-ics');
    ev[m[1]] = m[3];
  });
  return events;
}

function date_(s) {
  const m = /^(\d{4})(\d\d)(\d\d)(?:T(\d\d)(\d\d)(\d\d)Z)?$/.exec(s || '');
  if (!m) throw new Error('unexpected date in the feed');
  return m[4] === undefined
    ? new Date(+m[1], m[2] - 1, +m[3])
    : new Date(Date.UTC(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6]));
}

function plain_(s) {
  return s.replace(/\\([\\;,nN])/g, (_, c) => (c === 'n' || c === 'N' ? '\n' : c));
}

function md5_(s) {
  return Utilities.base64Encode(Utilities.computeDigest(Utilities.DigestAlgorithm.MD5, s, Utilities.Charset.UTF_8));
}
