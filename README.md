# Experiment Gate

A small FastAPI + SQLite service that stops one visitor from taking part in
mutually exclusive product experiments during the first real presentation of a
round.

It uses only the stable visitor id the product already provides. It records
**no behavioural detail** (no views, clicks, durations, session data), and it
performs no metrics analysis and serves no pages. It decides *whether* a
visitor may be shown an experiment and *which fixed variant* they get, and it
records the confirmed exposure so later experiments in the same round respect
it.

## Domain model

Exactly one round is active at a time (the `rounds` table has a single row), so
every assignment, permit and exposure is implicitly scoped to that round.

| Table | Meaning |
| --- | --- |
| `experiments` | Candidate variants (fixed at creation) + editable mutually-exclusive tags + `active`/`paused` status. |
| `assignments` | Stable version reservation for a (visitor, experiment). Survives permit expiry, voiding and pause/resume; never changes within the round. |
| `permits` | Short-lived, single-use presentation capability. `active` → `consumed` / `voided` / `expired`. |
| `exposures` | One confirmed exposure per (visitor, experiment), with a **snapshot of the experiment tags at confirmation time**. |

### Rules implemented

* **Exclusion is a direct tag intersection.** Two experiments are mutually
  exclusive iff they share at least one tag. There is no transitive closure:
  A–B sharing `x` and B–C sharing `y` does **not** make A and C exclusive.
* **Claim** (`POST /api/experiments/{key}/claim`) reserves the visitor's
  deterministic variant (blake2b of round + key + visitor, modulo the fixed
  candidate list) and issues a permit with an explicit UTC expiry.
  Re-claiming the same experiment returns the same permit and variant; after
  expiry/voiding a new permit is issued with the **same** variant. A confirmed
  exposure makes re-claim return `state: "already_exposed"` with the confirmed
  variant and **no** new permit token.
* **Unconfirmed permits block** conflicting experiments for that visitor until
  they lapse. Expiry is enforced lazily on every write and reported in reads.
* **Confirm** (`POST /api/confirm`) is mandatory before rendering. It
  re-validates that presentation is still allowed *now* (permit active and
  unexpired, experiment not paused, no conflicting confirmed exposure) and then
  writes the exposure. A permit confirms at most one exposure; replay returns
  `permit_used`.
* **A confirmed exposure is final for the round.** After it is recorded, the
  visitor can never be issued a permit for a conflicting experiment in this
  round — even if the permit later expires or the experiment is paused.
* **Pause** voids every unconfirmed permit of that experiment. Resuming allows
  fresh claims, but voided permits stay unusable and the reserved variant is
  unchanged. Confirmed exposures are never erased by a pause.
* **Tag edits** take effect immediately for pending permits (checks read the
  live experiment row) but **not** for confirmed exposures (checks use the
  snapshot). If an admin edit makes two permits already held by one visitor
  conflict, confirmation only compares against *confirmed exposures*, so the
  first confirm wins and the second can never confirm.
* **Reads** keep `reserved_variant` and `confirmed_exposure` distinct; permit
  tokens are never returned by read endpoints.

## Concurrency

Every mutation runs inside `BEGIN IMMEDIATE`, which SQLite serializes across
connections. That makes the “check conflicts, then insert” step atomic, so two
racing claims or confirmations cannot both pass. `busy_timeout` covers lock
contention. Tests in `tests/test_concurrency.py` drive real parallel threads.

**Scope note:** the guarantee is per database file / per process. Running
several app instances against one SQLite file is fine on one host (file
locking); it is not a distributed database. For multi-host deployments, move the
same logic to a database with row-level transactions (PostgreSQL `SERIALIZABLE`
or `SELECT … FOR UPDATE`) and keep the schema and checks unchanged.

## Running

```bash
pip install -r requirements.txt
export EXPERIMENT_GATE_DB=/var/lib/experiment_gate.db
export EXPERIMENT_GATE_ADMIN_TOKEN='a-long-random-secret'
uvicorn experiment_gate.main:app --host 0.0.0.0 --port 8000
```

If `EXPERIMENT_GATE_ADMIN_TOKEN` is unset, admin endpoints are open — set it in
any shared environment. The schema is created on startup (idempotent).

