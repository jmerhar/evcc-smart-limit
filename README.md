# evcc-smart-limit

[![CI](https://github.com/jmerhar/evcc-smart-limit/actions/workflows/ci.yml/badge.svg)](https://github.com/jmerhar/evcc-smart-limit/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/jmerhar/evcc-smart-limit/branch/main/graph/badge.svg)](https://app.codecov.io/gh/jmerhar/evcc-smart-limit)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A small companion for [evcc](https://evcc.io) that charges your car in the cheapest hours of the
week, without a charging plan.

It sets one thing in evcc: a charging point's **price limit** (evcc's *Cheap Grid Charging*, used
in **Smart** mode). Every 15 minutes it works out how much charging the car needs, looks at the
past week's prices and evcc's forecast, and sets the limit so the car charges only in the cheapest
hours of that week. While the car is away it keeps the limit at what a plug-in now would get, so
evcc's price chart shows whether, and when, plugging in would charge. You keep using evcc as
before; solar charging, plans and the minimum charge level work as usual.

Optionally, it also sends you a notification while the car is unplugged when cheap hours are
coming, so you know when to plug in. See [Plug-in reminders](#plug-in-reminders).

**It's for you if** you have a dynamic electricity tariff in evcc, your car reports its charge
level to evcc, and you don't charge to a schedule: you plug in when it suits you and want the car
charged cheaply by the time it's needed again.

**It's not for you if** you need the car charged by a fixed time (use evcc's charging plans), or
evcc doesn't know your car's charge level.

## How it decides

- **How many hours the car needs.** From the car's charge level, its charge limit (evcc's, or the
  one set in the car if lower), its battery and the charging power. A 40 kWh top-up at 11 kW is
  about 4 hours.
- **Which hours are cheap.** It takes the last 7 days of prices that evcc stored, plus evcc's
  forecast, and sets the limit to the price that only the car's number of cheapest hours stayed
  at or below. So the car charges in roughly the week's cheapest hours, and an emptier car, which
  needs more hours, accepts a little more.
