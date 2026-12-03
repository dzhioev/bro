# Trails recording pipeline

Trails is the universal registry for LLM runs across harnesses.
Recorders and readers use the synchronous `TrailsStore` contract;
the `trails` credential selects its concrete backend, and a process without that credential records locally.

`legacy/` holds the store generation being retired.

## Record scheme

- `model.py` owns the start, stored and served documents, and record and tool digests.
  `validate_exported_header` reads an import's input without accepting a served inference or index.
- `projectors.py` owns the lazy `bro.trail_projectors` registry, the fold, the index stamp and the message envelope.
  An index has one stamp for the whole trail.

- `store.py` owns the new `TrailsStore` contract, paging through immutable row windows, and backend dispatch.
  `importing.py` owns the import mark, identity comparison, and digest proof used by store implementations.
- `local.py` writes stores in `store/` under the trails root, beside the legacy layout.
  The atomic header's byte boundary commits the row prefix;
  readers can use that prefix while a writer holds the trail lock.
  The local index file preserves the fold's key order in its summary and row entries.
- `transfer.py` exports committed prefixes without their indexes and streams store directories in fork order.
  An import proves the prefix it skips and seals with the whole source digest even on a rerun.
- `contract_test_helper.py` exercises the local and PostgreSQL stores directly and again through `NetworkStore` over loopback;
  their own test modules cover file and database mechanics.

## Running your own PostgreSQL store

`PostgresStore` supports PostgreSQL 14 through 18, including self-managed databases without AWS.
Install the `trails-server` extra for PostgreSQL support.

Create a database and a login role that can create and use tables in its `public` schema.
As a database administrator, run the following in `psql`:

```sql
CREATE ROLE trails LOGIN;
CREATE DATABASE trails;
\connect trails
GRANT USAGE, CREATE ON SCHEMA public TO trails;
```

Set the role's password with `\password trails` for password authentication,
or configure the server's `pg_hba.conf` for certificate authentication and map the certificate identity to the role.
Use the same role on subsequent opens so it owns the objects it migrates.
The store creates and upgrades its schema when opened.

The `trails` credential uses `backend: postgres` and a `connection` object of libpq keywords.
For a password login over TLS using the system's CA store:

```json
{"backend":"postgres","connection":{"host":"db.example.net","port":5432,"dbname":"trails","user":"trails","password":"<password>","sslmode":"verify-full","sslrootcert":"system"}}
```

For client certificate authentication:

```json
{"backend":"postgres","connection":{"host":"db.example.net","dbname":"trails","user":"trails","sslmode":"verify-full","sslrootcert":"system","sslcert":"/path/to/client.crt","sslkey":"/path/to/client.key"}}
```

For a server certificate issued by your own CA, pass its trust bundle:

```json
{"backend":"postgres","connection":{"host":"db.example.net","dbname":"trails","user":"trails","password":"<password>","sslmode":"verify-full","sslrootcert":"/path/to/ca.crt"}}
```

Backups and failover remain the operator's responsibility.
The store connects directly through libpq; a connection proxy is outside this setup.

To serve the store over HTTP, keep the PostgreSQL configuration above without a `legacy` member in `$BRO_STORE/creds/trails.cred`.
In the same private directory, put the server's token table in `$BRO_STORE/creds/trails_tokens.cred`:

```json
{"tokens":{"recorder":{"token":"<secret>","permissions":["write"]}}}
```

Start `BRO_STORE=/path/to/store trails-server --host 127.0.0.1` behind a reverse proxy that terminates TLS.
Give clients the proxy's `https://` base URL and their own token in their `trails` credential, not the database login or the token table.
The server speaks HTTP to the proxy; certificates and TLS configuration are the operator's responsibility.

## Dual-store transition

A PostgreSQL server credential carrying `legacy` serves both stores and requires the pre-provisioned transition tables.
The legacy backend must be DynamoDB or a local store, so the transition can fence its writes and sweep.
`transition_schema.py` holds their creation and removal statements, separately from the PostgreSQL store's schema revisions.
`transition_file.py` validates and encodes the named-start digests and pending summon pointers carried through the cutover.

