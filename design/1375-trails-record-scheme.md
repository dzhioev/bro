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

The owner set two goals for the migration on 2026-11-29:

1. the library of stored trails stays usable after it:
   what a reader shows of a trail is what it shows today, but for the differences §16 names (§11.5);
2. legacy code and legacy data fields can be removed as if they had never existed:
   nothing recorded before this design leaves a provision in the scheme, the store, the projectors or the readers,
   beyond the `run` members the owner chose to keep (§3.2),
   and nothing that serves the transition leaves a trace once it is deleted (§18.2).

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
- a converted trail is a trail a current recorder could have written:
  no rule of §3 to §5 is relaxed for data recorded before this design,
  and what the conversion cannot derive it fills by a stated rule (§11.2).
  `run` is the one exception, which the owner chose over inventing launch facts:
  four members every start declares may be absent on a trail recorded before this design,
  and one member only such trails carry (§3.2);
- a trail keeps its id through the conversion, whatever its form, since every reference to a stored trail names it;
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
- **Declared members** — the header members a start request sets and nothing changes afterwards, but for the transition's one command that completes them (§10.4):
  `record`, `forked_from`, `summoned_by` and `run`.
- **Store members** — the header members the store keeps itself:
  `id`, `schema`, `started_at`, `last_alive_at`, `end`, `extent`, `tools`, and `importing` while an import runs.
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
  A **fill** is a member or a value the conversion writes by rule where the legacy store holds none (§11.2),
  and the **transition file** carries what the adapter needs of the snapshot (§11.6).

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
 "extent": 27, "tools": ["9f2c…"],
 "index": {"by": "bro@1", "through": 27, "usage": {"gpt-6.1-sol": {"input_tokens": 91230, "output_tokens": 4410}},
           "kinds": {"system_prompt": 1, "user_input": 4, "llm_call": 12, "tool_result": 10}, "turns": 4}}
