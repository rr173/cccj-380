# Tactile transfer leaflet service

Fixed-page, fixed-width tactile transfer leaflets built from a structured route
and a versioned phrase-to-braille-cell table. The service computes each
orientation independently, records page-level reviews against exact content,
issues both directions as one set, and lets a reader decode a held issue using
its issue number and the orientation it was printed in.

No natural-language translation is performed. Route text is a list of token
references into a conversion table; page numbers are computed, never hand
written.

## Run

```sh
python3 -m tactile serve --port 8000     # HTTP service on 127.0.0.1:8000
python3 -m tactile serve --state state.json
                                         # same, durable across restarts
python3 -m tactile demo                  # print the built-in sample layout
python3 -m tactile demo --json           # same, machine readable
```

There are no third-party dependencies; Python 3.10+ with the standard library
is enough. Without `--state` the service keeps everything in memory, which is
what the existing release tests rely on.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Tests are deterministic and re-runnable; every test that needs HTTP starts its
own server on an ephemeral port. The suite covers geometry invariants, every
break rule, both failure modes and their reasons, marker/digit repagination,
minimal fill order, the full review/issue/read lifecycle, review scoping after a
table revision, the HTTP surface, and the physical kit closure (registration
atomicity, reservations, handover, recalls, returns, idempotency, restart and
recall-vs-delivery ordering).

## Content model

A **route** has a `route_id`, `geometry`, a pinned `table_version`, an optional
`footer`, and two directions, `origin` and `destination`. Geometry is
`line_width` × `page_lines` cells; the last `footer_lines` lines of every page
are reserved for the footer, so `content_lines = page_lines - footer_lines`.

Each direction has an ordered list of items:

* `instruction` — an ordered list of tokens.
* `fork` — a heading and a list of options, each option a label plus the marker
  id it leads to.

A token is one of:

* `{"phrase": "key"}` — cells looked up in the table.
* `{"marker": "item_id"}` — rendered as the actual decimal page number of that
  item in the direction being laid out.
* `{"glue_before": true}` / `{"glue_after": true}` — never break at this side.

The footer may also use `{"page": true}`, the reserved page-number placeholder.
It renders the face's own page number as decimal digits.

A table defines `version`, `separator`, optional `clusters`,
`no_break_before`, `no_break_after`, `phrases`, all ten `digits`,
`marker_prefix` and `marker_suffix`. Cell strings carry no whitespace; tokens
are the only place spacing is expressed.

Marker ids are logical identities shared by both directions; the page each
marker resolves to is per-direction, so the two faces can paginate differently.
A marker may only be referenced inside the direction that contains the item —
otherwise the leaflet would point at a page holding unrelated content.

## Layout rules

* Lines are exactly `line_width` cells wide at most; every page has exactly
  `page_lines` lines, footer reserved lines included. Padded lines are written
  as empty strings so the physical page never changes height.
* A separator cell is printed between tokens that stay on one line and is
  dropped when a line break happens at a token boundary.
* Phrases may be broken between cells, but never inside a table `clusters`
  entry, after a `no_break_after` cell, or before a `no_break_before` cell.
  A token boundary inherits the same restriction when either adjacent cell is a
  no-break cell or the tokens are glued.
* Markers and page placeholders are atomic — their digits are never split.
* An instruction may span lines but never pages. A fork stays entirely on one
  page and every one of its options is exactly one line.
* Page numbers are decimal digits encoded one cell at a time through the
  table's `digits`. A page number that gains a digit is wider, which can push
  content onto another page. Layout is iterated until the page each marker
  prints agrees with where its target actually lands. If it cycles, the layout
  fails with `page_numbering_unstable`; no leaflet is emitted.
* Among valid layouts, the fewest total pages wins, then earlier pages and
  lines are filled first. Line breaking is a minimum-line-break dynamic program
  over the atoms (ties resolve to the longest earliest line); page packing then
  fills pages greedily in reading order, which is optimal for the page count of
  a contiguous ordered partition. Because pages are only ever added after the
  previous one is full, and lines only after the previous one is full, earlier
  pages and lines are packed before later ones.
