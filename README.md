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
| POST | `/api/admin/identities/merge` (alias `/api/admin/visitors/merge`) | `{"source_visitor_id","keep_visitor_id"}` — merge two identity groups |
| GET | `/api/admin/identities/{visitor_id}` | Identity group and primary id |
| GET | `/api/admin/round` | – |

`ttl_seconds` defaults to 300 and is capped at 3600.

Errors use one envelope:

```json
{"error": {"code": "visitor_conflict", "message": "...", "details": {...}}}
```

Codes: `visitor_conflict`, `experiment_paused`, `already_exposed`,
`permit_rejected` (`permit_not_found`, `permit_visitor_mismatch`,
`permit_used`, `permit_voided`, `permit_expired`), `not_found`,
`unauthorized`, `validation_error`, `conflict`,
`gift_merge_already_redeemed`, `http_error`.

## Identity groups and admin merges

The same person may first browse under an anonymous visitor id and later take
part in experiments or register for a trial gift under a logged-in id.  The
external identity system decides that two ids are the same person; an
administrator then records that decision with an identity merge.  This service
performs no identification itself, never splits a group and serves no page.

### Merge operation

`POST /api/admin/identities/merge` (the alias
`POST /api/admin/visitors/merge` is mounted too) requires the usual
`X-Admin-Token` and accepts:

```json
{"source_visitor_id": "anon-123", "keep_visitor_id": "user-456"}
```

Common aliases are accepted for the fields: `source_id`/`source`/
`anonymous_id`/`from_visitor_id` and `keep_id`/`keep`/`target_visitor_id`/
`primary_visitor_id`.  Both ids are grouped lazily, so merging ids that have
no history yet is allowed.  The response returns the surviving
`primary_visitor_id` (always the kept group's *current* primary id, not
necessarily the literal `keep_visitor_id`), every `members` id, and summaries
of the experiment and trial-gift changes.  `GET
/api/admin/identities/{visitor_id}` returns the same identity description.

```bash
curl -X POST http://127.0.0.1:8000/api/admin/identities/merge \
  -H 'Content-Type: application/json' \
  -H 'X-Admin-Token: secret' \
  -d '{"source_visitor_id": "anon-123", "keep_visitor_id": "user-456"}'
# -> {"merged": true, "idempotent": false,
#     "primary_visitor_id": "user-456",
#     "members": ["anon-123", "user-456"],
#     "experiment": {"voided_permits": 2, ...},
#     "trial_gift": {"campaigns": [...]}, ...}
```

Membership is stored in `identity_groups` / `identity_members`; every merge is
append-only audited in `identity_merge_log`.  Historical rows (exposures,
permits, assignments, gift records, settlement orders and batches) always keep
their original visitor id -- merging only changes group membership.

Repeating a merge whose two ids already share a group is idempotent: it returns
`"idempotent": true` and never voids a newly issued permit or changes a
registration.  After a merge, presenting either id to any experiment or
trial-gift endpoint acts on the same person.

### Experiment-side folding

* **Confirmed exposures are immutable history.** Their original visitor id,
  variant, confirmation time and the mutually-exclusive tag snapshot are never
  modified.  Every old exposure keeps constraining the merged person's new
  experiments.
* **One surviving version per experiment.** If several members confirmed the
  same experiment, the earliest confirmed variant governs future claims; a
  same-confirmation-time tie resolves to the lexicographically smaller original
  visitor id.  With no confirmed exposure, the earliest reserved assignment
  wins.  Reserved assignments converge on that variant; a first claim by a
  member with no history inherits it instead of hashing a fresh variant.
* **Unconfirmed permits are voided.** All still-active presentation permits of
  both groups are voided (`voided_reason: "identity_merged"`, lapsed ones first
  marked expired), so the frontend must re-claim.  New exposures still record
  the original visitor id of the current visit.
* **Reads distinguish history from the current version.**
  `GET /api/visitors/{visitor_id}` now carries an `identity` block and, per
  experiment, an `effective_variant` plus separate `confirmed_exposures`
  (each with its original visitor id) while the legacy
  `reserved_variant`/`confirmed_exposure` fields remain for the requested id.
  Any member id returns the same person-level view.

