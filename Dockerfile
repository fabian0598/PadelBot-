FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 TZ=Europe/Berlin
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY padelbot ./padelbot
COPY config.yaml .
# Run as an unprivileged user; data/ is the only place it writes.
RUN useradd --uid 1000 --create-home padelbot && mkdir -p /app/data && chown padelbot /app/data
USER padelbot
VOLUME ["/app/data"]
CMD ["python", "-m", "padelbot", "run"]