Write transactions and the legacy unreported-trail sweep share an advisory lock with the transition commands.
`trails transition` reports the state; `trails freeze` waits for writes in flight and stops recording on both wires without stopping `/v2` imports or administration.
`trails cutover FILE` loads the metadata and switches recording to PostgreSQL while frozen.
`trails cutover --undo` restores legacy service while frozen, until `trails unfreeze` makes the cutover final.
`trails reset` empties the PostgreSQL store and the transition metadata while legacy is serving.
The commands require the administer permission and print the resulting state as JSON.

After cutover, `/v1` reads and non-recording writes answer 410 once admitted.
When unfrozen, the adapter accepts named starts with no initial records, appends, ends and keepalives over `/v1` and writes them to PostgreSQL.
It answers retries by the original named-start digest, including starts imported at cutover.
Other recorders receive an invalid-request response that tells them to update the installation.
`trails complete` requires PostgreSQL to be serving and adds counts to the transition state:
resolved, dropped and pending summon pointers, and declared and pending Claude releases.
Run it before retiring the adapter to recover declarations the recorders could not supply at start.

For the retirement check, read the service's `trails /v1 recorder start trail_id=… host=… workspace=…` and `trails /v1 recorder update-required trail_id=… host=… workspace=…` log lines since cutover.
Values are quoted when present and `None` when unavailable.
These lines identify installations still on `/v1` but do not prove every older session has ended.

### Moving the hosted store

Use a `trails` service credential with read and administer permissions throughout the move.
Rehearse with recording running: time a full snapshot, then convert, import, check and sample the `/v2` reads before `trails reset`.
A rehearsal can see legacy headers and rows from different moments;
review the conversion report and resolve unexplained differences before the window.

During the window:

1. Run `trails freeze` and confirm `trails transition` reports the store frozen and serving legacy.
2. Run `trails snapshot --all --jobs N -o A` and `trails convert --jobs N A -o B`.
   Take the snapshot during the freeze even if `A` already holds a rehearsal copy.
   Stop if conversion fails; keep the snapshot unchanged for verification and repairs.
3. Run `trails check` and confirm it finds no trails, then run `trails import B/store`.
4. Run `trails check --against B/store` and sample the converted trails through `/v2`, including a Claude fork chain, a synthesized native trail, a native run-log trail and the largest trail.
5. Run `trails cutover B/transition.json` and confirm `trails transition` reports PostgreSQL serving while the store is still frozen.
6. Run `trails unfreeze` and confirm the cutover is final and a recorder that held rows during the freeze has caught up.

To abort before unfreezing, run `trails cutover --undo` if the cutover ran, then `trails unfreeze`.
The PostgreSQL copy remains until reset.
After unfreezing there is no rollback: fix the service forward, rebuild a faulty index with `trails reindex`, or convert the source snapshot again and replace the affected trails.
If a trail has grown since the snapshot, use the corrected snapshot rows followed by all the newer rows from an export, and replace while frozen.

With no `legacy` member a PostgreSQL server listens on `/v2` alone and does not read transition state.
A legacy credential without PostgreSQL keeps serving `/v1` alone.

## Legacy architecture

```text
bro · claude recorders                     readers
          │                                  │
          └────────── TrailsStore ────────────┘
                         │
              ┌──────────┴──────────┐
              ▼                     ▼
         LocalStore             NetworkStore
              │                     │ HTTP(S)
              ▼                     ▼
      local JSON/JSONL         trails-server
                                    │ off-loop dispatch
                                    ▼
                               TrailsStore
                              ┌─────┴──────┐
                              ▼            ▼
                         LocalStore   DynamoStore
                                      │
                                 DynamoDB + S3
```