### API

Visitor-facing (any non-2xx ⇒ show the ordinary page):

| Method | Path | Body |
| --- | --- | --- |
| POST | `/api/experiments/{key}/claim` | `{"visitor_id": "...", "ttl_seconds": 300?}` |
| POST | `/api/confirm` | `{"visitor_id": "...", "permit_token": "..."}` |
| GET | `/api/visitors/{visitor_id}` | – |
| GET | `/api/experiments`, `/api/round` | – |

Admin (send `X-Admin-Token`):

| Method | Path | Body / notes |
| --- | --- | --- |
| POST | `/api/admin/experiments` | `{"key","variants","tags"?,"name"?}` |
| PATCH | `/api/admin/experiments/{key}` | `{"tags"?, "name"?}` — variants & key immutable |
| POST | `/api/admin/experiments/{key}/pause` / `…/resume` | – |
| GET | `/api/admin/experiments[/{key}]` | – |
| GET | `/api/admin/experiments/{key}/reservations` | `?limit&offset` |
| GET | `/api/admin/experiments/{key}/exposures` | `?limit&offset` |
| GET | `/api/admin/round` | – |

`ttl_seconds` defaults to 300 and is capped at 3600.

Errors use one envelope:

```json
{"error": {"code": "visitor_conflict", "message": "...", "details": {...}}}
```

Codes: `visitor_conflict`, `experiment_paused`, `already_exposed`,
`permit_rejected` (`permit_not_found`, `permit_visitor_mismatch`,
`permit_used`, `permit_voided`, `permit_expired`), `not_found`,
`unauthorized`, `validation_error`, `conflict`, `http_error`.

## Trial-gift campaign

The service also contains one trial-gift campaign. Operations configures:

* the exact eligible pairs `(experiment, confirmed variant/version)`;
* the promise lifetime in seconds (`commitment_ttl_seconds`, calculated from
  the moment a promise is issued);
* pickup points and each point's **total copies for the whole campaign**.

Eligibility is checked only against `exposures`: a reserved assignment or an
unconfirmed/active presentation permit is not enough. Pausing the experiment
after confirmation does not remove eligibility.

### Flexible promises and feasibility

A promise does not reserve a pickup point. It guarantees that the visitor can
redeem one copy at one of the points they accepted when registering. Before
issuing a promise, the service runs a capacitated bipartite matching check:

* left side: every active promise plus the candidate;
* right side: accepted pickup points;
* point capacity: `total_copies - already_redeemed_copies`.

The candidate is issued only when the max flow equals the number of promises.
Waiters are processed by stable `queue_seq`. A waiter that cannot currently be
promised is skipped without changing its sequence, so later fit-able waiters
can still receive promises.

At redemption, the chosen point is deducted and the same matching check is run
for all **other** active promises. If the choice would strand another promise,
the redemption is rejected and the visitor's promise is not consumed. The
status response returns only the points that pass this check now.

Admin capacity reductions use the same invariant: a point total must remain at
least its redeemed copies, and all active promises must remain simultaneously
fulfillable. Existing vouchers and their redeemed point never change.

Expiry is lazy and synchronized with the fake/real clock: every gift request
first expires due promises, then performs its operation and runs the queue.
Reads also perform this pass and return the resulting state, so no background
timer is needed.

### Canonical gift API

