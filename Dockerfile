FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080 \
    HOST=0.0.0.0 \
    DATA_DIR=/tmp/blog_writer_data \
    PUBLISHED_DIR=/tmp/blog_writer_data/published

WORKDIR /srv/app

# Create a dedicated non-root runtime user
RUN groupadd --system appuser && useradd --system --gid appuser --home /srv/app appuser

COPY pyproject.toml README.md ./
COPY app ./app

RUN pip install --no-cache-dir ".[gcp]" && \
    mkdir -p /tmp/blog_writer_data/published && \
    chown -R appuser:appuser /srv/app /tmp/blog_writer_data

USER appuser

EXPOSE 8080

# Cloud Run expects the container to listen on $PORT on 0.0.0.0.
# IAM authentication is enforced at the Cloud Run service boundary (see deployment/terraform/cloud_run.tf).
CMD ["sh", "-c", "exec adk api_server --host ${HOST} --port ${PORT} /srv/app"]
