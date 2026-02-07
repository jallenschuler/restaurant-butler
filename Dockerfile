FROM mcr.microsoft.com/playwright/python:v1.49.1-noble

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ src/
COPY tests/ tests/
COPY config/ config/
COPY catalogs/ catalogs/

# Create directories for runtime data (volumes mount over these)
RUN mkdir -p data logs quests/completed quests/expired

# Install Firefox browser (bypasses Cloudflare better than Chromium)
RUN playwright install firefox

ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["python", "-m", "src.main"]
