FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 TZ=Europe/Berlin
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY padelpot ./padelpot
COPY config.yaml .
VOLUME ["/app/data"]
CMD ["python", "-m", "padelpot", "run"]