- `legacy/store.py` owns `TrailsStore`, store-neutral errors (`TrailNotFound`, `ToolNotFound`, `AppendConflict`, `TrailCollision`, `TransientUnavailable`, `InvalidRequest`), pagination helpers, recorded-trail rehydration, and credential dispatch.
  `import_trail` is the one concrete write on the contract:
  it drives a backend's `begin_import`, `import_rows`, and `seal_import` over one recorded trail, chunking the rows and carrying each tool blob with the first chunk naming it.
  `resolve_config(store)` is where a process's backend is decided
  — the `trails` credential where it resolves, `local` where it does not, so configuring the credential is what opts a deployment into the service or dynamo backends;
  `selects_local_storage` is the predicate the launch layer asks of a scope it is composing a container for.
  Within a config, a missing `backend` selects `service`;
  `local` and `dynamo` are explicit.
  The `dynamo` branch lazy-imports the server package.
- `legacy/network.py` owns `NetworkStore`, the authenticated wire proxy.
  HTTPS is required except for HTTP loopback hosts.
  It pools its connections, one per request in flight, so concurrent callers never share a socket.
  It retries starts naming an id and sends an unnamed start once.
  It maps not-found, append-conflict, refused-permission, unsupported-operation, and transient transport failures onto the store errors and owns operation-specific retry schedules.
  A 404 becomes `TrailNotFound` only when its body reports the missing trail (`model.trail_not_found_body` is the shape both sides read), and a 409 becomes `TrailHasForks` only when its body names them (`model.trail_has_forks_body`);
  a missing tool blob (`model.tool_not_found_body`) and a start or import collision (`model.trail_collision_body`) are read the same way, and every other 404 surfaces as `HTTPStatusError` carrying what the response said.
  Its concrete `recompute`, `check`, and `relink` methods forward the Dynamo administration endpoints;
  they are not part of `TrailsStore`.
- An attach reopens the trail it names:
  each store clears `end` and restamps the start's own lifetime facts, including `git`, over the header latest-wins, leaving `summoned_by` to the run that opened the trail and the row-folded aggregate to the rows
  — `backends.attached_header` is the one place that decides which fields those are.
  The write is conditional on the extent the verdict was verified against, since an append landing meanwhile would leave the awarded spans off by its length;
  a lost race answers `backends.ATTACH_CONTENDED` and the caller resolves again.
- `legacy/local.py` stores each trail under `<root>/trails/<id>/` as `header.json` and `steps.jsonl`, with tool blobs under `<root>/trails/tools/<sha256>.json` and delete manifests under `<root>/manifests/delete/`.
  Appends are ordinal and `flock`-serialized, headers are atomically replaced, bodies remain inline, and listing preserves the selector/cursor contract.
  Reopening an older trail upgrades and atomically replaces its row stream under the same flock before stamping the header and writing.
  A stale open header gets `end.inference = unreported` when read.
  `stored_trail_ids`, `stored_header`, and `stored_rows` read the layout as written, formats untouched, for a copy that must not upgrade what it carries.
  An import builds its initial trail atomically under `<root>/staging/` and renames it into place with an import mark, so two begins of the same id settle on the rename and transfers refuse the live partial state.
- The local root is the global `bro.workspace.paths.trails_dir` under the runtime state root.
- `TRAILS_DISABLED` (presence-checked) disables a managed session's recorder on either harness.
  It leaves the harness's local run log or transcript intact.
- `server/server.py` serves the backends named by the required `trails` credential.
  `--entries <json>` loads the declared projectors, legacy formats and wire decoders before listening,
  with exactly one declared wire claiming untagged records.
  The hosted image supplies its declaration from `oops/trails/server/entries.json`; `/health` remains an unconditional liveness response.
  On a server with legacy routes, legacy repairs answer 501 where the backend provides no administration surface,
  while `DELETE /v1/admin/trails/{id}` reaches the contract method every legacy backend implements.
  The unreported-trail sweep starts only for a `DynamoStore`.