### Trial-gift-side folding

A qualifying confirmed exposure of *any* member id makes the person eligible.
The merge folds each affected campaign independently and only touches
campaigns the two groups actually use:

* **Both groups already redeemed the campaign** → the whole merge is rejected
  with `gift_merge_already_redeemed` (HTTP 409) and neither side changes.
* **One side redeemed** → its voucher is kept untouched and every other live
  registration/promise of the merged person is cancelled.
* **Neither side redeemed** → at most one live registration survives: an active
  promise outranks a waiting entry; within the same kind the earlier
  `queue_seq` wins.  Expired promises do not participate.  The winner keeps its
  queue position, accepted pickup points and promise deadline; losers are
  cancelled and their revoked promises can never be honoured.

Cancelled registrations release their share, and each affected campaign then
advances its queue under the normal rules.  The kept registration or voucher
can be operated with any member id; retrying a completed redemption still
returns the original voucher, and one person can never hold two vouchers for a
campaign.

### Concurrency and settlement

The merge runs in one `BEGIN IMMEDIATE` transaction together with the
experiment and gift folding, so a claim, confirmation, registration or
redemption observes either the complete pre-merge or the complete post-merge
state.  All state is in the same SQLite file and survives a restart.  Revenue
settlement is deliberately unaffected: orders keep the original visitor id
they were submitted with, attribution of new revisions still follows that id,
and delivered batches are never rewritten.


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

## Revenue settlement ledger

Finance settles the **net revenue** (`paid_amount - refunded_amount`, both
non-negative integers in the smallest currency unit; refunds can never exceed
the amount paid) of order revisions by experiment version. There is exactly
**one** ledger, enabled once and never modified. It lives in the same SQLite
database, changes nothing about presentation permits or the trial-gift
campaign, talks to no payment system, and records no click or behavioural
detail.

### Configuration and attribution

Enabling names the participating experiments and the pre-payment look-back
window (seconds, inclusive at both ends). The configuration is immutable:
a second enable call is rejected with `settlement_already_configured`.

Attribution is decided only when an order is **first seen** or when a newer
revision changes the paying visitor or the payment time:

* only *confirmed exposures* of that visitor in a named experiment count —
  reserved assignments and unconfirmed permits are not exposures;
* the confirmation time must fall in `[paid_at - lookback, paid_at]`;
* the most recently confirmed qualifying exposure wins; ties resolve to the
  smallest experiment key lexicographically, and the exposure's confirmed
  version is used;
* no qualifying exposure means the order is attributed to no version;
* a money-only revision keeps the existing attribution (including "none"),
  and exposures confirmed after the order exists never rewrite it;
* pausing an experiment does not revoke an already-confirmed exposure.

### Revisions

The order system submits complete snapshots with a positive integer
`revision`. Revisions may skip numbers. The highest revision number seen is
the current effective revision of an order; older snapshots never change
state. Re-sending the current revision with identical content is a no-op;
the same revision number with different content is rejected
(`revision_conflict`, HTTP 409). Orders without attribution are still stored
and their latest valid revision stays queryable.

Each order revision moves through three states: `current` (the one effective
revision), `superseded` (demoted by a newer revision before any close) and
`settled` (captured by a batch). At most one row per order is ever `current`,
enforced by a partial unique index.

### Closing batches

A close names a caller-provided `batch_id` and covers every revision that took
effect since the previous close (the first close reaches back to enablement).
For each order it compares the previously settled attribution and net with
the current ones and settles **only the signed difference**:

* attribution moved: reverse the old net out of the old version (negative),
  post the new net to the new version (positive);
* same version: post only the net change;
* the unattributed side posts nothing.

The response contains the non-zero-difference order lines and signed totals
grouped by experiment and version. A batch with no differences is confirmable
as an explicit empty batch. Re-posting or querying the same `batch_id` always
returns the original, immutable result — later refunds and corrections appear
as differences in subsequent batches instead of rewriting delivered results.

