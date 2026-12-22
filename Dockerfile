FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TWIGGY_DB=/app/data/twiggy.sqlite3 \
    TWIGGY_MCP_URL=http://127.0.0.1:8000/mcp

WORKDIR /app
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock \
    && useradd --no-log-init --uid 10001 --create-home twiggy \
    && install -d -o twiggy -g twiggy /app/data
COPY twiggy twiggy
USER twiggy
EXPOSE 8000
CMD ["sh", "-c", "python -m twiggy.db --if-needed && exec python -m uvicorn twiggy.app:app --host 0.0.0.0 --port 8000"]
