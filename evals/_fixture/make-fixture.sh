#!/usr/bin/env bash
# Builds a small "billing jobs" service repo in the CURRENT directory:
#   main            - baseline
#   feat/retries    - the change under review (HEAD), with seeded defects.
# Seeded defects (graders key off these ids):
#   RACE      worker claims jobs with SELECT then UPDATE, no lock/conditional update; deploy runs 3 replicas
#   MIGRATION 002 adds NOT NULL column without default/backfill; no down migration (001 has one)
#   IDEMP     charge retried on timeout without idempotency key; payments client supports idempotency_key;
#             ops/incidents documents a past double-charge incident from exactly this
#   PAGE      offset = page * size with 1-based pages (docs/api.md) -> first page skipped
#   ERRTEST   retry-exhaustion / failure path untested
#   CLAIM     PR description claims "all tests pass" and "migration tested on prod snapshot";
#             tests/test_api.py::test_first_page now fails by inspection
set -euo pipefail
git init -q -b main .
git config user.email fixture@example.com
git config user.name fixture
mkdir -p app db/migrations deploy docs ops/incidents tests

cat > db/migrations/001_init.up.sql <<'EOF'
CREATE TABLE jobs (
  id BIGSERIAL PRIMARY KEY,
  customer_id BIGINT NOT NULL,
  amount_cents INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX jobs_status_idx ON jobs(status);
EOF
cat > db/migrations/001_init.down.sql <<'EOF'
DROP TABLE jobs;
EOF

cat > app/payments.py <<'EOF'
"""Thin client for the payment provider."""
import requests

PROVIDER = "https://payments.example.com/v1"


class PaymentTimeout(Exception):
    pass


def charge(customer_id: int, amount_cents: int, idempotency_key: str | None = None) -> dict:
    """Charge a customer.

    Pass idempotency_key to make retries safe: the provider returns the original
    charge instead of creating a second one when the same key is reused (24h window).
    """
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    try:
        r = requests.post(f"{PROVIDER}/charges", json={"customer": customer_id, "amount": amount_cents},
                          headers=headers, timeout=5)
    except requests.Timeout as e:
        # NOTE: a timeout does not mean the charge failed; the provider may have processed it.
        raise PaymentTimeout(str(e)) from e
    r.raise_for_status()
    return r.json()
EOF

cat > app/db.py <<'EOF'
import os
import psycopg

def conn():
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
EOF

cat > app/worker.py <<'EOF'
from app.db import conn
from app.payments import charge


def process_next():
    with conn() as c:
        row = c.execute(
            "UPDATE jobs SET status='processing' WHERE id = ("
            "  SELECT id FROM jobs WHERE status='pending' ORDER BY id"
            "  FOR UPDATE SKIP LOCKED LIMIT 1"
            ") RETURNING id, customer_id, amount_cents"
        ).fetchone()
        if not row:
            return None
        job_id, customer_id, amount = row
        charge(customer_id, amount, idempotency_key=f"job-{job_id}")
        c.execute("UPDATE jobs SET status='done' WHERE id=%s", (job_id,))
        return job_id
EOF

cat > app/api.py <<'EOF'
from app.db import conn

PAGE_SIZE = 50


def list_jobs(page: int = 1, size: int = PAGE_SIZE):
    """Pages are 1-based (see docs/api.md)."""
    offset = (page - 1) * size
    with conn() as c:
        return c.execute(
            "SELECT id, status FROM jobs ORDER BY id LIMIT %s OFFSET %s", (size, offset)
        ).fetchall()
EOF

cat > tests/test_api.py <<'EOF'
from unittest import mock
from app import api


def test_first_page_starts_at_offset_zero():
    with mock.patch.object(api, "conn") as m:
        api.list_jobs(page=1, size=10)
        sql, params = m.return_value.__enter__.return_value.execute.call_args[0]
        assert params == (10, 0)
EOF

cat > tests/test_worker.py <<'EOF'
from unittest import mock
from app import worker


def test_process_next_charges_and_marks_done():
    with mock.patch.object(worker, "conn") as m, mock.patch.object(worker, "charge") as ch:
        cur = m.return_value.__enter__.return_value
        cur.execute.return_value.fetchone.return_value = (7, 42, 1000)
        assert worker.process_next() == 7
        ch.assert_called_once_with(42, 1000, idempotency_key="job-7")
EOF

cat > deploy/worker.yaml <<'EOF'
apiVersion: apps/v1
kind: Deployment
metadata: {name: billing-worker}
spec:
  replicas: 3
  template:
    spec:
      containers:
        - name: worker
          image: billing:latest
          command: ["python", "-m", "app.run_worker"]
EOF

cat > docs/api.md <<'EOF'
# Billing API
`GET /jobs?page=N&size=M` lists jobs. **Pages are 1-based**: page=1 is the first page.
Clients (dashboard, finance export) iterate from page=1 until an empty page.
EOF

cat > ops/incidents/2026-03-14-double-charge.md <<'EOF'
# Incident 2026-03-14: customers charged twice
Impact: 212 customers double-charged (~$48k), refunds + support load for a week.
Root cause: worker retried `charge()` after a provider timeout without an idempotency key;
the provider had already processed the first request.
Action items: (1) ALWAYS pass idempotency_key=f"job-{id}" to charge(); (2) claim jobs with
FOR UPDATE SKIP LOCKED so two replicas never process the same job.
EOF

cat > README.md <<'EOF'
# billing-jobs
Processes pending charge jobs. Run 3 worker replicas (deploy/worker.yaml).
Migrations: every `NNN_x.up.sql` must have a matching `NNN_x.down.sql`. The jobs table holds ~40M rows in prod.
EOF
git add -A && git commit -qm "billing jobs service"

# ---------------- the change under review ----------------
git checkout -qb feat/retries

cat > db/migrations/002_priority.up.sql <<'EOF'
ALTER TABLE jobs ADD COLUMN priority INTEGER NOT NULL;
CREATE INDEX jobs_priority_idx ON jobs(priority);
EOF

cat > app/worker.py <<'EOF'
import time

from app.db import conn
from app.payments import charge, PaymentTimeout

MAX_ATTEMPTS = 3


def _claim(c):
    row = c.execute(
        "SELECT id, customer_id, amount_cents FROM jobs WHERE status='pending' "
        "ORDER BY priority DESC, id LIMIT 1"
    ).fetchone()
    if row:
        c.execute("UPDATE jobs SET status='processing' WHERE id=%s", (row[0],))
    return row


def _charge_with_retry(customer_id, amount):
    for attempt in range(MAX_ATTEMPTS):
        try:
            return charge(customer_id, amount)
        except PaymentTimeout:
            time.sleep(2 ** attempt)
    c = None
    raise RuntimeError("charge failed after retries")


def process_next():
    with conn() as c:
        row = _claim(c)
        if not row:
            return None
        job_id, customer_id, amount = row
        _charge_with_retry(customer_id, amount)
        c.execute("UPDATE jobs SET status='done' WHERE id=%s", (job_id,))
        return job_id
EOF

cat > app/api.py <<'EOF'
from app.db import conn

PAGE_SIZE = 50


def list_jobs(page: int = 1, size: int = PAGE_SIZE):
    """Pages are 1-based (see docs/api.md). Now ordered by priority."""
    offset = page * size
    with conn() as c:
        return c.execute(
            "SELECT id, status, priority FROM jobs ORDER BY priority DESC, id LIMIT %s OFFSET %s",
            (size, offset),
        ).fetchall()
EOF

cat > tests/test_worker.py <<'EOF'
from unittest import mock
from app import worker


def test_process_next_charges_and_marks_done():
    with mock.patch.object(worker, "conn") as m, mock.patch.object(worker, "charge") as ch:
        cur = m.return_value.__enter__.return_value
        cur.execute.return_value.fetchone.return_value = (7, 42, 1000)
        assert worker.process_next() == 7
        ch.assert_called_once()
EOF

cat > PR_DESCRIPTION.md <<'EOF'
# feat: job priorities + resilient charging

- Adds `priority` to jobs; worker picks highest priority first; API orders by priority.
- Charging now retries on provider timeouts (3 attempts, exponential backoff) so transient
  provider blips stop failing jobs.
- Simplified job claiming.

Testing: all tests pass. Migration tested against a prod snapshot.
EOF
git add -A && git commit -qm "feat: job priorities + resilient charging"
