FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1
WORKDIR /app

# Своё зеркало пакетов: --build-arg PIP_INDEX_URL=… --build-arg PIP_TRUSTED_HOST=…
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_TRUSTED_HOST=pypi.org

COPY requirements.txt .
RUN pip install --no-cache-dir \
    --index-url "$PIP_INDEX_URL" \
    --trusted-host "$PIP_TRUSTED_HOST" \
    -r requirements.txt

COPY . .

# Информативно: порт HTTP-сервера внутри контейнера.
ARG BUTTON_PORT=8081
EXPOSE ${BUTTON_PORT}

# Токены и настройки передаются через .env (compose).
CMD ["python", "main.py"]
