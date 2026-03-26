# Quest mode (`quests/*.yaml`)

Quest mode lets you create **one-off booking requests** as YAML files under `quests/`. The daemon discovers these files automatically and will keep polling until the quest is fulfilled or expires.

## Lifecycle / folders

- **Active**: `quests/*.yaml` (any filename)
- **Fulfilled**: moved to `quests/completed/`
- **Expired**: moved to `quests/expired/`
- **Template**: `quests/example-quest.yaml` is a **template only** and is intentionally **ignored** by the daemon — copy it to create a real quest.

## Quick start

- **Copy the template**:

```bash
cp quests/example-quest.yaml quests/my-quest.yaml
```

- **Edit** `quests/my-quest.yaml` and set restaurants/dates/time window.

## Quest YAML fields

All fields below are supported by the current implementation in `src/quest.py`.

- **`description`** *(string, required)*: Human-readable description shown in logs and notifications.
- **`enabled`** *(bool, optional; default `true`)*: Set to `false` to temporarily disable a quest file without deleting it. Disabled quests are ignored by the daemon.
- **`party_size`** *(int, optional; default `2`)*: Number of guests.
- **`restaurants`** *(list, required)*: Preference-ordered list of restaurants to try.
  - You can specify each restaurant in **one of two ways**:
    - **Catalog reference (recommended)**:
      - **`ref`** *(string, required)*: Restaurant ID from `catalogs/*.yaml`, e.g. `ref: rolf-and-daughters`
      - **`seating_preference`** *(string, optional)*: override the catalog default
    - **Explicit fields**:
      - **`name`** *(string, required)*: Display name.
      - **`url`** *(string, required)*: Full OpenTable restaurant page URL.
      - **`seating_preference`** *(string, optional)*: e.g. `"Bar Seating"`, `"Patio"`.

  Catalog references let you maintain URLs in one place (see `catalogs/nashville.yaml`).
- **`dates`** *(list, required)*: Target dates to search. Supports:
  - **Single ISO date**: `YYYY-MM-DD`
  - **Inclusive range (mapping)**: `{start: YYYY-MM-DD, end: YYYY-MM-DD}`
  - **Inclusive range (2-item list)**: `[YYYY-MM-DD, YYYY-MM-DD]`

  Ranges are expanded automatically at load time. Past dates are ignored each cycle.
- **`time_range`** *(list, required)*: A 2-item list `[start, end]` (inclusive), e.g. `["5:00 PM", "8:00 PM"]`.
  - Accepts 12-hour (`"5:00 PM"`) or 24-hour (`"17:00"`) formats.
- **`poll_interval_minutes`** *(int, optional; default `30`)*: Minutes between checks. Recommended **15–120** to avoid bans.
- **`expires`** *(ISO date string, optional)*: Hard expiry date (`YYYY-MM-DD`). After this date the quest is moved to `quests/expired/`.
- **`notify`** *(bool, optional; default `true`)*: Whether to send notifications when fulfilled/expired.

## Full example (all options)

See the “FULL EXAMPLE” block at the top of:

- `quests/example-quest.yaml`

## Restaurant catalogs (optional, recommended)

Catalog files live under `catalogs/<city>.yaml` and provide stable IDs so your
quests/snipes can reference restaurants without copy/pasting URLs.

Example:

```yaml
restaurants:
  - ref: "rolf-and-daughters"
    seating_preference: "Bar Seating"   # optional override
```

## Quest CLI (optional helper)

The container entrypoint includes a small CLI:

```bash
docker compose run --rm butler quest add --help
docker compose run --rm butler quest list
docker compose run --rm butler quest cancel <quest-name>
```

Note: the `quest add` CLI currently expects **explicit dates**; date ranges are supported in YAML files directly.

To temporarily pause a quest without deleting it, add:

```yaml
enabled: false
```

## Global overrides that also apply to quests

- **Global blackout dates** in `config/global.yaml` (`blackouts:`) apply to quests too — the bot will never book on those dates even if the quest matches.

