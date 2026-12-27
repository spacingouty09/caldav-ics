# caldav-ics

Turn any CalDAV calendar into a plain `.ics` feed.

Many calendar services let you sign in over CalDAV but don't offer a link that other apps can subscribe to. caldav-ics
signs in, reads your events, and writes one small `.ics` file per account. Serve those files from any web server and
subscribe from any app that accepts a calendar link.

- **One way, read-only.** It only sends CalDAV read requests and never changes the source calendar.
- **Simple output.** Repeating events become single events and times become UTC, so basic readers get them right.
- **Less data.** Only the title, start, end and location are published. Descriptions, guests, links and attachments are left out.
- **Safe when things break.** A failed read keeps the last good file.

## How it works

```mermaid
flowchart LR
  A[CalDAV server] -- "sign in, read only" --> B[caldav_ics.py<br>every minute, or as you set]
  B -- writes --> C["public/*.ics"]
  C -- "subscribe by link<br>can take hours to refresh" --> F["Google Calendar<br><small>by link, also other apps that<br>support .ics but not CalDAV</small>"]
  C --> E[Google Apps Script<br>optional, for faster refresh]
  E -- every 5 minutes, or as you set --> F
```

There are two separate parts:

1. **CalDAV to ICS** (`caldav_ics.py`). This is the whole tool for most uses.
2. **Google Apps Script** ([`examples/google-apps-script`](examples/google-apps-script/Code.gs)), optional. Its only purpose is
   faster refresh in Google Calendar.

Both routes end in Google Calendar, so pick one per feed, or you'll see every event twice:

| Route | Refresh | Setup |
|---|---|---|
| Subscribe by link | Google decides, can take hours | In Google Calendar: **Other calendars → + → From URL** |
| Google Apps Script | Every 5 minutes, or as you set | [A short script](#optional-faster-refresh-in-google-calendar) in your Google account |

Other calendar apps that support `.ics` links but not CalDAV can subscribe by link too. The script is only for Google Calendar.

## Quick start

You need Python 3.10 or newer, on macOS or Linux.

```bash
git clone https://github.com/spacingouty09/caldav-ics.git
cd caldav-ics
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp settings.example.ini settings.ini
```

Put your CalDAV link, username and refresh interval in `settings.ini`:

```ini
[settings]
refresh_minutes = 1
base_url = https://calendar.example.com
timezone = Asia/Tokyo

[work]
url = https://caldav.example.com
user = me@example.com
```

`work` can be any name you like, and each extra account gets its own section. Then sign in and run it:

```bash
.venv/bin/python caldav_ics.py login work
.venv/bin/python caldav_ics.py run
.venv/bin/python caldav_ics.py urls
```

`login` asks for the password at a hidden prompt and lets you pick calendars. Many services want an app password or a
separate CalDAV password here, not your normal one. Repeat `login` for each extra account.

## Feed addresses

| Kind | Address | How |
|---|---|---|
| Private (default) | `<base_url>/work/<48 random characters>.ics` | Nothing to set |
| Public | `<base_url>/work.ics` | `public = yes` under `[work]` |

Anyone who has a private address can read that feed, so treat it like a password. To replace a leaked one, delete that account's
`secret` line in `config.json` and run again. The old address stops working.

## Settings

You edit `settings.ini`. Changes apply by themselves, within a minute if you use the timer below.

| Under `[settings]` | Default | Meaning |
|---|---|---|
| `refresh_minutes` | 1 | How often the timer refreshes the feeds. Raise it if your CalDAV server limits requests. |
| `base_url` | empty | Where `public/` is served. Only used by `urls`. |
| `timezone` | `UTC` | Used for events that carry no time zone |
| `back_days`, `ahead_days` | 7, 60 | The days published, around today |
| `lookback_days` | 730 | How far back to look for repeating events. Some servers only match a series by its first start, so raise this if an old series is missing. |

| Under each account | Meaning |
|---|---|
| `url`, `user` | The CalDAV link and username. After changing either one, run `login NAME` again. Until then that feed keeps its last good file, so your saved password is never sent to a new server by surprise. |
| `title` | Optional. The calendar name that apps show. |
| `public` | Optional. `yes` publishes without a secret address. |

Passwords, the calendars you picked and the secret addresses are in `config.json`, which `login` writes for you. Setups from before
`settings.ini` existed keep working without it.

## Run it on a schedule

[`deploy/`](deploy) has a systemd service and timer. The timer checks every minute and refreshes only when `refresh_minutes`
have passed, so you change the interval in `settings.ini` and never touch systemd. They expect the project in `/opt/caldav-ics`, owned by
a user called `caldav-ics`. Change both if yours differ.

```bash
sudo cp deploy/caldav-ics.service deploy/caldav-ics.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now caldav-ics.timer
```

## Serve the files

Point any web server at `public/`, and only at `public/`: the folder above it holds your logins. Use HTTPS and turn folder listing off.

[`deploy/docker-compose.yml`](deploy/docker-compose.yml) is one way to do it without opening a port: a small file server behind a
Cloudflare Tunnel. Create a tunnel, send your hostname to `http://files:8080`, put `TUNNEL_TOKEN=...` in `deploy/.env`, then:

```bash
chmod 600 deploy/.env
docker compose -f deploy/docker-compose.yml up -d
```

## Optional: faster refresh in Google Calendar

Google Calendar can subscribe to a feed by link, but it may take hours to notice a change. This script checks every 5 minutes
instead, or at the interval you set. If that delay is fine for you, skip it.

1. Create a project at [script.google.com](https://script.google.com) and paste in [`Code.gs`](examples/google-apps-script/Code.gs).
2. In **Project Settings → Script properties**, add one property per feed. Name it `FEED_` plus a calendar name, such as
   `FEED_Work`, and use the feed address as its value.
3. Optional: add a property `EVERY_MINUTES` with 1, 5, 10, 15 or 30. Free Google accounts allow
   [90 minutes of trigger time a day](https://developers.google.com/apps-script/guides/services/quotas), so 1 is a tight fit.
4. Run `setup` once and allow access. Run it again after changing `EVERY_MINUTES`.

Each feed gets its own new calendar. The script changes only events it made itself, and finds its calendar by a saved id, so
your other calendars aren't touched. Upcoming events that leave the feed are removed. Finished events stay as history.

It reads feeds made by caldav-ics, not every `.ics` file, because it relies on their simple format.

To stop it, delete the `sync` trigger, then delete the calendars it made if you don't want to keep them.

## Security

- `config.json` holds your CalDAV passwords in plain text, readable only by the user who runs the tool. Use an app password
  that you can cancel.
- The login goes only to the server you named, over HTTPS. If that server points to another host, `login` asks you first.
- `settings.ini`, `config.json`, `public/` and `.env` are in `.gitignore`. Keep them out of git.
- Check that you're allowed to copy a work calendar elsewhere before you do it.

## Good to know

- If a feed that had events suddenly comes back empty, the old file is kept until it has stayed empty for about an hour.
- Tasks and reminders aren't published, only events.
- Edits never travel back to the CalDAV server.

## Tests

```bash
.venv/bin/python tests/test_caldav_ics.py
node tests/test_apps_script.js
```

## License

[MIT](LICENSE)
