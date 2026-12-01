"""Deterministic isolated evaluation worker."""

import asyncio
import logging
import os
import signal

from invoice_intelligence.bootstrap import (
    build_container,
    build_evaluation_worker_service,
    close_application_container,
)
from invoice_intelligence.config.logging import configure_logging
from invoice_intelligence.config.settings import get_settings
from invoice_intelligence.infrastructure.observability.metrics import (
    get_metrics_registry,
)
from invoice_intelligence.infrastructure.persistence.database import create_business_engine
from invoice_intelligence.workers.evaluation_queue_database import (
    evaluation_queue_database_url,
)

_LOGGER = logging.getLogger(__name__)


async def _run() -> None:
    settings = get_settings()
    configure_logging(settings, component="evaluation")
    dsn = evaluation_queue_database_url()
    worker_id = os.environ.get("INVOICE_INTELLIGENCE_EVALUATION_WORKER_ID", "").strip()
    if not worker_id:
        raise RuntimeError("Evaluation Worker requires a stable worker ID")
    engine = create_business_engine(dsn)
    container = build_container(settings)
    service, repository = build_evaluation_worker_service(
        engine, settings, memory_benefit_batch=container.memory_benefit_batch,
        model_call_recorder=container.model_call_recorder,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, getattr(signal, "SIGTERM", signal.SIGINT)):
        try:
            loop.add_signal_handler(signum, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        while not stop.is_set():
            recovered = await service.recover_expired()
            if recovered:
                _LOGGER.warning(
                    "evaluation_leases_recovered",
                    extra={"stage": "lease_recovery", "candidate_count": recovered},
                )
                get_metrics_registry().increment(
                    "invoice_worker_lease_expired_total",
                    value=recovered,
                    labels={"worker": "evaluation"},
                )
            job = await service.execute_one(worker_id)
            if job is not None:
                current = await repository.get_job(job.tenant_id, job.job_id)
                outcome = current.status.value if current is not None else "unknown"
                _LOGGER.info(
                    "evaluation_job_observed",
                    extra={
                        "job_id": job.job_id, "tenant_id": job.tenant_id,
                        "worker_id": worker_id, "outcome": outcome,
                        "attempt_count": current.attempt_count if current else job.attempt_count,
                        "error_code": current.failure_code if current else None,
                        "next_attempt_at": current.next_attempt_at.isoformat()
                        if current and current.next_attempt_at else None,
                    },
                )
                get_metrics_registry().record_worker(
                    worker="evaluation",
                    outcome=outcome,
                    retryable=current is not None
                    and current.failure_code is not None
                    and current.status.value == "failed",
                )
            try:
                await asyncio.wait_for(stop.wait(), timeout=2.0)
            except TimeoutError:
                pass
    finally:
        engine.dispose()
        await close_application_container(container)


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
