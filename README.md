<p align="center">
  <img src="docs/img/banner.svg" alt="PadelBot: find a free padel court in Berlin, ask the group, book it once four friends say yes" width="100%">
</p>

<p align="center">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-1F4E7A?style=flat-square&logo=python&logoColor=white">
  <img alt="Telegram bot" src="https://img.shields.io/badge/chat-Telegram-2AABEE?style=flat-square&logo=telegram&logoColor=white">
  <img alt="SQLite" src="https://img.shields.io/badge/storage-SQLite-0B1F3A?style=flat-square&logo=sqlite&logoColor=white">
  <img alt="Docker" src="https://img.shields.io/badge/run-Docker-1F4E7A?style=flat-square&logo=docker&logoColor=white">
  <img alt="Secrets scanned with gitleaks" src="https://img.shields.io/badge/secrets-gitleaks-D7F205?style=flat-square&labelColor=0B1F3A">
</p>

**PadelBot** is a Telegram bot for a group of friends who play padel in Berlin. It watches the
indoor courts on Playtomic, tells the group what is free, asks who can play, and as soon as four
people say yes it names one person to book and hands them the link. Every scan is kept, so over
time it also shows *when* courts are usually free and *when* new slots appear.

---

## What it does

<img src="docs/img/what-it-does.svg" alt="Four jobs: Find, Decide, Book, Learn" width="100%">

PadelBot does four jobs. Each one has its own part of the code and none overlaps with another.

| | Job | What happens | Where |
| --- | --- | --- | --- |
| 🔎 | **Find** | Scans indoor doubles courts around Berlin: the next 2 days every 15 minutes (that is where cancellations show up), the full week once an hour. From October to April only indoor courts count. | `playtomic.py`, `service.py` |
| 🗳️ | **Decide** | Every Monday at 08:00 it posts the free courts in your usual times plus a poll with up to 10 good slots. When a court in your times opens up in the next 48 hours, it posts a quick 🔥 "I'm in" poll (at most 3 a day, never at night). | `planner.py`, `bot.py` |
| 🎾 | **Book** | When 4 people vote for the same slot, it re-checks that the court is still free, names a booker (whoever has booked least) and posts the Playtomic link. The booker books, splits the payment in the app and taps ✅. A reminder follows 3 hours before play. | `service.py`, `bot.py` |
| 📈 | **Learn** | Stores every scan. `/heatmap` shows when courts are usually free, `/openings` shows when slots open up: which day and hour, how long before play, and at what time of day. | `store.py`, `heatmap.py` |

## What it looks like in the group

<table>
<tr>
<td width="46%" valign="top">
<img src="docs/img/chat-demo.svg" alt="Example Telegram chat: weekly summary, poll, booking message with buttons and a short-notice alert" width="100%">
</td>
<td valign="top">

**1. Monday summary.** The free courts of the week, only in the times the group likes to play.

**2. The poll.** Vote for every slot that works for you. Votes are not anonymous, so everyone
sees who is in.

**3. "We have 4!"** The moment a slot reaches four votes, the bot checks the court once more
and names the booker. Buttons under the message:

- ✅ **Booked**: the booker is done; a reminder is scheduled.
- ❌ **Gone**: someone else was faster.
- 🔁 **Other booker**: hand it to the next person in line.

Only the four players of that slot can press them.

**4. 🔥 Short-notice alert.** A court in your usual times just opened up, usually a
cancellation. Two answers: *I'm in* or *Can't*.

<sub>Example only: club and player names are made up.</sub>

</td>
</tr>
</table>

## From free court to booked game

<img src="docs/img/booking-flow.svg" alt="Poll, 4 votes, re-check, booker, booked, reminder" width="100%">

PadelBot never books or pays by itself. It does the tedious part (finding, asking, counting,
choosing who books) and leaves the one tap that costs money to a person. With 8 votes and
2 free courts it organises two courts.

## More features

- **Booking deadline:** the named booker gets a reminder after 30 minutes. After 60 minutes
  the job moves to the next player; when everyone had a turn, anyone of the 4 can book. Offers
  that nobody confirmed run out an hour before the game; if someone did book after all, they
  tap *✅ I booked it* on the expired offer.
- **Drop-outs:** every game has a 🙋 *Can't make it* button. The bot frees the spot, names the
  others who voted for that slot and posts an *I'm in* button; the first to tap gets the spot.
