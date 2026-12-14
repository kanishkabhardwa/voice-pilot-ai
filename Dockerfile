# syntax=docker/dockerfile:1

# ---- frontend build -------------------------------------------------------
FROM node:26-alpine AS frontend
RUN echo "os-refresh 2026-12-14" && apk upgrade --no-cache
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---- runtime --------------------------------------------------------------
FROM python:3.13-alpine
RUN echo "os-refresh 2026-12-14" && apk upgrade --no-cache
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    DATA_DIR=/app/data
WORKDIR /app
RUN apk add --no-cache --virtual .build-deps gcc musl-dev python3-dev libffi-dev
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && apk del .build-deps
COPY backend ./backend
COPY --from=frontend /build/dist ./frontend/dist
RUN addgroup -S app && adduser -S -G app app && mkdir -p /app/data && chown -R app:app /app
USER app
EXPOSE 8000
CMD ["sh", "-c", "exec uvicorn backend.app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
