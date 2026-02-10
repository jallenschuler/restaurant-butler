# AGENTS.md

This repository is maintained with help from automated coding agents. These rules apply to both human and AI contributors.

## Project context

Restaurant Butler is a Docker-based daemon that automates OpenTable reservations. It supports two modes:

- **Snipe mode** (`config/sniper.yaml` + `config/global.yaml`) -- midnight booking at advance-release restaurants.
- **Quest mode** (`quests/*.yaml`) -- polling-based ad-hoc booking requests.

Credentials live in `.env` (gitignored). See `README.md` for full setup instructions.

## Core principles

- **Small, safe changes** -- prefer incremental edits over large refactors.
- **Deterministic behavior** -- avoid flaky logic (timing-dependent UI, random sleeps without retries/backoff).
- **Fail loudly, recover gracefully** -- surface actionable errors, but keep the daemon running when possible.
- **No breaking surprises** -- preserve existing CLI/config behavior unless explicitly changing it.
- **No unused or dead code** -- remove obsolete code; keep the codebase clean.

## Development workflow

- **Read before writing** -- scan relevant modules and existing patterns before adding new ones.
- **One change per commit** -- keep commits focused and easy to revert.
- **Prefer clarity over cleverness** -- readable code beats "smart" code.

## Testing & maintenance

- **Keep README updated** -- the README is the primary user-facing document. Update it when CLI, config, or setup steps change.
- **Maintain example-quest.yaml** -- update the template when new quest options are introduced.
- **Never execute the example quest** -- `quests/example-quest.yaml` is a template and must always be ignored by the daemon.
- **Write unit tests** -- exercise new or modified core functionality; ensure all tests pass.
- **Test via Docker** -- stop the systemd service before running `docker compose` locally to avoid container conflicts.
