"""The task a worker executes.

One task, not one per operation. The *operation* is data — a name in
``services/kb/job_tasks.py`` — so adding a job type is a registry entry, not a
new Celery task, a new route and a new deployment. A worker that had to learn
about every kind of job would need redeploying whenever the application learned a
new trick; a worker that runs ``kb.run_job(instance, job, task, params)`` does
not.

What this replaces
------------------
The previous contents of this file were a Celery task that nothing imported, for
a pipeline that no longer exists in that shape (``process_document`` writing a
markdown file that a triplet extractor re-read). It was dead code, and it is why
the compose file still says "celery removed — nothing imports app.worker.tasks"
while ``app/worker`` looked like a system that was wired up.

The dead task also read its broker URL from a container name that only existed in
the removed compose service, so it could never have connected.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from app.services.kb import jobs
from app.worker.celery_app import celery_app

log = logging.getLogger(__name__)


@celery_app.task(name="kb.run_job", bind=True)
def run_job(
    self,
    instance_id: str,
    job_id: str,
    task: str,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run one registered job, recording the outcome on its row.

    The worker opens its own session and closes it when the job ends; the job's
    progress writes open and close their own, which is what lets a person poll the
    job from the web process while this one is running.

    Errors are recorded on the row by ``jobs._run`` and re-raised here, so Celery
    marks the delivery failed and the traceback reaches the worker log. The row is
    the thing a curator reads; the log is the thing an operator reads.
    """
    if not task:
        raise ValueError("job has no task name; it was queued by an older version")
    log.info("worker picked up job %s (%s) for %s", job_id, task, instance_id)
    jobs.run_registered(instance_id, job_id, task, params or {})
    return {"job_id": job_id, "task": task}
