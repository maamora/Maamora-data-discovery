"""
Airflow DAG: supplier_pipeline

Mirrors what `run_all.py` does — same stages, same code, just orchestrated
by Airflow so we get retries, per-task logs, an execution history and the
ability to trigger or backfill from the UI.

The two collect stages (b2bmap, kerix) fan out in parallel — they write to
disjoint natural keys (b2bmap_url vs external_url) and rely on
ON CONFLICT DO NOTHING, so concurrent inserts are safe.

Project code is on PYTHONPATH via the airflow image (Dockerfile copies
./ into /opt/airflow/project). DATABASE_URL is passed via the compose
environment so all tasks talk to the same suppliers Postgres.
"""

from datetime import datetime, timedelta

from airflow import DAG
from airflow.operators.python import PythonOperator

import collect
import contact_info_collect
import dedup
import enrich
import export
import kerix_collect
import price_signal
import rank


# Kept out of the DAG default_args so the lambdas below don't accidentally
# close over a stale value at parse time.
KERIX_LIMIT = 1950
COLLECT_PAGES = 3


def _collect_b2bmap():
    collect.save(collect.scrape(pages=COLLECT_PAGES, include_categories=True))


def _collect_kerix():
    kerix_collect.save(kerix_collect.scrape(limit=KERIX_LIMIT))


default_args = {
    "owner": "maamora",
    "retries": 1,
    "retry_delay": timedelta(minutes=5),
    "email_on_failure": False,
    "email_on_retry": False,
}


with DAG(
    dag_id="supplier_pipeline",
    description="Discover, enrich, dedup and rank Morocco B2B suppliers.",
    default_args=default_args,
    # Manual trigger by default — this pipeline hits real websites and
    # takes 1–2 h at full volume, we don't want it running on a cron
    # without someone deciding to. Flip to e.g. '@weekly' if desired.
    schedule=None,
    start_date=datetime(2026, 7, 1),
    catchup=False,
    max_active_runs=1,
    tags=["scraping", "suppliers", "b2bmap", "kerix"],
) as dag:

    t_collect_b2bmap = PythonOperator(
        task_id="collect_b2bmap",
        python_callable=_collect_b2bmap,
        execution_timeout=timedelta(minutes=15),
    )

    t_collect_kerix = PythonOperator(
        task_id="collect_kerix",
        python_callable=_collect_kerix,
        execution_timeout=timedelta(minutes=60),
    )

    t_price_signal = PythonOperator(
        task_id="price_signal",
        python_callable=price_signal.main,
        execution_timeout=timedelta(minutes=5),
    )

    t_contact_info = PythonOperator(
        task_id="contact_info",
        python_callable=contact_info_collect.main,
        execution_timeout=timedelta(minutes=20),
    )

    t_enrich = PythonOperator(
        task_id="enrich",
        python_callable=enrich.main,
        execution_timeout=timedelta(minutes=120),
    )

    t_dedup = PythonOperator(
        task_id="dedup",
        python_callable=dedup.main,
        execution_timeout=timedelta(minutes=5),
    )

    t_rank = PythonOperator(
        task_id="rank",
        python_callable=rank.main,
        execution_timeout=timedelta(minutes=5),
    )

    t_export = PythonOperator(
        task_id="export",
        python_callable=export.main,
        execution_timeout=timedelta(minutes=5),
    )

    [t_collect_b2bmap, t_collect_kerix] >> t_price_signal
    t_price_signal >> t_contact_info >> t_enrich >> t_dedup >> t_rank >> t_export
