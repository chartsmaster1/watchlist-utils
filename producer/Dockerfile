# Charts-data producer image for the Cloud Run Job.
# Build context is this producer/ directory:
#   docker build -t charts-data-producer producer/
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    WORK_DIR=/tmp/producer-work

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY scripts/ scripts/
COPY extra_symbols.txt .

# Ephemeral work dir holds previous + new snapshot (~9 GB today);
# Cloud Run counts /tmp against instance memory unless an ephemeral
# disk volume is attached — size the job accordingly (see README).
RUN useradd --create-home producer && mkdir -p /tmp/producer-work \
    && chown -R producer:producer /app /tmp/producer-work
USER producer

ENTRYPOINT ["python", "scripts/run_producer.py"]
