FROM python:3.12-slim

WORKDIR /usr/src

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        libpq-dev \
        netcat-traditional \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh \
    && chmod +x /usr/local/bin/entrypoint.sh
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]

COPY --chown=1000:root . .
# Some platforms (OpenShift, Kubernetes with a restricted security context) run
# the container as an arbitrary UID in group 0. The entrypoint writes
# collectstatic output under /usr/src at startup, so group 0 needs the same
# permissions as the owner. Harmless where the container runs as 1000.
RUN mkdir -p /usr/src/static /usr/src/media \
    && chown -R 1000:root /usr/src \
    && chmod -R g=u /usr/src
USER 1000

EXPOSE 8000

# Compose overrides this with `command:`; Kubernetes Deployments rely on it.
CMD ["gunicorn", "drt_core.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3", "--worker-tmp-dir", "/dev/shm", "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-"]