```

| Member | Kept by | Value |
|---|---|---|
| `id` | the store | the trail's id: 1 to 64 characters of `[0-9A-Za-z-]`; a start names a `lulid` (`bro.base.lulid`) |
| `schema` | the store | the version of the store layout the document is in, `1` |
| `record` | the start | `{format, version, id}`: the record format, a name matching `[a-z][a-z0-9-]*`; the record version, a non-negative integer; and the record file's id, its file name without the suffix, a non-empty string |
| `forked_from` | the start | the edge, absent on a root (§3.3) |
| `summoned_by` | the start | the summon pointer, absent where the session was not summoned or its summoner had no trail yet (§3.3) |
| `run` | the start | what the lifetime declared, below |
| `started_at` | the store | the store's clock when the start created the trail |
| `last_alive_at` | the store | the store's clock at the trail's last append, end or keepalive |
| `end` | the store | null while the trail is open, else `{at, reason, detail?}` |
| `extent` | the store | the number of rows |
| `tools` | the store | the tool digests attached to the trail, in the order they were first attached (§3.4) |
| `importing` | the store | the import mark, present while an import runs (§5.5) |
| `index` | a projector | the trail index, or null (§4.2) |

Every time is the store's clock as a `%Y-%m-%dT%H:%M:%S.%fZ` UTC string, as today.

`run` is an object the store keeps as sent.
It knows these members and refuses a start in which one of them has another type:

| Member | Type | In a header | Meaning |
|---|---|---|---|
| `harness` | non-empty string | always | the harness that ran the lifetime |
| `interactive` | boolean | always | a conversation, or a one-shot run |
| `surface` | non-empty string | always | the driving surface |
| `version` | non-empty string | every start | the framework version that ran it |
| `bro` | non-empty string | every start | the persona |
| `hold` | non-empty string | every start | the session's hold |
| `recipe` | object | every start | the LLM recipe the lifetime ran |
| `harness_version` | non-empty string | where it applies | the release of the harness's own program, where that is not the framework's, as Claude Code's is |
| `launch` | string | where it applies | the launch line of a managed session |
| `location` | object | where it applies | where a managed session ran |
| `git` | object | where it applies | the state of the tree a session attached |
| `launch_context` | array | earlier trails alone | what a launcher injected at launch, below |

- A start requires the seven members of the first two groups.
  A trail recorded before this design may lack `version`, `bro`, `hold` and `recipe`, where its recorder declared none (§11.2):
  the conversion invents no launch fact, and an import accepts such a header (§5.5).
- `launch_context` is a list of records, each `{kind, subtype, title}` with a `content` or a `fields` member:
  the system prompt, the instruction files, the MCP servers and the git state a launcher injected into a Claude session.
  The channel that carried it was retired in September 2026, so no recorder declares the member;
  the trails converted with one keep it (§11.2), and `rewind show` renders it.
- Any other member is kept untouched, so a launch fact added later needs no change to the store.
- The store reads `harness` and `bro` for the list selectors (§5.4) and interprets nothing else;
  what sits inside `recipe`, `location` and `git` is the recorder's.

`end.reason` is `ok`, `raised` or `error`.
`detail` is a non-empty string, which a `raised` or an `error` end always carries (§5.3).

A header served for a trail whose stored `end` is null and whose `last_alive_at` lies an hour or more in the past carries
`end: {at: <last_alive_at>, inference: "unreported"}`.
Nothing is stored:
a writer that comes back advances `last_alive_at`, and the trail reads as open again.

### 3.3 Edges and summon pointers

- `forked_from` is `{trail_id, step, kind}`:
  the trail that holds the history, the last step of it the history includes, and how the trail came to continue it
  — `resume`, `trail` or `branch` (`design/1303-unified-resume.md`, §4.1).
- `summoned_by` is `{trail_id}` or `{trail_id, step, call_id}`:
  the summoner's trail, and with it the row holding the `llm_call` whose response made the summon and the id of that tool call as the record carries it.
  `step` and `call_id` come together.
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
| `bro` | a native run log (`harnesses/native/harness/bro/native/run_log.py`) | one step line of the log | the log's own `open.format`, which is 2 |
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
 "extent": 212, "tools": [],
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
   A store that answers requests gives the attempt a deadline, which covers the projector's own work as well as the store's (§8.5).
   When the attempt fails or passes its deadline, a header or a rows read is answered with the index as stored,
   and a messages read is refused as transiently unavailable, naming `trails reindex`.
   A messages read computes a page only from one state of the trail in which the stamp names the store's projector and covers the page's rows.
   An append can leave the index behind, or another server rebuild it under another revision, between the attempt and the read;
   where the state the read sees is such a one, the read makes the attempt again, within the same deadline.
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

It reads version 2.
A record is a step line:
a JSON object with a `kind` among the step kinds (`system_prompt`, `user_input`, `notification`, `llm_call`, `tool_result`, `error`), an `at`, and a `body`.

- The row entry is `{ts: <at>, kind}`.
- `fold` counts the row under its kind;
  adds a turn for a `user_input`;
  and for an `llm_call` whose `body.response.usage` is an object adds it under `body.response.model`, or under `unknown`.
  It keeps no `state`.
- `messages` is today's projection:
  an `llm_call` decoded through the wire its `wire` names;
  the text kinds under their own types;
  a `tool_result` with its `tool_name`, `call_id` and `is_error`.
  An `llm_call` that names no wire is a record the projector cannot read (§4.1).
- `owner` is `run.bro`.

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
  a `run` without one of the seven members a start requires (§3.2).
- Where the id is free, the store creates the trail with the request's declared members:
  `started_at` and `last_alive_at` are now, `end` is null, `extent` is 0, `tools` is empty.
  It answers `{id, started_at, extent: 0, created: true}`.
- Where the id holds a trail whose declared members are the request's and which carries no import mark,
  it creates nothing and answers `{id, started_at, extent, created: false}` with that trail's values.
  Two sets of declared members are the same when their canonical JSON is.
- Any other trail under the id is a collision.

A start carries no rows.
A recorder mints its id, keeps it, and sends the same request until it is answered, so a start whose answer was lost creates no second trail.
Nothing changes a trail's declared members after its start, so the stored trail itself decides a repeated request, and the store keeps no digest of it.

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
- An append to a trail that carries an import mark is a collision (§5.5).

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
   the declared members and the store members as stored, without `index`.
   The store validates it as a start's request, except that the id is any trail id
   and that `run` may lack `version`, `bro`, `hold` and `recipe` (§3.2),
   and requires `started_at` and `last_alive_at`, an `end` that is null or one §5.3 accepts with its `at`, an `extent`, and `tools`.
   §3.2's inferred end is a read's and never a stored outcome:
   an export writes null in its place (§13.4), and a begin refuses a header that carries one.
   The trail its `forked_from` names must be stored already, unless the store was opened to accept edges into other stores (§7.3).
   - Where the id is free, the store creates the trail with the declared members, `started_at` and `last_alive_at` as recorded,
     `extent` 0, `end` null, no tool list, and the **import mark** `importing: {extent, end, tools}` holding the recorded values.
     It answers `{trail_id, extent: 0, digest, created: true}`.
   - Where the id holds a trail with the same declared members and `started_at`,
     and either the same import mark or no mark and the same `extent`, `end` and `tools`,
     it answers `{trail_id, extent, digest, created: false}` with the stored extent.
   - Any other trail under the id is a collision.

   `digest` is the trail digest of the rows the store holds for the trail (§5.7), that of no rows for a new one.
2. The rows travel through `import_rows(trail_id, offset, records, tools?)`, which is §5.2's append for a trail that carries an import mark:
   it follows every rule of §5.2 but leaves `last_alive_at` alone, and it refuses rows past the mark's extent.
   On a trail without a mark it answers §5.2's duplicate where the rows are stored already, and anything else is a collision.
   `append` on a trail that carries a mark is a collision too:
   a recorder never writes into an import, and an import never into a recorded trail.
3. `seal_import(trail_id, digest)` takes the trail digest of every row the trail was recorded with.
   A trail whose stored rows have another digest is a collision, with or without a mark.
   For a trail without a mark it otherwise answers `{trail_id, extent, duplicate: true}`.
   For one with a mark it refuses while the stored extent is not the mark's, or a tool digest the mark lists is not attached;
   otherwise it sets `end` to the mark's and removes the mark, and answers `{trail_id, extent}`.

An importer proves that the rows it does not send are the rows it holds:

- where a begin answers an extent above 0, it computes the trail digest of its own first rows up to that extent and stops on a difference, which is a collision;
- it sends the rows from that extent on;
- it seals every trail, one the begin found complete included, so the store compares the whole trail with the digest of the source.

A start under the id of a trail that carries an import mark is a collision (§5.1), and a transfer refuses to read such a trail as its source.
An import that died is run again, by the same three steps.
The destination computes its own index (§4.4);
none travels.

For example, an import of a trail of 300 rows dies after 200.
Run again, its begin answers `{extent: 200, digest: d200, created: false}`;
the importer finds d200 to be the digest of its first 200 rows, sends rows 200 to 299, and seals with the digest of all 300.
Had the directory been another conversion of the same header, its first 200 rows would have another digest, and the importer would stop there.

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
A long route carries an error met after its answer began in its closing object, under the status this table gives (§6).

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
| `POST /v2/admin/trails/{id}/import/rows` | admin | the import's rows, with `{offset, records, tools?}` |
| `POST /v2/admin/trails/{id}/import/seal` | admin | seal, with `{digest}` |
| `DELETE /v2/admin/trails/{id}` | admin | delete |
| `POST /v2/admin/trails/{id}/reindex`, `POST /v2/admin/reindex` | admin | `reindex`, `reindex_stale` |
| `POST /v2/admin/check` | admin | check, with an optional `trail_id` |

- A request carries a record as a JSON string.
- A request body over 1 KiB travels gzip-compressed, and the server compresses a response over 1 KiB for a client that accepts it.
- The request cap stays 64 MiB;
  an import and both recorders send at most 100 records or 8 MiB in one append, and a larger record travels alone.
- The routes of `check`, `reindex`, `reindex_stale`, `delete_trail`, an import's begin and seal, and the transition's commands (§10.1) are **long routes**:
  they stream their answer, with a heartbeat while they work.
  A refusal the server knows before the operation starts, a denied permission or a malformed request, is answered with its plain status.
  Otherwise a long route answers 200 with a body of line feeds, the heartbeat, closed by exactly one JSON object:
  `{"result": …}`, the operation's answer, or `{"error": {"status": …, "body": …}}`, the status and the body §5.8 gives the error that ended it.
  `NetworkStore` reads an error object as it reads a response of that status, with the same error and the same rule for trying again,
  and a body that ends without its closing object as a transient failure.
  So a refusal met after the first heartbeat, such as an undo that finds the cutover made final while it waited for the lock, reaches the caller as the refusal it is.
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
- A store directory without `index.json` files is the **export layout**, which `trails export` writes.
  `trails import` reads any store directory, a party member's private store among them.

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
  A read's attempt has no deadline here, so it always completes (§4.4).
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
  record_id      text NOT NULL,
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
- The transition's tables are not the store's:
  no revision creates or drops them, and no table of this section carries a column for the transition (§10.1).

### 8.2 Transactions

- A start is one transaction around an `INSERT … ON CONFLICT DO NOTHING`, which also writes the empty index (§4.4);
  where it inserts nothing, the stored trail decides the answer (§5.1).
- Every other write to a trail is one transaction that locks the trail's `trails` row (`SELECT … FOR UPDATE`) from its first statement to its commit.
  Two writers of one trail therefore run one after the other, and writers of different trails never wait for each other.
  An append's rows, the new extent and the advanced index commit together.
- A read runs in one read-only `REPEATABLE READ` transaction.
  The index a read of one trail brings current (§4.4) is written first, in a write transaction of its own,
  and a messages read checks the stamp again inside its read transaction, which is the one state §4.4 asks for.
- A rebuild deletes the trail's `trail_index` row, which removes its `row_index` rows, and writes both again, in one transaction.
- Writes run at `READ COMMITTED`.
- A store operation never holds one pooled connection while it waits for another.

### 8.3 Schema revisions

- A schema revision is a file `bro/trails/server/schema/NNNN_<name>.sql` whose number is its revision.
  Its first line declares its **floor**, the oldest revision whose server still works against the schema once it is applied.
- The database keeps `schema_revisions (revision integer PRIMARY KEY, floor integer NOT NULL, applied_at timestamptz NOT NULL)`, the **ledger**.
  A database without a ledger, or with an empty one, is at revision 0.
- Opening a `PostgresStore` takes a transaction-scoped advisory lock under one fixed key, and inside that transaction creates the ledger where the database has none and reads its newest revision, R.
  With N the newest file:

  | Case | The store |
  |---|---|
  | R < N | applies revisions R + 1 to N and records each in the ledger, in that same transaction, so that two servers starting together apply each once |
  | R = N | runs |
  | R > N, and the floor recorded for R is at most N | runs: the newer schema still serves it |
  | R > N, and that floor is above N | refuses to open, naming N, R and the floor |

- A revision that adds leaves the floor where it was, and one that removes or changes what an older server reads raises it to its own number.
  A change therefore adds in one release and removes in a later one, and a rollback across an adding revision starts.
- A revision runs without the statement timeout of §8.5.
- The connecting role must be able to create tables in the database's `public` schema.

For example, the two tasks of a first deployment open an empty database together.
One takes the lock, creates the ledger, finds revision 0, applies revision 1 and commits;
the other then takes the lock, reads revision 1, and runs.

In another, the image at revision 3 is deployed over one at revision 2, and revision 3 only adds a table, so its floor is 1.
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
- A read's attempt to bring an index current (§4.4) has a deadline of 15 seconds,
  which the store measures around the whole attempt:
  a statement timeout bounds neither the projector's work nor an attempt of several statements.
- `check`, `reindex`, `reindex_stale`, `delete_trail`, and an import's begin and seal, which read the digest of every stored row (§5.5), can walk a trail of any length.
  They run without the statement timeout, and their routes answer through a heartbeat (§6).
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
Through the RDS Data API and with the master credential, it runs for the role name R the three statements below,
each as a call of its own and in this order, since a Data API call runs one statement:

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
- A second custom resource creates the transition's tables the same way, after this one (§10.1).
- The service depends on both custom resources, so a deployment whose bootstrap or check fails replaces no task:
  the service goes on running the image and the configuration it had.
  Such a deployment rolls back and leaves the cluster behind, retained and protected from deletion (§9.1);
  the operator deletes that cluster before the next attempt creates another.
- No role the stack holds can alter or drop R afterwards, which a role that logs in with tokens and owns its own tables does not need.
- The task role is granted `rds-db:connect` as R.
- Should the check fail on Aurora, the fallback is a role with a password held as a secret the task receives, and no IAM login:
  the `trails` credential already allows it (§8.4).

### 9.3 Configuration and image

- The stack writes the server's store configuration in §8.4's shape, with the cluster's writer endpoint, the database, the role and the stack's region.
  All traffic goes to the writer endpoint.
- The image installs `bro[trails-server,aws]`, carries Amazon RDS's global CA bundle at a pinned digest, and points `PGSSLROOTCERT` at it.
- `entries.json` declares the projectors and the wire decoders the image must serve:
  the groups `bro.trail_projectors` and `bro.llm.wires`,
  and until the deletions landing the legacy trail formats, `bro.trail_formats`, which the legacy store and the converter's comparison read.
  The server loads every one before it listens, as today.

## 10. The transition

From its first deployment until the deletions of §14.1, one image serves both stores:
`/v2` on PostgreSQL, and `/v1` on the legacy store until the cutover.
No deployment switches stores.
One row of state in PostgreSQL does, and an operator's command changes it.

### 10.1 The transition state

Three tables hold everything the transition keeps, and nothing else in the database names it:

- `transition` holds one row:
  `frozen`, a boolean, false at first;
  `serving`, `legacy` at first or `postgres`;
  and `final`, a boolean, false at first.
- `transition_starts` holds, for a trail a named start created over `/v1`, the digest the legacy store computes for that request (§10.2).
- `transition_pointers` holds, for a trail whose summon pointer awaits its summoner's row, the step and the message index its recorder sent (§10.2).

The tables are the hosted deployment's, not the store's.
A custom resource of the stack creates them through the Data API as the master, after the role bootstrap (§9.2),
with the one row of `transition`, and grants the server's role the reading and writing of their rows.
The master owns them, and no schema revision of §8.3 names them.

- The creating statements change nothing they find:
  a run over existing tables, at an update of the stack, leaves the tables and the row as they are.
- The resource keeps one physical id through every update, so CloudFormation never replaces it,
  and its removal from the stack is the only event that drops the tables.
- When the deletions landing takes the resource out of the stack, the resource drops the three tables.
  CloudFormation removes a resource only after the rest of an update has succeeded,
  so the tables go once every task runs an image that reads none of them, and a deployment that fails keeps them (§14.1).
  A removal that fails leaves the tables in place, where nothing reads them, and the operator drops them through the Data API as the master.
- A server whose `trails` credential carries `legacy` refuses to start where the tables are missing.
- The statements live with the transition's code, which the stack reads them from, and a test creates the tables with the same ones (§17).

Every write request, on either wire and for either store, runs inside a PostgreSQL transaction that first takes a shared advisory lock under one fixed key and reads the row;
an operation of several transactions takes the lock in each.
A command that changes the row takes the same lock exclusively.
PostgreSQL grants locks in the order they were asked for once a conflicting request waits,
so a command waits for the writes in flight, later writes wait for the command, and a command that has returned is seen by every write that follows.

- A command takes the lock under neither the lock timeout nor the statement timeout of §8.5, so it waits as long as the writes in flight take,
  and its route answers through a heartbeat, as §6's long routes do, so its client waits with it.
- A write that waits behind a command is answered 503 when its own lock timeout passes.
- A command whose connection is lost is run again:
  each one either repeats without harm or is refused by its requirement (§10.4).
  The row says `frozen` only once a freeze held the lock, which is once every write that began before it had finished,
  so `trails transition` tells whether the barrier stands.

A write is of one of two kinds:

- **recording** — a start, an append, an end or a keepalive, on either wire, and every other write of `/v1`;
- **import and administration** — the routes under `/v2/admin`, the import's rows among them (§5.5, §6).
  All of them need the administer permission, and none needs another.

| Request | `serving` is `legacy` | `serving` is `postgres` |
|---|---|---|
| `/v1` read | the legacy store | 410 |
| `/v1` start, append, end or keepalive | the legacy store, inside the state transaction | the adapter (§10.2) |
| any other `/v1` write | the legacy store, inside the state transaction | 410 |
| `/v2` read | PostgreSQL | PostgreSQL |
| `/v2` import and administration | PostgreSQL | PostgreSQL |
| `/v2` recording | 503 | PostgreSQL |

While `frozen` is true, every recording write answers 503, whatever `serving` says and whatever its token may do:
a token that also administers records no more than any other, and no repair of the legacy store runs.
Import and administration go on, which is how the window fills PostgreSQL.
A write whose state transaction cannot be opened answers 503:
the server never guesses which store is live.
A read consults the row without the lock.

The legacy store has one writer that no request starts:
its sweep, which every ten minutes marks as unreported the open trails nothing has written to for an hour.
A pass of the sweep runs as a write does, inside the state transaction, and does nothing unless `serving` is `legacy` and `frozen` is false.
So nothing writes to the legacy store while it is frozen, or after the cutover.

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
| `native.segment` | `record.id`; a `bro` start, which carries none, declares the trail's own id |
| `version`, `bro`, `hold`, `interactive`, `surface`, `location`, `git` | the `run` members of the same names |
| `native.llm`, `native.ride_command` | `run.recipe`, `run.launch` |
| `native.harness_version` | `run.harness_version`, unless it is `unknown` |
| `forked_from: {trail_id, step_id, kind}` | `forked_from: {trail_id, step, kind}` |
| `summoned_by: {trail_id}` | the same |
| `summoned_by: {trail_id, step_id, index}` | `{trail_id, step, call_id}`, or `{trail_id}` until its summoner's row is stored, as below |
| `body` | nothing; it must be `{"records": []}` |

- The adapter keeps the digest the legacy store computes for a start request (`StartRequest.start_sha256`) in `transition_starts`,
  and answers a repeated `/v1` start by that digest where §5.1 compares declared members:
  one request maps to other members once its summoner's row has arrived,
  and a trail the conversion carried over holds the members the conversion gave it (§11.2).
  So a start repeated across the cutover is answered with the trail the conversion carried over.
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
  Where the row is not stored yet, the pointer names its summoner's trail alone,
  the adapter keeps the step and the index in `transition_pointers`, and `trails complete` resolves them later (§10.4).
  Where the message at that index is no tool call, the pointer names the trail alone and nothing is kept.

For example, a landing-2 native session summons a child at step 12 of its trail, index 2.
The child's recorder starts its trail over `/v1` with `summoned_by: {trail_id, step_id: 12, index: 2}`.
Row 12 is stored, and its message at index 2 is the `tool_call` `call_Zx81`:
the header reads `summoned_by: {trail_id, step: 12, call_id: "call_Zx81"}`.
Had row 12 not arrived yet, the header would read `summoned_by: {trail_id}` until `trails complete` ran.

### 10.3 Older recorders

After the cutover the hosted store refuses, as an invalid request that says the installation must be updated:

- a `/v1` start that names no `id`, carries `lineage`, or carries records in its `body`;
- a `/v1` append, end or keepalive for a trail `transition_starts` does not hold.

Every recorder since #1303's landing 2 names its trails' ids, and none before did, so the two rules separate the generations exactly.
An older recorder treats the refusal as final:
its recording ends, the session's banner reads `session_recording: FAILING` with the message, and the session's record files keep the conversation.

The operator learns which older recorders matter in two places:

- Before the window, the conversion's report (§11.5) lists every trail an unnamed start created that was alive in the seven days before the snapshot, by `location.host` and `location.workspace`.
- After the cutover, the server logs each refusal with the trail id and, where the request or the stored header names them, the host and the workspace.

Older recorders do not drain on their own:
a live session keeps the runtime its root froze, as does every child that root starts,
and `ride resume` re-enters the runtime bundle a workspace's record names, where it names one.
The operator decides from those two lists which sessions to end or to restart on a current runtime.

### 10.4 Transition commands

Each is a `trails` subcommand over a route under `/v2/admin`, with the administer permission,
and each answers the `transition` row as it left it.

| Command | Requires | Effect |
|---|---|---|
| `trails transition` | — | none: it prints the row |
| `trails freeze` | — | `frozen` becomes true; it returns once every write that began before it has finished |
| `trails unfreeze` | — | `frozen` becomes false, and `final` becomes true where `serving` is `postgres` |
| `trails cutover FILE` | `frozen`, `serving` `legacy` | in one transaction, loads the transition file (§11.6) into `transition_starts` and `transition_pointers`, and `serving` becomes `postgres` |
| `trails cutover --undo` | `frozen`, `serving` `postgres`, `final` false | in one transaction, empties those two tables, and `serving` becomes `legacy` |
| `trails reset` | `serving` `legacy` | empties every table of §8.1 and those two tables |
| `trails complete` | `serving` `postgres` | completes the headers the adapter left short, as below; answers what it completed and what remains |
| `trails import --replace` | — | an import whose begin replaces a stored trail of the same id (§12.4) |

The first unfreeze after a cutover makes it final:
from then on PostgreSQL holds rows the legacy store lacks, and no command serves the legacy store again.

`trails complete` writes to declared members, which nothing else does after a start:

- for each trail in `transition_pointers` whose summoner's row is now stored,
  it sets the summon pointer by §10.2's rule and removes the entry;
- for each `claude` trail without a `run.harness_version`,
  it declares the release the trail's first line that names one carries.

A pointer still waiting when the transition's tables are dropped names its summoner's trail alone for good.

## 11. Converting the legacy store

### 11.1 The snapshot

`trails snapshot --all -o DIR` copies the legacy store through `/v1`, with the read permission, as the service serves it:

- the **inventory**: the id of every trail the legacy store holds;
- for each of them its header, as served by the read of that one trail;
- for each, exactly the rows its `extent` counts, as served, spilled bodies inline;
- every tool list a row names.

The listing of `/v1` cannot be the inventory.
It reads an index of the DynamoDB table that follows the table with a delay,
so a trail started just before a freeze can be missing from it, and a header it serves can count fewer rows than the trail holds.
The transition's image therefore adds one read to `/v1`, `GET /v1/inventory`, under the read permission:
a strongly consistent scan of the table itself, in pages of ids.
The read of one trail's header and the read of its rows are strongly consistent already.

So a snapshot taken while the store is frozen holds every trail and every row that any write was answered for.
It fails on a trail whose rows are fewer than its header counts.

It writes `inventory.json` and, in the earlier local layout, the trails (`trails/<id>/header.json`, `steps.jsonl`, `trails/tools/`),
validating nothing else, a trail at a time and without holding a trail in memory.
`--jobs N` copies N trails at once.
A snapshot that was interrupted is run again into the same directory.
It takes the inventory anew and reads every trail's header again.
It skips a trail only where that header is, byte for byte, the one it holds beside the trail's completed rows:
every write to a trail changes its header, its `last_alive_at` at the least, so an equal header means the rows it counted are still all the trail has.
It copies any other trail again, and removes a trail the inventory no longer names.
So a directory begun under one freeze, or in a rehearsal, and finished under another holds the legacy store as the last run found it.

Today's `trails export` cannot make this copy:
it imports into a local store, whose validation refuses about 290 of the stored trails (§22).

### 11.2 Headers

`trails convert DIR -o OUT` writes three things from a snapshot:
the converted directory `OUT/store`, the report `OUT/report.json` (§11.5), and the transition file `OUT/transition.json` (§11.6).
It converts a trail at a time, and its output for a given snapshot is the same bytes at every run.

A converted header is one a start could have created (§5.1), with its recorded id, times, outcome and extent,
but for the four `run` members §3.2 lets an earlier trail lack.
Where the legacy header lacks anything else a start requires, the conversion fills it by a rule of this section, and the report counts every fill.

| Legacy member | Becomes |
|---|---|
| `id`, `started_at`, `last_alive_at` | the same |
| `harness` | `run.harness` and `record.format` |
| `interactive`, `surface`, `bro`, `hold`, `location`, `git` | the `run` members of the same names |
| `version` | `run.version`; nothing where it is the mark of an earlier store (`1`, `2`, `legacy-session-log`), which is no framework version |
| `native.llm` | `run.recipe`; absent where the legacy header has none |
| `native.ride_command`, `native.cw_command` | `run.launch` |
| `native.harness_version` | `run.harness_version`; where it is `unknown`, the release the trail's first line that names one carries, and nothing where no line does |
| `native.segment` | `record.id`; a native trail, which has none, declares its own id (a fill) |
| `legacy_launch_context` | `run.launch_context` |
| `native.legacy_summoner: {session}` | `run.summoner_session`, the value of `session` |
| `forked_from: {trail_id, step_id, kind?}` | `forked_from: {trail_id, step, kind}`, the kind filled where the legacy edge has none, as below |
| `summoned_by` | §11.4 |
| `end` | null for the inferred `unreported` mark and for the legacy reason `lost`; otherwise `{at, reason, detail?}`, where a `raised` or an `error` end without a detail gets `no detail recorded` (a fill) |
| `extent` | the number of rows converted, which must equal it |
| `start_sha256` | the transition file (§11.6) |
| `subject` | nothing: a subject is what the records name (§4.6), and the report lists each subject the trail's index does not reproduce |
| `format`, `turn_count`, `last_billed_message_id`, `native.usage`, `native.step_counts_by_kind`, `native.lineage_head`, `usage`, `models`, `body_storage` | nothing: each is derived or names storage; §11.5 compares the derived ones |

- `record.version` is 1 for a Claude trail and 2 for a native one (§11.3).
- **The kind of an edge that has none** is the one today's recorders would give it (`design/1303-unified-resume.md`, §4.1):

  | The fork | Its kind |
  |---|---|
  | a Claude trail that records the transcript its parent records (`native.segment`) | `resume` |
  | any other Claude trail | `branch` |
  | a native trail whose `location` names the host and the workspace its parent's names | `resume` |
  | any other native trail | `trail` |

  A Claude lifetime that went on in its parent's transcript resumed it, and one that wrote a new transcript copied it.
  A native fork read its history out of the store:
  in its parent's workspace it was that session's next lifetime, and anywhere else it was another session continuing a trail.
- A trail whose end was `lost` reads as unreported after the conversion, with its `last_alive_at`:
  the mark was an earlier server's inference, never a writer's outcome.
- `run.summoner_session` is the mark of a summoning session that an earlier migration could not resolve to a trail.
  No reader interprets it.
- A header with a member this table does not name, a `harness` other than `bro` or `claude`, and a trail whose rows mix shapes, is not converted:
  the report names it, so nothing is dropped silently.

### 11.3 Rows and tool lists

| Legacy row | Its record |
|---|---|
| a Claude row | `body`, the transcript line, byte for byte |
| a native line row, `{run_log: 1, body}` | `body`, the step line, byte for byte, but for the `session_at` a system prompt gains, below |
| a native row from before run logs, whose fields are the record's own beside the store's | a synthesised step line, below |

Every native trail is declared version 2, so each of its records is a line a format-2 run log holds:

- **`session_at`.**
  A format-1 run log wrote its system prompt without `session_at`, and so did the recorders before run logs.
  Such a line at step 0 gains `session_at`, the length of its `body`,
  which says that the prompt names no part of its own for the session (`design/1303-unified-resume.md`, §3.3).
  In a line row the member is written after `turn_index`, where a format-2 recorder writes it, and no other byte of the line changes.
- **A synthesised line** is the canonical JSON of an object built from the row's fields:

  | Legacy field | In the line |
  |---|---|
  | `kind`, `body`, `turn_index`, `call_index`, `wire`, `response_id`, `tools_sha256`, `tool_name`, `call_id`, `is_error`, `job_ids` | the same member |
  | `ts` | `at`: the time the legacy store stamped on the row, since the recorders of the time sent none |
  | — | `wire`, `responses`, on an `llm_call` that names none: every such call is in that wire's shape |
  | — | `session_at` on a `system_prompt` at step 0 |
  | `tokens_in`, `tokens_out`, `tokens_reasoning`, `tokens_cached` | nothing: they repeat `body.response.usage` |
  | `trail_id`, `step_id`, `format`, `payload_sha256`, `usage` | nothing: they are the legacy store's own |

  A row with any other field, and an `llm_call` without a `tools_sha256`, is not converted, and the report names it.
- The step follows the row's `step_id`, and the record digest is computed anew.
- A trail's `tools` are the digests its legacy rows name in `tools_sha256`, in the order of first use, and the lists come from the snapshot.

Nothing reorders or inserts a row.
387 native trails of June and July 2026 hold their first user input ahead of their system prompt.
Each line of such a trail is a format-2 line, but the trail is not the sequence a run log holds,
so a trail resume, which writes a run log, refuses it (§15).

### 11.4 Summon pointers

A legacy summon pointer is `{trail_id}` or `{trail_id, step_id, index}`.
One that names the trail alone carries over as it is.
For the other, the conversion reads the summoner's converted row at that step, computes its messages, and takes the `call_id` of the `tool_call` at that index:
the pointer becomes `{trail_id, step, call_id}`.
Where that fails, the pointer names its summoner's trail alone, and the report says which case it was:

- the summoner is not in the snapshot, or the message at that index is no tool call;
- the summoner's trail holds no such row.
  This pointer also goes to the transition file (§11.6):
  its summoner's recorder may send the row after the cutover, and `trails complete` resolves the pointer then (§10.4).

No stored edge carries an `index`, so `forked_from` needs no such step.

### 11.5 The report

`OUT/report.json` holds the outcome of every check below, with the trails and rows concerned.
The move proceeds only when it shows:

| Check | For | Requirement |
|---|---|---|
| every trail converted | all | every trail of the snapshot's inventory is in the converted directory, and none was refused (§11.2, §11.3) |
| byte equality | Claude rows and native line rows | the record is the legacy `body`; for a line that gained `session_at`, the record without that member is |
| legacy digest | every row | the legacy `payload_sha256` verified again from the snapshot's row; a mismatch is listed, and blocks for Claude rows and line rows |
| index equality | every trail | `usage`, `turns` and `kinds` computed by the new projector equal the legacy `native.usage`, `turn_count` and `native.step_counts_by_kind`; each row's entry has the legacy row's `kind`, and a row is billed exactly where the legacy row carries `usage` |
| message equality | every trail | the messages the new projector computes from the converted rows equal the messages the legacy trail format projects from the snapshot's rows, but for `source.step` in place of `source.step_id`, a null `ts` where the record names no time, and the `raw` of a `harness_event` |
| edges | every fork | the parent is in the snapshot and holds the edge's step |

Index equality and message equality are the first goal's check (§1):
what a reader shows of a trail after the move is what it shows before it.
The converter computes the legacy side with the legacy trail formats, which the tree holds until the deletions landing.

The report also lists, without blocking:

- every fill, by its rule: the kinds, the details, the record ids, the wires and the `session_at` members;
- the summon pointers that name their summoner's trail alone, by case (§11.4);
- the subjects no index reproduces, with their text, and the version marks dropped (§11.2);
- the rows whose token fields differ from the usage of their response (§11.3);
- the legacy digests of pre-run-log rows it could not verify, which DynamoDB's rewriting of numbers explains (§22);
- the ends converted from `lost`, and the native trails that do not start with a system prompt;
- the older recorders of §10.3.

A difference under "index equality" or "message equality" is settled before the window:
the legacy store's own `check` and `recompute` repair a stored fold that disagrees with its rows, and anything else is a projector defect.

### 11.6 The transition file

`OUT/transition.json` carries what the adapter needs of the legacy store and no store directory holds (§10.1):

- `starts` — for each trail a named start created, its legacy `start_sha256`;
- `pointers` — for each summon pointer §11.4 set aside, its trail with the step and the index.

`trails cutover` loads it (§10.4).

## 12. The move

### 12.1 Preconditions

- The image of §10 serves the hosted store, the cluster exists, and the bootstrap's check passed (§9.2).
- A rehearsal's report met §11.5.
- The trail `01kydxed84-cbxcev16-r3smp6xv` has been deleted through the legacy store:
  its edge names step 303 of a parent that holds 111 rows, and #1174 decided its removal.
  The report's edges check refuses the move while it stays.
- The clients landing's integration branch is built (§14.1):
  its `rewind` is the reader of `/v2` that the rehearsal and the window use.
- The host that runs the move has room for the snapshot and the converted directory, several gigabytes each,
  and a `trails` credential whose token reads, writes and administers.
- No session is about to end.
  A recorder that stops while the store is frozen sends its last lines nowhere:
  a later lifetime of its workspace completes the trail, and a workspace that is dropped meanwhile never does (§19).

### 12.2 Rehearsal

Any time before the window, without freezing and with sessions recording as usual:

1. `trails snapshot --all`, `trails convert`, and a reading of the report.
2. `trails import` of the converted directory into PostgreSQL through `/v2`, and `trails check` against it (§12.3, steps 4 and 5).
3. Sample reads through `/v2`, with the `rewind` of the clients landing's integration branch and an administering token, which `/v2` serves before the cutover.
4. `trails reset`.

The rehearsal runs every command of the window but the three that change the state, over the whole store, and gives the window's duration.
A trail that was written while the rehearsal's snapshot read it can fail the report's index and message equality, since its header and its rows were read at different moments;
in the window no trail is written.

### 12.3 The window

| Step | Command | What it does |
|---|---|---|
| 1 | `trails freeze` | recorders are answered 503 and keep their sessions running on their record files |
| 2 | `trails snapshot --all -o A` | the legacy store, which nothing writes to now, from its inventory |
| 3 | `trails convert A -o B` | the converted directory, its transition file, and its report, read against §11.5 |
| 4 | `trails import B/store` | every trail of the converted directory into PostgreSQL through `/v2`, after a check that it lists no trail |
| 5 | `trails check --against B/store` | extent and trail digest of every trail equal between the directory and the store, and the same number of trails |
| 6 | `trails cutover B/transition.json` | `/v1` writes reach PostgreSQL through the adapter |
| 7 | `trails unfreeze` | recorders catch up, and the cutover is final |

- No step deploys, merges or restarts anything.
- `trails transition` shows the state after each of steps 1, 6 and 7.
- `trails import` copies trails parents first, `--jobs N` of them at once, in chunks of at most 100 rows or 8 MiB, never holding a whole trail.
- After step 5 the operator reads a sample through `/v2`, as in the rehearsal:
  a Claude fork chain, a native trail synthesised from rows and one recorded from a run log, the largest trail.
- A recorder of #1303's landing 2 that was running at step 1 sends its held batch again after step 7,
  and the store answers by §5.2:
  the trail it writes to is the one the conversion carried over, with the same rows under the same steps.
  A session started during the window starts its trail after step 7 and records from its first line.
- That recorder's Claude variant sends everything it holds in one request, where the native one sends bounded appends.
  A Claude session whose transcript grew by more than the request cap of §6 while the store was frozen is refused at every pass after step 7.
  Its transcript holds the conversation whole:
  the session's next lifetime on the clients landing, whose recorder sends bounded appends, records what is missing (§13.1).
  The window's duration bounds the case, and the rehearsal gives it.
- An older recorder is refused from step 7 on (§10.3).

### 12.4 Rollback

- **Before step 7.**
  `trails cutover --undo` where step 6 ran, then `trails unfreeze`.
  The legacy store was frozen, not changed, and serves again as it was.
  PostgreSQL keeps the imported copy until a `trails reset`.
- **After step 7** there is no way back to the legacy store:
  trails and rows recorded since exist in PostgreSQL alone, and the transition state refuses the undo (§10.4).
  - A defect in the server's code is fixed by a new release.
    An earlier image of this design would start, as far as §8.3 admits it,
    but today's deploy scripts run the image tagged `latest` whichever commit they deploy, so this design relies on fixing forward.
  - A defect in the conversion of a trail is repaired from the snapshot:
    convert again with the corrected converter and `trails import --replace` the trails concerned.
    A replacing begin removes the stored trail's rows, index and tool attachments and creates the trail anew under the same id, in one transaction;
    it refuses a stored trail that holds more rows than the incoming header counts, so rows recorded after the cutover are never lost to it.
    A trail that went on recording after the cutover is repaired from an export of it:
    the corrected rows of the snapshot followed by the rows the export holds beyond them, imported with `--replace` while the store is frozen.
  - A defect in a projector is a new revision and a `trails reindex`.
  - Lost or damaged data in PostgreSQL is restored from the backups of §9.1.

### 12.5 The verification period

For 7 days after the window the DynamoDB tables, the spill bucket and the snapshot stay untouched, and the `legacy` configuration stays in place:
nothing writes to the legacy store once it is cut over, its sweep included (§10.1).
The snapshot is in the earlier local layout, so a checkout from before the clients landing reads it with `rewind` for a comparison.

The deletions of §14.1 follow the period, and they remove `/v1` whole:
after them a request to `/v1` is answered 404, like any path the server does not route.
What a session was promised is its recording through the window and until the deletions, not past them.
So the deletions wait for a boundary the operator establishes, on every installation that records to the hosted store:

1. the installation is re-synced to the clients landing, so every root it launches from then on speaks `/v2`;
2. no root launched before that re-sync is still running.
   Such a root keeps the runtime it froze, as does every child it starts, whenever it starts it;
   the operator ends it, or accepts that its recording ends with the deletions.

The server's log of `/v1` writes since the cutover names the sessions that recorded through the adapter, by host and workspace, and is the operator's list for the second point.
Silence in that log establishes nothing:
a recorder that waits for its session's first record sends no request, and a failing one need not either.
A workspace whose record names an earlier runtime bundle and that is resumed after the deletions is not supported:
its recorder is answered 404 (§19).

## 13. Clients

### 13.1 Recorders

- The native recorder starts a trail from its log's `open`:
  `record` `{format: "bro", version: <open.format>, id: <run id>}`;
  `run` from the `open` entry (`harness` `bro`, `version`, `bro`, `hold`, `interactive`, `surface`, `recipe`) and the session facts (`launch`, `location`, `git`);
  the edge and the summon pointer as #1303 decides them.
  A trail it records for an earlier log that no trail held carries no `launch`, `git` or `summoned_by`, as today.
- The Claude recorder starts a trail with `record` `{format: "claude", version: 1, id: <the transcript's id>}`
  and `run` holding `harness` `claude`, the framework `version`, the session's `bro` and `hold`, `interactive` true, `surface` `ride`, the launch `recipe`,
  `harness_version` from the pinned Claude Code release (`bro.claude.provisioning.claude_code_version`), and the session facts.
- Both append record texts, step lines and transcript lines as their files hold them, in appends of at most 100 records or 8 MiB (§6).
  The Claude recorder sends everything it holds in one request today.
- What #1303 specified of a recorder stands:
  the recording map, the settling of entries through the extent probe and the duplicate answer, ids minted before the start is sent.
  The duplicate answer now compares the digest of the text itself.
- The native recorder's recovery of a batch the store kept in part goes with the clients landing:
  an append is all or nothing in every store the recorder then writes to.
- The Claude recorder finds a terminal `raise` by folding and projecting what it sends through the `claude` projector, where it uses the trail format today.
  The Claude usage publisher bills through the same `fold`, with a state of its own for each transcript it reads, the session's and each of its subagents', and publishes the sum over them.
  One state over several files would bill a response twice whenever another file's response came between two of its lines.

### 13.2 The summon path

A summon carries the tool call's id where it carries a message index today:

- the native loop keeps `{step, call_id}` for the tool call it runs (`bro.llm.tracker.ToolStepSource`);
- the summon request's content carries `step` and `call_id`, and summon control stamps the child with `summoned_by` `{trail_id, step, call_id}` (`ride/ride/bro_worker.py`, `bro.summon.summoned_by_from_env`);
- the child's recorder declares the pointer as it received it.

A root and its children run one runtime bundle, so the two ends of the request change together.

### 13.3 Readers and tools

- `rewind` reads through the contract.
  `list`, `show` and `tree` take the header's `run`, `record`, edges and `index` where they take `native` and the folded members today;
  the owner column comes from the projector's `owner`.
  `steps` prints each row's record, with the entry's `ts` and `kind`.
  A trail's subject is its index's, and `show` renders a `launch_context` where a trail declares one.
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
| `trails export [--all] [--jobs N] -o DIR [ID…]` | writes the named trails and their fork ancestry, or every trail, into a store directory; each trail is the rows its header counted when it was read, and its header as stored, with null where a read serves §3.2's inferred end |
| `trails import [--jobs N] DIR` | imports every trail of a store directory, parents first |
| `trails delete ID…` | deletes trails, in passes until no more can go |
| `trails reindex [--stale] [ID…]` | rebuilds indexes |
| `trails check [--against DIR] [ID…]` | checks trails, and with a store directory compares each trail's extent and trail digest with the directory's |

The store landing brings `import`, `check` and `reindex` in this form, since the move runs them.
`export` and `delete` reach the legacy store until the clients landing, and `trails migrate` goes with it, as trail-format upgrades do.
The commands of §10.4 and §11 exist from the store landing to the deletions landing (§14.1).

## 14. Rollout and mixed versions

### 14.1 Landings

| Landing | Carries | Its rollout |
|---|---|---|
| the store landing — the new store beside the old | the legacy modules moved aside, below; the model, the projectors, the contract and its three stores (the local store of §7, the PostgreSQL store, `NetworkStore` over `/v2`), the server's `/v2`, the transition (§10), the snapshot, the converter and the move's commands, the cluster and its bootstrap, the test PostgreSQL. Recorders, readers and the store that sessions record to are untouched | deploy the stack and the image; the service goes on serving `/v1` from the legacy store. Then the rehearsal (§12.2) and the window (§12.3) |
| the clients landing | every consumer moves to the new modules: recorders, the summon path, `rewind` and the display, `ride`, the benchmark's tools, the `trails` commands of §13.4; a session without a `trails` credential records to the local store of §7 | built before the window and merged after it; re-sync each installation |
| the deletions landing | the legacy store and everything that served it (§18.2) | merged after the verification period, once the adapter's recorders are retired (§12.5); one deployment of the stack and the image, below |

- The legacy generation of the store's code lives in `bro/trails/legacy/` from the store landing's first change to the deletions landing.
  That change moves today's modules there and rewrites their imports, changing no behaviour, and new code takes the paths of §18.1 from the start.
  The clients landing moves each consumer from the legacy package to the new modules, and the deletions landing deletes the package.
- The clients landing is built before the window and merges only after the cutover.
  Its recorders speak `/v2`, which answers 503 to them before the cutover.
  Built first, its `rewind` reads the rehearsal's and the window's samples (§12.2), its clients have exercised `/v2` while the legacy store still serves,
  and the time in which no installation can read the hosted store is that of one merge and one re-sync.
- Between the cutover and an installation's re-sync to the clients landing, that installation's sessions record through the adapter,
  and its `rewind` cannot read the hosted store:
  `/v1` reads answer 410.
- The deletions landing is one deployment, whose order CloudFormation gives:
  first the store configuration without `legacy`;
  then the service, task by task, on the image that reads neither `legacy` nor the transition's tables, while the earlier image's tasks, which hold the configuration they started with, go on serving;
  and only once that has succeeded, the removal of the transition's tables (§10.1), of today's configuration parameter, and of the stack's hold on the DynamoDB tables and the bucket.
  A deployment that fails before the removal rolls back to the earlier image, whose tables and configuration are as they were.
  After the removal the earlier image cannot start, and a defect is fixed forward.
- A session's image comes from the installation that launched it, not from the branch it works on.
  So the change that adds `libxml2` to the session image (§17) merges and is re-synced before the stages that run the test PostgreSQL;
  until then those tests run on CI alone.

### 14.2 Shared contracts

Each contract below is shared by processes that are deployed or started separately.

| Contract | Between | Mixed versions |
|---|---|---|
| `/v1` | recorders and readers of installations up to #1303's landing 2, and the server | served from the legacy store until the cutover; after it, writes of landing-2 recorders through the adapter, and everything else refused (§10); gone with the deletions landing, which is deployed once the roots that record through the adapter have ended (§12.5) |
| `/v2` | clients from the clients landing on, and the server | mounted from the store landing's deployment; a later change that an older client cannot read needs a new prefix |
| the store configuration | the stack that writes it and the image that reads it | the store landing writes the new configuration under a new parameter and leaves today's parameter as it is, so the previous image still starts; the deletions landing removes the old one |
| schema revisions | servers of two releases during a rolling deployment or a rollback | the floor rule (§8.3) |
| the `trails_tokens` credential | the operator's bootstrap and the server | unchanged |
| the store directory | every process that opens one: sessions of one host through the bind, `trails export` and `trails import`, the benchmark's retention | `layout.json` names the `schema`; a newer one is refused (§7.2) |
| the trails root | sessions on runtimes before and after the clients landing, on one host | each generation keeps its own subdirectories, and neither reads the other's (§7.4) |
| the summon request and `summoned_by` in a child's environment | a root and its children | one runtime bundle per root, so both ends agree (§13.2) |
| the snapshot, the converted directory, its report and its transition file | `trails snapshot`, `trails convert`, `trails import` and `trails cutover` of one checkout | one release writes and reads them; the window runs them from one commit (§12.3) |
| the transition's tables | the stack that creates and drops them, the server's tasks, and the operator's commands | created before the first task of the store landing's image starts, and dropped after the last task that reads them has stopped (§10.1, §14.1); the commands are that release's or a later one's |
| the store configuration's `legacy` member | the stack and the image | written with the store landing; removed by the deletions landing's deployment ahead of the image that no longer reads it, which the service's dependency on the parameter orders |
| the recording map | a recorder and its later lifetimes | unchanged: it keeps #1303's shape, and the recorder maps its `step_id` to the header's `step` |

## 15. What this hands to trail resume

#1303's trail resume is built after this design, and its §6.3 and §6.4 are revised against it.
What they stand on:

- The history is the chain's rows, each trail through its edge's `step`, read with `get_rows`:
  the records are the lines to write.
- A Claude chain restores to one transcript whose lines are those records.
- A native trail restores to a run log whose `open` comes from the header's `run` and `record.version`, whose steps are the records, and whose `tools` entries come from `get_tool` for the digests the header lists.
  Every native record is a format-2 line (§11.3), so the restore has one case, and what #1303's §6.4 provides for lines without `session_at` is not needed.
  The run log's own rules refuse a trail that is not the sequence a log holds, as the trails that open with a user input are (§11.3).
- The checks before a workspace exists read `run.harness`, `run.bro` and `run.recipe`.
  A trail recorded before this design may lack the last two (§3.2), and the launch is then refused, naming the member.

## 16. What changes for users

| Situation | Today | After |
|---|---|---|
| a recorder sends a record the server's code does not know | the append is refused and the recording ends | the row is stored; views show it once a projector reads it |
| a new run log format or Claude Code release | the server is deployed first | recorded as it is; a projector follows |
| a trail's header | `native` mixes what was declared with what was folded | `run` is what was declared, `index` what was folded |
| `rewind steps` | prints the stored row with its spilled attributes | prints the record, the line as the harness wrote it |
| a trail the reader has no projector for | cannot arise | its rows are shown raw, and the header says the index is absent |
| a trail's subject | the one a start declared or the server was given, else the transcript's first title | the transcript's first title; 322 sessions of April to July 2026 whose subject no record names lose it, and the report lists them |
| an edge recorded before edges had kinds | shows no kind | shows the kind the conversion filled (§11.2) |
| `rewind steps` of a native trail recorded before run logs | prints the stored row | prints the synthesised line: the row's own fields, without the token counts that repeated its usage |
| a summoned session's pointer to its summoner | a trail, a step and a message index | a trail, a step and the tool call's id |
| local trails | under the trails root | under `store/` in the trails root; trails recorded before are not read |
| retained benchmark runs | importable | those retained before the clients landing are not |
| the hosted store during its move | — | recorders of #1303's landing 2 read `session_recording: FAILING` for the window and then catch up |
| a session that ends while the store is frozen | — | its trail lacks its last lines until a later lifetime of the workspace records them |
| a session on a runtime older than #1303's landing 2, after the cutover | records | its recording ends with a message; its record files keep the conversation |
| `rewind` on an installation not yet re-synced, after the cutover | reads | refused until the installation is re-synced |
| a recorder of #1303's landing 2, after the deletions landing | records through the adapter | every pass fails on a 404; the landing is deployed once the roots launched before the re-sync have ended (§12.5) |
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
  an import that is interrupted and run again, one resumed from a directory whose first rows differ, and a seal with another digest;
  a header exported from a trail that reads as unreported, and imported again;
  a messages read whose index an append left behind between the attempt and the read;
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
- **Transition tests** create the transition's tables with the statements the stack's resource runs, and cover:
  a freeze that returns only after a write in flight has committed, the write signalling that it holds the lock,
  and one that outwaits a write held longer than the lock timeout;
  a write that arrives while the freeze waits, answered 503;
  each row of §10.1's table;
  the refusals of §10.4's requirements, the undo refused after the first unfreeze among them;
  a recording write refused while the store is frozen and before the cutover under a token that also administers, and an import's writes accepted;
  a snapshot that takes from the inventory a trail the listing does not show,
  and one resumed after a trail gained rows, which copies that trail again;
  a pass of the sweep that does nothing while the store is frozen and after the cutover;
  a cutover that loads the transition file, and an undo that empties its tables;
  the adapter's mapping, with a repeated start across the cutover answered by its digest;
  a summon pointer resolved at the start, and one kept aside and resolved by `trails complete`, which also declares a Claude trail's release;
  and each refusal of §10.3.
- **Conversion tests** run the converter over a snapshot fixture holding every row shape, every legacy header member of §11.2, each fill, and each case of §11.4.
  They cover byte equality, a line that gains `session_at`, message equality against the legacy trail formats,
  the report's blocking and non-blocking findings, a refused header and a refused row, and two runs producing the same bytes.
- **The move, end to end**, is one automated test:
  an emulated DynamoDB store filled through the legacy server, `trails snapshot`, `trails convert`, `trails import` into PostgreSQL, `trails check`, the cutover with its transition file,
  and, after the unfreeze, a landing-2 recorder's repeated start and held batch.
  A second test aborts before the unfreeze and finds the legacy store serving as before.
- **Recorder tests** drive both recorders against the local store and a loopback server:
  the start request of §13.1, appended texts equal to the file's lines, a backlog sent as bounded appends, and a trail settled across two lifetimes.
  A publisher test interleaves a transcript's response with a subagent's and counts each once.
- **Server tests** cover each route's permission, an import run under a token that administers and does not write,
  the 501 answer with its body, the 503 answers, gzip in both directions,
  and a long route's refusal met after its first heartbeat, read by `NetworkStore` as that refusal.
- **CDK tests** assert the cluster's properties, the security group rule, the grant, the custom resource's statements, its trigger and the service's dependency on it,
  the resource of the transition's tables with its statements, its grants and its drop on removal, the backup plan and both configuration parameters.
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

- `bro/trails/legacy/` whole, with its tests:
  the legacy model, store contract, trail-format interface, fold, upgrade table, import rules and transfer, the earlier local store, and `NetworkStore` over `/v1`.
  With it go the body spill (`SpillDescriptor`, `resolve_body`, the display's spilled body), delete manifests, `relink`, `migrate_trail` and `set_subject`;
- `bro/trails/server/dynamo.py`, `dynamo_types.py`, `dynamodb_reserved_words.txt`, `operations.py` and their tests, `moto`, and the `dynamo` backend;
- every `/v1` route, the adapter, the commands of §10.4 and §11,
  and, after a last `trails complete`, the stack's resource for the transition's tables, whose removal drops them (§10.1);
- the trail formats and their entry-point group `bro.trail_formats`, the lineage resolver, the attach path and the lineage head (`design/1303-unified-resume.md`, §5.2);
- the untagged-record fallback of the wire roster:
  the `LEGACY` mark on the `responses` wire, `WireRegistry.legacy_name`, and the server's check that one declared wire claims untagged records.
  Every stored `llm_call` names its wire (§11.3);
- the stack's ownership of the DynamoDB tables and the spill bucket, which stay in the account, retained, the `legacy` configuration, and today's store-configuration parameter.

The retained tables and bucket are deleted afterwards, with the owner's go-ahead.

Nothing in the tree, the schema or the wire then names the legacy store, the transition or `/v1`.
Of the data recorded before this design, a stored trail shows what the owner chose to keep:
an id of an earlier form, the `launch_context` and `summoner_session` members of `run`, and the absence of `run` members a start requires (§3.2, §11.2).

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
- A fill states what the conversion inferred, not what a recorder declared:
  an edge's kind, the detail `no detail recorded`, a native trail's own id as its `record.id`, the wire `responses`, and a `session_at` that names no session part (§11.2, §11.3).
- A trail recorded before this design may declare no `version`, `bro`, `hold` or `recipe`, and 1,029 such trails carry a `launch_context` no recorder declares (§3.2).
- 322 stored subjects that no record names are dropped, and the report lists them (§11.2).
- 387 native trails keep their first user input ahead of their system prompt, and a trail resume refuses them (§11.3).
- A converted trail that ended `lost` reads as unreported at its `last_alive_at`.
- A summon pointer the conversion or the adapter could not resolve names its summoner's trail alone (§11.4, §10.2).
- A recorder of #1303's landing 2 declares its trail's own id as a native trail's `record.id`,
  and no Claude Code release until `trails complete` reads one from the trail's lines (§10.4).
- A session that ends while the store is frozen records its last lines only when a later lifetime of its workspace runs (§12.1).
- After the deletions landing a recorder of #1303's landing 2 fails every pass on a 404 that says nothing of the cause (§12.5).
- A landing-2 Claude session whose transcript outgrew the request cap during the window records again only in its next lifetime (§12.3).
- The usage publisher's count rests on a response's lines being adjacent within one transcript, which the conversion verifies for recorded transcripts and nothing verifies for a subagent's (§13.1).
- A session started while the store is frozen starts its trail after the window, so its summons in that time carry no `summoned_by`, as during any outage of the store.
- Between the cutover and its re-sync to the clients landing, an installation's `rewind` cannot read the hosted store (§14.1).
- A local store rewrites a trail's `index.json` whole at each append, which costs more as the trail grows.
- A read of one trail whose index needs a rebuild longer than the attempt's deadline is served the stored index, and its messages are refused, until `trails reindex`.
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
| 5 | Rows from before run logs become synthesised step lines, version 0; decision 14 replaced the version | §3.6, §11.3 |
| 6 | A Claude trail's record version is 1, and the Claude Code release is a declared fact | §3.6 |
| 7 | A summon pointer names the tool call's id, and stored pointers are converted | §3.3, §11.4, §13.2 |
| 8 | Existing local trails and the trail stores of retained benchmark runs are dropped | §7.4 |
| 9 | The record formats are named `bro` and `claude` | §3.6 |
| 10 | A record has no rule beyond being text | §3.1 |
| 11 | The rest of the proposal: the three kinds of header members and the open `run`; `/v2` and the removal of `set_subject`, `migrate`, `relink`, the spill and delete manifests; the index policy; the schema floor; the test PostgreSQL; the raw snapshot and the conversion's gates; the rollback; the three landings | §3 to §14, §17 |

The owner settled these on 2026-11-29, in the design review, with the two goals of §1:

| # | Decision | Applied in |
|---|---|---|
| 12 | A converted trail is a trail a current recorder could have written: no rule is relaxed for earlier data, and the conversion fills by rule what it cannot derive | §1, §11.2 |
| 13 | An edge always names its kind, and the conversion infers the kind of the 140 edges recorded without one | §3.3, §11.2 |
| 14 | Every native trail is version 2: format-1 lines gain `session_at`, rows from before run logs are synthesised as format-2 lines with their wire named, and the fallback for untagged records is deleted | §3.6, §4.5, §11.3, §18.2 |
| 15 | `start_sha256` leaves the scheme: the stored declared members decide a repeated start, and the legacy digest is the transition's own | §5.1, §10.2 |
| 16 | An end's detail, a `record.id` and a summon pointer's call are never optional: the conversion fills the first two and reduces an unresolved pointer to its trail | §3.2, §3.3, §11.2, §11.4 |
| 17 | `version`, `bro`, `hold` and `recipe` are required at a start and may be absent on an earlier trail; nothing fills them | §3.2, §5.5 |
| 18 | The launch contexts stay in the store, as `run.launch_context`, and `native.legacy_summoner` as `run.summoner_session` | §3.2, §11.2 |
| 19 | A subject is read from the records alone; the 322 stored subjects no record names are dropped | §11.2 |
| 20 | The first unfreeze after a cutover makes it final | §10.4 |
| 21 | `/v1` goes with the deletions landing, with no stub left behind; the landing waits until the roots launched before each installation's re-sync have ended | §12.5, §18.2 |
| 22 | The clients landing is built before the window and merged after it | §12.1, §14.1 |
| 23 | The legacy modules move to `bro/trails/legacy/` in the store landing's first change, and new code takes its final paths at once | §14.1 |
| 24 | The transition keeps its state in tables of its own, which the hosted stack creates and drops, so the store's schema never names it | §8.1, §10.1, §14.1 |
| 25 | Message equality with the legacy projection is a gate of the conversion | §11.5 |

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
- The members of `run` the store types, and `location`, `git` and `recipe` checked as objects only (§3.2).
- A start refuses a null member, so its declared members have one form (§5.1).
- An append does not look at `end`, and an end replaces an earlier one, as today (§5.2, §5.3).
- A row entry's `ts` is null where the record names no time (§4.2).
- The index policy's edges:
  a trail is created with the empty index;
  an append advances a current index and never rebuilds one;
  a read's rebuild is bounded by a deadline;
  a messages read on an index that could not be brought current is a transient error (§4.4).
- A start's edge carries a `kind` (§5.1).
- Bodies over 1 KiB are compressed, in both directions (§6).
- "No projector" answers 501 with the format and version (§5.8).
- A page answers `last` where it answers `through` today, since `through` is the index stamp's (§5.4).
- The import: its mark, rows by the append's rules, the seal's checks, and the fork parent as the only trail required (§5.5).
- The trail digest (§5.7).
- The store directory: `rows.jsonl`, `bytes`, `tools/` at its top, `index.json` with the row entries, and its place under `store/` in the trails root (§7).
- The tables, the `bytea` record, and derived data in two tables of its own (§8.1).
- The floor declared in each revision's first line (§8.3).
- The transition: the advisory lock, the `transition` row, 503 for other tokens' `/v2` writes before the cutover, `reset` before the cutover alone (§10.1, §10.4).
- The adapter's mapping, and a pointer's index kept aside until `trails complete` (§10.2).
- An older recorder is refused with 400 and logged with its host and workspace (§10.3).
- The snapshot's layout and the converter's refusal of a header member it does not know (§11.1, §11.2).
- A legacy end of `lost` becomes no reported end (§11.2).
- The bootstrap's grants, without `CREATE` on the database, and its check after the grants (§9.2).
- The new configuration parameter beside today's (§14.2).
- The projector's `owner`, and the Claude billing rule by the last billed id (§4.1, §4.6).
- The summon request carries `call_id` (§13.2).
- The `trails` commands (§13.4, §10.4).

The design review added these, which the owner approves with the revised file:

- The inference rules for an edge's kind, and the fill texts and values (§11.2, §11.3).
- A version mark of an earlier store is dropped from `run`, where it was never a framework version (§11.2).
- A synthesised line drops the token counts that repeat its response's usage, and a row with a field §11.3 does not name is refused.
- No row is reordered: a trail that opens with a user input stays as recorded (§11.3).
- The transition file, and the cutover that loads it (§11.6, §10.4).
- `trails transition`, and `trails complete` in place of `trails resolve-pointers`, which also declares an adapter-started Claude trail's release (§10.4).
- A command waits for the state lock without the lock timeout (§10.1).
- The legacy sweep runs only while the legacy store serves and is not frozen (§10.1).
- After the cutover a `/v1` route the adapter does not serve answers 410 (§10.1).
- A read's attempt on an index has a deadline of 15 seconds, and the operations that walk a whole trail run without the statement timeout (§8.5).
- The transition's tables belong to the stack, which drops them after the deletions landing's image has replaced every task (§10.1, §14.1).
- The snapshot's inventory, a strongly consistent scan behind `GET /v1/inventory` (§11.1).
- A freeze stops recording under every token, and passes import and administration alone (§10.1).
- An import proves its rows by the trail digest: at a resumed begin and at every seal (§5.5).
- An import's rows have an operation and a route of their own, under the administer permission alone (§5.5, §6).
- A long route closes its heartbeat with a result or an error object (§6).
- A resumed snapshot skips a trail only where its header is unchanged (§11.1).
- An export writes null for an inferred end (§5.5, §13.4).
- A messages read checks the stamp in its own read (§4.4).
- A transition command's route answers through a heartbeat, and a lost command is run again (§10.1).
- The usage publisher keeps one fold state per transcript, and both recorders send bounded appends (§13.1).
- The deletions wait for the roots launched before each installation's re-sync to end, not for a silent log (§12.5).
- One Data API call per bootstrap statement, and the service's dependency on the bootstrap (§9.2).
- The summon request and the child's environment name the row `step`, as the header does (§13.2).
- The local store's implementation lands with the store, and its use by sessions with the clients (§14.1).

## 22. Assumptions and evidence

Read from the hosted store on 2026-11-29, in the design review, with a reading token:
every header, every row of every native trail, every summon pointer's row, and the title lines of every Claude trail.

- It holds 7,109 trails and 1.93 million rows: 4,605 native trails with 307 thousand rows, and 2,504 Claude trails with 1.62 million.
  The largest trail, of 566 thousand rows, has ended.
- No header carries a member outside §11.2's table.
  `version` is a mark of an earlier store on 2,823 headers (`1`, `2`, `legacy-session-log`);
  2,527 headers have no `hold`;
  1,064 Claude headers have no `bro`, all of them sessions backfilled from the legacy session logs of April to July 2026.
- The 1,029 launch contexts weigh 38 MB together.
  In a sample of 8 of their sessions, the transcript repeats the launch prompt in 2.
  114 of the headers without a `bro` name a persona in their launch prompt's heading,
  which equals the recorded `bro` in all 229 sessions that have both.
- Of the 140 edges without a kind, 112 are Claude's: 99 record their parent's transcript, and 13 a new one.
  28 are native: 3 name their parent's host and workspace, and 25 name no location.
- Of the 874 summon pointers with a step and an index, 850 resolve to a tool call, 849 of them a call of `bro__summon`;
  12 name a step their summoner's trail, which has ended, does not hold, and 12 an index at which the row has no message.
- 2,286 Claude headers and 3 native ones carry a subject.
  1,964 of them equal the trail's first `ai-title` line, and 322 are named by no record.
- 276 native trails hold line rows, 262 of a format-1 log and 14 of a format-2 one, and 4,323 hold rows from before run logs; none mixes the two.
  A row from before run logs carries, beside the store's own fields, exactly the fields §11.3 names.
  72,428 `llm_call` rows name no wire, and the request of every one is in the `responses` shape;
  9,399 carry token counts, which equal their response's usage in the 8 rows compared;
  every `llm_call` names a tool list;
  385 trails hold their system prompt at step 1, after a user input.
- 37 trails carry `start_sha256`.
  Of the 11 open trails, 5 were started by recorders older than #1303's landing 2, as were 99 of the trails alive since 2026-11-27.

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

Run on PostgreSQL 17.11 from the same wheel, in the design review:

- the lock order above holds;
- a wait for an advisory lock ends with SQLSTATE `55P03` when `lock_timeout` passes, and `SET LOCAL lock_timeout = 0` lifts the bound for one transaction;
- `json` keeps key order and a `\u0000` escape, `jsonb` and `->>` refuse the escape, and `bytea` keeps a NUL byte;
- `sha256(string_agg(sha256, '' ORDER BY step))` is §5.7's trail digest.

Read in AWS's documentation on 2026-11-29:

- the Data API serves Aurora PostgreSQL 17.4 and higher, on Serverless v2 and provisioned clusters, in every commercial Region but two;
- `ExecuteStatement` "runs a SQL statement", and the documentation promises no more than one a call;
- a database account for IAM authentication is created "as the master user", and nested memberships of `rds_iam` count.

Read in the code:

- both recorders split their files at line feeds alone (`Reader.read` in `run_log.py`, `read_lines_after` in `transcripts.py`), so a record holds none,
  and both decode strictly, so a record is valid UTF-8;
- the legacy store's sweep writes the `unreported` mark every ten minutes, outside any request (`sweep_unreported` in `dynamo.py`);
- the legacy listing queries the `all-index` index, which DynamoDB reads with eventual consistency, while a trail's header and its rows are read with `ConsistentRead` (`_list_trails`, `_optional_header`, `_query_rows` in `dynamo.py`);
- the landing-2 Claude recorder appends everything it holds in one request (`_StretchRecorder.tick`), and the native one in bounded batches;
- the usage publisher reads the session's transcript and its subagents' in one pass and keeps one set of billed ids over them (`SessionUsage` in `usage_publisher.py`);
- a recorder sends no request before its session's first record: the native one waits for the log's `open`, and the Claude one for a transcript to follow;
- a landing-2 recorder writes at least once a minute, an append or a keepalive (`KEEPALIVE_INTERVAL_SECONDS` in `record/spine.py`),
  and names every trail it starts (`MappedStart.prepare`);
- the native recorder gives every edge the kind `resume`, and the Claude recorder `resume` or `branch` by whether the transcript is one its map knows;
- no recorder declares a subject, and the `claude` fold alone derives one;
- the `responses` wire alone claims untagged records (`LEGACY` in `wires/responses/bro/wire_responses/decode.py`);
- a run log's rules require of a step line its `kind`, `at` and `body`, a system prompt with `turn_index` 0 and `session_at` at step 0, and a known tool list on an `llm_call` (`_State.accept` in `run_log.py`);
  nothing but the loop that writes it reads `call_index`;
- `ride resume` re-enters a runtime bundle only where the workspace's record names a materialized one, and otherwise freezes the installation as it is (`ride/ride/cli.py`);
- today's local store reads rows with `splitlines()`, which also splits at U+2028, U+2029 and U+0085 inside a record;
- `set_subject` has no caller in the repository;
- a landing-2 recorder treats a 5xx answer as transient and tries again at its next pass, holding its batch (`trail_recorder.py` in both harnesses), and an invalid request as final;
- a message index above 0 is the position of an output item in a recorded response for the `responses` and `messages` wires, and a position among decoded parts for `chat` (`wires/*/decode.py`).

Unverified:

- §9.2's statement on Aurora, which the bootstrap's own check settles at the first deployment;
- the window's duration, which the rehearsal gives;
- byte equality, index equality and message equality over every trail, which the rehearsal's report gives:
  the review read every native row's fields and no Claude row's text;
- whether any installation other than the owner's records to the hosted store, which the owner confirms before the window;
- file locks between a macOS host and the containers of its Docker VM, which today's local store already relies on and §7.2's bounded read does not need.