- `server/dynamo.py` owns `DynamoStore(TrailsStore)`:
  conditional append transactions, indexes, S3 body spill/resolution, UUID reads, and its store-owned thread pool for the spilled-row fan-out.
  Its migrate-on-write rewrites rows conditionally on their stored formats before conditionally advancing the header, so concurrent current-format rows are left alone and an interrupted migration resumes.
  The attributes its keys and indexes read (`gsi_pk`, `forked_from_id`, `segment`) are derived from the header at the write and left out of served headers;
  a header migration keeps them outside the format transform, then rederives them from the upgraded logical header.
  `server/dynamo_types.py` owns Dynamo conversion and row constants.
  `server/operations.py` remains the recompute/check engine and owns the manifested destructive operations, relinking and deletion.
- Stored rows are served rows.
  Claude message projection reparses the row's `body`;
  reads do not add `raw` or `record`.
  Dynamo's `body_s3` fields are resolved back to inline `body` values before a row leaves the store, and every spilled row must carry `body_encoding`.
- `legacy/backends.py` owns the `TrailFormat` contract and the `bro.trail_formats` entry-point registry.
  A format supplies `parse`, `classify`, `project`, `open`, `validate_create`, ownership and native-header display fields, whether its trails require a bro, and its declared emitted message types.
  Optional members are `native_record` (identity by default) and `resolve_lineage`.
  `bro-native-trails` and `bro-claude-trails` supply the native and Claude formats respectively.
  Each is a sibling distribution of its harness under `harnesses/`.
  Reads are format-neutral:
  `start_trail` is the one store method taking format-specific data, in its own `native`, `body`, and `lineage` arguments.
  A server refuses start and import requests naming an uninstalled format.
- `display/` owns the typed process-local display records, immutable scenario presets, stateful presentation core, renderer-neutral block operations,
  the live and recorded adapters, plain stream/retained terminal renderers, and the lazy embedded Textual trail view.
  A structured value renders as YAML (`_yaml.py`)
  — one flow line while it fits, block form with literal scalars once it does not, so an argument carrying code or a shell command reads as its own lines;
  the single-row layouts and the chat appearance keep their one-line form.
  Tool call and result text that is itself JSON is parsed and rendered the same way.
  The recorded adapter validates `/messages`, adapts headers/native steps/navigation rows, renders `git` and opaque `legacy_launch_context` from the header, and collects exact fork-bounded segments.
  It is a view layer only;
  none of its records enter trail storage or server contracts.
- `legacy/formats.py` owns schema-format validation and the ordered header/row upgrade table.
  Missing stored formats mean the first schema, reads upgrade in memory, and a newer format is refused with the unsupported record named.
  A row upgrade may reshape metadata but cannot change its harness body, whose backend storage remains stable through migration.
- `legacy/importing.py` owns what every backend's import does alike:
  the unsealed header a recorded one becomes
  — every field as recorded, the read projections and the fold-owned fields dropped, the server-derived native fold cleared down to the minted lineage cuts, the format label kept —
  the validation of a recorded header's start-owned fields, including `git`,
  the identity two recorded headers are matched on and the mark an import leaves on its header until the seal,
  the parent requirements interpreted through the header's in-memory upgrade and digest verification of every stored or carried tool blob,
  the digest match of rows re-sent over ones already stored,
  and the fields a seal writes from a replay of every row.
  Rows are stored as recorded, each keeping its format, so an imported trail reads through the in-memory upgrades and migrates the next time a writer reopens it.
- `legacy/transfer.py` moves trails whose imports are complete between stores as directories in the local store layout and refuses a source trail whose import is incomplete:
  `export_trails` writes the named trails and every ancestor reachable through `forked_from` and `summoned_by`, parents first, into a `LocalStore` at the output root through the import path, carrying each header and its rows and blobs;
  `import_layout` reads a layout as stored and imports every trail it holds into any store, parents first.
