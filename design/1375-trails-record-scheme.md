# Design: the trail store's record scheme, and the hosted store on PostgreSQL

This file is the specification of [#1375](https://github.com/dzhioev/bro/issues/1375).
It lives on the branch `design/1375-trails-record-scheme`, which is never merged:
the pull request that carries it is its design review only.

## 1. Goal, scope and constraints

Goal: the trail store keeps one rule.
A row is one line of a harness's record file, kept as it was written;
the header says once which file that is and what its lifetime declared;
and everything the store computes is an index that can be dropped and rebuilt.
The hosted store moves from DynamoDB and S3 to PostgreSQL in the same migration, so that every stored trail is rewritten once,
and the local store holds the same documents in the files it keeps today.

This design replaces that of [#1174](https://github.com/dzhioev/bro/issues/1174) (`design/1174-trails-postgres.md` on `design/1174-trails-postgres`), which moved today's documents to PostgreSQL as they are.
It keeps #1174's infrastructure decisions, with the changes §20 records.

What it enables, for example:

- A run log format or a Claude Code release that did not exist when the server was deployed is recorded as it is:
  an append checks an offset and never reads a record.
  The rows are served raw until a projector for them is installed (§4).
- A record no projector can read is one unreadable row of a trail that went on recording.
  Today the store refuses the append, and the session's recording stops.
- An append is one transaction at any size, so no recorder meets a batch the store kept in part.
- A tool result of several megabytes is one row, and nothing spills to object storage.
- A fix to how usage is counted is a new projector revision and a recompute.
  No stored row and no declared fact changes.
- [#1166](https://github.com/dzhioev/bro/issues/1166)'s message search adds its table to the index,
  and [#1331](https://github.com/dzhioev/bro/issues/1331) sums `index.usage` over a run's trails.
- [#1303](https://github.com/dzhioev/bro/issues/1303)'s trail resume reads record texts and writes them back in order (§15).
- The move stops no session:
  a recorder of #1303's landing 2 keeps running through the window and catches up from its record files (§12.3).

The owner settled the design's decisions between 2026-11-26 and 2026-11-29;
§20 records each one and the section that applies it.

Out of scope, each with where it belongs:

- message search (#1166) and a run's usage total (#1331), which this design only enables;
- recording from the host, a session's own trail reads, and a SQLite local store, which waits for them ([#1288](https://github.com/dzhioev/bro/issues/1288));
- trail resume, which #1303 revises on this scheme (§15);
- recorder resilience within a lifetime ([#1189](https://github.com/dzhioev/bro/issues/1189), [#1320](https://github.com/dzhioev/bro/issues/1320), [#1356](https://github.com/dzhioev/bro/issues/1356))
  and subagent transcripts ([#528](https://github.com/dzhioev/bro/issues/528));
- listing trails by summoner ([#524](https://github.com/dzhioev/bro/issues/524));
- serving reads from the standby, connection proxies, monitoring and alarms, and automated restores;
- the race in which a fork is started while its parent is being deleted, which every store has today and this design leaves as it is;
- the deploy scripts' reading of the image's `latest` tag, on which nothing here depends (§12.4).

Constraints:

- core imports no other workspace member, and client-side stores and recorders never import `bro.trails.server`;
- framework code stays consumer-neutral, so nothing outside the hosted deployment assumes AWS;
- a session's `trails` token may hold the record permission alone (`bro/trails/AGENTS.md`, "Service auth"),
  so nothing a recorder does needs the read permission;
- backward compatibility of interfaces is not a constraint (`AGENTS.md`, "Conventions"),
  but the trails in the hosted store are data:
  every one is converted, and the conversion is checked (§11);
- existing sessions and workspaces, the trails in local stores and the trail stores of retained benchmark runs are not data to keep:
  nothing converts or reads them (§7.4);
- from the cutover on, the hosted store serves recorders of #1303's landing 2 and later alone (§10.3);
- no file, pull request or task of this work carries prices or private infrastructure details:
  account ids, regions, hostnames, measured costs;
- a violated assumption fails fast, teardown goes through context managers,
  and no outcome depends on one process's write landing before another's read unless a signal establishes the order.

## 2. Concepts

Terms the repository already defines, as this design uses them:

- **Record file** — a file a harness writes to hold a conversation, in a format the harness owns:
  a native run log or a Claude Code transcript (`design/1303-unified-resume.md`, §2, where it is the "local record").
  A **lifetime** is one run of a session's harness program,
  and a **stretch** is what one lifetime adds to one record file.
- **Recorder** — the daemon beside a managed session that writes its trails:
  `bro.native.trail-recorder` and `bro.claude.trail-recorder`.
- **Canonical JSON** — a value as `bro.trails.model.canonical_json_bytes` encodes it:
  sorted keys, no whitespace, UTF-8.

Terms this design introduces:

- **Trail** — the recording of one stretch:
  a header and an ordered stream of rows.
- **Row** — one stored line, `{trail_id, step, sha256, record}`.
  Its **step** is its ordinal in the trail, from 0.
  Its **record** is one line of the record file, as text.
  Its **record digest**, `sha256`, is the SHA-256 of the record's UTF-8 bytes, in lower-case hex.
- **Extent** — the number of rows a trail holds.
- **Record format** and **record version** — the name of the kind of record file a trail's rows come from, and that file's own format number.
  The header declares both once (§3.6).
- **Declared members** — the header members a start request sets and nothing changes afterwards:
  `record`, `forked_from`, `summoned_by` and `run`.
- **Store members** — the header members the store keeps itself:
  `id`, `schema`, `started_at`, `last_alive_at`, `end`, `extent`, `start_sha256`, `tools`, and `importing` while an import runs.
- **Edge** — a trail's `forked_from`:
  the trail and step that hold the last line of its history (§3.3).
- **Summon pointer** — a trail's `summoned_by`:
  the tool call that summoned the session it records (§3.3).
- **Tool list** — the tools one `llm_call` request offered, stored once under its **tool digest**, the SHA-256 of its canonical JSON (§3.4).
- **Projector** — the code that reads the records of one record format (§4.1).
  Its **revision** is a number that changes whenever what it computes could change.
- **Index** — what a projector folded from a trail's rows:
  a **trail index** on the header and a **row entry** per row (§4.2).
  Its **stamp** is `by`, the projector and revision that computed it, and `through`, the number of rows it covers.
- **Message** — one unit of the generalised conversation a projector computes from a row (§4.3).
- **Store layout** — the shape of headers and rows, and of the files or tables that hold them.
  `schema` on a header is its version.
- **Store directory** — a directory in the file layout of §7.1:
  a local store, an export, or a party member's private store.
- **Hosted store** — the store the deployed trails-server serves.
  The **legacy store** is today's, on DynamoDB and S3,
  and the **legacy wire** is its HTTP interface under `/v1`.
- **Named start** — a start request that names its trail's id, as every recorder since #1303's landing 2 sends.
  A **landing-2 recorder** is one of that landing, which sends named starts over the legacy wire,
  and an **older recorder** is one from before it.
- **Transition state**, **freeze** and **cutover** — the server-side switch between the two stores (§10.1).
  **The window** is the time the hosted store spends frozen while its trails move (§12.3).
- **Snapshot** and **converted directory** — the raw copy of the legacy store, and the store directory converted from it (§11).

## 3. The scheme

### 3.1 Rows

1. A trail's rows are numbered from 0 without gaps, and a stored row never changes.
2. A record is text that encodes as UTF-8.
   That is its only rule:
   the store never parses a record, and a record need not be JSON.
3. The record digest covers the record's UTF-8 bytes alone, never a wrapper around it.
4. A row is served as `{trail_id, step, sha256, record, index}`,
   `index` being its row entry, or null where the index does not cover it (§4.2).

### 3.2 The header

```json
{"id": "01m7k0a3pq-7hd2m1xw-c0ffee42", "schema": 1,
 "record": {"format": "bro", "version": 2, "id": "01m7k09zzr-55aa0b1c-9d8e7f60"},
 "forked_from": {"trail_id": "01m7a4q2ms-0t3c9k1d-4b5a6c7d", "step": 9, "kind": "resume"},
 "run": {"harness": "bro", "version": "0.1.0", "bro": "dev", "hold": "guided", "interactive": true,
         "surface": "call", "recipe": {"type": "openai", "model": "gpt-6.1-sol"},
         "launch": "ride along --repo … dev", "location": {"host": "…", "workspace": "…"}, "git": {"branch": "…"}},
 "started_at": "2026-11-20T10:00:00.000000Z", "last_alive_at": "2026-11-20T10:41:07.120000Z",
 "end": {"at": "2026-11-20T10:41:07.120000Z", "reason": "ok"},
 "extent": 27, "start_sha256": "5f0c…", "tools": ["9f2c…"],
 "index": {"by": "bro@1", "through": 27, "usage": {"gpt-6.1-sol": {"input_tokens": 91230, "output_tokens": 4410}},
           "kinds": {"system_prompt": 1, "user_input": 4, "llm_call": 12, "tool_result": 10}, "turns": 4}}
```

| Member | Kept by | Value |
|---|---|---|
| `id` | the store | the trail's id: 1 to 64 characters of `[0-9A-Za-z-]`; a start names a `lulid` (`bro.base.lulid`) |
| `schema` | the store | the version of the store layout the document is in, `1` |
| `record` | the start | `{format, version, id?}`: the record format, a name matching `[a-z][a-z0-9-]*`; the record version, a non-negative integer; and the record file's id, its file name without the suffix, where the recorder knows it |
| `forked_from` | the start | the edge, absent on a root (§3.3) |
| `summoned_by` | the start | the summon pointer, absent where the session was not summoned or its summoner had no trail yet (§3.3) |
| `run` | the start | what the lifetime declared, below |
| `started_at` | the store | the store's clock when the start created the trail |
| `last_alive_at` | the store | the store's clock at the trail's last append, end or keepalive |
| `end` | the store | null while the trail is open, else `{at, reason, detail?}` |
| `extent` | the store | the number of rows |
| `start_sha256` | the store | the digest of the start request (§5.1); absent on a trail imported without one |
| `tools` | the store | the tool digests attached to the trail, in the order they were first attached (§3.4) |
| `importing` | the store | the import mark, present while an import runs (§5.5) |
| `index` | a projector | the trail index, or null (§4.2) |

Every time is the store's clock as a `%Y-%m-%dT%H:%M:%S.%fZ` UTC string, as today.

`run` is an object the store keeps as sent.
It knows these members and refuses a start in which one of them has another type:

| Member | Type | Meaning |
|---|---|---|
| `harness` | non-empty string, required | the harness that ran the lifetime |
| `version` | string | the framework version that ran it |
| `harness_version` | string | the release of the harness's own program, where that is not the framework's, as Claude Code's is |
| `bro` | non-empty string | the persona |
| `hold` | non-empty string | the session's hold |
| `interactive` | boolean | a conversation, or a one-shot run |
| `surface` | non-empty string | the driving surface |
| `recipe` | object | the LLM recipe the lifetime ran |
| `launch` | string | the launch line |
| `location` | object | where the session ran |
| `git` | object | the attached tree's state |
| `subject` | string | a subject the launcher declared |

Any other member is kept untouched, so a launch fact added later needs no change to the store.
The store reads `harness` and `bro` for the list selectors (§5.4) and interprets nothing else;
what sits inside `recipe`, `location` and `git` is the recorder's.

`end.reason` is `ok`, `raised` or `error`, and `detail` is a string.
An end a recorder reports carries a non-empty `detail` for `raised` and `error` (§5.3);
an imported end may lack it, as some recorded before this design do.

A header served for a trail whose stored `end` is null and whose `last_alive_at` lies an hour or more in the past carries
`end: {at: <last_alive_at>, inference: "unreported"}`.
Nothing is stored:
a writer that comes back advances `last_alive_at`, and the trail reads as open again.

### 3.3 Edges and summon pointers

- `forked_from` is `{trail_id, step, kind}`:
  the trail that holds the history, the last step of it the history includes, and how the trail came to continue it
  — `resume`, `trail` or `branch` (`design/1303-unified-resume.md`, §4.1).
  An edge recorded before #1303's landing 1 has no `kind`.
- `summoned_by` is `{trail_id, step?, call_id?}`:
  the summoner's trail, the row holding the `llm_call` whose response made the summon, and the id of that tool call as the record carries it.
  `call_id` requires `step`.
  A summoner that knows no step, as a Claude session does not, names the trail alone.
- Neither is checked against the store at a start:
  the trail it names may live in another store, and a summoner's row may not have arrived yet.
- Readers walk `forked_from` from a trail to its root, and a trail some edge names is not deleted (§5.6).
  Nothing walks `summoned_by`.

A pointer names a tool call by its id because the id is part of the record:
it means the same under any projector, where a position among a projector's messages would not.

### 3.4 Tool lists

A tool list is a JSON array, the `tools` of one `llm_call` request.
It is stored once, under the SHA-256 of its canonical JSON, the digest `bro.trails.model.tools_sha256` computes and a native step line names in `tools_sha256`.

An append that carries a tool list attaches it to the trail (§5.2), and the header lists the digests attached.
So an export carries a trail's tool lists without reading its rows.
Tool lists are shared between trails, and nothing deletes one.

### 3.5 Three contracts

| Contract | Owner | Where its version lives | When it changes |
|---|---|---|---|
| the store layout | the store | `schema` on the header | the store migrates itself (§7.2, §8.3) |
| the record | the harness that writes the record file | `record` on the header, declared once by the recorder | nothing blocks: rows are stored as sent, and views wait for a projector |
| the index and the messages | the projector for the record format | `index.by` | the index is recomputed (§4.4) |

- No row carries a version.
  A trail is one lifetime's stretch of one file, so one declaration on the header is exact.
- A reader that meets a `schema` newer than it knows refuses the document, naming both versions.
- The store uses `record` for one thing:
  choosing the projector.
  A start that declares a format or a version no installed projector reads is accepted like any other.

### 3.6 Record formats

| `format` | The record file | A record | `version` |
|---|---|---|---|
| `bro` | a native run log (`harnesses/native/harness/bro/native/run_log.py`) | one step line of the log | the log's own `open.format`: 1 or 2. Version 0 marks step lines the conversion synthesised from rows recorded before run logs existed (§11.3) |
| `claude` | a Claude Code transcript | one line of the transcript | 1: JSON Lines in which a line names the release that wrote it in its own `version` member |

- A run log's other entries are not rows.
  `open` gives the start its `record` and `run`, a `tools` entry is a tool list, and `end` is the trail's `end`.
  So step n of a log is step n of its trail, as today.
- The Claude Code release a lifetime runs is a declared fact, `run.harness_version`.
  It is not the record version, because every Claude Code update would then declare a version no deployed projector has seen.
  Version 1 changes only if the transcript stops being lines that describe themselves.
- A harness that comes to write a second kind of record file registers a second format name.

### 3.7 Example

The native trail of §3.2 forks from a root, `01m7a4q2ms-0t3c9k1d-4b5a6c7d`, at its step 9.
Step 12 of the fork is an `llm_call` whose response calls `summon` under the call id `call_Zx81`,
and the summoned session runs the Claude harness:

```json
{"id": "01m7k2v9ha-3ke81pzt-77aa12bc", "schema": 1,
 "record": {"format": "claude", "version": 1, "id": "5a0c1f0e-2b7d-4c1a-9e55-0d2f6a7b8c90"},
 "summoned_by": {"trail_id": "01m7k0a3pq-7hd2m1xw-c0ffee42", "step": 12, "call_id": "call_Zx81"},
 "run": {"harness": "claude", "version": "0.1.0", "harness_version": "2.1.322", "bro": "eyebro", "hold": "unattended",
         "interactive": true, "surface": "ride", "recipe": {"type": "anthropic", "model": "claude-opus-5-5"},
         "launch": "ride solo … eyebro", "location": {"host": "…", "workspace": "…"}},
 "started_at": "2026-11-20T10:12:30.000000Z", "last_alive_at": "2026-11-20T10:19:02.500000Z",
 "end": {"at": "2026-11-20T10:19:02.500000Z", "reason": "ok"},
 "extent": 212, "start_sha256": "c41e…", "tools": [],
 "index": {"by": "claude@1", "through": 212, "usage": {"claude-opus-5-5": {"input_tokens": 310, "output_tokens": 8120}},
           "kinds": {"user": 31, "assistant": 88, "attachment": 9, "mode": 21, "ai-title": 20, "last-prompt": 43},
           "turns": 3, "subject": "Review the append path", "state": {"last_billed": "msg_01Qz"}}}
```

Two of its rows, and one of the native trail's:

```json
{"trail_id": "01m7k2v9ha-3ke81pzt-77aa12bc", "step": 7, "sha256": "d2a4…",
 "record": "{\"type\":\"assistant\",\"timestamp\":\"2026-11-20T10:13:05.120Z\",\"version\":\"2.1.322\",\"message\":{\"id\":\"msg_01Qy\",…}}",
 "index": {"ts": "2026-11-20T10:13:05.120Z", "kind": "assistant", "usage": {"input_tokens": 4, "output_tokens": 310}}}

{"trail_id": "01m7k2v9ha-3ke81pzt-77aa12bc", "step": 8, "sha256": "07be…",
 "record": "{\"type\":\"mode\",\"mode\":\"default\"}",
 "index": {"ts": null, "kind": "mode"}}

{"trail_id": "01m7k0a3pq-7hd2m1xw-c0ffee42", "step": 13, "sha256": "81f3…",
 "record": "{\"turn_index\":2,\"call_index\":5,\"tool_name\":\"bro__summon\",\"call_id\":\"call_Zx81\",\"is_error\":false,\"body\":\"…\",\"kind\":\"tool_result\",\"at\":\"2026-11-20T10:19:03.000000Z\"}",
 "index": {"ts": "2026-11-20T10:19:03.000000Z", "kind": "tool_result"}}
```

Row 8 carries no time of its own, so its entry's `ts` is null.

## 4. Projectors and the index

### 4.1 The projector

A projector is an object a distribution registers under the entry-point group `bro.trail_projectors`, named after the record format it reads.
Two distributions registering one name is an error, and a projector is loaded only when a trail of its format is read or written.

| Member | What it is |
|---|---|
| `format` | the record format it reads |
| `revision` | a positive integer |
| `versions` | the record versions it reads |
| `fold(index, step, record)` | the next trail index and the row's entry, from the trail index so far and one row |
| `messages(step, record, entry)` | the row's messages, from the record and its row entry |
| `message_types` | the message types it may emit |
| `owner(header)` | the declared fact a listing shows as the trail's owner, or none |

1. A projector is total.
   `fold` and `messages` return a result for any text:
   a record it cannot read gets a row entry with a null `kind`, changes nothing else in the index, and projects to one `harness_event` carrying the text.
2. `fold` is a function of its arguments alone.
   Folding a trail's rows in order from the empty trail index, `{"usage": {}, "kinds": {}, "turns": 0}`, gives one result wherever it runs.
3. `messages` depends on its arguments and on the wire decoders installed beside it:
   an `llm_call` whose wire is not installed projects to one `harness_event`, as today.
4. The revision changes with every change that could alter a `fold` or a `messages` result.
5. A store has **the projector for a trail** when a projector is registered for the trail's `record.format` and its `versions` hold the trail's `record.version`.

`bro-native-trails` registers `bro` and `bro-claude-trails` registers `claude` (§4.5, §4.6).
Neither needs its harness or a provider SDK.

### 4.2 The index

The trail index is one JSON object:

| Member | Value |
|---|---|
| `by` | the stamp's projector, `<format>@<revision>` |
| `through` | the stamp's row count: the index covers steps 0 to `through` − 1 |
| `usage` | provider-raw usage by model, numeric leaves summed over the billed rows |
| `kinds` | the number of rows of each kind |
| `turns` | the number of user turns |
| `subject` | a subject the records name, where they name one |
| `state` | whatever the projector needs to fold the next row, where it needs anything |

The store sets `by` and `through`;
every other member is `fold`'s.

A row entry is an object with `ts`, the record's own time or null, and `kind`, the record's kind or null,
plus whatever the projector's `messages` needs of the fold, such as the usage a Claude row is billed for.

An index is in one of three states:

- **absent** — the store holds none, and the header's `index` is null;
- **current** — its `by` names the projector the store has for the trail, and its `through` equals the extent;
- **behind** — anything else:
  it covers fewer rows than the trail holds, or another revision computed it.

The index is one function of the whole trail, so it has one stamp, on the header, and no row carries one.
Rebuilding a trail's index replaces all of it in one atomic step:
one transaction in PostgreSQL (§8.2), one file replacement in a store directory (§7.2).

### 4.3 Messages

A message is `{type, ts, source: {step, index}, …}`, in the vocabulary `/messages` serves today (`bro/trails/AGENTS.md`, "Surfaces"):
`system_prompt`, `user_input`, `notification`, `llm_call`, `reasoning`, `assistant`, `tool_call`, `tool_result`, `error` and `harness_event`, each with the members it has today.

`source.step` is the row the message comes from.
`source.index`, the **message index**, numbers the messages of one row:
0 for the row itself, and from 1 for the parts of a response.
It tells a display's messages apart and nothing stored refers to it, so a projector revision may number parts differently.

Messages are computed when they are read and never stored.

### 4.4 When a store computes the index

1. **A start**, and an import's begin, creates the trail with the empty index, stamped `through` 0, when the store has the projector for the trail.
2. **An append** advances the index when the store has the projector for the trail and the index was current before it:
   it folds the appended rows in the same write.
   An append never rebuilds an index and never fails because of one:
   an error in projector code is logged and leaves the index where it was.
3. **A read of one trail** — its header, its rows or its messages — first brings the index current, when the store has the projector for the trail:
   by folding on from `through` when the stamp names that projector, and by rebuilding from step 0 otherwise.
   When that attempt fails or outlasts the request's time bound, a header or a rows read is answered with the index as stored,
   and a messages read is refused as transiently unavailable, naming `trails reindex`.
4. **A list** serves every header with its index as stored, and computes nothing.
5. **`reindex`** rebuilds a trail's index from step 0 under no time bound (§5.7).
6. **Without the projector for the trail** a store computes nothing.
   It serves the header with the index it holds, which may be null, and the rows with their entries;
   a messages read answers that the store has no projector, naming the format and version (§5.8).

A reader therefore sees how far the index goes from the header alone:
`index` null, or `index.through` against `extent`, and `index.by`.
A reader that is answered "no projector" and has one itself reads the trail's rows from step 0, folds them to get their entries, and computes the messages locally;
one that has none shows the rows raw and says so.

For example, a server is deployed with `claude@2` while every Claude trail's stamp says `claude@1`.
A list still shows the `claude@1` index.
`rewind show` of one trail rebuilds that trail's index before it answers.
A live trail's next append leaves its index behind, and the next read of the trail rebuilds it.
`trails reindex --stale` rebuilds the rest in one pass.

### 4.5 The `bro` projector

It reads versions 0, 1 and 2.
A record is a step line:
a JSON object with a `kind` among the step kinds (`system_prompt`, `user_input`, `notification`, `llm_call`, `tool_result`, `error`), an `at`, and a `body`.

- The row entry is `{ts: <at>, kind}`.
- `fold` counts the row under its kind;
  adds a turn for a `user_input`;
  and for an `llm_call` whose `body.response.usage` is an object adds it under `body.response.model`, or under `unknown`.
  It keeps no `state`.
- `messages` is today's projection:
  an `llm_call` decoded through the wire its `wire` names, or through the wire that claims untagged records where it names none;
  the text kinds under their own types;
  a `tool_result` with its `tool_name`, `call_id` and `is_error`.
- `owner` is `run.bro`.
- The three versions read alike.
  Versions 1 and 2 differ in the log's `open` entry and in `session_at` on step 0, neither of which the projector reads.
  A version-0 line may lack `wire` and `turn_index` and carry fields recorders of the time kept, which pass through.

### 4.6 The `claude` projector

It reads version 1.
A record is a transcript line:
a JSON object with a `type`, and a `timestamp` on the lines that have one.

- The row entry is `{ts: <timestamp or null>, kind: <type>}`, plus `usage` on a row that is billed.
- `fold` counts the row under its kind.
  It adds a turn for a `user` line with a message that is neither `isMeta` nor made of tool results alone.
  It takes the first non-empty `aiTitle` of an `ai-title` line as `subject`.
- **Billing.**
  Claude Code writes one response as several lines that share `message.id` and repeat its usage.
  An `assistant` line bills when its message carries a `usage` object, its model is not `<synthetic>`, the line is not an `isApiErrorMessage`,
  and its `message.id` differs from `state.last_billed`, or it has no id.
  A billing line adds its usage under its model, becomes `state.last_billed`, and carries the usage in its row entry.
- `messages` is today's projection:
  an `assistant` line decoded through the `messages` wire, with one `llm_call` message on a billed row;
  a `user` line as a `user_input`, as `tool_result`s, or as a `notification`;
  an `attachment` as a `notification` or, for a queued prompt, a `user_input`;
  any other line as a `harness_event`.
- `owner` is `run.location.workspace`, as today.

The billing rule compares with the last billed id alone, so `state` stays one id however long the trail.
§22 records that it reproduces the billing stored for 400 sampled trails.

## 5. Store operations

`TrailsStore` (`bro/trails/store.py`) is the contract every store implements:
the local store, the PostgreSQL store, and `NetworkStore`, which forwards it over the wire of §6.
Each operation below states what it takes, what it does, and what it refuses;
the store that holds the trail enforces every rule, so a rule holds whichever client sends the request.

### 5.1 Start

Input: `{id, record, forked_from?, summoned_by?, run}`.

- The store refuses, as an invalid request:
  any other member, or a member that is null;
  an `id` that is not a `lulid`;
  a `record`, an edge, a summon pointer or a `run` that is not of §3.2's and §3.3's shapes;
  an edge without a `kind`.
- The **start digest** is the SHA-256 of the request's canonical JSON.
- Where the id is free, the store creates the trail:
  `started_at` and `last_alive_at` are now, `end` is null, `extent` is 0, `tools` is empty, `start_sha256` is the start digest.
  It answers `{id, started_at, extent: 0, created: true}`.
- Where the id holds a trail whose `start_sha256` is the start digest and which carries no import mark,
  it creates nothing and answers `{id, started_at, extent, created: false}` with that trail's values.
- Any other trail under the id is a collision.

A start carries no rows.
A recorder mints its id, keeps it, and sends the same request until it is answered, so a start whose answer was lost creates no second trail.

### 5.2 Append

Input: a trail id, `offset`, `records`, a list of texts, and optionally `tools`, an object of tool lists by digest.

- The store refuses, as an invalid request:
  a negative `offset`;
  a record that is not text or does not encode as UTF-8;
  a tool list whose canonical JSON does not have the digest it is sent under.
- A trail the store does not hold answers "trail not found".
- With e the trail's extent and n the number of records:

  | Condition | Result |
  |---|---|
  | `offset` = e | the records become rows e to e + n − 1; the tool lists are stored where absent and attached where not yet attached; `extent` becomes e + n; `last_alive_at` is now when n > 0; the index advances (§4.4). Answer `{extent: e + n, appended: n}` |
  | n > 0, `offset` + n = e, and the rows from `offset` on have the records' digests | nothing changes. Answer `{extent: e, appended: 0, duplicate: true}` |
  | anything else | an append conflict carrying `offset` and e |

- An append is all or nothing:
  no reader sees some of its rows, and a failure leaves none.
- An append does not look at `end`.

An append of no records is therefore the probe a recorder with the record permission alone uses:
it is answered with the extent when `offset` equals it and with a conflict naming the extent otherwise.
An append sent again after its answer was lost is answered as a duplicate.

For example, a trail holds 7 rows.
An append at offset 7 with 2 records answers `{extent: 9, appended: 2}`.
The same request again answers `{extent: 9, appended: 0, duplicate: true}`.
An append at offset 7 with two other records is a conflict, `offset` 7 against extent 9.
An append at offset 9 with no records answers `{extent: 9, appended: 0}`.

### 5.3 End and keepalive

- `end(trail_id, reason, detail?)` sets `end` to `{at: now, reason, detail?}` and `last_alive_at` to now.
  `reason` is `ok`, `raised` or `error`, and `detail` is required and non-empty for `raised` and `error`;
  anything else is an invalid request.
  An end over an earlier one replaces it.
- `keepalive(trail_id)` sets `last_alive_at` to now.
- Both answer "trail not found" for a trail the store does not hold.

### 5.4 Reads

- `get_trail(trail_id)` — the header, with its index (§4.4) and the inferred end of §3.2.
- `list_trails(harness?, bro?, forked_from?, since?, until?, cursor?, limit?)` — one page of the headers that match every selector given, newest first by `(started_at, id)`.
  `harness` and `bro` match `run.harness` and `run.bro`, `forked_from` matches `forked_from.trail_id`, and `since` and `until` bound `started_at`, both inclusive.
  A page holds 1 to 100 headers.
  It answers `{trails, next}`, `next` being an opaque cursor, or null after the last page.
- `get_rows(trail_id, after?, limit?)` — one page of rows in step order, from the step after `after`.
  A page holds 1 to 500 rows.
  It answers `{rows, next, last}`:
  `last` is the step of the last row the page evaluated, or null for an empty page,
  and `next` is `last` where rows follow it, else null.
- `get_row(trail_id, step)` — one row.
- `get_messages(trail_id, types?, after?, limit?)` — the messages of one page of rows, optionally of the given types alone.
  It answers `{messages, next, last}`, `next` and `last` as for the rows the page evaluated, which a type filter does not shorten.
- `get_tool(digest)` — one tool list, or "tool list not found".

A read of one trail sees one state of it:
the rows a page holds are rows the header it was read under counts.
A page read without a `limit` has the size it has today.

### 5.5 Import

An import stores a trail recorded elsewhere, with its recorded times and outcome.
It needs the administer permission.

1. `begin_import(header)` takes an exported header:
   the declared members and the store members, without `index`.
   The store validates it as a start's request, except that the id is any trail id,
   and requires `started_at` and `last_alive_at`, an `end` that is null or `{at, reason, detail?}`, an `extent`, and `tools`.
   The trail its `forked_from` names must be stored already, unless the store was opened to accept edges into other stores (§7.3).
   - Where the id is free, the store creates the trail with the declared members, `started_at`, `last_alive_at` and `start_sha256` as recorded,
     `extent` 0, `end` null, no tool list, and the **import mark** `importing: {extent, end, tools}` holding the recorded values.
     It answers `{trail_id, extent: 0, created: true}`.
   - Where the id holds a trail with the same declared members, `started_at` and `start_sha256`,
     and either the same import mark or no mark and the same `extent`, `end` and `tools`,
     it answers `{trail_id, extent, created: false}` with the stored extent.
   - Any other trail under the id is a collision.
2. The rows travel through `append` (§5.2), with the trail's tool lists.
   On a trail that carries an import mark, an append leaves `last_alive_at` alone and refuses rows past the mark's extent.
3. `seal_import(trail_id)` answers `{trail_id, extent, duplicate: true}` for a trail without a mark.
   It refuses while the stored extent is not the mark's, or a tool digest the mark lists is not attached.
   Otherwise it sets `end` to the mark's and removes the mark, and answers `{trail_id, extent}`.

A start under the id of a trail that carries an import mark is a collision (§5.1), and a transfer refuses to read such a trail as its source.
An import that died is run again:
the begin answers the stored extent, the importer sends the rows from there on, and the seal finishes it.
The destination computes its own index (§4.4);
none travels.

### 5.6 Delete

`delete_trail(trail_id)` needs the administer permission.
It refuses, naming them, while any trail's `forked_from` names the trail.
Otherwise it removes the header, the rows, the index and the trail's tool attachments, and answers `{trail_id, extent}`.
Nothing records what was removed.

### 5.7 Reindex and check

Both need the administer permission, and every store implements them.

- `reindex(trail_id)` rebuilds the trail's index from step 0 with the projector the store has for it, and answers `{trail_id, by, through}`.
  It refuses a trail the store has no projector for.
  `reindex_stale()` does the same for every trail whose index is absent or behind and for which the store has the projector, and answers the trails it rebuilt.
- `check(trail_id?)` examines one trail or all.
  For each it answers `{trail_id, extent, digest, ok}`:
  - `digest` is the **trail digest**, the SHA-256, in hex, of the rows' record digests concatenated in step order as 32-byte values;
  - `ok` says that the steps run from 0 to `extent` − 1 without a gap and that every row's stored digest is the digest of its record.

Two stores hold the same rows of a trail exactly when its extent and trail digest are equal in both.

### 5.8 Errors

| Error | Meaning | Over the wire |
|---|---|---|
| invalid request | the request breaks a rule no retry changes | 400 |
| permission denied | the token lacks the route's permission | 401, 403 |
| trail not found, tool list not found | | 404, with the missing id in the body |
| append conflict | §5.2, with `expected` and `extent` | 409 |
| collision | the id holds a different trail (§5.1, §5.5) | 409, naming the id |
| trail has forks | §5.6, naming the forks | 409 |
| no projector | the store has no projector for the trail (§4.4), with `format` and `version` | 501 |
| transient | the store cannot answer now: a lost database connection, a frozen store (§10.1), an index that could not be brought current (§4.4) | 503 |

A client treats a transient error, and any status of 500 or above other than 501, as worth retrying,
and an invalid request, a denied permission and a collision as final.

## 6. The wire

The server mounts the contract under `/v2`.
Bearer tokens and their three independent permissions are unchanged (`bro/trails/AGENTS.md`, "Service auth").

| Route | Permission | Operation |
|---|---|---|
| `POST /v2/trails` | write | start; 201 for a trail it created, 200 for one it found |
| `GET /v2/trails` | read | list |
| `GET /v2/trails/{id}` | read | header |
| `POST /v2/trails/{id}/rows` | write | append, with `{offset, records, tools?}` |
| `GET /v2/trails/{id}/rows` | read | rows |
| `GET /v2/trails/{id}/rows/{step}` | read | one row |
| `GET /v2/trails/{id}/messages` | read | messages, `type` repeated for a filter |
| `POST /v2/trails/{id}/end` | write | end |
| `POST /v2/trails/{id}/keepalive` | write | keepalive |
| `GET /v2/tools/{digest}` | read | one tool list |
| `POST /v2/admin/trails/{id}/import` | admin | begin an import, with `{header}` |
| `POST /v2/admin/trails/{id}/import/seal` | admin | seal |
| `DELETE /v2/admin/trails/{id}` | admin | delete |
| `POST /v2/admin/trails/{id}/reindex`, `POST /v2/admin/reindex` | admin | `reindex`, `reindex_stale` |
| `POST /v2/admin/check` | admin | check, with an optional `trail_id` |

- A request carries a record as a JSON string.
- A request body over 1 KiB travels gzip-compressed, and the server compresses a response over 1 KiB for a client that accepts it.
- The request cap stays 64 MiB;
  an import and the native recorder send at most 100 records or 8 MiB in one append, and a larger record travels alone.
- `check` over every trail and `reindex_stale` stream their answer, with a heartbeat while they work, as today's `check` does.
- `/health` stays an unauthenticated liveness answer that touches no store.
- `NetworkStore` retries a start, an append, an end and the import requests three times over about 2.6 seconds, and a keepalive once, as today;
  every one of them is safe to send again.
- The server retries nothing.

§10 adds the transition's routes and says what `/v1` answers.

## 7. The local store

The local store keeps the mechanics it has today
— a directory per trail, a header file replaced atomically, a JSON Lines row file, one `flock` per trail —
and holds the documents of §3.

### 7.1 The store directory

```text
<store directory>/
  layout.json                  {"schema": 1}
  trails/<id>/header.json      the header without its index, plus `bytes`
  trails/<id>/rows.jsonl       one row per line: {"trail_id": …, "step": …, "sha256": …, "record": …}
  trails/<id>/index.json       the trail index with a `rows` list of the row entries in step order
  trails/<id>/.lock
  tools/<digest>.json          a tool list's canonical JSON
  staging/                     trails being created
```

- `bytes` in `header.json` is the length in bytes of the first `extent` lines of `rows.jsonl`.
  It is the directory's own bookkeeping and no read serves it.
- A row line is JSON with non-ASCII text kept as it is, ending in one line feed.
  A record's own line feeds are escaped inside its JSON string, so a line is a row.
- `index.json` belongs to the store that computed it:
  an export writes none, and an import ignores one.
- A store directory without `index.json` files is the **export layout**:
  `trails export` writes it, `trails import` reads it, and a party member's private store is one.

### 7.2 Writes, reads and a crash

- A write to a trail holds the trail's exclusive lock.
  It first cuts `rows.jsonl` back to `bytes`:
  lines past it are rows of a write that died between the row file and the header, rows no caller was answered for.
  It then appends its rows and syncs them, and replaces `header.json` with the new `extent` and `bytes`.
- A read holds the shared lock, reads the header, and then exactly `bytes` bytes of `rows.jsonl`, split at line feeds alone.
  A reader therefore never meets a torn line, whether or not the lock reached the writer.
- A start builds the trail's directory under `staging/` and renames it into place, so the rename decides between two starts of one id;
  the loser answers by §5.1's rules for a taken id.
  An import's begin does the same.
- A tool list is written once, to a temporary name and renamed.
- The index is rewritten whole under the trail's exclusive lock and replaces `index.json` in one rename.
  A read has no time bound here, so §4.4's attempt always completes.
  A reader that may not write to the directory serves the index it computed and keeps none.
- A list reads every trail's header and index.
- A delete removes the trail's directory under its lock.
- A store directory whose `layout.json` names a newer `schema` is refused.
  One of an older `schema` is read through an upgrade in memory, and each trail is rewritten under its lock at its next write.

### 7.3 Where local stores live

- A process without a `trails` credential records to the store directory `store/` under the trails root `bro.workspace.paths.trails_dir()` names:
  `<runtime-root>/trails/store/` on the host.
  A boxed session reaches it through the bind of the trails root at `/var/ride/trails`, which does not change.
- A joined party member's private store is `store/` under its own trails root, and the host imports it into the host's store when the member settles, as today.
  That import accepts an edge into another store.
- A benchmark trial's store is `store/` under the trial's trails root, and a retained run carries that directory.

### 7.4 Trails in the earlier layout

The files today's local store keeps under a trails root (`trails/`, `manifests/`, `staging/`) stay where they are.
Nothing reads them, converts them or deletes them:
a session on an earlier runtime goes on writing there, beside `store/`, and neither generation sees the other's trails.
The same holds for the trail stores of benchmark runs retained before this design:
`benchmark import-trails` reads store directories alone.

## 8. The hosted store on PostgreSQL

`PostgresStore` (`bro/trails/server/postgres.py`) implements the contract against any PostgreSQL database.

### 8.1 Tables

Schema revision 1 creates:

```sql
CREATE TABLE trails (
  id             text COLLATE "C" PRIMARY KEY,
  record_format  text NOT NULL,
  record_version integer NOT NULL,
  record_id      text,
  forked_from_id text COLLATE "C",
  forked_from    json,
  summoned_by    json,
  harness        text NOT NULL,
  bro            text,
  run            json NOT NULL,
  started_at     text COLLATE "C" NOT NULL,
  last_alive_at  text COLLATE "C" NOT NULL,
  "end"          json,
  extent         integer NOT NULL CHECK (extent >= 0),
  start_sha256   text,
  importing      json
);
CREATE INDEX trails_newest ON trails (started_at DESC, id DESC);
CREATE INDEX trails_by_harness ON trails (harness, started_at DESC, id DESC);
CREATE INDEX trails_by_bro ON trails (bro, started_at DESC, id DESC) WHERE bro IS NOT NULL;
CREATE INDEX trails_by_fork_parent ON trails (forked_from_id, started_at DESC, id DESC)
  WHERE forked_from_id IS NOT NULL;

CREATE TABLE rows (
  trail_id text COLLATE "C" NOT NULL REFERENCES trails (id) ON DELETE CASCADE,
  step     integer NOT NULL CHECK (step >= 0),
  sha256   bytea NOT NULL,
  record   bytea NOT NULL,
  PRIMARY KEY (trail_id, step)
);

CREATE TABLE tools (
  digest text COLLATE "C" PRIMARY KEY,
  list   text NOT NULL
);
CREATE TABLE trail_tools (
  trail_id text COLLATE "C" NOT NULL REFERENCES trails (id) ON DELETE CASCADE,
  position integer NOT NULL,
  digest   text COLLATE "C" NOT NULL REFERENCES tools (digest),
  PRIMARY KEY (trail_id, digest)
);

CREATE TABLE trail_index (
  trail_id text COLLATE "C" PRIMARY KEY REFERENCES trails (id) ON DELETE CASCADE,
  by       text NOT NULL,
  through  integer NOT NULL,
  summary  json NOT NULL
);
CREATE TABLE row_index (
  trail_id text COLLATE "C" NOT NULL REFERENCES trail_index (trail_id) ON DELETE CASCADE,
  step     integer NOT NULL,
  entry    json NOT NULL,
  PRIMARY KEY (trail_id, step)
);
```

- `record` holds the record's UTF-8 bytes and `sha256` the digest's 32 bytes.
  `bytea` keeps any text, a NUL character included, which `text` refuses.
- `forked_from`, `summoned_by`, `run`, `"end"`, `importing`, `summary` and `entry` hold JSON text exactly as the store encoded it;
  the `json` type keeps key order and a `\u0000` escape, where `jsonb` refuses the escape.
- `harness`, `bro`, `forked_from_id` and the three `record_` columns are written from the header by the store's code at the start.
  No statement and no schema revision computes from a `json` column in SQL:
  any JSON operator fails on a value that carries `\u0000`.
- `COLLATE "C"` compares ids and times bytewise, the order the local store sorts them in.
- `summary` is the trail index without its stamp.
- Everything derived lives in `trail_index` and `row_index`:
  emptying the two tables drops every index and touches no row.
- `tools.list` is the canonical JSON whose SHA-256 is `digest`.
- The store keeps its own bookkeeping in `schema_revisions` (§8.3).
  Revision 1 also creates what the transition needs, the `transition` table and the `trails.pending_summon_index` column (§10),
  and the revision of the deletions drops both.

### 8.2 Transactions

- A start is one transaction around an `INSERT … ON CONFLICT DO NOTHING`, which also writes the empty index (§4.4);
  where it inserts nothing, the stored trail decides the answer (§5.1).
- Every other write to a trail is one transaction that locks the trail's `trails` row (`SELECT … FOR UPDATE`) from its first statement to its commit.
  Two writers of one trail therefore run one after the other, and writers of different trails never wait for each other.
  An append's rows, the new extent and the advanced index commit together.
- A read runs in one read-only `REPEATABLE READ` transaction.
  The index a read of one trail brings current (§4.4) is written first, in a write transaction of its own.
- A rebuild deletes the trail's `trail_index` row, which removes its `row_index` rows, and writes both again, in one transaction.
- Writes run at `READ COMMITTED`.
- A store operation never holds one pooled connection while it waits for another.

### 8.3 Schema revisions

- A schema revision is a file `bro/trails/server/schema/NNNN_<name>.sql` whose number is its revision.
  Its first line declares its **floor**, the oldest revision whose server still works against the schema once it is applied.
- The database keeps `schema_revisions (revision integer PRIMARY KEY, floor integer NOT NULL, applied_at timestamptz NOT NULL)`.
- Opening a `PostgresStore` whose newest file is N against a database whose newest recorded revision is R:

  | Case | The store |
  |---|---|
  | R < N | applies revisions R + 1 to N, in one transaction under a transaction-scoped advisory lock, so that two servers starting together apply each once |
  | R = N | runs |
  | R > N, and the floor recorded for R is at most N | runs: the newer schema still serves it |
  | R > N, and that floor is above N | refuses to open, naming N, R and the floor |

- A revision that adds leaves the floor where it was, and one that removes or changes what an older server reads raises it to its own number.
  A change therefore adds in one release and removes in a later one, and a rollback across an adding revision starts.
- A revision runs without the statement timeout of §8.5.
- The connecting role must be able to create tables in the database's `public` schema.

For example, the image at revision 3 is deployed over one at revision 2, and revision 3 only adds a table, so its floor is 1.
The deployment fails its health check and is rolled back:
the revision-2 tasks start against a database at revision 3, whose floor, 1, is not above 2, and run.
Had revision 3 dropped a column revision 2 reads, its floor would be 3, and the revision-2 tasks would refuse to start, naming 2, 3 and 3.

### 8.4 The `trails` credential

```json
{"backend": "postgres",
 "connection": {"host": "<host>", "port": 5432, "dbname": "<database>", "user": "<role>", "sslmode": "verify-full"},
 "iam_region": "<region>"}
```

- `connection` holds libpq connection keywords, passed to libpq as they are;
  `host`, `dbname` and `user` are required.
  A password, where one is used, is a keyword like any other.
- `iam_region` is optional.
  With it the store mints an RDS IAM authentication token for every new connection, signed for that region with the process's AWS credentials;
  `connection` must then carry `sslmode` `verify-full` and no `password`.
  `boto3` is imported in this mode alone and comes from the `aws` extra.
- Any other top-level member is refused, but for the transition's `legacy` (§10.1).
- The store names no database and no role of its own:
  whoever writes the credential does.
- `build_store` loads `bro.trails.server.postgres` lazily for `backend` `postgres`.
  The `trails-server` extra carries `aiohttp`, `psycopg[binary]` and `psycopg-pool`.

### 8.5 Failure

- A lost connection, a failed connect, a wait for a pooled connection that timed out,
  and a database refusing work for a transient reason raise the transient error, which the server answers with 503.
  The transient SQLSTATEs are class `08`, `57P01` to `57P03`, `25006`, `40001`, `40P01`, `55P03`, `57014` and `53300`.
  The connection the failure happened on is discarded.
- Every connection runs with a 20-second statement timeout and a 10-second lock timeout,
  so a request waiting on the database is answered within the client's 30-second socket timeout.
  They are the time bound of §4.4.
- The server runs store calls on a thread pool of its own, and the store's connection pool holds exactly as many connections,
  so no call waits for a connection.
  The pool validates an idle connection before lending it and replaces connections past a maximum lifetime.
- The server opens its store before it listens:
  a database it cannot reach, or a schema it cannot bring current or run against, fails the start.

## 9. The hosted deployment

### 9.1 Cluster and backups

`TrailsServerStack` gains, as #1174 decided:

- Aurora PostgreSQL, major version 17, with a Serverless v2 writer in one of the platform VPC's two availability zones and a Serverless v2 reader in the other, each at 0.5 to 4 ACU.
  The reader takes no traffic:
  it is the standby a failover promotes.
- The platform VPC's two public subnets, instances that are not publicly accessible, and a security group that admits port 5432 from the trails service's security group alone.
- IAM database authentication on, the RDS Data API on, storage encrypted, deletion protection on, the cluster retained when it leaves the stack, and `rds.force_ssl` set to 1.
- A generated master credential in Secrets Manager, which the role bootstrap alone uses.
- Automated backups retained for 7 days,
  and an AWS Backup plan that keeps a weekly snapshot for 90 days and a monthly one for 365 days in a retained vault.
  A restore creates a new cluster from a snapshot by hand.

The stack names the database and the server's role, and writes both into the store configuration (§9.3).

### 9.2 Role bootstrap

On PostgreSQL 16 and later a role that is not a superuser and creates another is granted the new role, with the admin option, by the bootstrap superuser, and cannot revoke that grant.
RDS routes the login of every member of `rds_iam`, direct or through other roles, to IAM token authentication.
A master that created the server's role and granted it `rds_iam` would therefore lose its password login, and the Data API with it.

So a custom resource creates the role under a creator that does not outlive the statement.
Through the RDS Data API and with the master credential, it runs, for the role name R:

```sql
DO $bootstrap$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'R') THEN
    CREATE ROLE trails_bootstrap NOLOGIN CREATEROLE;
    GRANT trails_bootstrap TO CURRENT_USER WITH SET TRUE;
    SET LOCAL ROLE trails_bootstrap;
    CREATE ROLE "R" LOGIN;
    RESET ROLE;
    DROP ROLE trails_bootstrap;
  END IF;
END
$bootstrap$;
GRANT rds_iam TO "R";
GRANT CREATE ON SCHEMA public TO "R";
```

- Dropping the creator removes the only membership in R, so the master has no path to `rds_iam`.
- The statement is idempotent.
  The custom resource runs at the stack's creation and whenever its statement changes, not at every update.
- After the grants the custom resource makes one more Data API call as the master and fails the deployment unless it is answered:
  the check that the master kept its password login on Aurora itself, where this statement has not run yet (§22).
- No role the stack holds can alter or drop R afterwards, which a role that logs in with tokens and owns its own tables does not need.
- The task role is granted `rds-db:connect` as R.
- Should the check fail on Aurora, the fallback is a role with a password held as a secret the task receives, and no IAM login:
  the `trails` credential already allows it (§8.4).

### 9.3 Configuration and image

- The stack writes the server's store configuration in §8.4's shape, with the cluster's writer endpoint, the database, the role and the stack's region.
  All traffic goes to the writer endpoint.
- The image installs `bro[trails-server,aws]`, carries Amazon RDS's global CA bundle at a pinned digest, and points `PGSSLROOTCERT` at it.
- `entries.json` declares the projectors and the wire decoders the image must serve:
  the groups `bro.trail_projectors` and `bro.llm.wires`.
  The server loads every one before it listens, as today.

## 10. The transition

From its first deployment until the deletions of §14.1, one image serves both stores:
`/v2` on PostgreSQL, and `/v1` on the legacy store until the cutover.
No deployment switches stores.
One row of state in PostgreSQL does, and an operator's command changes it.

### 10.1 The transition state

The table `transition` holds one row:
`frozen`, a boolean, false at first, and `serving`, `legacy` at first or `postgres`.

Every write request, on either wire and for either store, runs inside a PostgreSQL transaction that first takes a shared advisory lock under one fixed key and reads the row.
A command that changes the row takes the same lock exclusively.
PostgreSQL grants locks in the order they were asked for once a conflicting request waits,
so a command waits for the writes in flight, later writes wait for the command, and a command that has returned is seen by every write that follows.

| Request | `serving` is `legacy` | `serving` is `postgres` |
|---|---|---|
| `/v1` read | the legacy store | 410 |
| `/v1` write | the legacy store, inside the state transaction | the adapter (§10.2) |
| `/v2` read | PostgreSQL | PostgreSQL |
| `/v2` write, token with the administer permission | PostgreSQL | PostgreSQL |
| `/v2` write, any other token | 503 | PostgreSQL |

While `frozen` is true, every write from a token without the administer permission answers 503, whatever `serving` says.
A write whose state transaction cannot be opened answers 503:
the server never guesses which store is live.
A read consults the row without the lock.

The server reaches the legacy store through a `legacy` member of its `trails` credential, which holds today's DynamoDB configuration.
It is present from the first deployment to the deletions.

### 10.2 The adapter

After the cutover, `/v1` accepts the writes of a recorder of #1303's landing 2 and stores them as §3's documents.
It unwraps a request and reads no record.

| `/v1` start member | Becomes |
|---|---|
| `id` | `id` |
| `harness` | `run.harness`, and `record.format`: `bro` or `claude` |
| — | `record.version`: 2 for `bro`, 1 for `claude` |
| `native.segment` | `record.id` |
| `version`, `bro`, `hold`, `interactive`, `surface`, `location`, `git`, `subject` | the `run` members of the same names |
| `native.llm`, `native.ride_command` | `run.recipe`, `run.launch` |
| `native.harness_version` | `run.harness_version`, unless it is `unknown` |
| `forked_from: {trail_id, step_id, kind}` | `forked_from: {trail_id, step, kind}` |
| `summoned_by: {trail_id, step_id?, index?}` | `summoned_by: {trail_id, step?}`, and `call_id` as below |
| `body` | nothing; it must be `{"records": []}` |

- `start_sha256` is the digest the legacy store computes for the request (`StartRequest.start_sha256`),
  so a start repeated across the cutover is answered with the trail the conversion carried over.
- A start for any other harness, or with any other member, is an invalid request.
- An append to a `bro` trail takes records of the shape `{"run_log": 1, "body": <text>}`, and the row's record is `body`.
  An append to a `claude` trail takes texts.
  A record of any other shape is an invalid request.
  Offsets, duplicates, conflicts and tool lists follow §5.2, and the record digest is the unwrapped text's.
- End and keepalive follow §5.3.
- Every answer has today's shape.
- A landing-2 recorder still sends a summon pointer's `index`, a position among the messages of the summoner's row.
  The adapter resolves it at the start when the store already holds that row:
  it computes the row's messages and takes the `call_id` of the `tool_call` at that index.
  Otherwise it keeps the index aside, in `trails.pending_summon_index`, which no read serves, and `trails resolve-pointers` resolves it later (§10.4).

For example, a landing-2 native session summons a child at step 12 of its trail, index 2.
The child's recorder starts its trail over `/v1` with `summoned_by: {trail_id, step_id: 12, index: 2}`.
Row 12 is stored, and its message at index 2 is the `tool_call` `call_Zx81`:
the header reads `summoned_by: {trail_id, step: 12, call_id: "call_Zx81"}`.
Had row 12 not arrived yet, the header would read `summoned_by: {trail_id, step: 12}` until `trails resolve-pointers` ran.

### 10.3 Older recorders

After the cutover the hosted store refuses, as an invalid request that says the installation must be updated:

- a `/v1` start that names no `id`, carries `lineage`, or carries records in its `body`;
- a `/v1` append, end or keepalive for a trail that has no `start_sha256`.

Every recorder since #1303's landing 2 names its trails' ids, and none before did, so the two rules separate the generations exactly.
An older recorder treats the refusal as final:
its recording ends, the session's banner reads `session_recording: FAILING` with the message, and the session's record files keep the conversation.

The operator learns which older recorders matter in two places:

- Before the window, the conversion's report (§11.5) lists every trail without `start_sha256` that was alive in the seven days before the snapshot, by `location.host` and `location.workspace`.
- After the cutover, the server logs each refusal with the trail id and, where the request or the stored header names them, the host and the workspace.

Older recorders do not drain on their own:
a live session keeps the runtime its root froze, and `ride resume` re-enters a runtime bundle a workspace's record names.
The operator decides from those two lists which sessions to end or to restart on a current runtime.

### 10.4 Transition commands

Each is a `trails` subcommand over a route under `/v2/admin`, with the administer permission.

| Command | Requires | Effect |
|---|---|---|
| `trails freeze` | — | `frozen` becomes true; it returns once every write that began before it has finished |
| `trails unfreeze` | — | `frozen` becomes false |
| `trails cutover` | `frozen`, `serving` `legacy` | `serving` becomes `postgres` |
| `trails cutover --undo` | `frozen`, `serving` `postgres` | `serving` becomes `legacy` |
| `trails reset` | `serving` `legacy` | empties every table of §8.1 |
| `trails resolve-pointers` | `serving` `postgres` | resolves every summon pointer whose index the adapter kept aside and whose summoner's row is now stored; answers the ones it resolved and the ones that remain |
| `trails import --replace` | — | an import whose begin replaces a stored trail of the same id (§12.4) |

A cutover can be undone only while the store is frozen, when PostgreSQL holds nothing but what was imported.

## 11. Converting the legacy store

### 11.1 The snapshot

`trails snapshot --all -o DIR` copies the legacy store through `/v1`, with the read permission, as the service serves it:

- every header the listing returns, as served;
- for each, exactly the rows its `extent` counts, as served, spilled bodies inline;
- every tool list a row names.

It writes them in the earlier local layout (`trails/<id>/header.json`, `steps.jsonl`, `trails/tools/`), validating nothing, a trail at a time and without holding a trail in memory.
`--jobs N` copies N trails at once.
A snapshot that was interrupted is run again and skips the trails it completed.

Today's `trails export` cannot make this copy:
it imports into a local store, whose validation refuses about 290 of the stored trails (§22).

### 11.2 Headers

`trails convert DIR -o OUT` writes a store directory from a snapshot.
It converts a trail at a time, and its output for a given snapshot is the same bytes at every run.

| Legacy member | Becomes |
|---|---|
| `id`, `started_at`, `last_alive_at`, `start_sha256` | the same |
| `harness` | `run.harness` and `record.format` |
| `version`, `bro`, `hold`, `interactive`, `surface`, `location`, `git` | the `run` members of the same names |
| `native.llm` | `run.recipe`; absent where the legacy header has none |
| `native.ride_command`, `native.cw_command` | `run.launch` |
| `native.harness_version` | `run.harness_version`, unless it is `unknown` |
| `native.segment` | `record.id` |
| `native.legacy_summoner`, `legacy_launch_context` | `run.legacy_summoner`, `run.legacy_launch_context` |
| `subject` | `run.subject`, where the converted trail's index names no subject or another one |
| `forked_from: {trail_id, step_id, kind?}` | `forked_from: {trail_id, step, kind?}` |
| `summoned_by` | §11.4 |
| `end` | null for the inferred `unreported` mark and for the legacy reason `lost`; otherwise `{at, reason, detail?}` |
| `extent` | the number of rows converted, which must equal it |
| `format`, `turn_count`, `last_billed_message_id`, `native.usage`, `native.step_counts_by_kind`, `native.lineage_head`, `usage`, `models`, `body_storage` | nothing: each is derived or names storage; §11.5 compares the derived ones |

- `record.version` is 1 for a Claude trail.
  For a native trail it follows from its rows (§11.3):
  0 for rows recorded before run logs;
  2 for line rows whose step 0 carries `session_at`, and 1 for other line rows;
  and for a trail with no row, 2 with a `start_sha256` and 1 without.
- A trail whose end was `lost` reads as unreported after the conversion, with its `last_alive_at`:
  the mark was an earlier server's inference, never a writer's outcome.
- A header with a member this table does not name, a `harness` other than `bro` or `claude`, and a trail whose rows mix shapes, is not converted:
  the report names it, so nothing is dropped silently.

### 11.3 Rows and tool lists

| Legacy row | Its record |
|---|---|
| a Claude row | `body`, the transcript line, byte for byte |
| a native line row, `{run_log: 1, body}` | `body`, the step line, byte for byte |
| a native row from before run logs, whose fields are the record's own beside the store's | a synthesised step line: the canonical JSON of the row's fields without the store's own (`trail_id`, `step_id`, `format`, `ts`, `payload_sha256`, `usage`), plus `at`, the row's `ts` |

- The step follows the row's `step_id`, and the record digest is computed anew.
- A trail's `tools` are the digests its legacy rows name in `tools_sha256`, in the order of first use, and the lists come from the snapshot.
- A synthesised line is declared as version 0 of `bro` (§3.6).
  Its `at` is the time the legacy store stamped on the row, since the recorders of the time sent none.

### 11.4 Summon pointers

A legacy summon pointer is `{trail_id, step_id?, index?}`.
`trail_id` and `step_id` carry over as `trail_id` and `step`.
For an `index`, the conversion reads the summoner's converted row at that step, computes its messages, and takes the `call_id` of the `tool_call` at that index.
Where the summoner is not in the snapshot, its trail holds no such row, or the message there is not a tool call, the pointer keeps `trail_id` and `step` alone, and the report names it.

No stored edge carries an `index`, so `forked_from` needs no such step.

### 11.5 The report

`trails convert` writes a report beside its output.
The move proceeds only when the report shows:

| Check | For | Requirement |
|---|---|---|
| every trail converted | all | none refused (§11.2) |
| byte equality | Claude rows and native line rows | the record is the legacy `body` |
| legacy digest | every row | the legacy `payload_sha256` verified again from the snapshot's row; a mismatch is listed, and blocks for Claude rows and line rows |
| index equality | every trail | `usage`, `turns` and `kinds` computed by the new projector equal the legacy `native.usage`, `turn_count` and `native.step_counts_by_kind`; each row's entry has the legacy row's `kind`, and a row is billed exactly where the legacy row carries `usage` |
| edges | every fork | the parent is in the snapshot |

It also lists, without blocking:
the summon pointers it could not resolve;
the legacy digests of pre-run-log rows it could not verify, which DynamoDB's rewriting of numbers explains (§22);
the subjects kept under `run`;
the ends converted from `lost`;
and the older recorders of §10.3.

A difference under "index equality" is settled before the window:
the legacy store's own `check` and `recompute` repair a stored fold that disagrees with its rows, and anything else is a projector defect.

## 12. The move

### 12.1 Preconditions

- The image of §10 serves the hosted store, the cluster exists, and the bootstrap's check passed (§9.2).
- A rehearsal's report met §11.5.
- The trail `01kydxed84-cbxcev16-r3smp6xv` has been deleted through the legacy store:
  its edge names step 303 of a parent that holds 111 rows, and #1174 decided its removal.
- The host that runs the move has room for the snapshot and the converted directory, several gigabytes each,
  and a `trails` credential whose token reads, writes and administers.

### 12.2 Rehearsal

Any time before the window, without freezing and with sessions recording as usual:

1. `trails snapshot --all`, `trails convert`, and a reading of the report.
2. `trails import` of the converted directory into PostgreSQL through `/v2`, and `trails check` against it (§12.3, steps 4 and 5).
3. Sample reads through `/v2`.
4. `trails reset`.

The rehearsal runs every command of the window but the three that change the state, over the whole store, and gives the window's duration.
A trail that was written while the rehearsal's snapshot read it can fail the report's index equality, since its header and its rows were read at different moments;
in the window no trail is written.

### 12.3 The window

| Step | Command | What it does |
|---|---|---|
| 1 | `trails freeze` | recorders are answered 503 and keep their sessions running on their record files |
| 2 | `trails snapshot --all -o A` | the legacy store, which no write can change now |
| 3 | `trails convert A -o B` | the converted directory and its report, read against §11.5 |
| 4 | `trails import B` | every trail of B into PostgreSQL through `/v2`, after a check that it lists no trail |
| 5 | `trails check --against B` | extent and trail digest of every trail equal between B and the store, and the same number of trails |
| 6 | `trails cutover` | `/v1` writes reach PostgreSQL through the adapter |
| 7 | `trails unfreeze` | recorders catch up |

- No step deploys, merges or restarts anything.
- `trails import` copies trails parents first, `--jobs N` of them at once, in chunks of at most 100 rows or 8 MiB, never holding a whole trail.
- After step 5 the operator reads a sample through `/v2`:
  a Claude fork chain, a native trail of each record version, the largest trail.
- A recorder of #1303's landing 2 that was running at step 1 sends its held batch again after step 7,
  and the store answers by §5.2:
  the trail it writes to is the one the conversion carried over, with the same rows under the same steps.
  A session started during the window starts its trail after step 7 and records from its first line.
- An older recorder is refused from step 7 on (§10.3).

### 12.4 Rollback

- **Before step 7.**
  `trails cutover --undo` where step 6 ran, then `trails unfreeze`.
  The legacy store was frozen, not changed, and serves again as it was.
  PostgreSQL keeps the imported copy until a `trails reset`.
- **After step 7** there is no way back to the legacy store:
  trails and rows recorded since exist in PostgreSQL alone.
  - A defect in the server's code is fixed by a new release.
    An earlier image of this design would start, as far as §8.3 admits it,
    but today's deploy scripts run the image tagged `latest` whichever commit they deploy, so this design relies on fixing forward.
  - A defect in the conversion of a trail is repaired from the snapshot:
    convert again with the corrected converter and `trails import --replace` the trails concerned.
    A replacing begin removes the stored trail's rows, index and tool attachments and creates the trail anew under the same id, in one transaction;
    it refuses a stored trail that holds more rows than the incoming header counts, so rows recorded after the cutover are never lost to it.
  - A defect in a projector is a new revision and a `trails reindex`.
  - Lost or damaged data in PostgreSQL is restored from the backups of §9.1.

### 12.5 The verification period

For 7 days after the window the DynamoDB tables, the spill bucket and the snapshot stay untouched, and the `legacy` configuration stays in place.
The snapshot is in the earlier local layout, so a checkout from before the clients landing reads it with `rewind` for a comparison.
The deletions of §14.1 follow the period, once the operator has read the server's log of `/v1` writes and of refusals (§10.3) and accepts what it shows.

## 13. Clients

### 13.1 Recorders

- The native recorder starts a trail from its log's `open`:
  `record` `{format: "bro", version: <open.format>, id: <run id>}`;
  `run` from the `open` entry (`harness` `bro`, `version`, `bro`, `hold`, `interactive`, `surface`, `recipe`) and the session facts (`launch`, `location`, `git`);
  the edge and the summon pointer as #1303 decides them.
  A trail it records for an earlier log that no trail held carries no `launch`, `git` or `summoned_by`, as today.
- The Claude recorder starts a trail with `record` `{format: "claude", version: 1, id: <the transcript's id>}`
  and `run` holding `harness` `claude`, the framework `version`, `harness_version` from the pinned Claude Code release (`bro.claude.provisioning.claude_code_version`), and the session facts.
- Both append record texts: step lines and transcript lines as their files hold them.
- What #1303 specified of a recorder stands:
  the recording map, the settling of entries through the extent probe and the duplicate answer, ids minted before the start is sent.
  The duplicate answer now compares the digest of the text itself.
- The native recorder's recovery of a batch the store kept in part goes with the legacy store (§14.1), since an append is all or nothing.
- The Claude recorder finds a terminal `raise` by folding and projecting what it sends through the `claude` projector, where it uses the trail format today.
  The Claude usage publisher bills through the same `fold`.

### 13.2 The summon path

A summon carries the tool call's id where it carries a message index today:

- the native loop keeps `{step_id, call_id}` for the tool call it runs (`bro.llm.tracker.ToolStepSource`);
- the summon request's content carries `step_id` and `call_id`, and summon control stamps the child with `summoned_by` `{trail_id, step_id, call_id}` (`ride/ride/bro_worker.py`, `bro.summon.summoned_by_from_env`);
- the child's recorder declares `summoned_by: {trail_id, step, call_id}`.

A root and its children run one runtime bundle, so the two ends of the request change together.

### 13.3 Readers and tools

- `rewind` reads through the contract.
  `list`, `show` and `tree` take the header's `run`, `record`, edges and `index` where they take `native` and the folded members today;
  the owner column comes from the projector's `owner`.
  `steps` prints each row's record, with the entry's `ts` and `kind`.
  A trail without a current index shows what the header holds and says that the index is absent or behind;
  a trail no installed projector reads shows its rows raw under one line that says so.
- `bro.trails.cost` prices `llm_call` messages by the provider `run.recipe.type` names.
- The benchmark's tools read a trial's store directory:
  the trajectory conversion attaches a summoned session's trajectory to the `tool_call` whose `call_id` its summon pointer names,
  and `benchmark import-trails` imports a retained store directory.
- `ride` binds the trails root as today, and adopts a member's private store through the import (§7.3).

### 13.4 The `trails` commands

| Command | What it does |
|---|---|
| `trails export [--all] [--jobs N] -o DIR [ID…]` | writes the named trails and their fork ancestry, or every trail, into a store directory; each trail is the rows its header counted when it was read |
| `trails import [--jobs N] DIR` | imports every trail of a store directory, parents first |
| `trails delete ID…` | deletes trails, in passes until no more can go |
| `trails reindex [--stale] [ID…]` | rebuilds indexes |
| `trails check [--against DIR] [ID…]` | checks trails, and with a store directory compares each trail's extent and trail digest with the directory's |

`trails migrate` goes with trail-format upgrades.
The commands of §10.4 and §11 exist from the store landing to the deletions landing (§14.1).

## 14. Rollout and mixed versions

### 14.1 Landings

| Landing | Carries | Its rollout |
|---|---|---|
| the store landing — the new store beside the old | the model, the projectors, the PostgreSQL store, `/v2`, the transition (§10), the snapshot and the converter, the cluster and its bootstrap, the test PostgreSQL. Recorders, readers and the local store are untouched | deploy the stack and the image; the service goes on serving `/v1` from the legacy store. Then the rehearsal (§12.2) and the window (§12.3) |
| the clients landing | recorders, the summon path, `NetworkStore`, `rewind` and the display, the benchmark's tools, the local store in §7's layout, the `trails` commands of §13.4 | merged after the window; re-sync each installation |
| the deletions landing | the legacy store and everything that served it (§18.2) | merged after the verification period (§12.5); deploy the image and the stack |

- The clients landing merges only after the cutover:
  its recorders speak `/v2`, which answers 503 to them before it.
- Between the cutover and an installation's re-sync to the clients landing, that installation's sessions record through the adapter,
  and its `rewind` cannot read the hosted store:
  `/v1` reads answer 410.
- Until the deletions landing the tree holds both generations of the store's code.
  How the new modules sit beside the old ones in that time is the plan's;
  §18.1 gives the end state.
- A session's image comes from the installation that launched it, not from the branch it works on.
  So the change that adds `libxml2` to the session image (§17) merges and is re-synced before the stages that run the test PostgreSQL;
  until then those tests run on CI alone.

### 14.2 Shared contracts

Each contract below is shared by processes that are deployed or started separately.

| Contract | Between | Mixed versions |
|---|---|---|
| `/v1` | recorders and readers of installations up to #1303's landing 2, and the server | served from the legacy store until the cutover; after it, writes of landing-2 recorders through the adapter, and everything else refused (§10) |
| `/v2` | clients from the clients landing on, and the server | mounted from the store landing's deployment; a later change that an older client cannot read needs a new prefix |
| the store configuration | the stack that writes it and the image that reads it | the store landing writes the new configuration under a new parameter and leaves today's parameter as it is, so the previous image still starts; the deletions landing removes the old one |
| schema revisions | servers of two releases during a rolling deployment or a rollback | the floor rule (§8.3) |
| the `trails_tokens` credential | the operator's bootstrap and the server | unchanged |
| the store directory | every process that opens one: sessions of one host through the bind, `trails export` and `trails import`, the benchmark's retention | `layout.json` names the `schema`; a newer one is refused (§7.2) |
| the trails root | sessions on runtimes before and after the clients landing, on one host | each generation keeps its own subdirectories, and neither reads the other's (§7.4) |
| the summon request and `summoned_by` in a child's environment | a root and its children | one runtime bundle per root, so both ends agree (§13.2) |
| the recording map | a recorder and its later lifetimes | unchanged: it keeps #1303's shape, and the recorder maps its `step_id` to the header's `step` |

## 15. What this hands to trail resume

#1303's trail resume is built after this design, and its §6.3 and §6.4 are revised against it.
What they stand on:

- The history is the chain's rows, each trail through its edge's `step`, read with `get_rows`:
  the records are the lines to write.
- A Claude chain restores to one transcript whose lines are those records.
- A native trail restores to a run log whose `open` comes from the header's `run` and `record.version`, whose steps are the records, and whose `tools` entries come from `get_tool` for the digests the header lists.
  A trail of version 0 or 1 holds lines without `session_at`, which #1303's §6.4 already provides for.
- The checks before a workspace exists read `run.harness`, `run.bro` and `run.recipe`.

## 16. What changes for users

| Situation | Today | After |
|---|---|---|
| a recorder sends a record the server's code does not know | the append is refused and the recording ends | the row is stored; views show it once a projector reads it |
| a new run log format or Claude Code release | the server is deployed first | recorded as it is; a projector follows |
| a trail's header | `native` mixes what was declared with what was folded | `run` is what was declared, `index` what was folded |
| `rewind steps` | prints the stored row with its spilled attributes | prints the record, the line as the harness wrote it |
| a trail the reader has no projector for | cannot arise | its rows are shown raw, and the header says the index is absent |
| a subject set through the server | `PATCH /v1/trails/{id}` | gone: a subject is declared at the start or read from the records |
| a summoned session's pointer to its summoner | a trail, a step and a message index | a trail, a step and the tool call's id |
| local trails | under the trails root | under `store/` in the trails root; trails recorded before are not read |
| retained benchmark runs | importable | those retained before the clients landing are not |
| the hosted store during its move | — | recorders of #1303's landing 2 read `session_recording: FAILING` for the window and then catch up |
| a session on a runtime older than #1303's landing 2, after the cutover | records | its recording ends with a message; its record files keep the conversation |
| `rewind` on an installation not yet re-synced, after the cutover | reads | refused until the installation is re-synced |
| `trails migrate`, `relink`, delete manifests | exist | gone |

## 17. Testing

- **The test PostgreSQL.**
  A helper starts one PostgreSQL 17 per test worker from the `postgresql-binaries` wheel, pinned to a 17 release:
  it unpacks the wheel's archive once, under a lock, into a directory of its own rather than through the wheel's `bin()`;
  runs `initdb` and `pg_ctl` in a temporary directory, never as root;
  listens on a Unix socket in a short temporary directory, since a socket path is limited to 107 bytes;
  and builds a template database at the newest schema revision, from which each test gets a fresh database.
  The session image gains Debian's `libxml2`, which the wheel's `postgres` needs.
  The PostgreSQL tests are a gate stage of their own that reports `skipped`, with the reason, where the binary cannot start, and fails instead when `GITHUB_ACTIONS` is set, as the `sandbox` stage does.
- **The contract suite** runs on four stores:
  the local store, the PostgreSQL store, and `NetworkStore` over a loopback server backed by each.
  It covers every operation of §5 with its refusals;
  a record with a NUL character, with U+2028, and with a line feed, each read back as sent;
  the index states and each rule of §4.4;
  an import that is interrupted and run again;
  and a round trip through `trails export` and `trails import` between any two stores, compared by `check`.
- **PostgreSQL tests** cover:
  two appenders at one offset, and two starts of one id;
  the bytewise listing order;
  two stores opening an empty database together;
  each row of §8.3's table, with a server one revision behind a schema whose floor admits it and one whose floor does not;
  a terminated backend raising the transient error, and the next call succeeding;
  one token minted per new connection in IAM mode, with `boto3` stubbed;
  the credential's validation;
  and the bootstrap statement run as a role-creating role that is not a superuser, under a `pg_hba.conf` rule that rejects members of a stand-in for `rds_iam`:
  the creator still logs in afterwards.
- **Local store tests** cover the cut back to `bytes` after a write that died between the two files,
  and a read that takes no lock while a writer appends.
- **Projector tests** hold each projector to fixtures of real records of every version it reads:
  the trail index, the row entries and the messages.
  They cover totality, with text that is not JSON, JSON that is not an object, and objects of the wrong shape;
  and the Claude billing rule over a response written as several lines with other lines between them.
- **Transition tests** cover:
  a freeze that returns only after a write in flight has committed, the write signalling that it holds the lock;
  a write that arrives while the freeze waits, answered 503;
  each row of §10.1's table;
  the refusals of §10.4's requirements;
  the adapter's mapping, with a repeated start across the cutover;
  a summon pointer resolved at the start, and one kept aside and resolved later;
  and each refusal of §10.3.
- **Conversion tests** run the converter over a snapshot fixture holding every row shape, every legacy header member of §11.2 and each case of §11.4.
  They cover byte equality, the report's blocking and non-blocking findings, a refused header, and two runs producing the same bytes.
- **The move, end to end**, is one automated test:
  an emulated DynamoDB store filled through the legacy server, `trails snapshot`, `trails convert`, `trails import` into PostgreSQL, `trails check`, the cutover,
  and a landing-2 recorder's held batch arriving afterwards.
  A second test aborts before the unfreeze and finds the legacy store serving as before.
- **Recorder tests** drive both recorders against the local store and a loopback server:
  the start request of §13.1, appended texts equal to the file's lines, and a trail settled across two lifetimes.
- **Server tests** cover each route's permission, the 501 answer with its body, the 503 answers, and gzip in both directions.
- **CDK tests** assert the cluster's properties, the security group rule, the grant, the custom resource's statement and its trigger, the backup plan and both configuration parameters.
- **The image check** records and projects through the image over `/v2` against a PostgreSQL container, with cases for both record formats,
  and a start with a declared projector removed fails naming it.
- A test waits on the signal that establishes the state it needs, never on a sleep.

## 18. Implementation mapping

### 18.1 The end state

- `bro/trails/model.py` — the header, the row, the start request and their validation, ids, the digests.
- `bro/trails/projectors.py` — `Projector`, the `bro.trail_projectors` registry, the folding of a trail's rows, and the index states.
  It replaces `backends.py`, `rows.py` and `formats.py`.
- `bro/trails/store.py` — the contract of §5, its errors, the concurrent row windows, and credential dispatch.
- `bro/trails/local.py` — the local store (§7).
- `bro/trails/network.py` — `NetworkStore` over `/v2`.
- `bro/trails/importing.py`, `transfer.py` — the import's shared rules, and export and import of store directories, streaming.
- `bro/trails/server/server.py`, `postgres.py`, `schema/` — the server, the PostgreSQL store and its revisions.
- `bro/trails/lineage.py` — the chain walks, which stay.
- `bro/trails/display/`, `rewind.py`, `admin.py`, `cost.py` — readers and commands (§13.3, §13.4).
- `harnesses/native/trails/`, `harnesses/claude/trails/` — the `bro` and `claude` projectors.
- `harnesses/native/harness/bro/native/trail_recorder.py`, `harnesses/claude/harness/bro/claude/trail_recorder.py`, `usage_publisher.py` — §13.1.
- `bro/llm/tracker.py`, `harnesses/native/harness/bro/native/loop.py`, `bro/bro.py`, `bro/summon.py`, `ride/ride/authority_scope.py`, `ride/ride/bro_worker.py` — §13.2.
- `bro/workspace/paths.py`, `ride/ride/trails.py`, `ride/ride/workspace/spawn.py` — §7.3.
- `benchmark/bro/benchmark/` — trial stores, the trajectory conversion and `import-trails` (§13.3).
- `oops/cdk/bro/oops/cdk/trails.py`, `oops/trails/server/` — §9, the image's entries and its check.
- `ride/ride/setup/container/Dockerfile`, `local/bro/local/run_tests.py` — the test PostgreSQL's library and stage (§17).

### 18.2 Deletions

In the deletions landing:

- `bro/trails/server/dynamo.py`, `dynamo_types.py`, `dynamodb_reserved_words.txt`, `operations.py` and their tests, `moto`, and the `dynamo` backend;
- the `/v1` routes, the adapter, the `transition` table and the `pending_summon_index` column by a schema revision, after a last `trails resolve-pointers`, and the commands of §10.4 and §11;
- the trail formats and their entry-point group `bro.trail_formats`, the lineage resolver, the attach path and the lineage head (`design/1303-unified-resume.md`, §5.2);
- the body spill (`SpillDescriptor`, `resolve_body`, the display's spilled body), delete manifests, `relink`, `migrate_trail` and `set_subject`;
- the native recorder's recovery of a partly kept batch;
- the stack's ownership of the DynamoDB tables and the spill bucket, which stay in the account, retained, and the `legacy` configuration.

The retained tables and bucket are deleted afterwards, with the owner's go-ahead.

### 18.3 Documentation

With the landing that changes what each describes:
`bro/trails/AGENTS.md`, `harnesses/native/trails/AGENTS.md`, `harnesses/claude/trails/AGENTS.md`;
`bro/setup/AGENTS.md` (the `trails` credential);
`bro/reference/extending.md` (the projector entry-point group);
`bro/reference/ride.md` ("Session recording", "Summoning another bro");
both harness references ("Session recording");
`oops/AGENTS.md`, `oops/README.md`, `oops/cdk/README.md`;
`benchmark/AGENTS.md` and `benchmark/README.md`;
`local/AGENTS.md` ("Test gate").

## 19. Known approximations

- A row entry's `ts` is null where the record names no time.
  The legacy store stamped its own clock there.
- A converted pre-run-log row is a synthesised line, and its `at` is the legacy store's receive time.
- A converted trail that ended `lost` reads as unreported at its `last_alive_at`.
- A summon pointer the conversion or the adapter could not resolve names its step without the call (§11.4, §10.2).
- A recorder of #1303's landing 2 declares no `record.id` for a native trail and no Claude Code release through the adapter.
- A session started while the store is frozen starts its trail after the window, so its summons in that time carry no `summoned_by`, as during any outage of the store.
- Between the cutover and its re-sync to the clients landing, an installation's `rewind` cannot read the hosted store (§14.1).
- A local store rewrites a trail's `index.json` whole at each append, which costs more as the trail grows.
- A read of one trail whose index needs a rebuild longer than the request's bound is served the stored index, and its messages are refused, until `trails reindex`.
- A list shows each index as stored, which after a projector's revision changed is the earlier revision's until a read or a reindex.
- A recorder still verifies a trail by its last row alone (`design/1303-unified-resume.md`, §10).
- Tool lists are never deleted.

## 20. Decision record

The owner settled these on 2026-11-29, on the proposal presented from 2026-11-26:

| # | Decision | Applied in |
|---|---|---|
| 1 | The local store keeps today's file mechanics and holds the new documents; a SQLite store type waits for #1288 | §7 |
| 2 | Recorders of #1303's landing 2 are served after the cutover through a temporary `/v1` write adapter | §10.2 |
| 3 | The hosted role keeps IAM login and is created under a temporary creator role | §9.2 |
| 4 | No deployment switches stores: one image serves both, and freeze and cutover are commands on a state row | §10, §12.3 |
| 5 | Rows from before run logs become synthesised step lines, version 0 | §3.6, §11.3 |
| 6 | A Claude trail's record version is 1, and the Claude Code release is a declared fact | §3.6 |
| 7 | A summon pointer names the tool call's id, and stored pointers are converted | §3.3, §11.4, §13.2 |
| 8 | Existing local trails and the trail stores of retained benchmark runs are dropped | §7.4 |
| 9 | The record formats are named `bro` and `claude` | §3.6 |
| 10 | A record has no rule beyond being text | §3.1 |
| 11 | The rest of the proposal: the three kinds of header members and the open `run`; `/v2` and the removal of `set_subject`, `migrate`, `relink`, the spill and delete manifests; the index policy; the schema floor; the test PostgreSQL; the raw snapshot and the conversion's gates; the rollback; the three landings | §3 to §14, §17 |

Carried from #1174, settled by the owner on 2026-11-03:
Aurora PostgreSQL 17 Serverless v2 with a standby and its backups (§9.1);
a store that works with any PostgreSQL, IAM login being a mode (§8.4);
exact JSON text in `json` columns (§8.1);
an unreported trail inferred when its header is read (§3.2);
a delete that keeps no record (§5.6);
`relink` dropped (§18.2);
503 for a lost database connection, and a server that retries nothing (§8.5, §6);
the import through the service (§12.3);
tests on `postgresql-binaries` (§17);
a 7-day verification period before DynamoDB support is deleted (§12.5);
and the deletion of the legacy fork (§12.1).

Changed from #1174:
its tables and its shared implementation over today's documents (§8.1);
its lineage index, which #1303 removed the need for;
its role bootstrap statement (§9.2);
its refusal of any newer schema (§8.3);
its quiesced window and its switch revision (§10, §12.3);
and its rollback by export back to DynamoDB (§12.4).

## 21. Details this file fixes beyond the proposal

Each follows from a decision above.
The owner approved them with the written file on 2026-11-29.

- Ids: 1 to 64 characters of `[0-9A-Za-z-]`, a `lulid` for a start (§3.2).
- The members of `run` the store types, `harness` alone being required, and `location`, `git` and `recipe` checked as objects only (§3.2).
- A start refuses a null member, so the start digest has one form (§5.1).
- An append does not look at `end`, and an end replaces an earlier one, as today (§5.2, §5.3).
- A row entry's `ts` is null where the record names no time (§4.2).
- The index policy's edges:
  a trail is created with the empty index;
  an append advances a current index and never rebuilds one;
  a read's rebuild is bounded by the request's time;
  a messages read on an index that could not be brought current is a transient error (§4.4).
- A start's edge carries a `kind` (§5.1).
- Bodies over 1 KiB are compressed, in both directions (§6).
- "No projector" answers 501 with the format and version (§5.8).
- A page answers `last` where it answers `through` today, since `through` is the index stamp's (§5.4).
- The import: its mark, rows through the ordinary append, the seal's checks, and the fork parent as the only trail required (§5.5).
- The trail digest (§5.7).
- The store directory: `rows.jsonl`, `bytes`, `tools/` at its top, `index.json` with the row entries, and its place under `store/` in the trails root (§7).
- The tables, the `bytea` record, and derived data in two tables of its own (§8.1).
- The floor declared in each revision's first line (§8.3).
- The transition: the advisory lock, the `transition` row, 503 for other tokens' `/v2` writes before the cutover, `reset` before the cutover alone (§10.1, §10.4).
- The adapter's mapping, and a pointer's index kept aside until `trails resolve-pointers` (§10.2).
- An older recorder is refused with 400 and logged with its host and workspace (§10.3).
- The snapshot's layout and the converter's refusal of a header member it does not know (§11.1, §11.2).
- A legacy end of `lost` becomes no reported end, and a legacy subject the records do not give is kept as `run.subject` (§11.2).
- The bootstrap's grants, without `CREATE` on the database, and its check after the grants (§9.2).
- The new configuration parameter beside today's (§14.2).
- The projector's `owner`, and the Claude billing rule by the last billed id (§4.1, §4.6).
- The summon request carries `call_id` (§13.2).
- The `trails` commands (§13.4, §10.4).

## 22. Assumptions and evidence

Read from the hosted store on 2026-11-28, with a reading token:

- It holds 7,095 trails and 1.92 million rows, all in trail format 1, none with an import mark.
  One trail, still being written, holds 561 thousand of the rows, which is why transfers and rebuilds stream.
- 1,703 trails have ids that are not `lulid`s: UUIDs and upper-case ULIDs.
  Every id fits `[0-9A-Za-z-]{1,64}`.
- No header carries a member outside §11.2's table.
  `legacy_launch_context` is on 1,029 headers, `native.legacy_summoner` on 39, `native.cw_command` on 999;
  165 Claude headers have no recipe;
  91 ends carry the reason `lost`, and 30 `raised` or `error` ends carry no detail.
- 152 trails have an edge, none with an `index`, 12 with a `kind`, and every parent is stored.
  One edge names a step past its parent's rows, the legacy fork of §12.1.
- 874 summon pointers carry a `step_id` and an `index`, all into native trails;
  12 name a step their summoner's trail does not hold, and one summoner is not stored.
- 28 trails carry `start_sha256`.
- In a sample of 72 trails over every month and both harnesses, no trail mixes row shapes;
  the legacy digest verifies for every Claude row and every line row;
  it verifies for 84% of the pre-run-log rows, and every row it fails for is an `llm_call`, whose inline body DynamoDB returns with whole-valued floats as integers;
  every pre-run-log `llm_call` names a tool list.
- Replaying today's fold over 112 sampled ended trails reproduces the stored usage, turn count, kinds, and every row's kind and usage.
- Over 400 sampled Claude trails, 174 thousand rows, the billing rule of §4.6 marks exactly the rows the legacy store billed, and no `message.id` recurs after another id was billed.
- Today's `trails export` validates through the local store's import, which refuses an end of `lost`, a `raised` or `error` end without a detail, a Claude header without a recipe, and a missing summoner:
  about 290 trails.

Run on PostgreSQL 18.6 from the `postgresql-binaries` wheel, in a session container:

- The wheel's `postgres` does not start in the session image, for want of `libxml2.so.2`;
  with Debian's `libxml2` unpacked beside it, `initdb` and `pg_ctl` run as the session's user.
  The wheel publishes releases of PostgreSQL 17 for Linux and macOS.
- A Unix socket path over 107 bytes is refused, and the wheel's `bin()` unpacks into its own package directory without a lock.
- A role with `CREATEROLE` that is not a superuser, creating a role, is granted it with the admin option by the bootstrap superuser, and its `REVOKE` is refused.
  A `pg_hba.conf` rule on `+group` matches that creator through the admin-only membership.
  After §9.2's statement the role has no member, the creator logs in under the rule, and a second run changes nothing.
- `text` refuses a NUL character and `bytea` keeps it;
  `json` keeps its input exactly, while `jsonb` and any JSON operator on `json` refuse a `\u0000` escape.
- A shared advisory lock asked for after an exclusive request began to wait is granted after it:
  the order §10.1 relies on.

Found by the review of #1174's design (trail `01m6h92rpd-3xe873f6-jcsbxfys`), whose findings were not published:

- the PostgreSQL 16 role behaviour, and §9.2's statement, tested there on 17;
- RDS's `pg_hba` rule `hostssl all +rds_iam all pam`, and AWS's own instruction to create IAM roles as the master;
- the test binaries' three faults (§17);
- ECS's deployment circuit breaker rolls the service back, which a refusal of every newer schema would defeat;
- aiohttp decompresses gzip request bodies on its own;
- the deploy scripts run the image tagged `latest`, so deploying an older commit after a newer build runs the newer image.

Read in the code:

- both recorders split their files at line feeds alone (`Reader.read` in `run_log.py`, `read_lines_after` in `transcripts.py`), so a record holds none;
- today's local store reads rows with `splitlines()`, which also splits at U+2028, U+2029 and U+0085 inside a record;
- `set_subject` has no caller in the repository;
- a landing-2 recorder treats a 5xx answer as transient and tries again at its next pass, holding its batch (`trail_recorder.py` in both harnesses), and an invalid request as final;
- a message index above 0 is the position of an output item in a recorded response for the `responses` and `messages` wires, and a position among decoded parts for `chat` (`wires/*/decode.py`).

Unverified:

- §9.2's statement on Aurora, which the bootstrap's own check settles at the first deployment;
- the window's duration, which the rehearsal gives;
- whether any installation other than the owner's records to the hosted store, which the owner confirms before the window;
- file locks between a macOS host and the containers of its Docker VM, which today's local store already relies on and §7.2's bounded read does not need.
