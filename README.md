# Restaurant Butler

Automated OpenTable reservation daemon -- snipes advance-release slots at midnight and fulfills ad-hoc booking quests around the clock.

Runs in Docker as a long-lived **systemd user service**. Handles login, OTP verification, availability polling, booking, and email notifications -- fully unattended.

## Features

- **Snipe mode** -- targets restaurants that release reservations on a fixed advance window (e.g. 42 days out). Fires at midnight to grab newly opened slots.
- **Quest mode** -- ad-hoc booking requests defined in simple YAML files. Polls for availability on a configurable interval until a match is found and booked.
- **Restaurant catalogs** -- maintain a `catalogs/<city>.yaml` file of your favorite restaurants and reference them by short ID across quests and snipes.
- **Automated OTP handling** -- reads OpenTable one-time verification codes via IMAP so the daemon can log in and verify bookings without manual intervention.
- **Email notifications** -- sends booking confirmations and failure alerts via Gmail SMTP.
- **Booking constraints** -- per-restaurant caps (max per week / month, minimum days between) prevent over-booking.
- **Global blackout dates** -- block all bookings during vacations or other do-not-book windows.
- **Garbage collection** -- automatic cleanup of old screenshots, logs, and database history to prevent disk fill.
- **Quest CLI** -- manage quests from the command line (`quest add`, `quest list`, `quest cancel`).

## How It Works

```
                        ┌──────────────────────────────┐
                        │     Restaurant Butler         │
                        │         (daemon)              │
                        ├───────────┬──────────────────┤
                        │ Snipe Mode│   Quest Mode     │
                        │ (midnight)│   (polling)      │
                        └─────┬─────┴────────┬─────────┘
                              │              │
                              ▼              ▼
                     ┌────────────────────────────────┐
                     │   Playwright (headless Firefox) │
                     │   ─ OpenTable login (OTP/IMAP)  │
                     │   ─ Availability search         │
                     │   ─ Booking + confirmation      │
                     └────────────┬───────────────────┘
                                  │
                    ┌─────────────┼─────────────┐
                    ▼             ▼              ▼
              ┌──────────┐ ┌──────────┐  ┌─────────────┐
              │ SQLite DB│ │  Email   │  │ Screenshots │
              │ (state)  │ │ (notify) │  │  (debug)    │
              └──────────┘ └──────────┘  └─────────────┘
```

The daemon runs inside a Docker container. **Snipe mode** fires at midnight to target the newly opened date on restaurants with fixed advance-release windows. **Quest mode** polls on a configurable interval (e.g. every 5 minutes) to find any availability matching your criteria. Both modes use Playwright with headless Firefox to automate the full OpenTable booking flow, including passwordless OTP login via IMAP.

## Quick Examples

**Quest** -- find a dinner reservation for 2 at any of three restaurants, any evening next week:

```yaml
description: "Dinner for 2, any evening next week"
party_size: 2
restaurants:
  - ref: "rolf-and-daughters"
    enabled: true
    seating_preference: "Bar Seating"
  - ref: "urban-grub"
  - ref: "the-optimist"
dates:
  - [2026-04-06, 2026-04-12]
time_range: ["5:00 PM", "8:30 PM"]
poll_interval_minutes: 5
expires: 2026-04-13
notify: true
```

**Snipe** -- at midnight, grab the newly opened slot 6 weeks out at a hard-to-book restaurant:

```yaml
restaurants:
  - ref: "your-restaurant-id"
    enabled: true
    advance_days: 42
    time_preferences: ["5:30 PM", "7:00 PM", "8:30 PM"]
    day_preferences: ["thursday", "friday", "saturday"]
    party_size: 2
    max_per_week: 1
    max_per_month: 2
    min_days_between: 5
    requires_credit_card: true
```

## Prerequisites

- Docker + Docker Compose (`docker compose ...`)
- A working OpenTable account
- A Gmail account + **Gmail App Password** for the bot to:
  - send notification emails (SMTP)
  - read forwarded OpenTable verification-code emails (IMAP)

## Setup

### 1. Clone

```bash
git clone https://github.com/schuler/restaurant-butler.git
cd restaurant-butler
```

### 2. Create `.env`

Copy the example and fill in your credentials:

```bash
cp .env.example .env
# Edit .env with your values
```

Minimum required variables:

| Variable | Description |
|---|---|
| `OPENTABLE_EMAIL` | Your OpenTable login email |
| `SMTP_EMAIL` | Gmail address used by the bot (SMTP + IMAP) |
| `SMTP_PASSWORD` | Gmail App Password for `SMTP_EMAIL` |
| `NOTIFICATION_EMAIL` | Where to receive booking notifications |

