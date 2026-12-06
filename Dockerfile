FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .
COPY config.example.yaml ./

# config.yaml, .env and data/ are mounted at runtime (see docker-compose.yml)
ENV GRAPPLELABS_ROOT=/app
CMD ["grapplelabs-ads", "bot"]