Every mutation runs in `BEGIN IMMEDIATE`, so a revision is committed wholly
before or wholly after a close: nothing is missed or settled twice. The close
scans only the `current` rows via a partial index — never settled history,
unrelated orders or other visitors' exposures — and all state survives a
service restart.

### Settlement API

All endpoints require the same `X-Admin-Token` as other admin endpoints when
`EXPERIMENT_GATE_ADMIN_TOKEN` is set.

| Method | Path | Purpose |
| --- | --- | --- |
| `PUT`/`POST` | `/api/admin/settlement/config` | Enable the ledger once: `{"experiment_keys": [...], "lookback_seconds": N}` |
| `GET` | `/api/admin/settlement/config` | Read the immutable configuration |
| `POST` | `/api/admin/settlement/orders` | Submit one full order revision snapshot |
| `GET` | `/api/admin/settlement/orders/{order_id}` | Current effective revision and attribution |
| `POST` | `/api/admin/settlement/batches/close` | Close `{"batch_id": "..."}`; retry-safe |
| `GET` | `/api/admin/settlement/batches/{batch_id}` | Fetch a delivered batch (identical to the close response) |
| `GET` | `/api/admin/settlement/batches` | List batches in close sequence |

#### Enable and submit

```bash
curl -X PUT http://127.0.0.1:8000/api/admin/settlement/config \
  -H 'Content-Type: application/json' -H 'X-Admin-Token: secret' \
  -d '{"experiment_keys": ["landing", "checkout"], "lookback_seconds": 3600}'

curl -X POST http://127.0.0.1:8000/api/admin/settlement/orders \
  -H 'Content-Type: application/json' -H 'X-Admin-Token: secret' \
  -d '{
    "order_id": "ord-123",
    "revision": 1,
    "visitor_id": "visitor-123",
    "paid_at": "2026-11-27T09:30:00+08:00",
    "paid_amount": 12500,
    "refunded_amount": 0
  }'
```

`paid_at` must carry a timezone offset (e.g. `Z` or `+08:00`); it is
normalized to an integer microsecond instant. The submission response reports
`status` (`accepted` / `unchanged` / `ignored_stale`), `change`
(`created` / `amount` / `attribution_and_amount` / `none`) and the resolved
`attribution` (`null` when unattributed).

#### Close and reconcile

```bash
curl -X POST http://127.0.0.1:8000/api/admin/settlement/batches/close \
  -H 'Content-Type: application/json' -H 'X-Admin-Token: secret' \
  -d '{"batch_id": "fin-2026-11"}'
```

```json
{
  "batch_id": "fin-2026-11",
  "seq": 1,
  "opened_at": "1970-01-01T00:00:00.000000Z",
  "closed_at": "2026-11-27T10:00:00.000000Z",
  "previous_watermark_us": 0,
  "watermark_us": 1795812000000000,
  "lines": [
    {
      "order_id": "ord-123",
      "old": null,
      "new": {
        "attribution": {"experiment_key": "landing", "experiment_name": "landing", "version": "treatment"},
        "net_amount": 12500,
        "revision": 1
      },
      "entries": [
        {"experiment_key": "landing", "version": "treatment", "signed_net_amount": 12500}
      ]
    }
  ],
  "totals": [
    {"experiment_key": "landing", "version": "treatment", "signed_net_amount": 12500}
  ]
}
```

A later partial refund of the same order settles on the same version as a
single negative delta; a revision that moves the order to another version
produces one reversal and one new posting. Repeating the close with
`fin-2026-11`, or calling `GET .../batches/fin-2026-11`, returns exactly the
payload above.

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

The settlement suites (`tests/test_settlement_*.py`) additionally cover the
immutable one-time configuration, inclusive look-back and recency/tie-break
attribution, money-only revisions keeping attribution, revision skipping and
same-number conflicts, signed delta settlement across batches (refunds,
reversals, version moves, empty batches), retry/query idempotency, index-backed
close scans, real-thread revision/close races, and durability across a service
restart.
