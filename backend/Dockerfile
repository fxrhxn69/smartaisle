FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /srv

# Install dependencies only (code runs from /srv so migrations/ resolve relative to the source tree).
COPY pyproject.toml ./
RUN mkdir -p app seed && touch app/__init__.py seed/__init__.py \
 && pip install --no-cache-dir . && pip uninstall -y smartaisle-backend \
 && rm -rf app seed

COPY app ./app
COPY seed ./seed
COPY migrations ./migrations

RUN useradd --create-home --uid 10001 appuser
USER appuser
EXPOSE 8000

# Only the reverse proxy can reach this container (not published in compose), so proxy headers are trusted.
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
