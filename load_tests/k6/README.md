# Olivet Backend k6 Load Testing Suite

See [docs/load-testing-plan.md](../../docs/load-testing-plan.md) for the full architecture analysis, bottleneck targets, and SLO rationale.

## 1. Prerequisites

1. Install [k6](https://k6.io/docs/get-started/installation/).
2. Start your **staging** FastAPI server (`ENVIRONMENT=staging`, multi-worker Uvicorn, **not** `TESTING=1`) and Celery workers (`default,bulk_imports,notifications`).
3. Seed multi-tenant load-test data and generate `fixtures/seed_manifest.json`:
   ```bash
   .venv/bin/python -m scripts.seed_load_test --schools 5 --students-per-arm 25 --reset
   ```
   `--reset` deactivates previous `LOAD-*` schools rather than deleting them (published
   academic records can't be hard-deleted — see `docs/load-testing-results.md` §4.1); each
   run gets a fresh school code, so old runs just accumulate until you recreate the DB.

## 2. Running Test Profiles

```bash
# 1. Smoke test (default)
k6 run -e BASE_URL=http://127.0.0.1:8000 load_tests/k6/main.js

# 2. Baseline (50 VUs, 15m)
k6 run -e BASE_URL=http://127.0.0.1:8000 -e PROFILE=baseline load_tests/k6/main.js

# 3. Term & Result-Day Spike
k6 run -e BASE_URL=http://127.0.0.1:8000 -e PROFILE=spike load_tests/k6/main.js

# 4. Stress / Breakpoint
k6 run -e BASE_URL=http://127.0.0.1:8000 -e PROFILE=stress load_tests/k6/main.js

# 5. Soak (60m)
k6 run -e BASE_URL=http://127.0.0.1:8000 -e PROFILE=soak load_tests/k6/main.js
```

## 3. Running Individual Scenarios

Set `SCENARIO` to isolate one workload (`daily_ops`, `term_computation`, `result_day_spike`, `background_jobs`, `login_storm`, `broadsheet_mark_book_export`, or `promotion_rush`):

```bash
k6 run -e BASE_URL=http://127.0.0.1:8000 -e SCENARIO=login_storm load_tests/k6/main.js
k6 run -e BASE_URL=http://127.0.0.1:8000 -e SCENARIO=term_computation load_tests/k6/main.js
k6 run -e BASE_URL=http://127.0.0.1:8000 -e SCENARIO=broadsheet_mark_book_export load_tests/k6/main.js
```

`POST .../class-groups/{id}/promote` is async (`202` + Celery job, polled via
`GET .../class-groups/{id}/jobs/{task_id}`, same pattern as timetable generation). This
scenario queues the job, then polls until `promotion_status` is `COMPLETED`/`FAILED`, so
`group:promotion` only measures the fast queue-time call; look at the job's turnaround
(`promote_class_group_job_status` under `group:reads`) for end-to-end latency.

`promotion_rush` is a one-shot burst, not a repeatable loop: each seeded class arm can only
be meaningfully promoted once per `--reset` cycle (the second call onward for the same arm
fails validation, since there are no more `ENROLLED` students left to promote). It fires one
request per `(school, class_group)` pair — `vus` defaults to 20 (override with
`-e PROMOTION_VUS=<n>`) — and is intentionally excluded from `smoke`/`baseline`/`spike`, which
expect every request to be idempotent and succeed. It also requires a real Celery worker
consuming the `default` queue (`task_always_eager` must be off).

```bash
k6 run -e BASE_URL=http://127.0.0.1:8000 -e SCENARIO=promotion_rush load_tests/k6/main.js
```

## 4. Saving Results

```bash
mkdir -p load_tests/k6/results
k6 run --summary-export=load_tests/k6/results/baseline-summary.json \
  -e BASE_URL=http://127.0.0.1:8000 -e PROFILE=baseline load_tests/k6/main.js
```
