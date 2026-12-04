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

# The code stays owned by root: the running user can read it, not change it.
COPY . .
# At runtime the app writes only STATIC_ROOT (collectstatic in the entrypoint)
# and MEDIA_ROOT, by default /usr/src/static and /usr/src/media. They belong to
# UID 1000 and group 0 with the same permissions for both, because some
# platforms (OpenShift, Kubernetes with a restricted security context) run the
# container as an arbitrary UID in group 0. A DJANGO_STATIC_ROOT or
# DJANGO_MEDIA_ROOT elsewhere must be made writable the same way (or mounted).
RUN mkdir -p /usr/src/static /usr/src/media \
    && chown -R 1000:root /usr/src/static /usr/src/media \
    && chmod -R g=u /usr/src/static /usr/src/media
USER 1000

EXPOSE 8000

# Compose overrides this with `command:`; Kubernetes Deployments rely on it.
CMD ["gunicorn", "drt_core.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3", "--worker-tmp-dir", "/dev/shm", "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-"]
