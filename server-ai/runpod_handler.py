"""
RunPod Serverless burst worker.

server-main sends a RunPod request (no job data in it) whenever a job lands in the
queue while no Kaggle worker has room. Each request claims ONE job from the queue via
/internal/fleet/burst/claim, processes it, and reports via /internal/fleet/complete,
the same flow a Kaggle PULL worker uses. If a Kaggle worker already took the job, the
claim comes back empty and the request ends at once, so RunPod idles down to zero.

Env: FLEET_MANAGER_URL (".../api/v1/internal/fleet"), REGISTRATION_SECRET,
     RUNPOD_CONCURRENCY (jobs per GPU worker, default 2: one on the GPU while the
     other downloads/uploads; the pipeline is thread-safe).
"""
import asyncio
import logging
import os
import sys

import requests
import runpod

sys.path.append(os.path.dirname(os.path.abspath(__file__)))

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | [%(threadName)s] | %(message)s",
    force=True,
)
logger = logging.getLogger("RunPodWorker")

API_URL = os.environ["FLEET_MANAGER_URL"].rstrip("/")
SECRET = os.environ["REGISTRATION_SECRET"]
CONCURRENCY = max(1, int(os.environ.get("RUNPOD_CONCURRENCY", "2")))

# Load models once per worker, at cold start, outside the request path.
from app_ai.service.processing_service import ai_models  # noqa: E402,F401
from app_ai.worker.job_runner import run_job  # noqa: E402

logger.info("Models loaded. RunPod burst worker ready.")


def _claim_job() -> dict | None:
    resp = requests.post(f"{API_URL}/burst/claim",
                         headers={"Authorization": f"Bearer {SECRET}"}, timeout=15)
    resp.raise_for_status()
    return resp.json().get("job")


def _handle(event: dict) -> dict:
    rid = (event.get("input") or {}).get("rid", "?")
    job = _claim_job()
    if not job:
        logger.info(f"[{rid}] Queue empty (already taken by another worker). Nothing to do.")
        return {"status": "empty"}
    ok = run_job(job, API_URL, SECRET, worker_id=None)
    return {"status": "success" if ok else "failed", "job_id": job["job_id"]}


async def handler(event: dict) -> dict:
    # Run in a thread so RunPod can overlap up to CONCURRENCY jobs on one worker.
    return await asyncio.to_thread(_handle, event)


def concurrency_modifier(current_concurrency: int) -> int:
    return CONCURRENCY


if __name__ == "__main__":
    runpod.serverless.start({"handler": handler, "concurrency_modifier": concurrency_modifier})
