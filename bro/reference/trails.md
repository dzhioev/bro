# Trails

A trail records the stretch of one record file written by one lifetime of a session's harness.
The harness writes its own file, and its recorder sends lines from that file to the trail store.
The store keeps a header and ordered rows; it does not have to understand the record format to accept the recording.

## Records, headers and indexes

A row is `{trail_id, step, sha256, record, index}`.
`step` counts from zero with no gaps, and `record` is the original line text without its line delimiter.
`sha256` covers the UTF-8 bytes of that text alone, not the row around it.
A row's `index` is a derived entry, or null if there is none; the record does not change when the index does.

The header separates three kinds of information:

- **Declared by the recorder:** `record` identifies the file by `format`, `version` and `id`; `run` describes the lifetime, including its harness, framework version, bro, hold, launch surface, interactivity and model recipe.
  A managed run can also declare its launch line, workspace location and git state.
  `forked_from`, when present, names the source trail, the last step included from it and the edge kind (`resume`, `trail` or `branch`).
  `summoned_by` names the summoner's trail and, when known, the `step` and `call_id` of the tool call that made the summon.
- **Kept by the store:** `id` and the document layout's `schema`; `started_at` and `last_alive_at`; `end`; `extent`, the number of stored rows; `tools`, the attached tool-list digests; and `importing` while an import runs.
  An open trail stores `end: null`.
  An `end` with `inference: unreported` is a read-time inference from stale liveness, not a verdict from the writer.
- **Computed from the records:** `index` is null if absent.
  Otherwise `by` is the projector's `<format>@<fold revision>` stamp and `through` is the number of rows covered.
  The index summarizes row kinds, user turns and provider-raw usage by model, with a subject if the records name one.
  A row entry carries its timestamp `ts` and `kind` when known, and may carry a credited `call` with `model`, provider-raw `usage`, and optional `service_tier`.

| Record format | Version | What becomes a row |
|---|---|---|
| `bro` | The native run log's `open.format` (2) | A step line. `open`, `tools` and `end` supply metadata, not rows. |
| `claude` | 1 | A Claude Code transcript line. The lifetime's Claude Code release is `run.harness_version`, not the record version. |

A projector reads the declared record format and version.
It folds the records into a rebuildable index and computes conversation messages on read.
A message's `source.step` names its row; `source.index` can be shared by several messages from the same wire part, so it is not a unique message key.
Compare `index.through` with `extent` to see how much of the trail is indexed, and check `index.by` to see which revision produced it.
A list reads the stored index without refreshing it.
An index with the installed fold revision is current when it covers the extent and behind when it does not.
A lower revision is older, and a higher revision or an index for which no projector is installed is newer.
Reading one trail's header or rows can catch up a behind index or rebuild an absent or older one,
but never overwrites a newer index or retries an active build failure.
The local and PostgreSQL stores also keep search entries derived from projected messages.
The header's `search` stamp tracks their revision and coverage separately from `index`.
Both stamps carry a build identifier and, for a failed build, the step and error.
`rewind show` reports both stamps against the reader's installed revisions, including the step and error of any failure.
Messages are projected directly from records and do not need an index.
Each record holding a decoded model response yields an `llm_call` message, with `response_id` when recorded, but without usage.
`service_tier` on a message or credited call names a response-level tier;
provider-specific fields nested in usage stay in the raw `usage` of the credited call.
Count and price calls using credited row entries from a fold covering the whole trail,
not the `llm_call` messages, which can share a response id.
The projector also reads the records that set the system prompt and the tool list a call ran under:
a `bro` trail's `system_prompt` step and each `llm_call`'s `tools_sha256`,
and the `api-request-shape` record a `claude` trail's `api-request` names.
Claude Code writes those request records from release 2.1.322 on.
Releases 2.1.280 to 2.1.296 record the system prompt and the tool list only in `prompt_snapshot` attachments at session start, so a tool loaded later is missing from them;
earlier releases record neither, and their trails have no system prompt or tool list to read.
Each record holding a system prompt projects to a `system_prompt` message, and a `prompt_snapshot` that request records repeat projects to a raw `harness_event`.