- **Optionally, urgency.** After prices rise, last week's cheap hours keep the limit low for days.
  With [urgency](#urgency) an emptying car stops waiting for them and accepts this week's prices.

It checks evcc every minute, so it also reacts within a minute when a car is plugged in or
unplugged, or the limit in evcc changes.

Each decision is one line in the log, for example:

```
write: new limit | limit 0.21874 | charge level 60% (24.0 kWh to go) | cheapest 2.4 h of 190 h | next slot at or below it 2026-11-16T03:15+01:00 (0.21512)
```

With [urgency](#urgency) and a nearly empty car, the line names the target and when its hours must
come by instead, for example `cheapest 2.2 h before 2026-12-04T11:02+01:00 to reach 24%, urgency
100%`.

## When it leaves the limit alone

- The charging point isn't in **Smart** mode, or a charging plan is active. While the car is
  unplugged, this is the mode the next plug-in would charge in.
- **You changed the price limit yourself** in evcc: it stops touching it until you remove the limit
  (**Remove limit**, or switching it off) or unplug the car, and takes over again within a minute,
  or, after an unplug, once evcc has read the car's charge level again. A limit you set while the
  car is unplugged lasts until the car has been plugged in and unplugged again, so it covers the
  next charge; reminders wait for it too.
- The car is unplugged and evcc doesn't know its charge level (see [What evcc
  needs](#plug-in-reminders)); the last limit then stays in evcc.
- The car's charge level is unknown. While the car stays plugged in, it keeps using the last
  known one for up to 6 hours.
- evcc's optimizer controls the charging point, or evcc charges by a planner tariff that isn't
  the grid price.
- The charging point is a heat pump or another heating device (not supported).

When it steps aside, the last limit it set stays in evcc.

## Requirements

- evcc 0.317 or newer, with a dynamic grid tariff.
- A car whose charge level evcc knows (a vehicle integration), and its battery capacity set in
  evcc (or `CAPACITY_KWH`).
- Docker, on any machine that can reach evcc (amd64 or arm64, such as a Raspberry Pi).

If evcc has stored less than a week of prices, the tool compares with fewer days at first, as
little as today and tomorrow, and the week fills up over the following days.

## Installing

### 1. Add the service

If evcc runs with Docker Compose, add this to the same compose file:

```yaml
services:
  evcc-smart-limit:
    image: ghcr.io/jmerhar/evcc-smart-limit:0.6
    restart: unless-stopped
    environment:
      EVCC_URL: http://evcc:7070   # evcc's service name and port
      TZ: Europe/Amsterdam         # your time zone, for the log
      DRY_RUN: "true"              # only log for now
    volumes:
      - smart-limit-data:/data

volumes:
  smart-limit-data:
```

[`docker-compose.yml`](docker-compose.yml) is the same with a few hardening options, and works on
its own.

Where evcc runs decides `EVCC_URL`:

| evcc runs | `EVCC_URL` |
|---|---|
| in the same compose file | `http://evcc:7070` (evcc's service name) |
| in another compose project on the same host | `http://evcc:7070`, after joining evcc's network: `networks: [evcc_default]` on this service and `evcc_default: {external: true}` under `networks:` (`docker network ls` shows its name) |
| directly on the host, or with `network_mode: host` | `http://host.docker.internal:7070`, with `extra_hosts: ["host.docker.internal:host-gateway"]` on this service |
| on another machine, or as a Home Assistant add-on | `http://<its address>:7070`; run this container on any Docker host that can reach it |

An API key is not needed: evcc doesn't require one for what this tool reads and writes. If your
evcc or a proxy in front of it does, create one under **Configuration → API Key** and pass it as
`EVCC_API_KEY` (or as a file with `EVCC_API_KEY_FILE`).

### 2. Check the log

```sh
docker compose up -d evcc-smart-limit
docker compose logs -f evcc-smart-limit
```

It starts with `controlling charging point 1 at http://evcc:7070 (dry run: nothing is written)`
and logs a decision every 15 minutes, and straight away when a car is plugged in or the limit in
evcc changes. In a dry run, decisions that would change evcc start with `dry run,`. After the first
decision `docker ps` shows the container as healthy. If something looks wrong, see
[Troubleshooting](#troubleshooting).

### 3. Let it set the limit

When the decisions look sensible, remove `DRY_RUN` (or set it to `"false"`) and run
`docker compose up -d evcc-smart-limit` again. You can watch the limit change in evcc, in the
charging point's settings under **Cheap Grid Charging**.

Then, if you like: [urgency](#urgency), so an emptying car accepts dearer prices, and
[plug-in reminders](#plug-in-reminders).

### Several charging points

Run one container per charging point, each with its own `LOADPOINT` and its own data volume.

## Settings

All settings are environment variables. Most installations only need the first group.

**Essential**

| Variable | Default | What it does |
|---|---|---|
| `EVCC_URL` | `http://evcc:7070` | Where this container reaches evcc (see the table above). |
| `TZ` | `UTC` | Your time zone, for the log and for reminder times. |
| `DRY_RUN` | `false` | `true` logs the decisions without changing evcc. Plug-in reminders are still sent, marked as dry run. |
| `LOADPOINT` | `1` | Which charging point, counted from 1 in the order evcc's main page shows them. |

**Often used**

| Variable | Default | What it does |
|---|---|---|
| `URGENCY_START`, `URGENCY_FLOOR` | off | Turn on [urgency](#urgency), e.g. `50` and `20`. Set both or neither. |
| `FACTOR` | `1` | How eager it is. Higher lets more hours through: `2` lets twice the needed hours through, so the car charges sooner and fuller at slightly higher prices. Raise it if the car is often less full than you'd like. |
| `CHARGE_POWER_KW` | from evcc | The car's real charging power. Set it if the car charges slower than evcc expects, e.g. a car that charges on one phase. |
| `CAPACITY_KWH` | from evcc | The car's usable battery capacity, if evcc doesn't know it. |
| `REMINDERS_URL` | none | Where [plug-in reminders](#plug-in-reminders) are sent, as an [Apprise](https://github.com/caronc/apprise/wiki) URL, e.g. `ntfy://ntfy.sh/your-topic`. Reminders are off unless set. Or `REMINDERS_URL_FILE`. |

**Advanced**

| Variable | Default | What it does |
|---|---|---|
| `WINDOW_DAYS` | `7` | Days of past prices it compares with. Longer is pickier and slower to follow a price trend. |
| `MIN_HOURS` | `1` | The fewest hours it asks for. Higher lets a nearly full car top up at slightly dearer prices. |
| `URGENCY_LOOKAHEAD_HOURS` | `12` | With urgency on, how far after the plug-in an urgent charge looks for its cheapest hours. Shorter charges sooner; longer can wait for cheaper hours further off. |
| `HEARTBEAT_URL` | none | A push monitor (e.g. Uptime Kuma or healthchecks.io), called every few minutes while it reaches evcc. Give the monitor 30 minutes before it alerts. Or `HEARTBEAT_URL_FILE`. |
| `EVCC_API_KEY` | none | evcc's API key, only for an evcc that requires one. Or `EVCC_API_KEY_FILE`. |
| `LOG_LEVEL` | `INFO` | `DEBUG` for more detail. |
| `REMINDERS_MIN_CHARGE_PERCENT` | `5` | The smallest energy to the charge limit that is worth a reminder, as a percentage of the battery. |
| `REMINDERS_EVENING_TIME` | `18:00` | When a reminder for a block that starts before noon is due, on the evening before. |
| `REMINDERS_LEAD_HOURS` | `3` | How long before a block that starts at or after noon its reminder is due. |
| `REMINDERS_QUIET_START`, `REMINDERS_QUIET_END` | `22:00`, `07:00` | Times of day when no reminder is due. |
| `REMINDERS_MAX_PER_DAY` | `2` | The most reminders sent per local day. |
| `REMINDERS_AUTO_MUTE_DAYS` | `3` | Reminders stop when they have gone unanswered this many days, until the car is plugged in again. `0` never stops them. |

### Urgency

Without urgency the tool waits for prices like last week's cheapest. That works well while prices
are steady, but after prices rise those cheap hours keep the limit low for up to a week, and the
car can run quite low while it waits.

Urgency adds two charge levels:

- **`URGENCY_START`**, e.g. `50`: above it nothing changes. Below it, the tool becomes less picky,
  a little at first and more as the car empties.
- **`URGENCY_FLOOR`**, e.g. `20`: below it the car is charged back up to it whatever the price.

With 50 and 20, a car at 45% still waits for the week's cheap hours, at 35% it takes about the
cheapest sixth of the week, at 25% most of it, and below 20% anything. Choose the start where you'd
begin to care, and the floor where the car has to charge whatever it costs.

Below the start, the car still waits for the cheapest hours it can get soon. After
you plug in, the tool looks at the next `URGENCY_LOOKAHEAD_HOURS` (12) of the forecast and picks the
cheapest hours in it. The car charges in those, as far as they stay affordable for the level it
reaches: at least to the floor, and at most to the start. A car plugged in at 2% in the evening
charges in the night's cheapest hours, for example up to 24%, and then waits for cheaper hours as
usual.

- The 12 hours count from the plug-in. If you plug in in answer to a
  [reminder](#plug-in-reminders), the car charges within the hours that reminder named.
- After the 12 hours, without a forecast for them, or when the tool didn't see the plug-in (it
  started with the car already connected), a car below the floor charges straight away.
- The plan assumes the car charges at the power the tool expects; set `CHARGE_POWER_KW` if it
  charges slower. If you need the car sooner, switch the charging point to Fast.

### Plug-in reminders

With `REMINDERS_URL` set, the tool sends you a notification while the car is unplugged when cheap
hours are coming, so you can plug in for them. Any notification service Apprise supports works,
such as ntfy, Telegram or email. For example:

> Cheap charging hours tonight from 02:00. Plug in before then. Car at 48%, expected to charge to
> about 64% (target 80%). Average price €0.21/kWh.

**What evcc needs.** evcc must keep reading the car's charge level while it is unplugged, which it
does only for the charging point's **default vehicle** with the charge level's **poll mode
"always"** (both in the charging point's settings; a poll interval of an hour is enough). Without
that, the log shows `reminder plan: skip: charge level unknown`.

**What a reminder is about.** A *block*: the hours the car would charge in if it were plugged in
now, with cheap hours up to an hour apart counted as one block. Reminders are sent only when the
next plug-in would charge in Smart mode, which with a default vehicle is its mode; switching the
charging point to Off stops them. Without a default vehicle, the mode just before the car was
unplugged counts, so reminders start after the first plug-in once the tool is running.

**When.** Times are in `TZ`. The tool checks every 15 minutes, so a reminder can come up to 15
minutes late.

- A block starting before noon: on the evening before, at `REMINDERS_EVENING_TIME`.
- A block starting at or after noon: `REMINDERS_LEAD_HOURS` before it starts.
- A block that has already started: at once, telling you to plug in now. A block under way gets
  this at most once a day.
- Never in the quiet hours. A reminder due then waits for their end, if its block hasn't ended.

**How often.** A reminder is *outstanding* until you plug in or its block starts (for a block
already under way, for `REMINDERS_LEAD_HOURS`), and no other reminder is sent meanwhile. If you plug
in for a late evening block, the car also charges in the night's block after it; if you don't, the
night's block gets its own reminder once the first has started, unless the quiet hours or the
daily limit stop it. Each block is announced once, even
as its start and end move with the charge level and the prices. At most `REMINDERS_MAX_PER_DAY`
reminders go out in a local day; a block over that limit is not announced later.

**When you're away.** A reminder is *missed* when its outstanding time ends with the car still
unplugged. Once reminders have gone unanswered for `REMINDERS_AUTO_MUTE_DAYS` (3) since the first
miss, they stop until you plug in at your charger; a plug-in at a public charger doesn't count. If
sending fails, the tool tries again at its next check, while the block is still worth charging in.

**Trying it out.** With `DRY_RUN: "true"` reminders are still sent, saying that the car won't charge
because of this tool, and the `reminder plan:` lines in the log show what the reminders are waiting
for. The figures in a message are forecasts, so it says "expected".

## Day to day

- **To take over yourself**, change the price limit in evcc, plugged in or not. The tool leaves it
  alone until you remove the limit or unplug the car after that charge; then it takes over again
  within a minute. A charging plan or another mode also takes precedence while active.
- **To stop it setting a limit at all**, switch the charging point to another mode, set `DRY_RUN:
  "true"`, or stop the container. To stop only the reminders, remove `REMINDERS_URL`. Removing the
  limit is not enough: that hands control back, and it sets a new one within a minute.
- **evcc's minimum charge level** still works: below it evcc charges at full power at any price, up
  to that level, and then hands back to the price limit. As a safety net for when this tool isn't
  running, set it below `URGENCY_FLOOR`. If your car's charge level is often unknown to evcc, leave
  it at 0%: evcc then charges that share of the battery on every plug-in, whatever the price.
  `HEARTBEAT_URL` is the other way to notice the tool has stopped.

## Updating and removing

- **Update:** `docker compose pull evcc-smart-limit && docker compose up -d evcc-smart-limit`.
  The `0.6` tag follows fixes; a new feature release (0.7) needs the tag changed. Read the
  [changelog](CHANGELOG.md) before changing it: a feature release can change what the tool does.
- **Remove:** `docker compose rm -sf evcc-smart-limit`, then delete the service from the compose
  file and `docker volume rm` its volume. The last limit it set stays in evcc: remove it in the
  charging point's settings under **Cheap Grid Charging**.

## Troubleshooting

| Log line | What it means |
|---|---|
| `evcc: GET /api/state: ConnectError` | It can't reach evcc: check `EVCC_URL` and the network (see [Installing](#1-add-the-service)). |
| `evcc: GET /api/history/tariffs: HTTP 404` | evcc is older than 0.317. |
| `evcc: … HTTP 401` | evcc (or a proxy) requires an API key: set `EVCC_API_KEY`. |
| `evcc: evcc has no charging point N` | `LOADPOINT` names a charging point evcc doesn't have. |
| `invalid settings: …` | A setting is wrong, and the service doesn't start; the lines after it say which (for example only one of `URGENCY_START` and `URGENCY_FLOOR` set, or `REMINDERS_EVENING_TIME` in the quiet hours). |
| `cannot write to /data` | The data volume isn't writable by the container's user (uid 1000). Use a named volume as above, or `chown 1000:1000` the directory you mount. |
| `skip: mode is …, not smart` | Switch the charging point to **Smart**. |
| `skip: charge level unknown` | evcc doesn't know the car's charge level. |
| `skip: battery capacity unknown; set CAPACITY_KWH` | Set the capacity in evcc's vehicle settings, or `CAPACITY_KWH`. |
| `skip: limit changed by hand …; paused …` | You changed the limit. Remove it in evcc (or unplug the car after the charge) to hand control back. |
| `skip: vehicle not connected, and no plug-in has been seen yet` | Without a default vehicle, evcc shows Off while the car is away; the tool sets a limit again after the first plug-in once it is running. |
| `skip: evcc charges by a planner tariff …` | evcc's planner tariff isn't the grid price (e.g. a CO₂ tariff), so a price limit would mean something else. Not supported. |
| `skip: evcc's optimizer controls this charging point` | evcc's optimizer sets the limit itself. |
| `reminders muted: none answered for N days …` | Not an error. Reminders stopped after going unanswered for `REMINDERS_AUTO_MUTE_DAYS`, and resume when the car is plugged in at your charger. |
| `reminder plan: …` | Not an error. What the reminders are doing while the car is unplugged (waiting, skipping and why, or sending), logged when it changes. |
| `reminder plan: skip: no plug-in has been seen yet` | Without a default vehicle, reminders start after the first plug-in once the tool is running. |
| `reminder times are in UTC; set TZ …` | `TZ` isn't set, so reminder times are in UTC. |
| `reminder not sent; trying again at the next check` | The notification service refused the message or can't be reached. Check `REMINDERS_URL` and that the service is up. |
| `reminder could not be sent` | The notification service failed with an error; the traceback says which. It is tried again at the next check. |
| `reminder took over 60s to send and may still arrive` | The notification service is slow. The reminder counts as sent, so it isn't repeated if it does arrive late. |
| `REMINDERS_URL is not a URL Apprise can send to` | At start: Apprise does not recognise the URL, so no reminder will arrive. Check it against [Apprise's URL formats](https://github.com/caronc/apprise/wiki). |
| `reminder not sent: the memory file cannot be saved …` | The data volume is full or not writable. Nothing is sent until the tool can record the reminder, so it can't repeat one. |
| `block from … not announced: the day's reminders are used up` | Not an error. `REMINDERS_MAX_PER_DAY` reminders went out today, so this block is passed over. |
| `… no forecast slot at or below it` | Not an error: no price in the forecast is low enough yet, so the car waits. If it waits too long after a price rise, turn on urgency. |

To see a single decision without waiting or changing anything:

```sh
docker compose run --rm evcc-smart-limit once
```

## Testing your settings against past prices

`backtest` replays evcc's stored prices with a record of your car's charge levels and compares the
result with charging as soon as the car is plugged in. It needs `CAPACITY_KWH` and
`CHARGE_POWER_KW`, and a CSV with columns `time` (e.g.
`2026-11-15T12:00:00+01:00`) and `soc` (the charge level in %), and optionally `connected` (1 or
0); evcc's InfluxDB export (`vehicleSoc`) is one source. Then:

```sh
docker compose run --rm -v "$PWD/levels.csv:/levels.csv:ro" \
  -e CAPACITY_KWH=77 -e CHARGE_POWER_KW=11 evcc-smart-limit \
  backtest --from 2026-11-01T00:00:00 --to 2026-11-15T00:00:00 --soc /levels.csv --limit-soc 80
```

It prints the energy, cost, average price and lowest and final charge level of both strategies.
Other settings such as `FACTOR` and urgency apply as in the running service, so you can compare
them.

## Tested setups

Verified in regular use:

- evcc 0.319.x;
- a Kia EV9 (99.8 kWh) through evcc's Kia EU Data Act (Pleos) integration, as the charging point's
  default vehicle with poll mode "always", reporting its charge level and limit;
- a Zaptec Go 2 wallbox through a user-defined charger, three-phase at 11 kW;
- Frank Energie's dynamic tariff, which publishes 15-minute prices.

The amd64 image runs in that setup. The arm64 image is built but has not been run anywhere yet.
Plug-in reminders are not yet verified in regular use.

Reports from other setups are welcome: open an issue from the
[setup report form](https://github.com/jmerhar/evcc-smart-limit/issues/new/choose).

## Limitations

- It looks back a week, so it follows a lasting change in prices with some delay; urgency covers
  the case where that matters.
- One charging point per container; heating devices are not supported.
- It doesn't manage Fast charging: while a charging point is in Fast mode, it steps aside.
- Plug-in reminders rely on the forecast being right. They don't know whether you will plug in, or
  whether you can reach the charger.

## Development

```sh
make install   # virtualenv with the test tools
make check     # lint and the test suite with coverage, as CI runs them
make simulate  # the service over the whole price history in the fixtures (several minutes)
```

The tests also run the service over a few weeks of Frank Energie's published prices, kept in
`backend/tests/fixtures/`, with a car left plugged in and one plugged in only when reminded;
`make simulate` runs them over the whole history there.

## Licence

MIT
