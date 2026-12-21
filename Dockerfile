FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STREAM_CONTROL_HOST=0.0.0.0 \
    STREAM_CONTROL_DATA_DIR=/app/data \
    FORWARDED_ALLOW_IPS=*

WORKDIR /app

COPY pyproject.toml app.py ./
COPY stream_control ./stream_control

RUN python -m pip install --no-cache-dir .

CMD ["python", "app.py"]