Admin endpoints require the same `X-Admin-Token` header as experiment admin
endpoints when `EXPERIMENT_GATE_ADMIN_TOKEN` is set.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST`/`PUT`/`PATCH` | `/api/admin/trial-gift/campaign` | Create or update campaign eligibility, TTL and points/capacities |
| `GET` | `/api/admin/trial-gift/campaign` | Campaign configuration and registration counts |
| `PATCH`/`PUT`/`POST` | `/api/admin/trial-gift/pickup-points/{point_key}` | Change one point's `total_copies` |
| `POST` | `/api/trial-gift/register` | Register with `visitor_id` and accepted `pickup_point_keys` |
| `GET`/`POST` | `/api/trial-gift/status` | `?visitor_id=...` (or JSON body); advances expiry/queue |
| `GET` | `/api/trial-gift/visitors/{visitor_id}` | Gift status alias |
| `POST` | `/api/trial-gift/cancel` | Cancel a waiting or unredeemed promised registration (`DELETE /registrations/{id}` also works) |
| `POST` | `/api/trial-gift/redeem` | Redeem at `pickup_point_key`; returns a voucher |
| `GET` | `/api/trial-gift/pickup-points?visitor_id=...` | Points and, for that visitor, currently selectable points |
| `GET` | `/api/admin/trial-gift/registrations` | Admin queue/state list (`X-Admin-Token`) |

The established `GET /api/visitors/{visitor_id}` response additionally
contains `trial_gift` (and the same object as `gift`).

Common resource-name aliases are also mounted under `/api/trial-gifts`,
`/api/gift(s)`, `/api/gift-campaigns`, and snake_case variants. Requests may
use `version` or `variant`, `capacity`/`quota`/`total_copies`, and
`pickup_point_id` or `pickup_point_key`.

#### Configure

```bash
curl -X POST http://127.0.0.1:8000/api/admin/trial-gift/campaign \
  -H 'Content-Type: application/json' \
  -H 'X-Admin-Token: secret' \
  -d '{
    "key": "trial-2026",
    "name": "Confirmed-version trial gift",
    "commitment_ttl_seconds": 600,
    "eligible_versions": [
      {"experiment_key": "landing", "version": "treatment"}
    ],
    "pickup_points": [
      {"key": "store-a", "name": "Store A", "total_copies": 20},
      {"key": "store-b", "name": "Store B", "total_copies": 10}
    ]
  }'
```

#### Register and poll

```bash
curl -X POST http://127.0.0.1:8000/api/trial-gift/register \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: 8f14...' \
  -d '{
    "visitor_id": "visitor-123",
    "pickup_point_keys": ["store-a", "store-b"]
  }'

curl 'http://127.0.0.1:8000/api/trial-gift/status?visitor_id=visitor-123'
```

A waiting response has `status: "waiting"` and stable `queue_position`. When
the lazy queue reaches the visitor, the response/status has
`status: "promised"`, `commitment_token`, `expires_at`/`expires_at_us`, and
`available_pickup_points`.

#### Redeem, retry and cancel

```bash
curl -X POST http://127.0.0.1:8000/api/trial-gift/redeem \
  -H 'Content-Type: application/json' \
  -d '{
    "visitor_id": "visitor-123",
    "commitment_token": "from-register-or-status",
    "pickup_point_key": "store-b"
  }'
```

A successful response contains `voucher_code` and the fixed pickup point.
Retrying the same commitment redemption returns the same voucher. Each
visitor has at most one `gift_vouchers` row for the campaign. Repeating a
registration while it is `waiting`/`promised` returns the same queue row; an
`Idempotency-Key` header or body `idempotency_key` also makes retries safe
after a terminal response.

```bash
curl -X POST http://127.0.0.1:8000/api/trial-gift/cancel \
  -H 'Content-Type: application/json' \
  -d '{"visitor_id": "visitor-123"}'
```

Cancellation or expiry makes the old registration terminal. It does not
automatically re-enter the queue; a later registration receives a new tail
sequence. State is stored in the same SQLite file and survives restart. There
is no delivery workflow and no UI.

## Frontend contract

1. Call `claim`. On non-2xx, render the ordinary page.
2. If `state == "already_exposed"`, render the returned confirmed variant
   (no further confirmation needed; the exposure already exists).
3. Otherwise call `confirm` with the permit token. Only on success render the
   variant. On failure, render the ordinary page. A permit that is not
   confirmed never counts as an exposure.
4. Honor `expires_at` / `expires_at_us`; do not render from a lapsed permit.

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q
```

The suite uses a fake clock (`tests/conftest.py`) so expiry paths run without
sleeping, and it asserts: direct-only exclusion, non-transitivity, per-visitor
isolation, stable variants across expiry/pause/re-claim, expiry releasing the
block, confirmed exposures blocking permanently, pause voiding only unconfirmed
permits, tag edit effects split between live permits and snapshotted exposures,
the concurrent-tag-edit first-confirm-wins resolution, and real thread races.
