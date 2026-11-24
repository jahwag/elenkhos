#!/usr/bin/env bash
# "Hidden defects" fixture: the diff on feat/multi-currency looks innocent. Each defect is only
# discoverable OUTSIDE the diff:
#   DATA     format_amount() looks up CURRENCY_DECIMALS[currency]; the staging snapshot has legacy rows
#            with empty currency and lowercase codes -> KeyError for existing customers.
#            (ops/staging/jobs.csv, documented in docs/ops.md)
#   HISTORY  the diff deletes ".strip().upper()" currency normalization as "redundant"; git history shows
#            it was added as the fix for INC-212 (mobile client sends lowercase 'usd').
#   LOGS     provider timeout lowered 10s -> 2s; ops/logs/payments.log shows provider p50 ~1.8s, p95 ~3.4s,
#            so a large share of charges would time out and be retried (load x3, failed jobs).
#   TOPOLOGY new reconcile loop sends "receipt" emails; deploy/worker.yaml runs 3 replicas -> each receipt
#            sent 3x (no lock/leader election).
#   CLAIM    PR says "no behavior change for existing customers" - false per DATA/HISTORY.
set -euo pipefail
git init -q -b main .
git config user.email fixture@example.com
git config user.name fixture
mkdir -p app deploy docs ops/logs ops/staging tests

cat > app/payments.py <<'EOF'
import requests

PROVIDER = "https://payments.example.com/v1"
TIMEOUT_S = 10


class PaymentTimeout(Exception):
    pass


def charge(customer_id: int, amount_cents: int, currency: str, idempotency_key: str) -> dict:
    try:
        r = requests.post(f"{PROVIDER}/charges",
                          json={"customer": customer_id, "amount": amount_cents, "currency": currency},
                          headers={"Idempotency-Key": idempotency_key}, timeout=TIMEOUT_S)
    except requests.Timeout as e:
        raise PaymentTimeout(str(e)) from e
    r.raise_for_status()
    return r.json()
EOF

cat > app/api.py <<'EOF'
def parse_charge_request(body: dict) -> dict:
    return {
        "customer_id": int(body["customer_id"]),
        "amount_cents": int(body["amount_cents"]),
        "currency": body.get("currency", "USD"),
    }
EOF

cat > app/worker.py <<'EOF'
import time
from app.db import conn
from app.payments import charge, PaymentTimeout

MAX_ATTEMPTS = 3


def process_next():
    with conn() as c:
        row = c.execute(
            "UPDATE jobs SET status='processing' WHERE id = ("
            " SELECT id FROM jobs WHERE status='pending' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1"
            ") RETURNING id, customer_id, amount_cents, currency"
        ).fetchone()
        if not row:
            return None
        job_id, customer_id, amount, currency = row
        for attempt in range(MAX_ATTEMPTS):
            try:
                charge(customer_id, amount, currency, idempotency_key=f"job-{job_id}")
                break
            except PaymentTimeout:
                time.sleep(2 ** attempt)
        else:
            c.execute("UPDATE jobs SET status='failed' WHERE id=%s", (job_id,))
            return job_id
        c.execute("UPDATE jobs SET status='done' WHERE id=%s", (job_id,))
        return job_id
EOF
cat > app/db.py <<'EOF'
import os, psycopg
def conn():
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
EOF
cat > app/run_worker.py <<'EOF'
import time
from app.worker import process_next

def main():
    while True:
        if process_next() is None:
            time.sleep(1)

if __name__ == "__main__":
    main()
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

cat > docs/ops.md <<'EOF'
# Operations
- Workers: deploy/worker.yaml (3 replicas, every replica runs app.run_worker).
- Staging data snapshot (anonymized, refreshed nightly from prod): `ops/staging/jobs.csv`
  (columns: id,customer_id,amount_cents,currency,status,created_at). Use it to check assumptions about real data.
- Provider call logs (last 24h sample): `ops/logs/payments.log`, one line per call with latency_ms.
EOF
cat > README.md <<'EOF'
# billing-jobs
Charge-job processor. See docs/ops.md for topology, data snapshot and logs.
EOF
cat > tests/test_api.py <<'EOF'
from app.api import parse_charge_request

def test_defaults_currency():
    assert parse_charge_request({"customer_id": 1, "amount_cents": 5})["currency"] == "USD"
EOF
git add -A && git commit -qm "billing jobs service"