See `.env.example` for the full list of optional variables (IMAP overrides, credit card, phone).

### 3. Configure email forwarding (OTP codes)

OpenTable uses passwordless login via emailed one-time codes. The bot reads these codes via IMAP.

1. Set up a Gmail forwarding rule: **`OPENTABLE_EMAIL` -> `SMTP_EMAIL`**
2. Enable IMAP access on the `SMTP_EMAIL` mailbox
3. Create a Gmail App Password for `SMTP_EMAIL` (this becomes `SMTP_PASSWORD`)

### 4. Configure restaurants / quests

- Edit `config/sniper.yaml` to add snipe-mode restaurants
- Edit `config/global.yaml` for global settings (notifications, blackouts, retention)
- Optionally maintain restaurant catalogs in `catalogs/<city>.yaml` and reference them by `ref:` ID
- Add quest YAML files under `quests/` (copy `quests/example-quest.yaml` as a starting point)

Full quest YAML schema is documented in `quests/README.md`.

Both quest files and individual snipe restaurant entries support an optional
`enabled: false` flag so you can temporarily disable them without deleting them.

### 5. (Recommended) Configure retention

The daemon writes debug screenshots and daily log files. Configure cleanup thresholds in the `retention:` block of `config/global.yaml` to prevent disk fill. Sensible defaults are included.

## Usage

### Run locally (foreground)

```bash
docker compose up --build butler
```

Stop with:

```bash
docker compose down
```

### Install as a systemd user service (recommended)

1. Edit `systemd/restaurant-butler.service` and set `WorkingDirectory=` to the absolute path of this repo.

2. Run the installer:

```bash
./systemd/install.sh
```

3. Useful commands:

```bash
systemctl --user status restaurant-butler.service
systemctl --user restart restaurant-butler.service
journalctl --user -u restaurant-butler.service -f
```

4. To keep the service running after logout:

```bash
loginctl enable-linger $(whoami)
```

### Quest CLI

Manage quests from the command line:

```bash
docker compose run --rm butler quest add --help
docker compose run --rm butler quest list
docker compose run --rm butler quest cancel <quest-name>
```

> `example-quest` is reserved for the template file and is always ignored by the daemon.

### Global blackout dates

Configure **blackout dates** in `config/global.yaml` to prevent bookings during vacations or other windows:

```yaml
blackouts:
  - 2026-12-24
  - start: 2026-12-31
    end: 2027-01-02
```

Blackouts are **inclusive** and support individual dates, date ranges, and list-style ranges.

## Testing

Unit tests run inside Docker to match the runtime environment:

```bash
# Stop the systemd service first (if running) to avoid container conflicts
systemctl --user stop restaurant-butler.service

# Run tests
docker compose run --rm --build --entrypoint python butler -m unittest discover -s tests -p 'test_*.py'
```

## Project Structure

```
restaurant-butler/
├── src/                    # Python source code
│   ├── main.py             # Daemon entry point & orchestration
│   ├── config.py           # Configuration loading
│   ├── quest.py            # Quest data model & parsing
│   ├── quest_cli.py        # Quest management CLI
│   ├── quest_scanner.py    # Quest availability scanning
│   ├── scheduler.py        # Job scheduling logic
│   ├── state.py            # SQLite state management
│   ├── catalogs.py         # Restaurant catalog loading
│   ├── imap_otp.py         # IMAP OTP code retrieval
│   ├── maintenance.py      # Garbage collection
│   ├── notifications.py    # Email notifications
│   └── opentable/          # OpenTable browser automation
│       ├── auth.py         # Authentication & login
│       ├── booking.py      # Booking flow
│       ├── browser.py      # Playwright browser management
│       └── reservations.py # Reservation scraping
├── config/                 # YAML configuration
│   ├── global.yaml         # Global settings (notifications, blackouts, retention)
│   └── sniper.yaml         # Snipe-mode restaurant entries
├── catalogs/               # Restaurant catalog files
├── quests/                 # Quest YAML files (user-managed, gitignored)
│   ├── example-quest.yaml  # Template / reference
│   └── README.md           # Quest YAML schema documentation
├── tests/                  # Unit tests
├── systemd/                # Systemd service files & installer
├── Dockerfile
├── docker-compose.yml
└── .env.example            # Environment variable template
```

## License

[MIT](LICENSE)