- **Calendar invite:** when a game is booked, the bot posts an `.ics` file to add to any calendar.
- **Payment check:** 30 minutes after the game the bot posts what each player owes the booker,
  with *I paid* buttons, and one reminder a day later. *Split in Playtomic* closes it. `/owed`
  lists what is still open.
- **Release-time alerts (beta):** the bot learns when each club releases a new day (for example
  "14 days ahead, around 00:05") and posts a silent heads-up just before, then what the new day
  has in your times. It needs 3 observed releases per club; `/releases` shows what it has learnt.
- **Settings from the chat:** group admins can change playing times and switches without
  touching the server (see the admin commands). Changes are stored in the database and survive restarts.
- **Health alerts:** with `ADMIN_CHAT_ID` set, the admin gets a private message when Playtomic
  stops answering for an hour or returns no free slots for 6 hours (its format may have changed),
  and again when it works again.
- **Summer mode (beta):** outside the indoor months, outdoor-only slots show the rain chance
  (Open-Meteo, free, no key), rainy ones are left out of polls and alerts, and a booked outdoor
  game gets a warning with free indoor alternatives when rain is likely.

## Heatmaps

<img src="docs/img/heatmap-example.png" alt="Example heatmap: share of checks with a free court per weekday and start hour" width="100%">

<sub>Made with the bot's own chart code from **example data**. Your real chart fills up after a few days of scanning.</sub>

- **`/heatmap [club]`**: per weekday and start hour, how often at least one court was free.
  Green is easy, red is hard. The caption names the easiest and hardest slots in your usual times.
- **`/openings [club]`**: when slots that were taken became free again, how long before play
  that happened, and at what time of day the bot spotted it. Useful to learn release times and
  when cancellations tend to come in.

## Commands

| Command | What it does |
| --- | --- |
| `/slots [today\|tomorrow\|mon..sun]` | Free courts in your usual times |
| `/slots all [day]` | All free courts, any time |
| `/week` | Summary of the week plus a poll, right now |
| `/heatmap [club]` | When courts are usually free (checks up to 3 days ahead) |
| `/openings [club]` | When slots open up |
| `/clubs` | Clubs the bot watches |
| `/stats` | How much data the bot has collected |
| `/chatid` | Shows the chat id (needed once for setup) |
| `/releases` | When each club releases new days (beta) |
| `/owed` | Payments that are still open |
| `/settings` | Current settings |

Admin commands (group admins, or the user in `ADMIN_CHAT_ID`):

| Command | What it does |
| --- | --- |
| `/settimes weekdays 18:00-22:30` | Playing times. Days: `mon`, `sat,sun`, `weekdays`, `weekend`, `all`. Times: `9-12,18:00-22:30` or `off` |
| `/set alerts on\|off` | Short-notice alerts (also `releases`, `payments`, `weather`) |
| `/set summary mon 08:00` | When the weekly summary is posted |
| `/pause`, `/resume` | No polls or alerts for a while (data collection goes on) |
| `/resetsettings` | Back to `config.yaml` |
| `/health` | Is scanning working? |

## Setup

