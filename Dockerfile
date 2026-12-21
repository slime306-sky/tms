FROM python:3.12-slim

ARG GH_TOKEN=""
WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY . .

RUN set -e; \
    if [ -n "${GH_TOKEN}" ]; then \
      git config --global url."https://x-access-token:${GH_TOKEN}@github.com/".insteadOf "https://github.com/"; \
    fi; \
    pip install --no-cache-dir ".[server]"; \
    if [ -n "${GH_TOKEN}" ]; then \
      git config --global --unset-all url."https://x-access-token:${GH_TOKEN}@github.com/".insteadOf || true; \
    fi

EXPOSE 8000
CMD ["sh", "-c", "uvicorn os_tms.main:app --host 0.0.0.0 --port 8000 --root-path \"${ROOT_PATH:-}\""]
