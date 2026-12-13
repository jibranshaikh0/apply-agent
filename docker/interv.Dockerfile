# Intervention service: queue, push, dashboard, viewer. No worker here.
FROM python:3.12-slim

WORKDIR /app
# openssh-client: notifications are `ssh $HERMES_SSH hermes send ...`
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir fastapi==0.168.0 uvicorn==0.56.0

COPY src/interv/ src/interv/
COPY docker/interv-entrypoint.sh /usr/local/bin/interv-entrypoint
RUN useradd --create-home app && mkdir -p /data && chown -R app:app /app /data
USER app

# uvicorn imports `interv.api`, so the package dir must be on the path
ENV INTERV_DB=/data/interv.db PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"

ENTRYPOINT ["interv-entrypoint"]
CMD ["uvicorn", "interv.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080"]
