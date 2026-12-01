FROM docker.io/library/python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLASK_APP=src.app:create_app

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY config.yaml ./
COPY src/ ./src/

EXPOSE 5001

CMD ["python", "-m", "flask", "--app", "src.app:create_app", "run", "--host", "0.0.0.0", "--port", "5001"]
