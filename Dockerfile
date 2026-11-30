# Stage 1: Build frontend
FROM node:22-slim AS frontend-build
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm test && npm run build

# Stage 2: Production image
FROM python:3.13-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends gosu curl ca-certificates && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY VERSION ./VERSION
COPY backend/ ./backend/
COPY --from=frontend-build /build/dist ./frontend/dist/
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && mkdir -p /library /hosts

LABEL org.opencontainers.image.title="curAItor" \
      org.opencontainers.image.description="AI model library manager and sync tool" \
      org.opencontainers.image.vendor="lludlow" \
      org.opencontainers.image.source="https://github.com/lludlow/curaitor"

ENV PYTHONUNBUFFERED=1
ENV TZ=Etc/UTC
ENV PORT=8487
ENV LOG_LEVEL=INFO
ENV PUID=1000
ENV PGID=1000

EXPOSE 8487

HEALTHCHECK --interval=30s --timeout=10s --retries=3 --start-period=30s \
  CMD curl -f http://localhost:${PORT}/health || exit 1

ENTRYPOINT ["/entrypoint.sh"]
CMD ["sh", "-c", "exec python -m uvicorn backend.app:app --host 0.0.0.0 --port ${PORT}"]
