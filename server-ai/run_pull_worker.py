import time
import requests
import os
import sys
import logging
import threading
import random
from concurrent.futures import ThreadPoolExecutor

sys.path.append(os.getcwd())

# The AI models load on first import of processing_service, which happens inside
# main() after we report BOOTING, so an import/model failure is reported as FAILED
# instead of leaving the worker silently stuck in PENDING.
from app_ai.worker.job_runner import run_job

# --- Setup Verbose Logging ---
logging.basicConfig(
    level="INFO",
    format="%(asctime)s | %(levelname)s | [%(threadName)s] | %(message)s",
    force=True
)
logger = logging.getLogger("PullWorker")

# --- Configuration ---
try:
    API_URL = os.environ["FLEET_MANAGER_URL"]
    SECRET = os.environ["REGISTRATION_SECRET"]
    WORKER_ID = int(os.environ["WORKER_ID"])
    MAX_THREADS = int(os.environ.get("MAX_THREADS", 3))
except KeyError as e:
    print(f"FATAL: Missing env var: {e}")
    sys.exit(1)

shutdown_event = threading.Event()
# One permit per processing thread. We only poll for a new job when a thread is
# free; otherwise claimed jobs would sit in the executor's backlog, invisible to
# other workers, while their users wait.
free_slots = threading.BoundedSemaphore(MAX_THREADS)

def notify_fleet_manager(status: str, error: str = None):
    """Updates the worker status in the DB via the registration endpoint."""
    try:
        payload = {
            "worker_id": WORKER_ID,
            "status": status,
            "public_url": None,
            "error_message": error
        }
        headers = {
            "Authorization": f"Bearer {SECRET}",
            "User-Agent": f"Hydra-Pull-Worker/{WORKER_ID}"
        }

        response = requests.post(API_URL, json=payload, headers=headers, timeout=15)

        if response.status_code not in [200, 202]:
            logger.error(f"LifeCycle: Failed to notify ({status}): {response.status_code}")
        else:
            logger.info(f"LifeCycle: Reported {status.upper()}")

    except Exception as e:
        logger.error(f"LifeCycle: Error notifying fleet: {e}")

def thread_done_callback(future):
    """Reveals exceptions that happen inside threads and frees the slot."""
    try:
        future.result()
    except Exception as e:
        logger.critical(f"THREAD-CRASH: A processing thread died! Error: {e}", exc_info=True)
    finally:
        free_slots.release()

def process_single_job(job_data: dict):
    """Processes a single colorization/upscale job."""
    # Rename current thread for better logs
    threading.current_thread().name = f"Worker-{job_data['job_id'][:4]}"
    run_job(job_data, API_URL, SECRET, WORKER_ID)

def main():
    threading.current_thread().name = "Main-Loop"
    headers = {"Authorization": f"Bearer {SECRET}"}
    error_message = None
    clean_exit = False

    # 1. Report BOOTING
    notify_fleet_manager("booting")

    # 2. Load Models
    logger.info("Warming up AI models...")
    try:
        from app_ai.service.processing_service import ai_models
        _ = ai_models
    except Exception as e:
        logger.error(f"Model load failed: {e}")
        notify_fleet_manager("failed", error=f"Model Init Error: {e}")
        return

    # 3. Report ACTIVE
    notify_fleet_manager("active")
    logger.info(f"Pull Worker {WORKER_ID} ACTIVE with {MAX_THREADS} threads. Polling {API_URL}...")

    # --- Polling Tiers (Idle Time -> Sleep Range) ---
    SLEEP_TIERS = [
        (0.5 * 60, (1, 1)),  # < 30 sec idle -> INSTANT (Poll every 1s)
        (1 * 60, (1, 3)),   # < 1 min idle  → SUPER FAST (Burst Mode)
        (5 * 60, (4, 8)),   # 1-5 min idle  → FAST
        (10 * 60, (8, 14)),  # 5-10 min idle → MEDIUM
        (20 * 60, (14, 22)), # 10-20 min idle→ SLOW
        (float("inf"), (22, 30)) # > 20 min idle → CAPPED
    ]

    consecutive_errors = 0
    MAX_RETRIES = 5

    with ThreadPoolExecutor(max_workers=MAX_THREADS) as executor:
        last_job_time = time.monotonic()

        while not shutdown_event.is_set():
            # Wait for a free processing thread before asking for more work
            if not free_slots.acquire(timeout=1):
                continue
            slot_handed_off = False
            try:
                resp = requests.post(
                    f"{API_URL}/poll",
                    json={"worker_id": WORKER_ID},
                    headers=headers,
                    timeout=30
                )

                consecutive_errors = 0 # Reset on network success

                if resp.status_code != 200:
                    logger.warning(f"Poll non-200: {resp.status_code}. Sleeping 10s.")
                    time.sleep(10)
                    continue

                data = resp.json()
                command = data.get("command")

                # Handle Shutdown
                if command == "shutdown":
                    logger.warning("Intentional SHUTDOWN command received.")
                    clean_exit = True
                    shutdown_event.set()
                    break

                # Handle Processing
                if command == "process" and data.get("job"):
                    job = data["job"]
                    logger.info(f"Dispatched Job: {job['job_id']}")
                    future = executor.submit(process_single_job, job)
                    slot_handed_off = True  # released by thread_done_callback
                    future.add_done_callback(thread_done_callback)

                    # Reset idle timer because we just took work
                    last_job_time = time.monotonic()
                    # Poll again right away: during a burst the next job can go
                    # straight to the next free thread.
                    continue

                # --- Adaptive Idle Sleep Calculation ---
                now = time.monotonic()
                idle_duration = now - last_job_time
                sleep_time = 5 # default fallback

                for threshold, (low, high) in SLEEP_TIERS:
                    if idle_duration < threshold:
                        sleep_time = random.uniform(low, high)
                        break

                # Small delay before next poll based on current activity level
                time.sleep(sleep_time)

            except requests.exceptions.RequestException as e:
                consecutive_errors += 1
                wait_time = min(consecutive_errors * 5, 60)
                logger.warning(f"Network Error ({consecutive_errors}/{MAX_RETRIES}): {e}. Sleeping {wait_time}s.")
                if consecutive_errors > MAX_RETRIES:
                    error_message = f"Network Loss: {str(e)}"
                    break
                time.sleep(wait_time)

            except Exception as e:
                logger.critical(f"Critical Loop Error: {e}", exc_info=True)
                consecutive_errors += 1
                if consecutive_errors > 3:
                    error_message = f"Unexpected Failure: {str(e)}"
                    break
                time.sleep(10)

            finally:
                if not slot_handed_off:
                    free_slots.release()

    # 4. Final Cleanup Report
    if clean_exit:
        logger.info("Reporting CLEAN SHUTDOWN to fleet manager.")
        notify_fleet_manager("stopping")
    else:
        logger.error(f"Reporting UNEXPECTED FAILURE to fleet manager: {error_message}")
        notify_fleet_manager("failed", error=error_message)

    logger.info("Worker process finished.")

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        logger.critical(f"Top-level Crash: {e}", exc_info=True)
        notify_fleet_manager("failed", error=f"Unhandled Exception: {str(e)}")