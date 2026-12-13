# ADR-0003 — Background jobs: Redis and Celery, with a serial model lane

**Status:** accepted
**Date:** 2026-12-12
**Supersedes:** the note in `docker-compose.yml` that "redis and celery were
removed because nothing imports them".

---

## Context

Long operations ran as jobs whose progress lived in a `kb_jobs` row, executed by a
`ThreadPoolExecutor` inside the web process. That was a deliberate simplification:
it needs no broker, and the row makes progress visible without a result backend.

Two things broke it.

1. **Concurrency is per process, not per deployment.** With more than one gunicorn
   worker, a job submitted to worker A ran in A; the pool size was A's, and a
   second submission could wait behind a card regeneration with nothing in the UI
   to say why.
2. **Model work has a capacity of one.** Measured on this host: six concurrent
   requests to a 22.8 GiB vLLM model on 59 GB of unified memory reached 58/59 GB
   and the kernel killed the server (18.7 GB peak). A killed model server does not
   fail one request — every card in flight falls back to the deterministic
   renderer and is published as a list of facts. The in-process executor had no
   way to express "this lane is one wide".

The code that existed for Celery could never have run: `app/worker/tasks.py` was
imported by nothing, described a pipeline that no longer existed, and
`requirements.txt` pinned `redis==5.0.1` while the installed kombu required ≥ 6.1.
The compose comment recorded the conflict. So the question was not "why was Celery
removed" but "what would make it worth having".

---

## Decision

1. **Job work is named and parameterised, not closed over.**
   `services/kb/job_tasks.py` is a registry from a task name to a handler taking
   JSON-serialisable parameters. A closure captures the request's session and
   cannot cross a process boundary; that is the property that was missing.

2. **The job row remains the progress record.** Celery runs with
   `task_ignore_result=True` and no result backend. The broker decides *where* work
   runs; the row decides *what happened*. `GET /jobs/{id}` therefore does not
   depend on Redis being up.

3. **Two queues, split by the resource they compete for.**
   `kb-model` (concurrency 1) is every task that calls the model server — pipeline,
   card regeneration, card refresh, regenerate-all. `kb-io` (concurrency 2) is
   upload import and parsing. Separate worker containers, because
   `--concurrency` in Celery is per worker, not per queue.

4. **The queue is optional and degrades.** `KB_JOB_BACKEND=thread` remains the
   default in `.env.example`. With `celery` selected and the broker unreachable,
   submission falls back to the in-process executor and records
   `detail.dispatch_note` on the job row.

5. **Delivery is at-least-once, and the handler is idempotent.** `jobs._run` skips
   a job whose row is already `complete` or `failed`, which is what makes a
   redelivery safe.

6. **`redis-py` is lifted to `>=6.1,<7`.** Nothing in the application imports redis
   directly; only kombu, through Celery.

---

## Why this and not something else

- **Not a separate queue product (RabbitMQ, SQS).** Redis is already the right
  shape for this and one process lighter. The queue carries task references, not
  payloads — a job's parameters are a page id, a list of staged paths and a flag.
- **Not `--pool=prefork`.** With concurrency 1 or 2 there is nothing to gain, and
  each prefork child imports the whole application. Threads share one interpreter:
  ~80 MB per worker instead of ~1 GB. The job code opens its own session per job,
  so it is thread-safe by construction.
- **Not embedding jobs in the web process with a global semaphore.** A semaphore is
  per process; the failure mode this fixes is cross-process.
- **Not making the model server tolerant instead.** Its capacity is a property of
  the hardware, and the lane is a property of the scheduler. Fixing the scheduler
  is cheaper and survives a bigger model.

---

## Consequences

- **Two more processes to run and monitor** (`metamorph-redis`,
  `metamorph-worker-model`, `metamorph-worker-io`). They cost ~8 MB + 80 MB + 80 MB
  resident and are declared as quadlet units.
- **An upload now crosses a container boundary.** The API writes to
  `KB_UPLOAD_STAGING_DIR`; the job that imports it runs in a worker. All three
  containers must mount that path at the same place, or the job cannot see its
  input. This is the sharpest edge in the design. It was verified by uploading a
  file through the API and confirming from the worker container's log that *it*
  imported the document; that check is manual, not automated, and adding it to the
  integration suite is open work.
- **A killed worker leaves its job `running`** until the broker's 12-hour
  visibility timeout elapses or the API restarts and `interrupt_stale` clears it.
  The timeout is long on purpose: a short one would let a legitimate
  regenerate-all be re-delivered while still running.
- **Redis uses `noeviction`.** For a queue, an evicted message is a dropped job with
  no error anywhere a person would see. Refusing the write makes submission take
  its documented fallback instead.
- **One more dependency to keep in step.** The `redis-py`/kombu floor is a real
  constraint, recorded in `requirements.txt` where the pin used to be.

---

## What would make this wrong

If Metamorph were ever deployed as a single process with a single uvicorn worker,
the in-process executor would be simpler and equally correct — and
`KB_JOB_BACKEND=thread` is still that path. The queue earns its keep from
cross-process submissions and from the serial model lane, not from throughput.
