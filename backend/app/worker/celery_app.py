"""The Celery application: Redis as broker, one worker per queue.

Why a separate app from the web process
--------------------------------------
The web process must be able to *enqueue* without importing the worker, and the
worker must be able to run without importing the web. Both need the same Redis
URL and the same queue names, so those live here and nowhere else.

Queue topology, and why it is not one queue
-------------------------------------------
``kb-model`` and ``kb-io`` exist because they compete for different resources:

* model work is limited by the model server. On this host vLLM holds ~28 GiB and
  six concurrent requests were enough to trigger the OOM killer (18.7 GB peak),
  which does not fail one request — it kills the server and every card in flight
  silently falls back to a facts dump. Concurrency 1.
* upload import is CPU and disk. Two at once is useful and has nothing to do with
  the model.

A single queue with one concurrency setting would either serialise uploads behind
card regeneration or let model work run wide enough to kill the server. The split
is the point of putting a queue here at all.

Configuration
-------------
``REDIS_URL`` defaults to the container name the compose stack publishes, and is
overridable. ``KB_JOB_BACKEND`` (read by ``services/kb/jobs.py``) decides whether
anything is enqueued at all; the worker can run whether or not the web process
uses it, which makes the switch reversible without stopping the worker.
"""

from __future__ import annotations

import os

from celery import Celery

REDIS_URL = os.getenv("REDIS_URL") or "redis://127.0.0.1:6379/0"

QUEUE_MODEL = "kb-model"
QUEUE_IO = "kb-io"

celery_app = Celery("metamorph", broker=REDIS_URL, backend=None)

celery_app.conf.update(
    # No result backend: the job row in PostgreSQL is the progress record, and a
    # second copy in Redis would be a second truth to reconcile. A task returns
    # its summary to nobody — the worker writes it to the row.
    task_ignore_result=True,
    # At-least-once delivery with a broker-side ack: a worker killed mid-job
    # returns it to the queue instead of dropping it. The task itself is
    # idempotent (``jobs._run`` skips a job that already finished), which is what
    # makes redelivery safe.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # A prefetch of one per worker process. The default (4) would let a worker
    # hold jobs it has not started, so a queue with concurrency 1 could sit with
    # three jobs reserved while another worker is idle.
    worker_prefetch_multiplier=1,
    # Long jobs (a pipeline run over thousands of documents) exceed any sensible
    # visibility timeout; the row's own ``started_at`` is what tells a person it
    # is stuck, and ``interrupt_stale`` at startup is what clears it.
    broker_transport_options={"visibility_timeout": 60 * 60 * 12},
    task_default_queue=QUEUE_IO,
    # Explicit routing, so a task can never land on the model queue by default
    # and inherit a concurrency it cannot survive.
    task_routes={
        "kb.run_job": {"queue": QUEUE_IO},
    },
    timezone="UTC",
    enable_utc=True,
)

# The task module must be imported for the worker to register ``kb.run_job``.
celery_app.autodiscover_tasks(["app.worker"], force=True)
