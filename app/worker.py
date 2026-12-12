"""Background worker: runs the nightly job once a day at NIGHTLY_AT_UTC.

Nightly job = reconciliation, then LLM explanations of the day's risk flags.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.explain import explain_recent_flags
from app.llm import make_llm
from app.reconciliation import JobAlreadyRunning, run_reconciliation

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("worker")


def seconds_until_next_run(now: datetime) -> float:
    hour, minute = (int(x) for x in settings.nightly_at_utc.split(":"))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def nightly_job() -> None:
    try:
        result = run_reconciliation()
        log.info("reconciliation run %s: %s, %s mismatches",
                 result["run_id"], result["status"], result["mismatch_count"])
    except JobAlreadyRunning:
        log.info("reconciliation already running elsewhere; skipped")
    except Exception:
        log.exception("reconciliation failed")

    try:
        log.info("explained %s risk flags", explain_recent_flags(make_llm()))
    except Exception:
        log.exception("risk flag explanations failed")


def main() -> None:
    log.info("worker started; nightly job at %s UTC", settings.nightly_at_utc)
    while True:
        wait = seconds_until_next_run(datetime.now(timezone.utc))
        log.info("next nightly job in %.0f s", wait)
        time.sleep(wait)
        nightly_job()


if __name__ == "__main__":
    main()
