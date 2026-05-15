FROM python:3.12-slim

WORKDIR /app

# Install dependencies first (layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source (exclude dev artifacts via .dockerignore)
COPY src/ ./src/

# Default entrypoint: dashboard API (24/7 web server)
# Use `docker run <image> python -m agents.daily_notification_runner` for runner-only
ENV PYTHONPATH=/app/src
ENV PYTHONUNBUFFERED=1

EXPOSE 8000

# Default: FastAPI dashboard (runs 24/7)
CMD ["uvicorn", "agents.dashboard_api.app:app", "--host", "0.0.0.0", "--port", "8000"]