- `legacy/rows.py` owns aggregate folding, row construction, and message projection.
  `replay` folds a whole stored row stream from the minted state, the one fold `recompute`, `check`, and an import's seal share.
  `backends.SERVER_DERIVED_NATIVE_FIELDS` names what the fold owns:
  `validate_create` refuses those fields from a writer, and `AggregateState.replaying` clears them for the recompute/check re-fold.
  `native.lineage_head` (`legacy/lineage.py`) is among them, folded for the harnesses whose adapter resolves lineage.
  Its `cuts` are the exception the fold does not derive:
  the spans the mint verdict awarded, written once at start and carried through the replay seed.
  Client-side stores and recorders do not import `bro.trails.server`.
- **Recorder placement:**
  core `record/recording_map.py` owns the session recording map and item-to-step spans;
  `record/settling.py` probes and verifies its entries under the record permission.
  `record/spine.py` owns the shared write spine and starts whose minted ids are persisted before sending,
  and `record/session.py` the managed session a recorder runs in
  — the header `location` and `git`, plus the launch line under `native.ride_command`, read off the environment the session's launcher published (`bro/reference/ride.md`, "Forwarded env vars"),
  so a trail carries them whichever harness records it.
  Each engine distribution owns its recorder:
  `bro-native` contributes `bro.native.trail_recorder`, while `bro-claude` contributes `bro.claude.trail_recorder`.
  They may import the core store contract, schema, formats, and write spine, never the reverse.
- Trail formats mint lineage only when starting a trail, and a trail's step ids are its rows' line ordinals in local storage.
  Writers cannot mutate an edge;
  the Dynamo operator can repair one through manifested `relink`, and audits detect copied records across trails.
- Bro tool schemas are content-addressed and referenced by `tools_sha256` on a row;
  `legacy/model.py` owns its digest.

Writer-reported outcomes use `end.reason`.
Absence of a writer verdict is represented as `end.inference = unreported`, not as a failure verdict.

## Surfaces

- `server/v2.py` serves the record-scheme store under `/v2` when the app is given that store.
  Long operations stream heartbeats and end with one result or error object.
  Responses preserve key order, including in projected arguments, tool-result content, attachments and usage.
- `network.py` implements the `service` backend over `/v2`.
  See `NetworkStore.export_snapshot` for the consistency of an export over separate header and row requests.

- `legacy/model.py` owns `TRAIL_FORMAT`, `StartRequest`, the `git` header vocabulary and validator, shared validation constants, trail/step/lineage records, and body helpers.
  `StartRequest.from_wire()` / `to_wire()` is the one start-envelope validator;
  harness-native validation and body opening remain in each store.
  A step id is an ordinal in rows and lineage pointers.
- Core `record/spine.py` owns start, ordinal extent validation, batched appends, liveness, and ending;
  `bro.native.trail_recorder` records the session run's log as line rows.
  `bro.claude.trail_recorder` records each stretch of a Claude transcript as a trail of its own, deciding its edge from the recording map.
- `POST /v1/trails` starts from `body.records`, resolving `lineage` evidence when the request carries it.
  The response reports whether it `created` a trail, names the recording trail and the `extent` its writer appends from, and adds the verdict (`adopted`, `chunks`, and either `forked_from` or `attached`) where evidence was carried.
  A request without lineage evidence may name its `id`, validated by `bro.base.lulid.is_lulid`:
  a free id creates a trail with `start_sha256`, the digest of the canonical wire request including its id and body.
  A repeated request answers the existing trail at its current extent when that digest matches and no import is writing it;
  every other occupied id is a `model.trail_collision_body` collision.
  A contended start with no committed owner answers 503 so the named request can be retried.
  The digest is immutable and travels through export and import.
  `forked_from` accepts an optional `kind` (`resume`, `trail`, or `branch`), kept in the header and the typed pointer;
  `summoned_by` accepts no kind.
  201 is for a trail that was minted;
  a repeated named start, a declined adoption, and an attach create nothing, so they answer 200.
  `POST /v1/trails/{id}/records` appends at `offset`.
  A committed retry returns the current extent without folding again;
  any other extent mismatch is a conflict.
