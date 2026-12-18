FROM node:22-bookworm-slim AS frontend
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 CBU_DATA_DIR=/data CBU_STATIC_DIR=/app/static
WORKDIR /app
RUN tar --version && tar --help | grep -q -- --acls && tar --help | grep -q -- --xattrs
COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY backend/cbu ./cbu
COPY --from=frontend /build/dist ./static
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/api/health',timeout=3)" || exit 1
CMD ["uvicorn","cbu.main:app","--host","0.0.0.0","--port","8090","--no-proxy-headers"]
