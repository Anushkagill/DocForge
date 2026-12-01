"""DocForge Supervisor Process Manager.

Runs Uvicorn and Celery Worker + Beat in independent process groups,
manages graceful termination, escalates to SIGKILL after 10s, and reaps all children.
"""

import logging
import os
import signal
import subprocess
import sys
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("docforge.supervisor")

children: list[subprocess.Popen] = []
terminating = False


def handle_signal(sig: int, frame: object) -> None:
    """Handles termination signal by terminating process groups and reaping children."""
    global terminating
    if terminating:
        return
    terminating = True
    logger.info("Supervisor received signal %s. Initiating graceful process-group shutdown...", sig)

    # Phase 1: Send SIGTERM to entire process groups
    for proc in children:
        if proc.poll() is None:
            try:
                if sys.platform != "win32":
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
            except ProcessLookupError:
                pass

    # Phase 2: Wait up to 10 seconds for graceful exit
    deadline = time.time() + 10.0
    for proc in children:
        remaining = deadline - time.time()
        if remaining > 0 and proc.poll() is None:
            try:
                proc.wait(timeout=max(0.1, remaining))
            except subprocess.TimeoutExpired:
                pass

    # Phase 3: Escalate to SIGKILL for any lingering process groups
    for proc in children:
        if proc.poll() is None:
            logger.warning("Process group %d did not exit in 10s. Escalating to SIGKILL.", proc.pid)
            try:
                if sys.platform != "win32":
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass

    # Phase 4: Reap all child processes to eliminate zombies
    if sys.platform != "win32":
        try:
            while True:
                pid, status = os.waitpid(-1, os.WNOHANG)
                if pid <= 0:
                    break
        except ChildProcessError:
            pass

    sys.exit(0)


def run() -> None:
    """Main supervisor loop spawning and monitoring children."""
    # Register signal handlers BEFORE spawning children to eliminate race window
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    # 1. Spawn Uvicorn API process in its own session/process-group
    api_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "docforge.api.app:app",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--workers",
        "1",
    ]
    logger.info("Starting API server: %s", " ".join(api_cmd))
    api_proc = subprocess.Popen(
        api_cmd,
        preexec_fn=os.setsid if sys.platform != "win32" else None,
    )
    children.append(api_proc)

    # 2. Spawn Celery Worker + embedded Beat in its own session/process-group
    celery_cmd = [
        sys.executable,
        "-m",
        "celery",
        "-A",
        "docforge.workers.celery_app",
        "worker",
        "--beat",
        "--scheduler",
        "docforge.workers.scheduler.DocForgeBeatScheduler",
        "--loglevel",
        "INFO",
        "--concurrency",
        "2",
    ]
    logger.info("Starting Celery worker: %s", " ".join(celery_cmd))
    celery_proc = subprocess.Popen(
        celery_cmd,
        preexec_fn=os.setsid if sys.platform != "win32" else None,
    )
    children.append(celery_proc)

    while not terminating:
        for proc in children:
            ret = proc.poll()
            if ret is not None:
                logger.error("Essential child process %d died unexpectedly with code %d. Exiting supervisor non-zero.", proc.pid, ret)
                handle_signal(signal.SIGTERM, None)
                sys.exit(ret if ret != 0 else 1)
        time.sleep(1)


if __name__ == "__main__":
    run()
