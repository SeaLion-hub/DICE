import json
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone
from typing import Optional, Tuple

import redis
from dotenv import load_dotenv

from crawler_apify import run as run_crawler

load_dotenv(encoding="utf-8")

REDIS_URL = os.getenv("REDIS_URL")
QUEUE_NAME = os.getenv("QUEUE_NAME", "apify:dataset:jobs")
QUEUE_TIMEOUT = int(os.getenv("QUEUE_WORKER_TIMEOUT", "30"))
RETRY_SLEEP = int(os.getenv("QUEUE_WORKER_RETRY_SLEEP", "5"))
MAX_JOB_RETRIES = int(os.getenv("QUEUE_WORKER_MAX_RETRIES", "3"))
CRAWL_LAST_SUCCESS_TTL_DAYS = int(os.getenv("CRAWL_LAST_SUCCESS_TTL_DAYS", "7"))


logger = logging.getLogger("redis-worker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

_running = True


def _handle_signal(signum, frame):
    global _running
    logger.info("Received signal %s. Shutting down worker.", signum)
    _running = False


def _parse_job(payload: str) -> Optional[dict]:
    try:
        job = json.loads(payload)
        if not isinstance(job, dict):
            raise ValueError("Job payload is not a JSON object")
        return job
    except Exception as exc:
        logger.error("Failed to parse job payload: %s | payload=%s", exc, payload[:200])
        return None


def _process_job(
    job: dict,
    redis_client_instance: Optional[redis.Redis],
    queue_name: str,
):
    dataset_id = job.get("dataset_id")
    actor_task_id = job.get("actor_task_id") or job.get("task_id")
    run_id = job.get("run_id")
    finished_at = job.get("finished_at")
    retry_count = job.get("retry_count", 0)

    logger.info(
        "Processing job | dataset_id=%s actor_task_id=%s run_id=%s finished_at=%s retry_count=%s",
        dataset_id,
        actor_task_id,
        run_id,
        finished_at,
        retry_count,
    )

    try:
        run_crawler(
            job_dataset_id=dataset_id,
            job_task_id=actor_task_id,
            job_run_id=run_id,
            job_finished_at=finished_at,
        )
        if redis_client_instance and actor_task_id:
            key = f"crawl:last_success:{actor_task_id}"
            ttl_sec = CRAWL_LAST_SUCCESS_TTL_DAYS * 24 * 3600
            value = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                redis_client_instance.setex(key, ttl_sec, value)
            except Exception as e:
                logger.warning("Failed to set crawl last_success key %s: %s", key, e)
    except Exception:
        logger.exception(
            "crawl_failed dataset_id=%s actor_task_id=%s run_id=%s",
            dataset_id,
            actor_task_id,
            run_id,
        )
        if retry_count < MAX_JOB_RETRIES and redis_client_instance:
            new_job = {**job, "retry_count": retry_count + 1}
            try:
                redis_client_instance.rpush(queue_name, json.dumps(new_job))
                logger.info(
                    "requeued job dataset_id=%s actor_task_id=%s retry_count=%s",
                    dataset_id,
                    actor_task_id,
                    retry_count + 1,
                )
            except Exception as e:
                logger.error("Failed to requeue job: %s", e)


def main():
    global _running

    if not REDIS_URL:
        logger.critical("REDIS_URL is not configured. Worker cannot start.")
        sys.exit(1)

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    redis_client: Optional[redis.Redis] = None

    while _running:
        if redis_client is None:
            try:
                redis_client = redis.from_url(REDIS_URL, decode_responses=True)
                redis_client.ping()
                logger.info("Connected to Redis at %s", REDIS_URL)
            except Exception as exc:
                logger.error("Failed to connect to Redis: %s", exc)
                redis_client = None
                time.sleep(RETRY_SLEEP)
                continue

        try:
            item: Optional[Tuple[str, str]] = redis_client.blpop(QUEUE_NAME, timeout=QUEUE_TIMEOUT)
        except Exception as exc:
            logger.error("Redis BLPOP failed: %s", exc)
            redis_client = None
            time.sleep(RETRY_SLEEP)
            continue

        if not item:
            continue

        _, payload = item
        job = _parse_job(payload)
        if not job:
            continue

        _process_job(job, redis_client, QUEUE_NAME)

    logger.info("Worker stopped.")


if __name__ == "__main__":
    main()