* If no compliant layout exists, creation returns HTTP 422 `layout_invalid`
  with a machine-readable `reason` and the exact item/field, e.g.
  `missing_phrase`, `unbreakable_span`, `item_too_tall`, `fork_option_wraps`,
  `footer_overflow`, `page_numbering_unstable`, `unresolved_marker`. Nothing is
  stored.

## Review and issue

* Creating an artifact produces a pending release (a draft), covering both
  directions.
* Preview shows the draft, including a `page_digest` per face and the exact
  lines and footer that will be printed. `readable` is false until issue.
* A review names `orientation`, `page` and the face's `page_digest`. Digest
  mismatch is `409 content_mismatch`; a review against a superseded draft is
  `409 stale_review`; neither is recorded.
* A table or route revision creates a new pending release. The previous draft
  becomes `superseded`. Sign-offs carry over only for faces whose reader-facing
  bytes are unchanged *and* which are not part of the reader-affecting change
  set.
* "Reader-affecting" is computed from what a reader touches, not from the
  changed phrase alone: a face is affected when its printed cells changed, when
  a page number printed on it changed, or when pagination moved content on or
  off it (including the face's padded shape). Faces that only print a reference
  to a page that moved are affected too.
* The diff and carry-over are measured against the last **issued** release, not
  against an abandoned draft, so a review never silently inherits an
  intermediate state.
* Publishing requires every face of the release's `requires_review` set to be
  signed. Missing faces are listed. Issue covers both directions together.
* A revision that removes pages drops them from `requires_review` (they no
  longer exist); the diff still reports them under `removed`.
* Withdrawing an unissued artifact is allowed; withdrawing an issued one is
  refused, because readers already hold its page numbers.

## Reading

`GET /api/artifacts/{id}/read?orientation=…&release_id=…` reads an issued
release; omitting `release_id` reads its latest issue and counts as a problem if
there is none. `GET /api/issues/{issue}?orientation=…` decodes a held issue
using its issue number and the original direction. A marker resolves to the page that
item occupies in that direction of that issue. A marker that only exists in the
other direction returns `404 marker_not_in_direction` rather than a page number
that would send the reader somewhere wrong.

Issue numbers are `{artifact suffix}-{NNN}` and are burned only on issue.

## Physical kits

An issue is the logical leaflet. Physical copies are tracked separately, keyed
by the issue number a reader holds; issuing and reading keep exactly the
meaning described above.

A **batch** is one print run of one direction of one issued issue: a batch
number, the issue, `origin` or `destination`, and how many usable sheets it
contains. A batch is only accepted for an issue that has actually been issued. A
`GET /api/batches/{id}` reports `quantity`, `consumed` and `remaining`.

A **kit** is one physical two-face set with a unique kit number. Its two sheets
may come from different batches, but both must be the same issue and must
carry the direction they are placed in. Registering kits at a station is all
or nothing: a recalled batch, a direction or issue mismatch, a kit number that
appears twice (in the request or already in the store), or a shortage in any
named batch rejects the whole request and consumes nothing. Kit numbers are
compared in natural order (`K-2` before `K-10`) wherever choices are made.

A station **order** names an issue and a quantity. Open orders for the same
station and issue are filled in creation order, and within each only the
shortfall is filled; already-valid reservations are kept. Candidate kits are
in-stock kits at that station for that issue, taken in kit-number order. Orders
may therefore be partly reserved, and `GET /api/orders/{id}` always reports the
current `reservations`, `reserved_count` and `shortfall`. Registering new kits
or revoking reservations refills immediately under the same rules.

**Handover** is all-or-nothing and happens once. `POST /api/orders/{id}/deliver`
must name the complete current reservation, exactly. A list naming the order's
old reservation after a recall has refilled it is refused
(`delivery_does_not_match_reservation`), so a request holding stale kit numbers
never hands over different physical kits by accident. A partly reserved order
cannot be delivered (`not_fully_reserved`).

A **recall** is per batch and permanent. Every kit with a sheet from that batch
is isolated: in-stock and reserved kits become `quarantined` (reservations are
revoked); delivered kits get a `pending_return` obligation. Affected station/issue
orders are refilled from remaining valid stock at once. Because the two faces
can be different batches, either batch can be used to trace a kit:
`GET /api/batches/{id}/kits` lists every kit carrying a sheet from it, with
station, order and status, so two recalls of the same kit resolve to the same
record. A kit has at most one return obligation ever; a second recall only
adds its batch id to that obligation, and a collected obligation stays collected
even if it is recalled again. `GET /api/returns?batch=` lists obligations for a batch, including ones for kits
that were delivered first and recalled later.

Recall re-checks `required_batches` and `required_issues`: a registration whose
batches were recalled between staging and commit is rejected as a whole.

A delivered or returned kit is never distributed again. `POST /api/returns` with
the kit numbers collects pending obligations and is the only way a kit moves to
`returned`.

### Kit states

| State | Meaning |
| --- | --- |
| `in_stock` | at the station, available |
| `reserved` | held for one open order |
| `quarantined` | isolated by a recall, still physically at the station |
| `delivered` | handed over, no recall yet |
| `pending_return` | handed over and recalled; must be collected |
| `returned` | collected; never reissued |

### Ordering guarantees

Recall and handover take the same lock, so they are ordered, not interleaved.
If the handover commits first the kits are `delivered` and the recall turns them
into `pending_return` obligations. If the recall commits first the kits are
quarantined and the old handover request fails rather than delivering them.

All write endpoints take an **idempotency key** (`Idempotency-Key` header, or
`idempotency_key` in the body). The same key with the same canonical request
body returns the stored response byte-for-byte and does not re-execute; the
same key with different content is `409 idempotency_conflict`. Failures are not
stored, so a rejected request can be corrected and retried under its key.

With `--state FILE`, every successful mutation atomically rewrites the state
file (artifacts, releases, batches, kits, orders, deliveries, return
obligations and idempotency records) and start-up restores it. Registered batches
therefore remain usable for further registration and tracing after a restart.

### Fulfillment API

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/batches` | register a press batch |
| GET | `/api/batches/{id}` | batch counts and kit numbers |
| GET | `/api/batches/{id}/kits` | trace every kit from this batch |
| POST | `/api/batches/{id}/recall` | recall permanently, cascade to kits |
| POST | `/api/kits` | register kits into a station, all or nothing |
| GET | `/api/kits/{id}` | kit state, batches, order, return, history |
| GET | `/api/stock?station=&issue=` | station stock and state counts |
| POST | `/api/orders` | create an order and reserve what is available |
| GET | `/api/orders/{id}` | current reservation, shortfall, returns |
| GET | `/api/orders?station=&issue=` | list orders |
| POST | `/api/orders/{id}/deliver` | hand over the whole reservation once |
| POST | `/api/returns` | collect returned kits |
| GET | `/api/returns?batch=&status=&station=&issue=` | return obligations |
| GET | `/api/issues/{issue}` | issue detail plus its batches and kits |

## HTTP API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | liveness |
| GET | `/api/schema` | request-shape documentation |
| GET | `/api/tables` | built-in table versions |
| POST | `/api/artifacts` | `{"route": …, "table": …}` → draft |
| GET | `/api/artifacts/{id}` | artifact plus current release |
| POST | `/api/artifacts/{id}/revise` | `{"table": …}` and/or `{"route": …}` |
| POST | `/api/artifacts/{id}/supersede` | `{"reason": …}` withdraw a draft |
| GET | `/api/artifacts/{id}/preview?orientation=` | draft faces and digests |
| GET | `/api/artifacts/{id}/read?orientation=` | read the latest issue |
| GET | `/api/releases/{id}` | release detail, diff, pending faces |
| GET | `/api/releases/{id}/preview?orientation=` | preview a named release |
| POST | `/api/releases/{id}/review` | `{"reviewer", "faces": [...]}` |
| POST | `/api/releases/{id}/publish` | issue the set |
| GET | `/api/issues/{issue}?orientation=&marker=&page=` | decode a held issue |

Errors are JSON: `{"error": {"code", "message", "details": [...]}}`. The
fulfillment endpoints use `fulfillment_conflict` (409) for refused kit
operations, `idempotency_conflict` (409) for key reuse, and list one detail per
problem found (e.g. `batch_recalled`, `orientation_mismatch`, `duplicate_kit`,
`insufficient_quantity`, `not_fully_reserved`,
`delivery_does_not_match_reservation`, `already_delivered`).

## Example

```sh
curl -s -X POST localhost:8000/api/artifacts \
  -H 'content-type: application/json' \
  -d "$(python3 -c 'import json; from tactile.samples import demo_payload; print(json.dumps(demo_payload()))')"
```

After publishing, the issue number printed by the response is the key for the
physical side. A complete closure example:

```sh
ISSUE=<artifact suffix>-001

# One batch per face, of that issued issue.
curl -s -X POST localhost:8000/api/batches -H 'content-type: application/json' \
  -H 'Idempotency-Key: b-origin' \
  -d "{\"batch_id\":\"B-OR-1\",\"issue\":\"$ISSUE\",\"orientation\":\"origin\",\"quantity\":50}"
curl -s -X POST localhost:8000/api/batches -H 'content-type: application/json' \
  -H 'Idempotency-Key: b-dest' \
  -d "{\"batch_id\":\"B-DE-1\",\"issue\":\"$ISSUE\",\"orientation\":\"destination\",\"quantity\":50}"

# Make and place kits; faces from the same issue, possibly different batches.
curl -s -X POST localhost:8000/api/kits -H 'content-type: application/json' \
  -H 'Idempotency-Key: k-1' \
  -d "{\"station\":\"central\",\"issue\":\"$ISSUE\",
       \"kits\":[{\"kit_id\":\"K-1\",\"batches\":{\"origin\":\"B-OR-1\",
       \"destination\":\"B-DE-1\"}}]}"

# Order, hand over, then recall the origin face.
curl -s -X POST localhost:8000/api/orders -H 'content-type: application/json' \
  -d "{\"station\":\"central\",\"issue\":\"$ISSUE\",\"quantity\":1}"
curl -s -X POST localhost:8000/api/orders/ord_0001/deliver \
  -H 'content-type: application/json' -H 'Idempotency-Key: d-1' \
  -d '{"kit_ids":["K-1"]}'
curl -s -X POST localhost:8000/api/batches/B-OR-1/recall \
  -H 'content-type: application/json' -d '{"reason":"embossing defect"}'

# The handed-over kit is now pending return; collect it so it can never be reissued.
curl -s -X POST localhost:8000/api/returns -H 'content-type: application/json' \
  -d '{"kit_ids":["K-1"],"collected_by":"courier"}'
```

The response's `current_release.faces` carries the digests to post back to
`/api/releases/{id}/review`; then `publish`; then read.

## Module map

* `tactile/model.py` — route/table validation, errors, digests.
* `tactile/layout.py` — cell breaks, wrapping, pagination, stable numbering.
* `tactile/store.py` — releases, review scoping, diffing, issue.
* `tactile/preview.py` — draft preview.
* `tactile/reader.py` — issue numbers and marker decoding.
* `tactile/fulfillment.py` — press batches, kits, orders, handover, returns, recalls.
* `tactile/service.py` — composition, idempotency, durable state file.
* `tactile/server.py` — HTTP handler; `tactile/__main__.py` — CLI.
* `tactile/samples.py` — two sample table versions and a sample route.