`trails reindex` leaves newer index and search stamps untouched and reports them as refused.
Without a matching projector, the service answers message reads with HTTP 501.
A reader with the projector can then project locally; if neither has one, `rewind show` displays the records as raw text.

### Example

This native recording contains a system prompt, a user input and a model call.
The header declares the run log once and the index covers all three rows (workspace and launch details omitted):

```json
{
  "end": {
    "at": "2026-12-02T10:52:45.430736Z",
    "reason": "ok"
  },
  "extent": 3,
  "id": "01m8v65adv-mzh8hsfr-byhbx9qv",
  "index": {
    "by": "bro@3",
    "build": "11",
    "kinds": {
      "llm_call": 1,
      "system_prompt": 1,
      "user_input": 1
    },
    "through": 3,
    "turns": 1,
    "usage": {}
  },
  "last_alive_at": "2026-12-02T10:52:45.430736Z",
  "record": {
    "format": "bro",
    "id": "01m8v659sf-qyp4074t-acjaa1dk",
    "version": 2
  },
  "run": {
    "bro": "dev",
    "harness": "bro",
    "hold": "unattended",
    "interactive": false,
    "recipe": {
      "model": "echo",
      "type": "echo"
    },
    "surface": "test",
    "version": "0.1.0"
  },
  "schema": 1,
  "search": {"by": "bro@1/text@1", "through": 3, "build": "12"},
  "started_at": "2026-12-02T10:52:45.381611Z",
  "tools": [
    "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
  ]
}
```

The user-input row's `record` is the run-log line as written, escaped here only because it is a JSON string:

```json
{
  "index": {
    "kind": "user_input",
    "ts": "2026-12-02T10:52:44.722535Z"
  },
  "record": "{\"turn_index\":1,\"body\":\"How many moons does Mars have?\",\"kind\":\"user_input\",\"at\":\"2026-12-02T10:52:44.722535Z\"}",
  "sha256": "9b3de4b7764fb6c8fb13e208076de79549862f44a39b9a1235c41ddf42fbcdb2",
  "step": 1,
  "trail_id": "01m8v65adv-mzh8hsfr-byhbx9qv"
}
```

## Choosing a store

