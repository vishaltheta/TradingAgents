FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Berlin \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    ca-certificates \
    curl \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt* /app/
RUN if [ -f /app/requirements.txt ]; then \
      pip install --upgrade pip && pip install -r /app/requirements.txt; \
    else \
      pip install --upgrade pip && pip install \
        duckdb \
        numpy \
        pandas \
        pyarrow \
        pyyaml \
        streamlit; \
    fi

COPY . /app

RUN mkdir -p /app/logs /app/data/universes \
    && chmod +x /app/logs/*.sh 2>/dev/null || true

EXPOSE 8501

CMD ["streamlit", "run", "mission_control.py", "--server.address=0.0.0.0", "--server.port=8501"]
