FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 TZ=Europe/Berlin
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY padelpot ./padelpot
COPY config.yaml .
# Run as an unprivileged user; data/ is the only place it writes.
RUN useradd --uid 1000 --create-home padelpot && mkdir -p /app/data && chown padelpot /app/data
USER padelpot
VOLUME ["/app/data"]
CMD ["python", "-m", "padelpot", "run"]
