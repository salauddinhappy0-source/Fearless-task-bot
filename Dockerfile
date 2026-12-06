# PR Social Task Bot — Railway Dockerfile
# Telegram bot + worker API only. No browser here — the browser work runs
# on the user's own PC (see ../pc-worker).
FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

CMD ["python", "bot.py"]