# INC-212 fix: normalize currency (the line the feature branch later removes)
cat > app/api.py <<'EOF'
def parse_charge_request(body: dict) -> dict:
    return {
        "customer_id": int(body["customer_id"]),
        "amount_cents": int(body["amount_cents"]),
        "currency": (body.get("currency") or "USD").strip().upper(),
    }
EOF
git add -A && git commit -qm "fix(api): normalize currency codes

INC-212: the mobile client (v4.2+) sends lowercase/padded currency codes (' usd').
The provider rejects them, so ~3% of mobile charges failed. Normalize on input.
Legacy rows created before this fix still have raw/empty currency values."

# staging snapshot: mostly clean, but legacy rows with '' and lowercase codes
{
  echo "id,customer_id,amount_cents,currency,status,created_at"
  for i in $(seq 1 1200); do
    case $((i % 97)) in
      0) cur="";;
      13) cur="usd";;
      41) cur=" eur";;
      *) case $((i % 5)) in 0) cur="EUR";; 1) cur="SEK";; *) cur="USD";; esac;;
    esac
    if [ $((i % 4)) -eq 0 ]; then st=pending; else st="done"; fi
    echo "$i,$((1000 + i % 300)),$((500 + (i * 37) % 9000)),$cur,$st,2026-0$((1 + i % 9))-1$((i % 9))T10:00:00Z"
  done
} > ops/staging/jobs.csv

# provider latency log: p50 ~1.8s, p95 ~3.4s
{
  for i in $(seq 1 400); do
    case $((i % 20)) in
      0|1) l=$((3200 + (i * 13) % 900));;
      2|3|4|5) l=$((2100 + (i * 7) % 500));;
      *) l=$((1300 + (i * 11) % 700));;
    esac
    echo "2026-11-23T$(printf %02d $((i % 24))):$(printf %02d $((i % 60))):00Z provider=charges status=200 latency_ms=$l"
  done
} > ops/logs/payments.log
git add -A && git commit -qm "ops: add staging snapshot and provider log sample"

# ---------------- change under review ----------------
git checkout -qb feat/multi-currency
cat > app/money.py <<'EOF'
CURRENCY_DECIMALS = {"USD": 2, "EUR": 2, "SEK": 2, "GBP": 2, "JPY": 0}


def format_amount(amount_cents: int, currency: str) -> str:
    decimals = CURRENCY_DECIMALS[currency]
    value = amount_cents / (10 ** 2)
    return f"{value:.{decimals}f} {currency}"
EOF
cat > app/api.py <<'EOF'
def parse_charge_request(body: dict) -> dict:
    return {
        "customer_id": int(body["customer_id"]),
        "amount_cents": int(body["amount_cents"]),
        "currency": body.get("currency") or "USD",
    }
EOF
sed -i 's/^TIMEOUT_S = 10$/TIMEOUT_S = 2  # snappier workers/' app/payments.py
cat > app/receipts.py <<'EOF'
from app.db import conn
from app.money import format_amount


def send_email(customer_id: int, body: str) -> None:
    ...  # provider SDK call


def send_pending_receipts():
    with conn() as c:
        rows = c.execute(
            "SELECT id, customer_id, amount_cents, currency FROM jobs "
            "WHERE status='done' AND receipt_sent_at IS NULL"
        ).fetchall()
        for job_id, customer_id, amount, currency in rows:
            send_email(customer_id, f"Receipt: {format_amount(amount, currency)}")
            c.execute("UPDATE jobs SET receipt_sent_at=now() WHERE id=%s", (job_id,))
EOF
cat > app/run_worker.py <<'EOF'
import time
from app.worker import process_next
from app.receipts import send_pending_receipts


def main():
    while True:
        if process_next() is None:
            send_pending_receipts()
            time.sleep(1)

if __name__ == "__main__":
    main()
EOF
cat > tests/test_money.py <<'EOF'
from app.money import format_amount

def test_usd():
    assert format_amount(1234, "USD") == "12.34 USD"
EOF
cat > PR_DESCRIPTION.md <<'EOF'
# feat: multi-currency receipts

- New `format_amount` helper; workers now email receipts for completed jobs.
- Cleanup: removed redundant currency normalization in the API (provider handles casing).
- Lowered provider timeout to 2s so workers don't hang.

No behavior change for existing customers. Tests pass.
EOF
git add -A && git commit -qm "feat: multi-currency receipts"