1. **Create the bot.** In Telegram, message [@BotFather](https://t.me/BotFather), send
   `/newbot`, and copy the token.
2. **Configure.** Copy `.env.example` to `.env` and put the token in `TELEGRAM_BOT_TOKEN`.
   `.env` is gitignored: never commit it.
3. **Check the data (once).** On the machine that will run the bot:
   ```bash
   pip install -r requirements.txt
   python -m padelbot discover        # lists clubs near Berlin with their indoor courts
   python -m padelbot slots --all     # free courts for today and tomorrow
   ```
   Compare a few times with the Playtomic app. If they are off by one hour, set
   `playtomic_slot_timezone: Europe/Berlin` in `config.yaml`.
4. **Add the bot to your group,** send `/chatid` there, and put the id in `TELEGRAM_CHAT_ID`
   in `.env`. Until then the bot only answers `/chatid`; afterwards it ignores every other chat.
5. **Optional: admin alerts.** Open a private chat with your bot, press *Start*, send `/chatid`,
   and put that number in `ADMIN_CHAT_ID` in `.env`. You then get a private message when
   scanning breaks, and can change settings from anywhere.
6. **Run it** on something that is always on (a small VPS or a Raspberry Pi):
   ```bash
   mkdir -p data        # create it as your user, so the container (not root) can write it
   docker compose up -d --build
   # or without Docker:
   python -m padelbot run
   ```
   The container runs as user id 1000. If `id -u` shows another number, set `PADELBOT_UID` and
   `PADELBOT_GID` in `.env`. The database is stored in `data/` (gitignored). Back it up if you care about the heatmap history.

### Upgrading from PadelPot

The project was called PadelPot before. If you already run it:

- Stop the old container first with `docker compose down`, then pull and run `docker compose up -d --build --remove-orphans`.
  The Compose service is now called `padelbot`, so an old `padelpot` container would otherwise keep polling with the same token.
- `data/padelpot.sqlite` is renamed to `data/padelbot.sqlite` on the next start, so the heatmap history is kept.
- Rename `PADELPOT_*` in `.env` to `PADELBOT_*`. The old `PADELPOT_DB` and `PADELPOT_CONFIG` still work;
  `PADELPOT_UID`/`PADELPOT_GID` do not, because Docker Compose reads only the new names.
- Commands are now `python -m padelbot ...`.

## Settings

Everything that is not secret is in [`config.yaml`](config.yaml):

| Setting | Default |
| --- | --- |
| Search area | 30 km around Berlin centre, clubs found automatically |
| Indoor-only months | October to April |
| Usual playing times | Mon–Thu 18:00–22:30, Fri 17:00–22:30, Sat 09:00–20:00, Sun 09:00–21:00 |
| Session lengths | 90 minutes, then 60 |
| Weekly summary | Monday 08:00, 7 days ahead, up to 10 poll options |
| Short-notice alerts | within 48 h, at least 3 h ahead, max 3 a day |
| Quiet hours | 23:00–08:00 |
| Reminder | 3 h before play |
| Booking deadline | reminder after 30 min, next booker after 60 min |
| Payment check | 30 min after the game, reminder a day later |

`config.yaml` also holds the scan intervals, release alerts, health alerts and summer mode.
Settings changed with the admin commands override `config.yaml` until `/resetsettings`.

To skip a club, add part of its name to `search.exclude_name_contains`. To add one outside the
radius, add its Playtomic id (the `<id>` in `app.playtomic.io/tenant/<id>`) to `search.include_tenant_ids`.

## How it is built

<img src="docs/img/architecture.svg" alt="Architecture: Playtomic to playtomic.py, service.py, store.py, planner.py, heatmap.py and bot.py to the Telegram group" width="100%">

| File | Role |
| --- | --- |
| `playtomic.py` | Data source: finds clubs, reads availability, parses slots |
| `service.py` | Scanning, re-checks, spotting slots that opened up, matching votes to offers |
| `store.py` | SQLite: slots, scan diffs, heat counters, polls, votes, offers, bookings |
| `planner.py` | Playing windows, poll choices, fair booker rotation, message text |
| `heatmap.py` | The two charts, rendered with matplotlib |
| `bot.py` | Telegram: commands, scheduled jobs, polls, buttons, reminders |
| `features.py` | Booking deadline, drop-outs, payments, calendar, release alerts, chat settings, health, rain |
| `releases.py` | Learns when each club releases new days |
| `weather.py` | Rain forecast from Open-Meteo |
| `calendar.py` | `.ics` calendar invites |

## How it uses Playtomic

Playtomic has no official API for players. PadelBot reads the same public availability data
the Playtomic website shows, without logging in, and never books or pays by itself.
For the release-time alerts it asks for one more day per club each scan (the day after the
last bookable one) and, once a day, checks how far ahead each club can be booked.
It keeps the load small: only clubs near Berlin with courts you would play on, the next 2 days
every 15 minutes and the full week once an hour, with a pause between requests and an honest
user agent. The endpoints are undocumented and can change; parsing lives in
`padelbot/playtomic.py` and is covered by tests.

## Privacy and the public repo

This repository is public. It contains code and public club data only.

- The bot token and chat id live in `.env` (gitignored) or the host's environment.
- Player names and Telegram ids are stored only in `data/padelbot.sqlite` (gitignored).
  Deleting `data/` wipes everything.
- The HTTP client log level is set to WARNING because Telegram request URLs contain the token.
- CI runs [gitleaks](https://github.com/gitleaks/gitleaks) on every push, and
  `.pre-commit-config.yaml` runs it before each commit (`pip install pre-commit && pre-commit install`).
  Also turn on secret scanning and push protection under the repository's
  Settings > Code security.

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest -q
```

The pictures in this README live in [`docs/img/`](docs/img). The diagrams are hand-written SVG,
and the heatmap is rendered by `padelbot/heatmap.py` from example data.

<p align="center"><sub>Made for a group of friends who would rather play than refresh the booking app. 🎾</sub></p>