- `/steps` returns the native stream and `/messages` its generalized projection.
  A page carries `next`, the cursor of the page after it or null past the last row, and `through`, the last step ordinal it evaluated, which a `/messages` type filter does not shorten.
  Large bodies remain inline over the wire.
- `GET /v1/tools/{sha256}` serves a tool blob by digest under the read permission, answering `model.tool_not_found_body` when the store holds none.
- Bro projection decodes each `llm_call` through its recorded wire, deriving reasoning, assistant text, tool calls and terminal status, with service tier and non-completed stop on the call event.
  A refused native leg also carries the `stopped` extra on its `llm_call` step; it remains projected and counted although it never entered the conversation.
  Its text-bodied native kinds are system prompts, user inputs, and notifications, each projected under its own message type.
  Untagged records use the wire claiming legacy records; a wire unavailable to the reader leaves the whole record as one `harness_event`.
- Claude projection reads the transcript record a row carries, decoding assistant content through the `messages` wire.
  What claude puts into the model's input without the model or a person writing it
  — every `attachment` record, its system-prompt snapshot among them, and a task notification whether it opened a turn or was queued into one —
  projects to a `notification` whose `event` names it: the attachment type, or `task-notification`.
  A prompt queued mid-turn from any other origin is a `user_input`, like the `user` record it would have been at a turn's start.
- Header responses expose provider-raw usage by model.
  Usage-count normalization belongs to the wire decode side, not the trail format.
- List queries accept any combination of the selectors `harness`, `bro`, and `forked_from`, matching the trails that satisfy every one given,
  plus the common time range and opaque cursor.
- `GET /v1/inventory` serves pages of `ids` and a `next` cursor under the read permission.
  It scans the DynamoDB header table with strong consistency rather than reading the eventually consistent listing index.
- `DELETE /v1/admin/trails/{id}` removes a trail's rows and whatever they spilled, after writing a manifest of the header and rows it takes.
  Tool blobs are content-addressed and shared across trails, so no single trail's delete removes one.
  A trail some fork still points at is refused with the children named:
  a fork's chain walk resolves every ancestor, so a `forked_from` is never left pointing at nothing.
- `POST /v1/admin/trails/{id}/import`, `/import/rows`, and `/import/seal` are the import wire under the administer permission:
  begin creates the header unsealed, marked with the extent and end it was recorded with, and answers an existing trail as itself when it is the same import under way or a sealed trail with the same header, extent and end;
  a chunk stores rows verbatim from an offset, verifies by digest the ones already present, and adds none past the recorded extent or to a sealed trail;
  seal refuses until every recorded row is stored, then refolds the aggregate, records the end and drops the mark.
  A different trail under the same id answers `model.trail_collision_body`, so a restart over a partly imported run converges.
- `cost.py` prices the projected `llm_call` messages of one trail through the provider named by `native.llm.type`.
  `trail_cost` returns `None` instead of a partial total when any call is unpriced, while `strict_trail_cost` raises naming it;
  neither function follows lineage or summon edges.
- `rewind.py` (`rewind`) is the reader CLI for every harness, working through `TrailsStore`:
  it owns argument parsing, queries, follow polling, regex matching, and grep context, while every `show`, `steps`, `list`, `tree`, and `grep` record renders through the matching display preset.
  A `show`, `steps`, or `grep` snapshot reads its trail through `TrailsStore.collect_steps` / `collect_messages`, which fetch the step range as concurrent windows, and `--follow` continues on the sequential page cursor.
  `steps` prints every stored record whole.
  `tree` shows each edge's kind beside its step, and `show` names it at each chain boundary when present.
- `admin.py` (`trails`) is the operator CLI beside it.
  `export`, `delete` and `migrate` operate on the legacy store; `import`, `check` and `reindex` use the service's `/v2` routes.
