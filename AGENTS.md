# AGENTS.md

This repository is maintained with help from automated agents. Follow these rules whenever you make changes.

This program is a daemon that runs a docker container as a persistent systemd service. It works around the clock to search for and book restaurant reservations for it's user using OpenTable, which are configured either via `quests/*.yaml` (quest mode) or via `config/sniper.yaml` + `config/global.yaml` (snipe mode + global settings). Read the comments in those files (and `quests/README.md`) to understand the different modes of operation.

The user's OpenTable account login credentials are stored locally in the untracked file .env, and are required for the system to operate. Verification codes required for logging into an OpenTable account, or occassionally validating the account during the booking process, are available to the system via the user-configured SMTP_EMAIL (also in .env), which the system accesses using SMTP_PASSWORD which is an app password for accessing the gmail. Therefore, emails received from OpenTable to the users OPENTABLE_EMAIL shall always be forwarded to the SMTP_EMAIL for the system to access. You should always ensure that these values are set and available to you before attempting any booking.

## Core principles
- **Small, safe changes**: prefer incremental edits over large refactors.
- **Deterministic behavior**: avoid flaky logic (timing-dependent UI, random sleeps without retries/backoff).
- **Fail loudly, recover gracefully**: surface actionable errors, but keep the watchdog/service running when possible.
- **No breaking surprises**: preserve existing CLI/config behavior unless explicitly changing it.
- **No unused or dead code**: If code is no longer being used or has been otherwise replaced, don't keep the dead code hanging around. Always maintain a clean robust codebase.

## Development workflow
- **Read before writing**: scan relevant modules and existing patterns before adding new ones.
- **One change per commit**: keep commits focused and easy to revert.
- **Prefer clarity over cleverness**: readable code beats “smart” code.
- **Retain Plans**: Always keep updated plans and implementation records with context details for yourself stored in docs/ each time you do something important so that you can have a good understanding of what you've done and why in the future when we have to restart context or our computer for any reason, and want to resume our work.

## Testing & Maintenance

- **Keep README updated**: Always maintain a README.md in the root of the repo that contains the latest commands for managing the service or user-configuration, as well as a section explaining step-by-step how to set up and provision restaurant butler system from scratch (for new users). Always keep it up to to date when anything related changes.
- **Always maintain example-quest.yaml**: If new user-configurable options for quests are introduced, always update your example-quest.yaml file to reflect this.
- **Never execute the example quest**: `quests/example-quest.yaml` is a template file and must always be ignored by the daemon and CLI.
- **Create unit tests for core functionality**: Always create unit tests that exercise new or modified existing core functionality, and ensure all tests pass end-to-end.
- **Perform tests via Docker**: When doing testing during development, remember to always first ensure that the systemd service is not running on the development host, so that you don't conflict with it while using docker compose up/down to test changes to your docker image.