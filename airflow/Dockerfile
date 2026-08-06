# Airflow image with Playwright + our pipeline code baked in.
# Base image already has scheduler + webserver + a supported Python.
FROM apache/airflow:2.10.4-python3.12

# --- system deps for headless Chromium (matches playwright's own list) ---
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
        libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
        libxkbcommon0 libatspi2.0-0 libxcomposite1 libxdamage1 libxfixes3 \
        libxrandr2 libgbm1 libpango-1.0-0 libcairo2 libasound2 \
        libwayland-client0 libx11-xcb1 libxshmfence1 fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

# --- pip deps + Chromium browser binary (as airflow user) ---
USER airflow
COPY --chown=airflow:root requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && playwright install chromium

# --- project code, importable from any DAG via PYTHONPATH ---
# We copy only the pipeline .py modules, NOT tests/, docs/, data/, etc.
# The DAGs themselves live in ./airflow/dags and are mounted at runtime.
COPY --chown=airflow:root collect.py contact_info_collect.py enrich.py \
     kerix_collect.py price_signal.py dedup.py rank.py export.py \
     db.py run_all.py \
     /opt/airflow/project/
ENV PYTHONPATH=/opt/airflow/project
