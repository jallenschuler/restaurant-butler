# restaurant-butler

Restaurant Butler is a long-running daemon that runs in Docker and continuously searches for (and can book) OpenTable reservations based on either:

- `config/sniper.yaml` + `config/global.yaml` (restaurant “snipe” mode + global settings)
- `quests/*.yaml` (quest mode — ad-hoc booking requests)

It’s designed to run 24/7 as a **systemd user service**.

## Prerequisites

- Docker + Docker Compose (`docker compose ...`)
- A working OpenTable account (`OPENTABLE_EMAIL`)
- A Gmail account + **Gmail App Password** for the bot to:
  - send notification emails (SMTP)
  - read forwarded OpenTable verification-code emails (IMAP)

## Setup

1. **Clone**

```bash
git clone <your-repo-url>
cd restaurant-butler
```

2. **Create `.env`**

Create an untracked `.env` file in the repo root (Docker Compose reads it via `env_file: .env`).

Tip: you can start from the tracked `.env.example`, but note that OpenTable is passwordless (so `OPENTABLE_PASSWORD` is not used) and OTP retrieval is typically done by forwarding OpenTable emails to the `SMTP_EMAIL` inbox (see below).

Minimum variables:

- `OPENTABLE_EMAIL`: your OpenTable login email
- `SMTP_EMAIL`: the Gmail inbox the bot will use
- `SMTP_PASSWORD`: Gmail App Password for `SMTP_EMAIL`
- `NOTIFICATION_EMAIL`: where you want notifications sent

Optional overrides:

- `IMAP_HOST`, `IMAP_USER`, `IMAP_PASSWORD`: only if the OTP-reading IMAP inbox is different from `SMTP_EMAIL` (defaults are described in `config/global.yaml`)

3. **Configure email forwarding (OTP codes)**

OpenTable is passwordless and sends one-time codes by email. The bot reads those codes via IMAP.

- Configure Gmail to forward OpenTable emails from **`OPENTABLE_EMAIL` → `SMTP_EMAIL`**
- Ensure IMAP access is enabled for the **`SMTP_EMAIL`** mailbox and you’ve created an App Password (`SMTP_PASSWORD`)

4. **Configure restaurants / quests**

- Edit `config/sniper.yaml` (snipe restaurants) and `config/global.yaml` (global settings)
- (Optional) Maintain restaurant catalogs under `catalogs/<city>.yaml` and reference them via `ref:` in quests/snipes to avoid copy/pasting URLs.
- Or add quests under `quests/` (see examples in the config file, or run the quest CLI).
  - `quests/example-quest.yaml` is a **template** and is **ignored by the daemon** — copy it to a new filename for a real quest.

## Run locally (foreground)

```bash
docker compose up --build butler
```

Stop:

```bash
docker compose down
```

## Install as a systemd user service (recommended)

From the repo root:

```bash
./systemd/install.sh
```

Useful commands:

```bash
systemctl --user status restaurant-butler.service
systemctl --user restart restaurant-butler.service
journalctl --user -u restaurant-butler.service -f
```

To keep it running after logout:

```bash
loginctl enable-linger $(whoami)
```

## Quest CLI

The container entrypoint supports a quest management CLI:

```bash
docker compose run --rm butler quest add --help
docker compose run --rm butler quest list
docker compose run --rm butler quest cancel <quest-name>
```

Note: `example-quest` is reserved for the template file and is ignored by the daemon.

Quest YAML format + options are documented in `quests/README.md` (and `quests/example-quest.yaml`).

## Global blackout dates (vacations / do-not-book windows)

You can configure **global blackout dates** in `config/global.yaml` so the butler will **never book** reservations on those days — even if they match a restaurant’s snipe criteria or a quest’s date window.

Example:

```yaml
blackouts:
  - 2026-03-08
  - start: 2026-03-09
    end: 2026-03-14
```

Blackouts are **inclusive** and support multiple individual days and/or ranges.

## Testing

Unit tests are run via Python `unittest` **inside Docker** (so dependencies match the runtime image).

If the systemd service is running, stop it first so you don’t run two containers against the same mounted `data/` and `logs/`:

```bash
systemctl --user stop restaurant-butler.service
```

Run tests:

```bash
docker compose run --rm --build --entrypoint python butler -m unittest discover -s tests -p 'test_*.py'
```