- `trails snapshot --all -o DIR [--jobs N]` copies the legacy service's inventory under the read permission, without importing into a local store.
  Start in an empty output directory or reuse a directory owned by an earlier snapshot attempt.
  Freeze writers for a complete point-in-time copy.
  The command reads each trail's served header, streams its counted row prefix with inline bodies, and copies its referenced tool lists into the legacy local layout.
  Every run reads the inventory, headers and counted rows afresh:
  equal headers do not prove equal rows.
  Reruns reuse content-addressed tool blobs and prune trails absent from the new inventory.
  A successful run publishes `snapshot.json` with the inventory capture time and then `inventory.json`, a sorted JSON array of trail ids.
- `trails convert [--jobs N] DIR -o OUT` reads a completed legacy snapshot without contacting the service.
  The number of workers does not change the output bytes.
  Run it with an empty destination outside the snapshot, where it writes `store/`, `report.json` and `transition.json`.
  A conversion holds a shared snapshot lock so a snapshot refresh cannot replace its inputs between passes.
  The converter accepts legacy millisecond UTC starts and legacy `+00:00` end and liveness times with six or no fractional digits.
  It reports each normalization to the record scheme's UTC timestamp format as a fill.
  `report.json` separates blocking findings from legacy fills and other differences that do not stop the move;
  the command returns nonzero after writing the report if a blocking check failed.
  Rerun `snapshot` before converting a copy that lacks capture metadata.
- `trails import [--replace] [--jobs N] DIR` streams the whole store directory under the administer permission.
  A child trail starts importing after its in-directory fork parent has sealed.
  Rerun an interrupted import against the same directory to verify the stored prefix and resume at its end.
  `--replace` discards existing rows, index and tool attachments in PostgreSQL before transferring a trail anew, and refuses a trail whose stored extent exceeds the incoming extent.
  If the replacing begin loses its reply, first try a plain import; explicitly request replacement again if the old trail is still there.
- `trails check [--against DIR] [ID…]` verifies row order, extent and record digests under the administer permission.
  With a directory it also compares trail digests and extents;
  without ids it checks the whole store, reports the count, and requires matching inventories when comparing.
- `trails reindex [--stale] [ID…]` rebuilds indexes under the administer permission.
  Use `--stale` on its own to rebuild only stale indexes, or give ids to rebuild those trails from the start.
  With neither, it rebuilds every trail returned by the store check.
- `legacy/contract_test.py` runs the same contract suite against `LocalStore` and `NetworkStore` over a real loopback aiohttp server backed by `LocalStore`, the import wire and the blob read among it;
  `legacy/transfer_test.py` round-trips layouts between local stores;
  `harnesses/claude/trails/bro/claude_trails/lineage_test.py` drives the Claude resolver over a real store.
  `harnesses/claude/harness/bro/claude/trail_recorder_test.py` drives the adapter-owned recorder over one.
  `legacy/network_test.py` owns transport/retry/error mapping;
  `server/dynamo_test.py` owns Dynamo mechanics over moto-emulated DynamoDB and S3.
  `server/dynamo.py` owns the table, key, and index schema consumed by that fixture and by `bro.oops.cdk.trails.TrailsServerStack`.

## Service auth

Bearer auth is mandatory outside an explicit loopback-only `TRAILS_ALLOW_NO_AUTH=1` server run (`--trails-allow-no-auth`).
The hosted backend comes from the `trails` credential and the tokens it accepts from `trails_tokens`, a server-side credential of its own
— a client holds the one token it presents, never the table naming every token there is.
Credential schemas are documented in `bro/setup/AGENTS.md`.

`server/auth.py` owns the vocabulary.
Each token is named and carries its own set of the three permissions, which are independent:
a session's token records without reading, an analyst's reads and records, an operator's administers.
Every route declares the permission it demands, and a handler reaching the router without a declaration is answered 500 rather than served open.
Under `/v2`, a recording append requires write, while all three import routes, including import rows, require admin alone.
