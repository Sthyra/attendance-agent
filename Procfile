web: uvicorn agents.dashboard_api.app:app --host 0.0.0.0 --port $PORT
# For one-shot notification runner (invoked by cron, not 24/7):
runner: python -m agents.daily_notification_runner