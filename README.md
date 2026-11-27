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
