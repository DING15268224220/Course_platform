FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Asia/Shanghai
WORKDIR /app/backend
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources && apt-get update && apt-get install -y --no-install-recommends postgresql-client-15 tzdata && rm -rf /var/lib/apt/lists/*
COPY backend/requirements*.txt ./
RUN pip install --no-cache-dir -r requirements-cluster.txt
COPY backend/*.py ./
COPY backend/core/*.py ./core/
COPY frontend /app/frontend
RUN mkdir /data && chown 10001:10001 /data
USER 10001:10001
CMD ["waitress-serve", "--listen=0.0.0.0:8080", "--threads=10", "--max-request-body-size=210763776", "app:app"]