The `trails` credential selects the store for recording and for `rewind`.
[Ride's credential rules](ride.md#session-permissions-and-credentials) determine which instance a managed session sees.

- **Local files.** With no `trails` credential, or with `{"backend":"local"}`, the store is `store/` under the trails root.
  On the host that root is `<runtime-root>/trails`; a boxed session with the local backend normally sees it at `/var/ride/trails`.
  A boxed member joining an existing party instead uses its [member-specific trails root](ride.md#workspaces).
  Inside `store/`, `layout.json` identifies the layout;
  each `trails/<id>/` has a header, `rows.jsonl`, and `fold.json` when an index has been computed.
  Read-only stores can fold the rows in memory when the index is absent, older, or behind without an active failure.
  An atomic header commits the row file's byte prefix, so ordinary reads do not wait on an append.
  `search.json` commits a byte prefix of the current build's `search-<build>.jsonl`;
  no entries of previous builds are searchable.
  Shared tool lists live under `tools/`, keyed by digest.
- **Service.** The client credential is `{"base_url":"https://trails.example.net","token":"<client-token>"}`.
  `"backend":"service"` is optional.
  Give the base URL without `/v2`; the client adds the API path.
  The client requires HTTPS except on loopback.
- **PostgreSQL.** `"backend":"postgres"` opens a database directly using libpq keywords from the credential's `connection` object.
  Use this shape for the server's credential; clients of that server need only its URL and their own token.

## Running the service

`trails-server` with a PostgreSQL credential exposes the store over `/v2`.
The separate `trails_tokens` credential is the server's table of named bearer tokens.
Bearer authentication is required unless the server is bound to loopback and explicitly started with `--trails-allow-no-auth` without that credential.
Token permissions are independent:

| Permission | Allows |
|---|---|
| `read` | List trails, fetch headers, rows, messages and tool lists, and read index coverage. |
| `write` | Start trails, append records, report ends and keep trails alive. |
| `admin` | Import trails, delete them, rebuild indexes and check integrity. |

Grant a token only the permissions its holder needs.
A recorder can use a write-only token; an operator who exports as well as administers needs both `read` and `admin`,
and the `ride` that continues a trail from the service needs `read`.

### Background reindexing

One PostgreSQL-backed server at a time brings both derivations up to date, newest trails first.
It checks for work at startup, after an append leaves a derivation behind, and at least every five minutes so lost notifications do not strand work.
It leaves newer stamps untouched and skips builds with active failures until their revisions change, a missing decoder becomes available, or `trails reindex` forces a rebuild.

`trails index` prints JSON with the store's installed revisions and separate coverage counts for the index and search entries.
The counts include failures and the rows not covered by behind or absent stamps.
On PostgreSQL it also reports the active reindexer's holder, last processed trail, count of rebuilt trails and average rows per second;
without an active reindexer that field is `null`.

### Searching over the service

`POST /v2/search` takes a `query` object and optional `cursor` and `limit` fields.
The query requires a `pattern` and can restrict the walk to named `trails`, follow their fork `chain`, or filter by trail attributes and message properties.
Its `start` and `end` bounds apply to message timestamps, not trail lifetimes.
The response groups matching and context lines by entry and reports the trails completed and any locations the page skipped.
Send the same query with the response's `next` cursor until it is null, even if a page has no hits.
A busy server can refuse a page with HTTP 503; `NetworkStore` retries these refusals for up to 30 seconds.

### Running your own PostgreSQL store

The store supports PostgreSQL 14 through 18 and does not require AWS.
Install the framework with its `trails-server` extra, and install the trail-projector distributions for the formats you want the server to project.
For native conversations, also install the [decode-side distribution](llm_providers.md#choosing-or-adding-a-wire) for every recorded wire you want rendered; the `client` extras are not needed.
Without a call's decoder, the native projector can still index the trail but returns that record as a raw harness event with `missing_wire` naming the decoder.

As a database administrator, run this in `psql` to create a database and login role with access to its `public` schema:

```sql
CREATE ROLE trails LOGIN;
CREATE DATABASE trails;
\connect trails
CREATE EXTENSION IF NOT EXISTS pg_trgm;
GRANT USAGE, CREATE ON SCHEMA public TO trails;
```

Use `\password trails` in `psql` to set the password.
For certificate authentication instead, configure `pg_hba.conf` and map the client certificate's identity to the login role.
Use the same role on later opens so it owns the objects it migrates.
The store creates and upgrades its schema on open, before the server listens.
A server can open a database at a newer revision only if that revision's recorded compatibility floor permits it.

Create a private credential-store directory with a `creds/` subdirectory.
For this plain-file setup, put the PostgreSQL credential in `creds/trails.cred`; no `creds.json` is needed.
The `connection` object takes libpq keywords, including the required `host`, `dbname` and `user`.
For password login over TLS using the system CA store:

```json
{"backend":"postgres","connection":{"host":"db.example.net","port":5432,"dbname":"trails","user":"trails","password":"<password>","sslmode":"verify-full","sslrootcert":"system"}}
```

For client certificate authentication:

```json
{"backend":"postgres","connection":{"host":"db.example.net","dbname":"trails","user":"trails","sslmode":"verify-full","sslrootcert":"system","sslcert":"/path/to/client.crt","sslkey":"/path/to/client.key"}}
```

If your database server's certificate was issued by your own CA, set `sslrootcert` to its trust bundle, such as `/path/to/ca.crt`, in either example.
For RDS IAM login, add `iam_region` at the top level, keep `sslmode` set to `verify-full`, omit `password`, and install the `aws` extra.
The server uses its AWS credentials to mint a login token for each new database connection.

In the same store, put the token table in `creds/trails_tokens.cred`, replacing the placeholders with distinct secrets:

```json
{"tokens":{"recorder":{"token":"<write-token>","permissions":["write"]},"reader":{"token":"<read-token>","permissions":["read"]}}}
```

Start the server on loopback behind a reverse proxy that terminates TLS:

```bash
BRO_STORE=/path/to/store trails-server --host 127.0.0.1
```

The server speaks HTTP to the proxy.
Give each client the proxy's HTTPS base URL and its own token in its `trails` credential, not the database login or token table.
The operator manages certificates, TLS, database backups and failover.
The store connects directly through libpq; a database connection proxy is outside this setup.
For the AWS deployment, see the repository's [trails service deployment guide](https://github.com/dzhioev/bro/blob/master/oops/README.md#trails-service).

## Reading and administering

`rewind` uses the selected store to read recordings across harnesses.

| Command | Result |
|---|---|
| `rewind list` | Trails, newest start first, filtered by name selectors, lifetime and fork parent. |
| `rewind show ID [--chain]` | The trail's conversation, labeled by recorded step. |
| `rewind steps ID` | The trail's original records, labeled with step, timestamp and kind when available. |
| `rewind search PATTERN [ID…]` | Search recorded messages and stream hits with their trail and step. |
| `rewind tree ID` | The fork hierarchy, with edge kinds and steps. |
| `rewind system-prompt ID [--step N]` | The system prompt in force at the step, as text. |
| `rewind tools ID [--step N]` | The tool definitions in force at the step, as JSON. |

For `rewind list`, `--harness`, `--bro`, `--provider` and `--model` match the names recorded on the trail;
`--forked-from ID` selects its direct forks.
Each name selector accepts comma-separated alternatives and matches the whole name case-sensitively.
`*` matches zero or more characters and `?` matches one, so `--model 'gpt-6*,claude-opus-*'` matches either family.
Empty alternatives are errors; an absent or non-string name matches no selector.

`--start` and `--end` take UTC ISO-8601 prefixes from a year through seconds and up to six fractional digits, with an optional `Z` after the seconds or fraction.
A prefix denotes its first instant, so `--start 2026-12-01 --end 2026-12-02` selects trails overlapping that UTC day.
A trail must start before `--end` and last at least until `--start`; when both bounds are given, `--start` must be earlier than `--end`.
The lifetime ends at the recorded end time, or at the last liveness report for a trail inferred `unreported`.
Live trails have no upper bound on their lifetime.

`rewind show ID` renders the named trail's own rows.
Headings name the row's step, starting at 0;
a block combining a tool call and its result names both steps, as in `143–144 ASSISTANT`.
`--chain` shows fork ancestors first, each through its inclusive fork step, with a boundary naming each trail.
A missing parent, an out-of-range fork step or a cycle stops the chain there;
a notice marks the break before the history that could be read.
A history read for continuation instead requires the complete chain, including every row through each fork bound, and refuses a trail still under import.
It takes the named trail through the selected step, or through the extent its header counted when read.
`ride along` and `ride solo` continue a recorded conversation from such a history with `--from-trail` and `--at`, in a new workspace, on the harness that recorded it ([ride](ride.md#continuing-a-conversation-from-its-trail)).
`rewind show --follow ID` and `rewind steps --follow ID` read new rows until the trail ends.

`rewind system-prompt` and `rewind tools` print what the latest record at or before `--step` set, reading through fork ancestors;
the step defaults to the trail's last.
The tools are printed in the shape the trail recorded them.
A step that no record sets them for is an error.

### Searching recorded messages

`rewind search` searches indexed message text, not the rendered transcript or the trail header.
A trail's entries keep the message types of the projection that built them until a rebuild under the installed revisions, such as `trails reindex`.
It searches newest trails first and each trail in step order;
pass trail ids to restrict it to those trails, and `--chain` to include their fork ancestors in conversation order, each through its inclusive fork step.
Ancestors of a selected trail need not match its trail selectors.
When a chain breaks, the available history is still searched and the named trail counts as failed.

Search takes the same `--harness`, `--bro`, `--provider` and `--model` selectors as list.
Its `--start` and `--end` bound the messages' timestamps rather than the trail lifetime;
messages without timestamps match only an unbounded range.
Use `--type` to select message types and `--tool` to select calls and results by tool name.
Each takes the same comma-separated selector syntax.
User inputs, assistant text, reasoning, tool calls, tool results, errors and notifications are searched by default.
Use `--system-prompts` to include system prompts, or `--type system_prompt` to select only prompts.
A call is searched by its arguments;
other messages are searched by their content, with text blocks joined by newlines and structured values rendered as YAML.

Matching lines print as `trail:step:label:text`.
The label is the message type, with the tool name or notification event when present.
Use `-A N` for trailing context, `-B N` for leading context or `-C N` for both, up to 20 lines each within the same message.
`-A` and `-B` override `-C` on their respective sides.
Context lines use hyphens instead of colons, and `--` separates hits when context is requested.
`-m N` takes a positive limit and stops after N matching lines plus the context that follows the last one in its hit, before the next match.
Long lines are shown through a window, and a message contributes at most 50 matching lines.

Hits stream through a pager on a terminal; quitting the pager stops the search.
Use `--no-pager` for direct output and `--color auto|always|never` to control highlighting.
Outside the pager, pages that reach the store's time budget report progress to stderr.
Coverage gaps, skipped locations and messages cut at the matching-line limit also go to stderr.
The command exits 0 if it printed a match, 1 if it printed none, and 2 on an error such as an invalid pattern, a missing named trail or an unreachable store.
Coverage gaps do not change the status.

#### Patterns

Patterns match anywhere in a message unless anchored.
Each character is literal except the constructs below and their metacharacters, which can be escaped with a backslash to match literally.
For example, `rewind search -i 'error\b'` finds `error` at a word boundary, ignoring case.

| Pattern | Meaning |
|---|---|
| `.` | Any character except newline. |
| `[abc]`, `[a-z]`, `[^a-z]` | One listed character or range member; a negated class excludes newlines as well as its members. |
| `\t`, `\n`, `\r` | Tab, newline and carriage return. |
| `\d`, `\w`, `\s` | ASCII digit, ASCII letter/digit/underscore, and space/tab/carriage return/form feed/vertical tab, respectively. |
| `\D`, `\W`, `\S` | Complements of those sets, excluding newline. |
| `^`, `$`, `\b` | Start or end of a line, and a boundary between a word and a non-word character or the edge of a line. |
| `(…)`, `(?:…)`, <code>p\|q</code> | Non-capturing groups and alternation. |
| `*`, `+`, `?`, `{m}`, `{m,}`, `{m,n}` | Greedy repetitions, with explicit bounds from 0 to 255. |

Line breaks match only when spelled out as `\n` or a literal line feed, including as a class member or range endpoint.
`-i` uses Unicode simple case folding for literals and explicit class members, so `ж` matches `Ж` but `ß` does not match `ss`.
It does not widen the fixed ASCII escapes or word boundary.
Backreferences, lookaround, named groups, inline flags, lazy or possessive quantifiers, POSIX classes, unknown escapes and NUL are not accepted.

### Administrating the store

| Command | Result |
|---|---|
| `trails export [--jobs N] -o DIR ID…` | Write the selected trails and their fork ancestors to an empty store directory, without derived indexes. Use `--all` instead of ids to export the whole store. |
| `trails import [--jobs N] [--replace] DIR` | Import a store directory into the service, in fork order. The destination computes its own indexes. |
| `trails delete ID…` | Delete the selected trails. A trail with remaining forks cannot be deleted. |
| `trails index` | Report index and search coverage and background reindexer progress as JSON. |
| `trails reindex [ID…]` | Rebuild each selected trail's index and search entries from the start, or omit IDs for the whole store. Prints one JSON outcome per trail and exits 1 unless both derivations of every trail ended current. |
| `trails check [--against DIR] [ID…]` | Check steps, extents and record digests. With `--against`, also compare each trail's extent and aggregate digest with the directory; when no ids are given, require matching inventories. |

Export and `trails index` use the read permission on a service, while import, delete, reindex and check use administer permission.
Export, delete and `trails index` also work directly on a local store.
Import, reindex and check require a service credential.
A service export fetches each trail's header and rows separately:
a delete followed by a re-import under the same id can mix lifetimes during the export.

Rerun an interrupted import from the same directory: it verifies the prefix already copied and resumes at the next row.
`--replace` discards an existing trail's rows, index and tool attachments under that id and refuses to replace it with a shorter trail.
A replacing begin is not retried automatically.
If its reply is lost, try a plain import first to resume a committed replacement; request `--replace` again only if the old trail is still there.

## Extending

To add a record format, install a projector through [`bro.trail_projectors`](extending.md#entry-point-groups).
