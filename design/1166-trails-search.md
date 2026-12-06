# Trails search: `rewind grep` over a maintained search index

Specification of [#1166](https://github.com/dzhioev/bro/issues/1166).
Every decision in it was settled with the owner;
§15 lists the assumptions still unverified.

## 1. Goal, scope and constraints

`rewind grep` downloads and renders every trail's conversation for each search.
Across the hosted store that takes over twenty minutes,
and a single trail that would not render used to abort the whole search.
This design has the store keep per-message search text current,
so a search runs where the data lives.

Outcomes:

- A search over the whole hosted store returns its first hits within seconds and streams the rest.
- A malformed or not yet indexed trail never aborts a search and never changes its exit status;
  grep reports such gaps instead.
- `rewind grep`, `rewind list` and `rewind show` name locations the same way and select trails with the same syntax.

In scope:
the projector contract;
search text and its storage in the PostgreSQL and local stores;
the pattern language;
keeping derived data current, meaning the append path, forward-only stamps, the reindexer and reporting;
the store contract and the `/v2` wire;
the `rewind grep`, `rewind list`, `rewind show`, `trails reindex` and `trails index` commands;
rollout.

Out of scope:
searching trail metadata, which the selectors of §6 cover;
`rewind show`'s rendering beyond its location labels;
selectors on other commands;
the watch restart loop ([#1190](https://github.com/dzhioev/bro/issues/1190)).

Constraints:

- Interfaces change freely;
  clients update along with the server.
- The hosted service runs two server tasks and deploys by rolling replacement.
  Two server versions working on one database must never undo each other's derived data.
- The store interface must not expose a backend's regular-expression dialect.
- Statements in request paths stay under the PostgreSQL store's 20-second statement timeout.

The hosted store on 2026-12-05:

| Measure | Value |
|---|---|
| Trails | 7,603 (5,007 native, 2,596 Claude), 155 of them forks |
| Rows | 2.06M, about 10.7 GB of records |
| Search text (§4), estimated from a sample | about 1.7 G characters: tool results ~65%, system prompts ~9% |
| Projection on one worker | native ~220 rows/s, Claude ~1,700 rows/s; about 40 minutes for the whole store |

## 2. Concepts

- **Trail, row, step.**
  A trail's rows hold harness records verbatim;
  a row's step counts from 0.
- **Projector.**
  It interprets one record format through two functions.
  **fold** is a stateful pass over a trail's rows in step order;
  it produces a row entry per row and the trail index.
  **messages** depends on one row's step and record alone;
  it produces the row's messages.
- **Message.**
  A harness-neutral event, typed `system_prompt`, `user_input`, `notification`, `llm_call`, `reasoning`, `assistant`, `tool_call`, `tool_result`, `error` or `harness_event`.
  A message's **position** is its 0-based ordinal in the list `messages` returns for its row,
  and (trail, step, position) identifies a message.
- **Row entry.**
  The fold's output for one row:
  `ts`, `kind`, and the optional `call`, the model call credited to that row (§3.3).
- **Trail index.**
  The fold's per-trail summary:
  usage totals by model, row kinds, turns, subject, and the fold's state.
- **Search entry.**
  Derived from one message:
  trail, step, position, type, tool name, call id, event, timestamp and **search text** (§4).
- **Derivation.**
  Each of the two kinds of derived data a store keeps per trail:
  the **index** (the row entries and the trail index) and the **search entries**.
- **Revisions.**
  Each projector carries a **fold revision** and a **messages revision**;
  the search text rules carry one **text revision**.
  No revision decreases from one release to the next.
- **Stamps.**
  An **index stamp** is `<format>@<fold revision>` with `through`;
  a **search stamp** is `<format>@<messages revision>/text@<text revision>` with `through`, for example `claude@1/text@1`.
  `through` counts the rows covered from step 0.
  Against the revisions of the running code, a stamp is
  **current** when its revisions are equal and `through` equals the trail's extent,
  **behind** when its revisions are equal and `through` is smaller,
  **older** when a revision is smaller and none is larger,
  and **newer** when a revision is larger.
  A stamp larger in one revision and smaller in another cannot arise from a linear release history;
  it is logged as an error and its trail is skipped.
  A trail without a stamp is **absent** for that derivation.
- **Failure mark.**
  Records that a derivation failed for a trail under given revisions, with the step and the error.
- **Location.**
  `trail:step`.
- **Chain.**
  A trail with its fork ancestors, each included through its fork step (`fork_chain`).
- **Pattern, selector value, time range.**
  Defined in §5 and §6.

## 3. Projector contract

### 3.1 messages

`messages(step, record) -> list[Message]` depends on its arguments alone.
`ts` comes from the record:
Claude's `timestamp`, native's `at`.
A record the projector cannot interpret produces one `harness_event` carrying the raw record.
Message reads never need the index:
a store or a client holding the projector can project any row range directly.

### 3.2 llm_call messages

An `llm_call` message carries `model`;
`service_tier` when the record has one;
`stop` when the call did not complete;
and `response_id` when the record names its model response.
It carries no usage.
Every record holding a decoded model response produces one.
Claude writes one record per content block of a response,
so a Claude response yields one `llm_call` per record, all with the same `response_id`;
a reader that counts calls groups them by it.

### 3.3 fold and row entries

`fold(state, step, record) -> (state, entry)`, where the entry is `{ts, kind, call?}` and `call` is `{model, usage, service_tier?}`.
The fold credits each model response at most once.
Claude repeats a response's usage on every record of the response;
the fold credits the first of them, its state remembering the last credited response id.
A native record is a whole call and is always credited.
The trail index keeps its current fields.

### 3.4 Revisions and consumers

A projector declares `fold_revision` and `messages_revision`.
A change to what the fold produces bumps the fold revision;
a change to what `messages` produces bumps the messages revision.
This change alters the fold, since entries gain `call`:
the Claude projector moves to fold revision 2 and the native one to fold revision 3,
and both start their messages revision at 1.

`bro/trails/cost.py` prices the credited `call` of each row entry rather than `llm_call` messages.
A trail whose index is not current through its extent has no complete cost:
`trail_cost` returns `None` and `strict_trail_cost` raises.

## 4. Search text

### 4.1 Which messages

The indexed types are `user_input`, `assistant`, `reasoning`, `tool_call`, `tool_result`, `error`, `notification` and `system_prompt`.
`llm_call` and `harness_event` are not indexed.
A message whose search text is empty produces no search entry.

**System prompts** are the messages of type `system_prompt` and the `notification` messages whose event is `prompt_snapshot`.

### 4.2 Text of a value

| Value | Search text |
|---|---|
| String | The string as it is. For `tool_call` and `tool_result` only, a string whose trimmed form starts with `{` or `[` and parses as JSON is replaced by the YAML form of the parsed value. |
| Content-block list: a list whose elements are all objects with a string `type` | The `text` of its `text` blocks, joined with newlines; other blocks, such as images, contribute nothing. |
| Any other value | Its YAML form |
| Null or absent | Empty |

A `tool_call`'s text is the text of its `arguments`;
every other indexed type's text is the text of its `content`.

The YAML form is block style, with keys in their recorded order, multi-line strings as literal block scalars, and a width of 80 columns.
The renderer belongs to the search text rules;
changing it bumps the text revision.

### 4.3 Tool name and call id

A search entry stores the message's `call_id`.
Its tool name is the message's own `tool_name`;
a `tool_result` without one, as every Claude result is, takes the tool name of the `tool_call` with the same call id in the same trail.
The name is resolved when a search runs, not stored.

### 4.4 Example

A Claude row holding the result of a `git log` call becomes this search entry:

```
trail 01m91f09hb-zjr2fwkz-zgpkt3mt, step 144, position 0, type tool_result,
call id toolu_01E229ukZdYmQA95HBSuQPax (tool name Bash, from the step 143 call),
ts 2026-12-04T21:24:03.055Z, text:
44ae3626 2026-11-30 trails: add the PostgreSQL store and its test database
4bfb5972 2026-12-01 oops: provision aurora and serve both trails stores
11509aed 2026-12-02 trails: read through the record store contract
94:_INDEX_TIMEOUT_SECONDS = 15
```

A `tool_result` whose content is the JSON text `{"id":"1174","status":"dropped","tags":["trails","framework"]}` gets this text:

```
id: "1174"
status: dropped
tags:
  - trails
  - framework
```

## 5. Pattern language

A pattern is text in a regular language this design defines.
The client validates it;
each store compiles it into its engine.

### 5.1 Syntax

| Construct | Meaning |
|---|---|
| A character other than `\ . [ ] ( ) \| * + ? { } ^ $` | Itself |
| `\` followed by one of those characters | That character |
| `\t` `\n` `\r` | Tab, newline, carriage return |
| `.` | Any character except newline |
| `[…]`, `[^…]` | A bracket class with ranges (`a-z`) and class escapes; a negated class never matches newline |
| `\d` `\w` `\s` | `[0-9]`, `[A-Za-z0-9_]`, `[ \t\r\f\v]` |
| `\D` `\W` `\S` | Their complements, never matching newline |
| `^` `$` | Start and end of a line |
| `\b` | A boundary between a `\w` character and a non-`\w` character or the edge of a line |
| `(…)` `(?:…)` | Grouping; groups capture nothing |
| `\|` | Alternation |
| `*` `+` `?` `{m}` `{m,}` `{m,n}` | Greedy repetition, with `m ≤ n ≤ 255` |

Anything else is rejected with an error naming the construct:
backreferences, lookaround, named groups, inline flags, lazy and possessive quantifiers, `\A`, `\Z`, `\B`, `\p{…}`, POSIX classes such as `[[:alpha:]]`, and unknown escapes.

### 5.2 Semantics

A match never contains a newline unless the pattern spells out `\n`.

Under `-i`, each literal character and each bracket-class member also admits its simple Unicode case counterparts:
`ж` admits `Ж`, and `[a-f]` becomes `[a-fA-F]`.
Mappings that change length, such as `ß` to `SS`, are not applied.

A store decides whether a message matches, meaning some part of its text matches the pattern;
that answer is the same in both engines (§5.4).
Which lines matched, and where in them, is decided by the store's Python matcher (§7.3).

### 5.3 Compilation

In both engines,
class escapes and `\b` compile to explicit ASCII sets,
`-i` compiles into the expanded classes of §5.2,
and groups compile as `(?:…)`.

- **PostgreSQL:**
  the regular expression is prefixed with `(?n)`, so `^`, `$`, `.` and negated classes work by line.
- **Python:**
  `re` with `MULTILINE` alone;
  negated classes add `\n` to their exclusions.
- **`\b`** compiles in both to `(?:(?<![A-Za-z0-9_])(?=[A-Za-z0-9_])|(?<=[A-Za-z0-9_])(?![A-Za-z0-9_]))`.

For example, `fork_chain\b` under `-i` compiles for PostgreSQL to `(?n)[fF][oO][rR][kK]_[cC][hH][aA][iI][nN]` followed by that boundary group.

### 5.4 Agreement

For every pattern and every text, the two compiled forms agree on whether the text contains a match.
A test suite holds this:
one set of patterns and texts runs through Python and through the PostgreSQL test cluster.

## 6. Selectors and time ranges

### 6.1 Selector values

`--harness`, `--bro`, `--provider` and `--model` each take at most one value,
and so do grep's `--type` and `--tool` (§7.1).
A value is a comma-separated list of alternatives.
In an alternative, `*` matches any run of characters, including none, and `?` matches one character;
an alternative must match the whole name, case-sensitively.
An empty alternative, as in `a,,b` or a trailing comma, is a usage error.
A trail without the named field matches no value.

| Selector | Field |
|---|---|
| `--harness` | `run.harness` |
| `--bro` | `run.bro` |
| `--provider` | `run.recipe.type` |
| `--model` | `run.recipe.model` |

`--bro 'pm,lead'` selects either bro;
`--model 'gpt-6*,claude-opus-*'` selects both families;
`--bro '*'` selects every trail with a bro.

### 6.2 Time bounds

`--start` and `--end` take a UTC ISO-8601 prefix:
`YYYY`, optionally followed in turn by `-MM`, `-DD`, `THH`, `:MM`, `:SS` and a fraction.
A trailing `Z` is accepted only after the seconds and is removed before comparing.
Fields must be in range;
anything else is a usage error naming the value.
A bound is compared as text against timestamps written as `YYYY-MM-DDTHH:MM:SS[.fraction]Z`, as every record and header writes them.
The range is half-open, `[start, end)`:
`--start 2026-12-01 --end 2026-12-02` is exactly 2026-12-01 in UTC,
and `--start 2026-12-01T10` starts at 10:00 UTC.

### 6.3 What the range applies to

For `rewind list`, a trail's lifetime runs from its `started_at` to its **effective end**:
its recorded end time if it ended;
its `last_alive_at` if it is open and has been silent for at least one hour, the store's threshold for inferring `unreported`;
otherwise unbounded, since the trail is live.
A trail matches when it started before `end` and its effective end is at or after `start`.

For `rewind grep`, a hit matches when its message's timestamp lies in the range.
A message without a timestamp matches no range.

## 7. `rewind grep`

```
rewind grep [options] PATTERN [TRAIL…]
  -i, --ignore-case
  -A N, -B N, -C N        context lines within the message (-A and -B take precedence over -C)
  -m N, --max-count N     stop after N matching lines in total
  --chain                 include each named trail's fork ancestors
  --harness SEL --bro SEL --provider SEL --model SEL
  --start TIME --end TIME
  --type SEL --tool SEL   message types and tool names
  --system-prompts        include system prompts
  --color WHEN, --no-pager
```

### 7.1 What is searched

Without trail ids, grep searches every trail matching the selectors, each over its own rows.
With trail ids, it searches the named trails that also match the selectors;
a named trail that does not exist is an error.
`--chain` adds each named trail's ancestors through their fork steps, whatever the selectors say;
without trail ids it changes nothing, since every trail is searched anyway.
A chain whose fork step lies past its parent's rows is cut at that edge,
and coverage counts the named trail as failed.

The searched types are the indexed types except system prompts.
`--type` narrows them.
System prompts are searched only under `--system-prompts`, or when `--type` names `system_prompt`, which covers the `prompt_snapshot` notifications too.
`--tool` keeps the `tool_call` and `tool_result` entries whose tool name (§4.3) matches.

### 7.2 Order and streaming

Hits come newest trail first, by `started_at` and then id, and by step and position within a trail.
A named trail's chain comes in conversation order, root segment first.
Each message's hits print once, at their first occurrence.
Hits print as the store returns pages;
on a terminal they stream through the pager, and quitting the pager stops the search.

### 7.3 Hits

The store's Python matcher runs the compiled pattern over a matching message's text, taking leftmost non-overlapping matches.
The **matching lines** are the lines those matches cover;
**context lines** come from the same message.
A **hit** is one contiguous group of matching and context lines from one message,
so a message with distant matches yields several hits.
A line longer than 400 characters is clipped:
a matching line keeps 200 characters before its first match and 200 after it,
a context line keeps its first 400,
and `…` marks each cut.
Each matching line carries the character spans of its matches, which the client highlights.

### 7.4 Output

A matching line prints as `<trail>:<step>:<label>:<text>` and a context line as `<trail>-<step>-<label>-<text>`.
The label is the message type, followed after a space by the tool name for tool calls and results, or by the event for notifications.
When context is requested, `--` separates consecutive hits.

```
$ rewind grep -C 1 'sed -n' 01m91f09hb-zjr2fwkz-zgpkt3mt
01m91f09hb-zjr2fwkz-zgpkt3mt-143-tool_call Bash-  grep -n "def fork_chain" -A 3 bro/trails/lineage.py
01m91f09hb-zjr2fwkz-zgpkt3mt:143:tool_call Bash:  sed -n 1,20p bro/trails/reading.py
01m91f09hb-zjr2fwkz-zgpkt3mt-143-tool_call Bash-description: Read the fork chain walk
--
```

### 7.5 Coverage report and exit status

When the searched set has gaps, grep writes one line to stderr after its hits,
naming the nonzero counts of §9.1's coverage:

```
searched 7,603 trails; 412 with text from an older revision; 3 trails (1,208 rows) not yet indexed; 1 trail failed
```

"Not yet indexed" counts the behind and absent trails, and the rows their search entries do not cover.

grep exits 0 when it printed at least one matching line,
1 when it printed none,
and 2 on an error:
a usage error, an unreachable store, a refused permission, a missing named trail.
Coverage gaps and failed trails do not change the status.
`run_cli` turns every `CLIError` into status 1, so grep needs an error path of its own that returns 2.

## 8. `rewind show` and `rewind list`

`rewind show ID [--chain] [-f] [--interval S]` renders the trail's own rows;
`--chain` adds its fork ancestors through their fork steps.
Each block is labelled with its row's step instead of a running count;
a tool block that folds in its result shows both steps, as in `143–144 ASSISTANT 2026-12-04 21:24:02`.
In a chain, steps count within their segment, and the segment boundary names the trail.
The metadata block reports the search stamp beside the index stamp
— current, behind, older or absent —
with any failure mark and the step it names.

`rewind list [--harness SEL] [--bro SEL] [--provider SEL] [--model SEL] [--forked-from ID] [--start TIME] [--end TIME] [--limit N]`
lists the trails matching the selectors whose lifetime overlaps the range (§6.3), newest start first.
`--since` and `--until` are gone.

## 9. Store contract and wire

### 9.1 Contract

`TrailsStore` changes as follows.

- `list_trails` takes `harness`, `bro`, `provider`, `model`, `forked_from`, `start` and `end`, with the semantics of §6.
- `grep(query, cursor=None, limit=None) -> GrepPage` searches as §7 describes.
  A page holds at most `limit` hits, 100 by default and 500 at most,
  and spends at most a fixed time budget below the statement timeout.
  A page can be empty and still carry a `next` cursor, meaning the search continues.
  The first page carries the coverage of the searched set.
- `index_report() -> IndexReport` returns the report of §12.
- `reindex(trail_id)` forces a rebuild of both derivations;
  `reindex_stale` is gone.
- The served header gains `search`, the search stamp as `{by, through}` or null.
  Either stamp can carry `failed: {by, step, error}`.

A query and a page:

```json
{"pattern": "sed -n", "ignore_case": false, "trails": ["01m91f09hb-zjr2fwkz-zgpkt3mt"], "chain": false,
 "harness": null, "bro": null, "provider": null, "model": null, "start": null, "end": null,
 "types": null, "tool": null, "system_prompts": false, "before": 1, "after": 1}
```

```json
{"hits": [{"trail_id": "01m91f09hb-zjr2fwkz-zgpkt3mt", "step": 143, "position": 1, "type": "tool_call",
           "tool_name": "Bash", "ts": "2026-12-04T21:24:02.941Z",
           "lines": [{"text": "  grep -n …", "match": false, "spans": []},
                     {"text": "  sed -n 1,20p bro/trails/reading.py", "match": true, "spans": [[2, 8]]},
                     {"text": "description: Read the fork chain walk", "match": false, "spans": []}]}],
 "next": "…",
 "coverage": {"trails": 1, "current": 1, "older": 0, "behind": 0, "absent": 0, "failed": 0, "rows_behind": 0}}
```

A clipped line also carries `clipped_start` and `clipped_end`.

### 9.2 `/v2` routes

| Route | Permission | Change |
|---|---|---|
| `GET /v2/trails` | read | Takes `provider`, `model`, `start` and `end`; refuses unknown parameters, so an older client's `since` is an invalid request rather than silently ignored |
| `POST /v2/grep` | read | New; the body is `{query, cursor?, limit?}` and the response one page |
| `GET /v2/index` | read | New; the index report |
| `POST /v2/admin/trails/{id}/reindex` | administer | Rebuilds both derivations |
| `POST /v2/admin/reindex` | — | Removed |

`NetworkStore` implements the contract over these routes.

## 10. Keeping derived data current in the PostgreSQL store

### 10.1 Storage

A new schema revision with floor 1, so that servers on revision 1 keep running against it, adds:

- the `pg_trgm` extension;
- `search_entries (trail_id, step, position, type, tool_name, call_id, event, ts, text)`, keyed by `(trail_id, step, position)`, referencing `trails` with `ON DELETE CASCADE`, with a GIN trigram index on `text`;
- `search_stamps (trail_id, by, through)`, referencing `trails`;
- `derivation_failures (trail_id, kind, by, step, error, at)`, keyed by `(trail_id, kind)` with `kind` either `index` or `search`;
- one row of reindexer progress.

Search data references `trails`, not `trail_index`, so rebuilding a trail's index leaves its search entries alone.

### 10.2 Append

Within the append transaction, which holds the trail's lock,
the index advances over the appended rows when its stamp is current,
and the appended rows' search entries are written, advancing `through`, when the search stamp is current.
When either derivation raises, the rows still commit and that derivation stays behind.
Whenever an append leaves a derivation behind, its transaction notifies the channel the reindexer listens on (`NOTIFY`).

### 10.3 Forward-only rule

For each trail and derivation, a process compares the stored stamp with its own revisions.
Over a newer stamp it never writes that derivation's data or stamp for the trail;
it serves what is stored.
Over a behind stamp it may continue from `through`;
over an older or absent one it may rebuild from step 0.
The rule is checked inside the transaction that writes, under the trail's lock.
It governs the append path, the lazy index catch-up on reads, the reindexer and forced reindexing;
a forced reindex of a trail stamped by newer code is refused with an error naming the stamp.

### 10.4 Rebuilds

A rebuild commits in chunks, each its own transaction under the trail's lock,
so appends to a live trail wait for at most one chunk.
The first chunk under new revisions replaces the stamp;
for the index it also drops the trail's row entries,
while older search entries beyond the rebuilt prefix stay searchable until overwritten.
Coverage counts such a trail as older rather than behind while those entries remain.
Between chunks, the stamp records the revisions being built and how far the rebuild has come.

### 10.5 Reindexer

Every server process runs one reindexer thread;
only the holder of a PostgreSQL advisory lock works.
The others block on that lock over a dedicated connection and take over when the holder's session ends.
On taking the lock the holder scans for work, then waits for append notifications.

Its work is every trail with a derivation that is behind, older or absent relative to the holder's revisions, newest started first.
It skips derivations stamped by newer code and derivations carrying a failure mark under its own revisions.
It rebuilds each out-of-date derivation independently of the other.
A failure writes a failure mark with the step and the error, and the reindexer moves on;
a mark under older revisions is ignored, so a release with new revisions retries the trail.
After each trail it records its progress:
the current trail, the trails rebuilt, the rows processed and the rate.

### 10.6 Reads

`get_trail` and `get_rows` keep catching a single trail's index up within 15 seconds, under the forward-only rule.
Message reads and grep never wait on the index,
and search entries are never rebuilt during a read.

## 11. Local store

Each trail directory gains `search.jsonl`, one search entry per line,
and `search.json`, holding the search stamp and any failure mark.
Like `index.json` they are published after the rows they cover,
and appends write them under the trail's lock when the stamp is current.

grep compiles the pattern to Python and visits the selected trails in order.
A trail whose search stamp is not current is rebuilt when grep reaches it, if the store is writable;
in a read-only store it is searched as it stands and counted in the coverage.
A projection failure is recorded as a failure mark and counted as failed.
The local store has no reindexer and no PostgreSQL,
and it returns the same pages and coverage as §9.1.

## 12. Reporting

`trails index` prints `index_report()` as JSON and needs the read permission:

```json
{"revisions": {"text": 1, "projectors": {"bro": {"fold": 3, "messages": 1}, "claude": {"fold": 2, "messages": 1}}},
 "index":  {"current": 7590, "behind": 9, "older": 0, "absent": 0, "failed": 4, "rows_behind": 1208},
 "search": {"current": 7180, "behind": 3, "older": 412, "absent": 5, "failed": 3, "rows_behind": 20311},
 "reindexer": {"holder": "trails-task-1/pid 7", "trail": "01m…", "rebuilt": 412, "rows_per_second": 1650.0}}
```

`trails reindex [ID…]` forces a rebuild of both derivations and needs the administer permission;
without ids it covers the whole store.
`--stale` is gone, since the reindexer covers it.
`rewind show`'s metadata block carries the per-trail state (§8).

## 13. Rollout

Before release B, check on the hosted database that its character-type locale is UTF-8 (`datctype`), without which non-ASCII text yields no trigrams,
and that the server's database role may create `pg_trgm`.

1. **Release A, the guard alone.**
   Servers apply the forward-only rule to index stamps,
   and answer message reads of a trail whose index stamp is newer with a retryable 503,
   since their messages still depend on row entries.
   It changes no revision.
   Deploy it to both server tasks and confirm both run it before step 2;
   without it, the servers running today would rebuild trails back to the old revision while release B rolls out.
2. **Release B, everything else.**
   The schema revision applies at startup.
   While A and B overlap, A leaves B's newer stamps alone and B rebuilds over A's.
   Once B runs on both tasks, the reindexer rebuilds the indexes and fills the search entries,
   roughly 40 minutes of projection on one worker plus writes,
   and grep reports coverage gaps until it finishes.
   `rewind` installations update with B.
3. **Verification.**
   `trails index` reports every trail current;
   grep is timed with a pattern holding a literal and with one holding none;
   grep's hits are sampled against `rewind show` at their steps.

## 14. Implementation map

| Area | Change |
|---|---|
| `bro/trails/projectors.py`, `harnesses/*/trails/…/projector.py` | `messages(step, record)`; `call` in row entries; `response_id` on `llm_call`; `fold_revision` and `messages_revision` |
| `bro/trails/pattern.py` (new) | The pattern parser, validation and the two compilers |
| `bro/trails/search_text.py` (new) | The search text rules, the text revision, the YAML renderer moved out of `display/_yaml.py`, the matcher, hits and clipping |
| `bro/trails/store.py`, `local.py`, `network.py` | The contract of §9.1; the local search files and grep |
| `bro/trails/server/postgres.py`, `schema/0002_*.sql`, `v2.py` | Storage, the append path, the forward-only rule, chunked rebuilds, the reindexer, grep, the report and routes |
| `bro/trails/rewind.py`, `display/` | grep, list and show options; step labels; a streaming pager, since `bro/base/pager.py` takes only a complete text |
| `bro/trails/admin.py`, `cost.py`, `reading.py` | `trails index` and `trails reindex`; cost from row entries; the local projection fallback without a fold |
| `bro/reference/trails.md`, `bro/trails/AGENTS.md` | The record scheme's stamps and messages, the commands, and search |

## 15. Unverified assumptions

- The hosted database's character-type locale is UTF-8, and its role may create `pg_trgm`.
- The trigram index still serves patterns holding the lookaround form of `\b`.
- How long a pattern without a literal takes on the real store, and how large the trigram index grows.
- Projection speed on the server's CPU, which sets the rebuild window.
- Every Claude release repeats identical usage on each record of a response;
  this was checked on 107 multi-record responses of one session only.
