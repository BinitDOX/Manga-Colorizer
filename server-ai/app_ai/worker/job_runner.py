"""
Runs one queued job end to end. Shared by the Kaggle PULL worker and the RunPod burst handler.

Flow: download input (signed GCS URL) -> AI pipeline -> upload result (signed PUT URL)
-> report to the fleet manager's /complete endpoint, which wakes the waiting request.
"""
import asyncio
import logging

import requests

logger = logging.getLogger("JobRunner")


def run_job(job_data: dict, api_url: str, secret: str, worker_id: int | None) -> bool:
    """Processes a single job. Returns True on success. Never raises."""
    # Imported lazily so importing this module doesn't load the models.
    from app_ai.service.processing_service import process_image, ProcessingOptions

    job_id = job_data["job_id"]
    headers = {"Authorization": f"Bearer {secret}"}
    rid = f"JOB-{job_id[:8]}"
    logger.info(f"Starting job {job_id}")

    def report(payload: dict):
        payload = {"job_id": job_id, **payload}
        if worker_id is not None:
            payload["worker_id"] = worker_id
        requests.post(f"{api_url}/complete", json=payload, headers=headers, timeout=15)

    try:
        logger.info(f"[{rid}] Downloading image from GCS...")
        img_resp = requests.get(job_data["input_url"], timeout=45)
        img_resp.raise_for_status()

        logger.info(f"[{rid}] Executing AI pipeline...")
        result_bytes, width, height = asyncio.run(
            process_image(img_resp.content, ProcessingOptions(**job_data["options"]), rid)
        )

        logger.info(f"[{rid}] Uploading result to GCS...")
        upload_resp = requests.put(
            job_data["upload_url"],
            data=result_bytes,
            headers={"Content-Type": "image/png"},
            timeout=90
        )
        upload_resp.raise_for_status()

        report({
            "status": "success",
            "meta": {"width": width, "height": height,
                     "upscale_applied": job_data["options"].get("apply_upscale", False)}
        })
        logger.info(f"[{rid}] DONE: job {job_id} finalized.")
        return True

    except Exception as e:
        logger.error(f"[{rid}] FAILED: job {job_id} | Error: {e}")
        try:
            report({"status": "failed", "error": str(e)})
        except Exception as report_err:
            logger.error(f"[{rid}] Could not report failure: {report_err}")
        return False
