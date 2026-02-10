.PHONY: build up down test logs status restart

# Build the Docker image
build:
	docker compose build butler

# Start the daemon in the foreground
up:
	docker compose up --build butler

# Stop the daemon
down:
	docker compose down

# Run unit tests inside Docker
test:
	docker compose run --rm --build --entrypoint python butler \
		-m unittest discover -s tests -p 'test_*.py'

# Tail live logs from the systemd service
logs:
	journalctl --user -u restaurant-butler.service -f

# Show systemd service status
status:
	systemctl --user status restaurant-butler.service

# Restart the systemd service
restart:
	systemctl --user restart restaurant-butler.service
