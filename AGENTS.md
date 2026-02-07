# AGENTS.md

This repository is maintained with help from automated agents. Follow these rules whenever you make changes.

This program is a daemon that runs a docker container as a persistent systemd service. It works around the clock to search for and book restaurant reservations for it's user, which are configured either via quests/ or via config/config.yaml by the user. 

## Core principles
- **Small, safe changes**: prefer incremental edits over large refactors.
- **Deterministic behavior**: avoid flaky logic (timing-dependent UI, random sleeps without retries/backoff).
- **Fail loudly, recover gracefully**: surface actionable errors, but keep the watchdog/service running when possible.
- **No breaking surprises**: preserve existing CLI/config behavior unless explicitly changing it.

## Development workflow
- **Read before writing**: scan relevant modules and existing patterns before adding new ones.
- **One change per commit**: keep commits focused and easy to revert.
- **Prefer clarity over cleverness**: readable code beats “smart” code.
- **Retain Plans**: Always keep updated plans and implementation records with context details for yourself stored in docs/ each time you do something important so that you can have a good understanding of what you've done and why in the future when we have to restart context or our computer for any reason, and want to resume our work.

## Testing & Maintenance

- **Keep README updated**: Always maintain a README.md in the root of the repo that contains the latest commands for managing the service or user-configuration, as well as a section explaining step-by-step how to set up and provision restaurant butler system from scratch (for new users). Always keep it up to to date when anything related changes.
- **Perform tests via Docker**: When doing testing during development, remember to always first ensure that the systemd service is not running on the development host, so that you don't conflict with it while using docker compose up/down to test changes to your docker image.