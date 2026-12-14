# PadelPot

A Telegram group bot for a group of friends who play padel in Berlin. It watches the indoor
courts on Playtomic, posts what is free, asks the group who can play, and once 4 people say
yes it picks one person to book and posts the booking link. Over time it builds heatmaps of
when courts are free and when slots open up.

## What it does

- **Weekly summary (Monday 08:00):** free courts for the next 7 days in your usual times,
  followed by a poll with up to 10 good slots. Vote for every slot that works for you.
- **4 votes = we book:** when 4 people vote for the same slot, the bot checks the court is
  still free, names a booker (whoever has booked least so far) and posts the Playtomic link.
  The booker books, splits the payment in the Playtomic app and taps ✅. With 8 votes and 2
  free courts it organises two courts.
- **Short-notice alerts:** when a court in your usual times opens up in the next 48 hours
  (usually a cancellation), the bot posts a quick "I'm in" poll. At most 3 a day, never at night.
- **Heatmaps:** every scan is stored, so `/heatmap` shows when courts are usually free and
  `/openings` shows when slots open up: which day and hour, how long before play, and at what
  time of day they appear (release times and cancellations).
- **Winter = indoor:** from October to April only indoor doubles courts are offered.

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

## Setup

1. **Create the bot.** In Telegram, message [@BotFather](https://t.me/BotFather), send
   `/newbot`, and copy the token.
2. **Configure.** Copy `.env.example` to `.env` and put the token in `TELEGRAM_BOT_TOKEN`.
   `.env` is gitignored: never commit it.
3. **Check the data (once).** On the machine that will run the bot:
   ```bash
   pip install -r requirements.txt
   python -m padelpot discover        # lists clubs near Berlin with their indoor courts
   python -m padelpot slots --all     # free courts for today and tomorrow
   ```
   Compare a few times with the Playtomic app. If they are off by one hour, set
   `playtomic_slot_timezone: Europe/Berlin` in `config.yaml`.
4. **Add the bot to your group,** send `/chatid` there, and put the id in `TELEGRAM_CHAT_ID`
   in `.env`. Until then the bot only answers `/chatid`; afterwards it ignores every other chat.
5. **Run it** on something that is always on (a small VPS or a Raspberry Pi):
   ```bash
   mkdir -p data        # create it as your user, so the container (not root) can write it
   docker compose up -d --build
   # or without Docker:
   python -m padelpot run
   ```
   The container runs as user id 1000. If `id -u` shows another number, set `PADELPOT_UID` and
   `PADELPOT_GID` in `.env`. The database is stored in `data/` (gitignored). Back it up if you care about the heatmap history.

## Settings

Everything that is not secret is in [`config.yaml`](config.yaml): the search area, indoor
months, your usual playing times per weekday, session lengths (90 then 60 minutes), the
weekly summary time, scan intervals, alert limits and quiet hours.

Clubs are found automatically around Berlin. To skip one, add part of its name to
`search.exclude_name_contains`; to add one outside the radius, add its Playtomic id
(the `<id>` in `app.playtomic.io/tenant/<id>`) to `search.include_tenant_ids`.

## How it uses Playtomic

Playtomic has no official API for players. PadelPot reads the same public availability data
the Playtomic website shows, without logging in, and never books or pays by itself.
It keeps the load small: only clubs near Berlin with courts you would play on, the next 2 days
every 15 minutes and the full week once an hour, with a pause between requests and an honest
user agent. The endpoints are undocumented and can change; parsing lives in
`padelpot/playtomic.py` and is covered by tests.

## Privacy and the public repo

This repository is public. It contains code and public club data only.

- The bot token and chat id live in `.env` (gitignored) or the host's environment.
- Player names and Telegram ids are stored only in `data/padelpot.sqlite` (gitignored).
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

Code map: `playtomic.py` (data source), `store.py` (SQLite, scan diffs, heat counters),
`planner.py` (windows, poll choices, booker rotation), `service.py` (scanning and matching),
`heatmap.py` (charts), `bot.py` (Telegram).
