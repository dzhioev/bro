# Trails recording pipeline

Trails is the universal registry for LLM runs across harnesses.
Recorders and readers use the synchronous `TrailsStore` contract.
The [Trails reference](../reference/trails.md) owns the user-facing record scheme, store selection, service setup and commands.

## Record scheme

- `model.py` owns the start, stored and served documents, and record and tool digests.
  `validate_exported_header` reads an import's input without accepting a served inference or index.
- `projectors.py` owns the lazy `bro.trail_projectors` registry, the fold, the index stamp and the message envelope.
  An index has one stamp for the whole trail.
- `store.py` owns the `TrailsStore` contract, paging through immutable row windows, and backend dispatch.
  `importing.py` owns the import mark, identity comparison, and digest proof used by store implementations.
- `local.py` writes stores in `store/` under the trails root.
  The atomic header's byte boundary commits the row prefix;
  readers can use that prefix while a writer holds the trail lock.
  The local index file preserves the fold's key order in its summary and row entries.
- `transfer.py` exports committed prefixes without their indexes and streams store directories in fork order.
  An import proves the prefix it skips and seals with the whole source digest even on a rerun.
- `contract_test_helper.py` exercises the local and PostgreSQL stores directly and again through `NetworkStore` over loopback;
  their own test modules cover file and database mechanics.

- `record/recording_map.py` maps stretches of a local record file to ordinal spans in trails.
  `record/settling.py` probes the extent under the write permission and verifies a mapped tail through a duplicate append.
  `record/spine.py` persists a minted id before sending its start and tracks the open trail's extent and liveness.
  `record/session.py` supplies managed-session facts from the launcher environment.
- `wire.py` bounds append batches by both record count and encoded body size, allowing a single oversized record to travel alone.

## HTTP service

- `server/server.py` opens the store named by the required `trails` credential.
  `--entries <json>` loads the declared projectors and wire decoders before listening.
- `server/v2.py` serves the store over `/v2`.
  Long operations stream heartbeats and end with one result or error object.
  Responses preserve key order, including in projected arguments, tool-result content, attachments and usage.
- `network.py` implements the `service` backend over `/v2`.

## Readers

`display/` owns the display records, presets and renderers.
Structured values render as YAML, using block form with literal scalars when a flow line does not fit.
The recorded adapter takes launch context from `run.launch_context`, and projected messages and native lines from the store contract.
Finite reads collect ordered row windows concurrently;
follow reads only the rows beyond its cursor.
`reading.py` handles a local projection fallback from the trail prefix.
`cost.py` prices one trail's projected `llm_call` messages through the provider named by `run.recipe.type`.
`trail_cost` returns `None` instead of a partial total when any call is unpriced, while `strict_trail_cost` raises naming it;
neither follows lineage or summon edges.

## Service auth

`server/auth.py` parses and resolves the server's `trails_tokens` credential.
Each API route declares the permission it demands;
a handler reaching the router without a declaration is answered 500 rather than served open.
