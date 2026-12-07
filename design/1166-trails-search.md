# Trails search: `rewind grep` over a maintained search index

Specification of [#1166](https://github.com/dzhioev/bro/issues/1166).
Every decision in it was settled with the owner;
§15 lists the assumptions, those checked and those still unverified.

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
- Recording comes before searching:
  searches never occupy the server workers recording needs (§10.7).
- The hosted server's database role holds `CREATE` on the `public` schema, and not on the database.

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
- **Line.**
  A text splits into lines at each `\n`;
  no other character ends a line.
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
  Records that a derivation failed for a trail under given revisions, with the step and the error (§10.4).
- **Coverage.**
  How much of a searched set the search entries cover, as counts of trails by the state of their search stamp (§9.3).
- **Location.**
  `trail:step`.
- **Chain.**
  A trail with its fork ancestors, each included through its fork step (`fork_chain`).
- **Pattern, selector value, time range.**
  Defined in §5 and §6.

## 3. Projector contract

### 3.1 messages

`messages(step, record) -> list[Message]` takes no state from other rows:
its result depends on its arguments and on the wire decoders the process has installed.
`ts` comes from the record:
Claude's `timestamp`, native's `at`.
A record the projector cannot interpret produces one `harness_event` carrying the raw record.
Message reads never need the index:
a store or a client holding the projector can project any row range directly.

A model response is decoded through the wire its record names.
A process without that wire's decoder produces the same `harness_event`, marked with `missing_wire`, the wire's name.
The stamps account for the decoders in two ways.
A change to what a decoder produces bumps the messages revision of every projector that decodes through it.
And a record marked `missing_wire` never ends up under a current search stamp:
it fails the search derivation of its trail for that process (§10.4).

### 3.2 llm_call messages

An `llm_call` message carries `model`;
`service_tier` when the record has one;
`stop` when the call did not complete;
and `response_id` when the record names its model response.
It carries no usage.
Every record holding a decoded model response produces one.
Claude writes one record per content block of a response,
so a Claude response yields one `llm_call` per record, all with the same `response_id`.
A reader of messages tells a trail's responses apart by `response_id`,
and takes an `llm_call` without one as a response of its own.
A reader that counts or prices calls reads the credited row entries instead (§3.3).

### 3.3 fold and row entries

`fold(state, step, record) -> (state, entry)`, where the entry is `{ts, kind, call?}` and `call` is `{model, usage, service_tier?}`.
Claude repeats a response's usage on every record of the response.
The fold credits a record whose response id differs from the last one it credited, its state remembering that id,
so a response is credited once as long as no other response's record comes between its own.
Where one does, the response is credited again.
Transcripts of older Claude Code releases, which interleave the records of parallel sub-agents, can hold that order,
and their over-count is accepted (§15).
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
The benchmark's trial readers take token counts, cost and the number of calls from the same entries.

Three callers fold a record only to hand its entry to `messages`, and call `messages(step, record)` alone instead:
the native resume history, the Claude recorder's reading of its own transcript, and the `/v1` adapter's lookup of a summon's call.
The legacy conversion compares each converted row with its legacy form.
It compares the credited `call` with the usage the legacy fold billed,
and the messages after leaving `llm_call` out of both sides, since the two schemes emit it differently.
The recorded display reads no usage from `llm_call` messages;
no preset that renders recorded trails shows that record.

## 4. Search text

### 4.1 Which messages

The indexed types are `user_input`, `assistant`, `reasoning`, `tool_call`, `tool_result`, `error`, `notification` and `system_prompt`.
`llm_call` and `harness_event` are not indexed.
A message whose search text is empty produces no search entry,
except a `tool_call`: its entry is what gives its results their tool name (§4.3), so it exists whatever its text.
An entry with empty text has no lines and never matches.

**System prompts** are the messages of type `system_prompt` and the `notification` messages whose event is `prompt_snapshot`.

### 4.2 Text of a value

| Value | Search text |
|---|---|
| String | The string as it is. For `tool_call` and `tool_result` only, a string whose trimmed form starts with `{` or `[` and parses as JSON is replaced by the YAML form of the parsed value, where that form can be produced (below). |
| Content-block list: a list whose elements are all objects with a string `type` | The `text` of its `text` blocks, joined with newlines; other blocks, such as images, contribute nothing. |
| Any other value | Its YAML form |
| Null or absent | Empty |

A `tool_call`'s text is the text of its `arguments`;
every other indexed type's text is the text of its `content`.

The YAML form is always block form, one entry per line however short the value,
with keys in their recorded order and multi-line strings as literal block scalars.
The renderer belongs to the search text rules;
changing it bumps the text revision.

Both stores have to be able to hold every search text, so three rules close the derivation:

- A string keeps its own text when its JSON replacement cannot be produced:
  the parsed value holds `NaN` or an infinity, nests too deeply to render,
  or renders to text that does not encode as UTF-8, as a decoded lone surrogate does not.
- Every U+0000 becomes U+FFFD, since PostgreSQL text cannot hold U+0000.
- Line breaks at the end of the text are removed, so no text ends in an empty line.

### 4.3 Tool name, call id and timestamp

A search entry stores the message's `call_id`.
Its tool name is the message's own `tool_name`.
A `tool_result` without one, as every Claude result is, takes the name of the call it answers:
the last `tool_call` entry before it in the same trail, by step and position, with the same call id.
A result without a call id, or with no such call before it, has no tool name:
its label is the bare type, and `--tool` does not select it.
The name is resolved when a search runs, not stored,
and resolving it never adds a hit or repeats one, even where a trail uses a call id twice.

A search entry's `ts` is the message's timestamp as an instant in the form of §6.2.
A timestamp that reads as an ISO-8601 date and time with a UTC offset or `Z` is converted to UTC and cut to microseconds.
Any other value, as well as a missing one, leaves the entry without a `ts`.

### 4.4 Example

A Claude row holding the result of a `git log` call becomes this search entry:

```
trail 01m91f09hb-zjr2fwkz-zgpkt3mt, step 144, position 0, type tool_result,
call id toolu_01E229ukZdYmQA95HBSuQPax (tool name Bash, from the step 143 call),
ts 2026-12-04T21:24:03.055000Z, text:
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
A pattern holding U+0000 is rejected too, since no search text holds one (§4.2).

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
  the `regex` module with `MULTILINE` alone;
  negated classes add `\n` to their exclusions.
  The standard `re` is not used:
  it takes exponential time on some patterns of this language and lets no other thread run while it matches,
  where `regex` takes a time limit and releases the interpreter lock (§10.7).
- **`\b`** compiles in both to `(?:(?<![A-Za-z0-9_])(?=[A-Za-z0-9_])|(?<=[A-Za-z0-9_])(?![A-Za-z0-9_]))`.

For example, `fork_chain\b` under `-i` compiles for PostgreSQL to `(?n)[fF][oO][rR][kK]_[cC][hH][aA][iI][nN]` followed by that boundary group.

A valid pattern that an engine still refuses to compile, as PostgreSQL refuses one it finds too complex,
is an invalid request carrying the engine's reason.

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
A trail without the named field, or with a value there that is not a string, matches no value.

Both stores evaluate selectors in the same Python code, over the header's `run` as it is stored,
so one implementation decides what matches and no legal header can abort a search.
The PostgreSQL store does not apply its JSON operators to `run`:
they raise on a document that holds an escaped U+0000 anywhere, which a legal header can.
It may narrow the candidates in SQL by its `harness` and `bro` columns where a value holds no wildcard.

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
`YYYY`, optionally followed in turn by `-MM`, `-DD`, `THH`, `:MM`, `:SS` and a fraction of up to six digits.
A trailing `Z` is accepted only after the seconds.
Fields must be in range;
anything else is a usage error naming the value.

A bound stands for the first instant it can denote, its missing fields taking their lowest values:
`2026-12` is `2026-12-01T00:00:00.000000Z`.
Bounds, header times and search entries' `ts` (§4.3) all have that one form, UTC with six fraction digits,
in which the order of the text is the order of the instants.
The range is half-open, `[start, end)`:
`--start 2026-12-01 --end 2026-12-02` is exactly 2026-12-01 in UTC,
and `--start 2026-12-01T10` starts at 10:00 UTC.

### 6.3 What the range applies to

For `rewind list`, a trail's lifetime runs from its `started_at` to its **effective end**:
its recorded end time if it ended;
its `last_alive_at` if it is open and has been silent for at least one hour, the store's threshold for inferring `unreported`;
otherwise unbounded, since the trail is live.
A trail matches when it started before `end` and its effective end is at or after `start`.

For `rewind grep`, a hit matches when its entry's `ts` lies in the range.
An entry without a `ts` matches no range;
with neither bound given it is searched like any other.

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

A chain is followed from the named trail toward its root, and it can break on the way:
the parent a trail names does not exist,
the fork step lies past the rows the parent holds,
or a trail comes up a second time.
A break ends the chain there and nothing else.
grep searches the named trail and the ancestors reached before the break,
a parent short of its fork step over the rows it has,
and coverage counts the named trail as failed, whatever the state of its entries.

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

Every valid pattern is searched, including one the store's index cannot narrow, such as `[0-9]{5}` or `=>`:
the search then reads every selected message, a page at a time (§9.2).
When a page ends on its time budget and the output is not going through the pager,
grep logs how far the search has come to stderr, as in `searched 2,048 of 7,603 trails`.

### 7.3 Hits

The store's Python matcher runs the compiled pattern over a matching entry's text, taking leftmost non-overlapping matches.
A match **covers** every line that holds one of its characters, a line's closing `\n` counting as part of that line.
A match of no characters covers the line it stands in,
and one standing right after a `\n` stands in the line that follows.
The **matching lines** are the lines some match covers;
**context lines** come from the same entry.

Take the text of three lines `ab`, an empty line, and `cd`.
`^$` matches once, with no characters, and the empty second line is the matching line.
`b\n` matches the `b` and the break that closes the first line, so the first line alone matches.
`\n\n` matches the breaks that close the first two lines, so both of them match.

A **hit** is one contiguous group of matching and context lines from one entry,
so an entry with distant matches yields several hits.
A hit holds at most 100 lines;
a longer group continues in the hit after it.
Each hit carries `first_line`, the index of its first line in the text,
by which a reader tells a continuation from a separate group.

A line longer than 400 characters is clipped:
a matching line keeps 200 characters before its first match and 200 after it,
a context line keeps its first 400,
and `…` marks each cut.
Each matching line carries, for every match that covers it, the span of that match's characters within the line's text,
which the client highlights.
The span is empty for a match of no characters, and for one that covers only the line's closing `\n`.

### 7.4 Output

A matching line prints as `<trail>:<step>:<label>:<text>` and a context line as `<trail>-<step>-<label>-<text>`.
The label is the message type, followed after a space by the tool name for tool calls and results, or by the event for notifications.
When context is requested, `--` separates hits that are not contiguous;
a hit that continues the one before it follows without a separator.

`-m N` ends the output with the Nth matching line and the context lines that follow it,
as many as were asked for and short of the next matching line.
grep applies `-m` itself, reading pages until it has N matching lines:
a page's limit counts hits, not matching lines.

```
$ rewind grep -C 1 'sed -n' 01m91f09hb-zjr2fwkz-zgpkt3mt
01m91f09hb-zjr2fwkz-zgpkt3mt-143-tool_call Bash-  grep -n "def fork_chain" -A 3 bro/trails/lineage.py
01m91f09hb-zjr2fwkz-zgpkt3mt:143:tool_call Bash:  sed -n 1,20p bro/trails/reading.py
01m91f09hb-zjr2fwkz-zgpkt3mt-143-tool_call Bash-description: Read the fork chain walk
--
```

### 7.5 Coverage report and exit status

grep adds up the coverage of the pages it reads (§9.3), which counts the trails as they were when they were searched.
When that sum has gaps, grep writes one line to stderr after its hits, naming the nonzero counts:

```
searched 7,603 trails; 412 with text from an older revision; 3 trails (1,208 rows) not yet indexed; 1 trail failed
```

"Not yet indexed" counts the behind and absent trails, and the rows their search entries do not cover.
A search that stops early, at `-m` or when the pager quits, reports the trails it got through,
as in `searched 1,024 of 7,603 trails`, and the gaps among those.
A trail or a message that a page skipped as too slow to search (§10.7) gets a line of its own, naming its location.

grep exits 0 when it printed at least one matching line,
1 when it printed none,
and 2 on an error:
a usage error, an unreachable store, a server that stays too busy to take the search (§10.7), a refused permission, a missing named trail.
Coverage gaps, failed trails and skipped trails do not change the status.
`run_cli` turns every `CLIError` into status 1, so grep needs an error path of its own that returns 2.

## 8. `rewind show` and `rewind list`

`rewind show ID [--chain] [-f] [--interval S]` renders the trail's own rows;
`--chain` adds its fork ancestors through their fork steps.
Each block is labelled with its row's step instead of a running count;
a tool block that folds in its result shows both steps, as in `143–144 ASSISTANT 2026-12-04 21:24:02`.
In a chain, steps count within their segment, and the segment boundary names the trail.
Where the chain breaks (§7.1), show renders the segments it reached
and puts a notice naming the break where the missing history would begin.
The metadata block reports the search stamp beside the index stamp
— current, behind, older, newer or absent, against the revisions the reader has installed —
with any failure mark and the step it names.

`rewind list [--harness SEL] [--bro SEL] [--provider SEL] [--model SEL] [--forked-from ID] [--start TIME] [--end TIME] [--limit N]`
lists the trails matching the selectors whose lifetime overlaps the range (§6.3), newest start first.
`--since` and `--until` are gone.

## 9. Store contract and wire

### 9.1 Contract

`TrailsStore` changes as follows.

- `list_trails` takes `harness`, `bro`, `provider`, `model`, `forked_from`, `start` and `end`, with the semantics of §6.
- `grep(query, cursor=None, limit=None) -> GrepPage` searches as §7 describes and answers one page (§9.2),
  with the coverage of the trails that page got through (§9.3).
- `index_report() -> IndexReport` returns the report of §12.
- `reindex(trail_id)` forces a rebuild of both derivations;
  `reindex_stale` is gone.
- The served header gains `search`, the search stamp as `{by, through}` or null,
  and `failures`, the trail's failure marks by derivation, each `{by, step, error}` and for a missing decoder also `missing_wire`.
  `failures` is absent when the trail has no mark, and a mark can stand beside a null stamp (§10.4).
- An exported header carries neither derivation:
  the export drops `search` and `failures` as it drops `index`.

A query and a page:

```json
{"pattern": "sed -n", "ignore_case": false, "trails": ["01m91f09hb-zjr2fwkz-zgpkt3mt"], "chain": false,
 "harness": null, "bro": null, "provider": null, "model": null, "start": null, "end": null,
 "types": null, "tool": null, "system_prompts": false, "before": 1, "after": 1}
```

```json
{"hits": [{"trail_id": "01m91f09hb-zjr2fwkz-zgpkt3mt", "step": 143, "position": 1, "type": "tool_call",
           "tool_name": "Bash", "ts": "2026-12-04T21:24:02.941000Z", "first_line": 1,
           "lines": [{"text": "  grep -n …", "match": false, "spans": []},
                     {"text": "  sed -n 1,20p bro/trails/reading.py", "match": true, "spans": [[2, 8]]},
                     {"text": "description: Read the fork chain walk", "match": false, "spans": []}]}],
 "next": "…", "selected": 1, "skipped": [],
 "coverage": {"trails": 1, "current": 1, "older": 0, "behind": 0, "absent": 0, "failed": 0, "rows_behind": 0}}
```

A clipped line also carries `clipped_start` and `clipped_end`.

### 9.2 Pages

A search is a walk over the selected entries in the order of §7.2, and a page is one stretch of that walk.
A page ends at the first of these:
it holds `limit` hits, 100 by default and 500 at most;
its lines add up to 1 M characters;
the walk reaches its end;
or the page has spent its time budget of 5 seconds, which covers its statements, the matching and the building of the reply.
Only the search of a single trail can overrun that budget (§10.7).
So a page can be empty and still carry a `next` cursor, meaning the search continues;
`next` is null only at the end of the walk.

The cursor is opaque to the client.
It names the place the walk stopped, down to the line within an entry's text,
and carries what the walk needs to go on from there on any server;
a walk resumed from it returns no line twice.

The first page carries `selected`, the number of trails the search set out to walk.
Every page carries `skipped`, the locations this stretch gave up on as too slow to search (§10.7):
a trail, or one message of a trail.
A trail started or a row appended after a search began may or may not appear in it.

### 9.3 Coverage

A page's coverage counts the trails whose search that page completed,
each once, by the state its search derivation was in when the walk left it, against the answering store's revisions.
A trail the local store rebuilt on the way (§11) therefore counts as what the rebuild made of it,
and the pages of a search add up to the coverage of everything it searched.
A trail with an active failure mark (§10.4) counts as failed whatever its stamp says.

| Count | Trails |
|---|---|
| `failed` | Carrying an active failure mark; or named with `--chain` and its chain broken (§7.1) |
| `current` | Stamp current; or stamp newer and covering the trail's extent |
| `older` | Stamp older; or under rebuild with entries of an earlier build left beyond the rebuilt prefix (§10.4) |
| `behind` | Stamp of the store's revisions or of newer ones, short of the extent, with no such entries left |
| `absent` | No stamp and no active mark, as for a trail whose record format the store has no projector for |

`trails` is their sum,
and `rows_behind` adds up, over the behind and absent trails, the rows their search entries do not cover.
Whatever its state, a trail is searched through the entries it has.

### 9.4 `/v2` routes

| Route | Permission | Change |
|---|---|---|
| `GET /v2/trails` | read | Takes `provider`, `model`, `start` and `end` in place of `since` and `until`; an unknown parameter is an invalid request, as it is since release A (§13), so an older client's `since` is refused rather than ignored |
| `POST /v2/grep` | read | New; the body is `{query, cursor?, limit?}` and the response one page, or a retryable 503 from a server whose search workers are all busy (§10.7) |
| `GET /v2/index` | read | New; the index report |
| `POST /v2/admin/trails/{id}/reindex` | administer | Rebuilds both derivations |
| `POST /v2/admin/reindex` | — | Removed |

`NetworkStore` implements the contract over these routes.
It retries a search page refused with that 503, at growing delays, and fails after 30 seconds of refusals.

## 10. Keeping derived data current in the PostgreSQL store

### 10.1 Storage

A new schema revision with floor 1, so that servers on revision 1 keep running against it, adds:

- the `pg_trgm` extension, by `CREATE EXTENSION IF NOT EXISTS`:
  the statement passes for any role once the extension exists,
  while creating it takes the `CREATE` privilege on the database, which the hosted server's role does not hold (§13);
- `search_entries (trail_id, step, position, type, tool_name, call_id, event, ts, text)`, keyed by `(trail_id, step, position)`,
  with a GIN trigram index on `text`
  and an index on `(trail_id, call_id)` over its `tool_call` entries, which resolves tool names (§4.3);
- `search_stamps (trail_id, by, through)`;
- `derivation_failures (trail_id, kind, by, step, error, missing_wire, at)`, keyed by `(trail_id, kind)` with `kind` either `index` or `search`;
- one row of reindexer progress.

The three tables reference `trails` with `ON DELETE CASCADE`, not `trail_index`:
deleting or replacing a trail takes its search data and its failure marks with it,
and rebuilding a trail's index leaves its search entries alone.

### 10.2 Append

Within the append transaction, which holds the trail's lock,
the index advances over the appended rows when its stamp is current,
and the appended rows' search entries are written, advancing `through`, when the search stamp is current.
Each derivation's work runs in a savepoint of its own.
When it raises, whether in the projector, in the text rules or in the database refusing a write,
the savepoint rolls back, the rows still commit, and that derivation stays behind.
A derivation with an active failure mark (§10.4) is left behind without an attempt.
Whenever an append leaves a derivation behind, its transaction notifies the channel the reindexer listens on (`NOTIFY`).

### 10.3 Forward-only rule

For each trail and derivation, a process compares the stored stamp with its own revisions.
Over a newer stamp it never writes that derivation's data or stamp for the trail;
it serves what is stored, and searches it as it stands.
Over a behind stamp it may continue from `through`;
over an older or absent one it may rebuild from step 0.
The rule is checked inside the transaction that writes, under the trail's lock.
It governs the append path, the lazy index catch-up on reads, the reindexer and forced reindexing;
a forced reindex of a trail stamped by newer code is refused with an error naming the stamp.
The rule belongs to the derivations rather than to PostgreSQL, and the local store obeys it too (§11).

### 10.4 Rebuilds

A rebuild commits in chunks, each its own transaction under the trail's lock,
so appends to a live trail wait for at most one chunk.
A chunk is bounded in rows and in record bytes, so that it holds the lock for about a second.
The first chunk under new revisions replaces the stamp;
for the index it also drops the trail's row entries,
while the search entries of the earlier build beyond the rebuilt prefix stay searchable until replaced.
Coverage counts such a trail as older rather than behind while those entries remain.
Between chunks, the stamp records the revisions being built and how far the rebuild has come.
A forced reindex starts from step 0 under the store's own revisions and proceeds the same way.

A chunk of the search derivation replaces the entries of the steps it covers:
in the transaction that advances `through`, it deletes every entry of those steps and inserts the ones derived now.
A step that yields fewer entries than it did leaves none of the earlier ones inside the rebuilt prefix,
and the entries of steps at or beyond `through` are untouched.

A rebuild that fails for a reason a retry cannot change writes a failure mark with the step and the error:
the projector or the text rules raised, or the database refused the derived data.
A transient database error, such as a timeout, a lost connection or a lock not granted in time, writes none,
and the work is taken up again on a later scan (§10.5).
A mark needs no stamp beside it:
a rebuild whose first chunk fails leaves a mark and no stamp.

A mark is **active** for a process whose revisions for that derivation equal the mark's.
A mark under older revisions is spent, and one under newer revisions is the newer release's to handle.
An active mark stops automatic work on its derivation:
the append path leaves it behind, a read does not catch the index up, and the reindexer skips it.
A rebuild that completes deletes the trail's mark for that derivation,
and one that fails replaces a spent or active mark with its own.
No process deletes or replaces a mark under newer revisions, by the forward-only rule.
A forced reindex rebuilds whatever an active or spent mark says.

A record marked `missing_wire` (§3.1) fails the search derivation at its step with a mark that names the wire.
That mark is active only for a process that lacks the wire's decoder:
one that has it treats the mark as spent and rebuilds.

### 10.5 Reindexer

Every server process runs one reindexer thread;
only the holder of a session-level PostgreSQL advisory lock works.
The others ask for the lock again every 30 seconds with `pg_try_advisory_lock`, over a dedicated connection,
and one of them takes over once the holder's session has ended.
They do not block on the lock:
a statement waiting on it holds a snapshot for as long as it waits,
which keeps vacuum from reclaiming dead rows anywhere in the database.

The holder scans for work when it takes the lock, on every append notification, and at least every 5 minutes.
Notifications only shorten the wait.
The scan is what finds a trail left behind without one:
by an append through a server that sends none, as release A's do (§13),
or by a notification lost with its connection.
Between scans the holder's connection idles in `LISTEN`, which holds no snapshot.

Its work is every trail the server has a projector for
with a derivation that is behind, older or absent relative to the holder's revisions, newest started first.
It skips derivations stamped by newer code and derivations carrying an active failure mark.
It rebuilds each out-of-date derivation independently of the other (§10.4),
and after a failure it moves on to the next trail.
A spent mark does not hold it back, so a release with new revisions retries the trail.
After each trail it records its progress:
the current trail, the trails rebuilt, the rows processed and the rate.

### 10.6 Reads

`get_trail` and `get_rows` keep catching a single trail's index up within 15 seconds, under the forward-only rule,
unless the index carries an active failure mark.
Message reads and grep never wait on the index,
and search entries are never rebuilt during a read.

### 10.7 Search

A page (§9.2) is built by walking the selected trails a batch at a time.
The trails of a batch are the next ones in order whose headers pass the selectors (§6.1).
Each batch is one statement restricted to the batch's trails,
which returns the keys of their matching entries in order.
The page reads those entries' texts a few at a time as it reaches them,
and the Python matcher turns each into hits (§7.3),
so a page holds little more text than it returns.
One statement over the whole store would not do.
A statement that runs out of time is cancelled without returning what it had found,
and a pattern the trigram index cannot narrow makes it read every selected text.

The walk starts with a small batch, grows it while statements stay fast,
and halves it after a slow or cancelled one, down to a single trail.
Every statement is bounded by the page's remaining budget, with two exceptions:
a page runs at least one statement whatever is left of its budget,
and a single trail gets the store's whole statement timeout.
A trail whose statement is cancelled even then is skipped and named in the page's `skipped`.
The cursor carries the batch size the walk has reached,
so a page that follows a cancelled batch retries it with half the trails, on whichever server it lands.
Every page therefore returns a line, gets through a trail, or halves the batch,
and the walk cannot stand still.

Matching is bounded like the statements.
The matcher runs with the interpreter lock released and gives one entry's text at most 2 seconds;
an entry it cannot finish in that time is skipped and named in `skipped` with its step.
The page checks its budget between matches,
and when it ends inside an entry, the cursor names the line to go on from.
The local store's matcher has the same limit.

Search statements are never prepared.
A plan chosen without the pattern's value can scan the whole trigram index for every batch,
which turns a statement of milliseconds into one of seconds.

A server process runs search pages on at most half of its store workers, rounded down, and on at least one.
A page that finds none of them free is refused as transiently unavailable, the 503 of §9.4,
so searches cannot hold the workers recording needs.
A store opened with a single worker has none to hold back:
a search page can occupy it, and recording then waits out that page.

## 11. Local store

The local store keeps both derivations in files of their own in the trail's directory, under names no earlier release uses:

- `fold.json`, the index: its stamp, any failure mark, the trail index and the row entries, replaced whole as `index.json` was;
- `search.json`, the commit point of the search derivation:
  its stamp, any failure mark, and the name and committed byte length of the entries file;
- the entries file, `search-<n>.jsonl`, one search entry per line.

A release older than B rewrites `index.json` at its own revision whenever it reads a trail,
and nothing can stop it in a directory it shares.
Release B therefore leaves `index.json` to those releases and neither reads nor writes it.
An older reader keeps getting its messages through `index.json` as before, and never opens the files above.

`search.json` is replaced atomically, and it alone says what is committed.
An entries file is only ever appended to.
Bytes beyond the committed length are no part of the store:
a reader stops at that length, and the next writer truncates the file to it before appending.
An append, under the trail's lock and with a current stamp, writes the new rows' entries at the committed length
and then publishes `search.json` with the new `through` and length.
A rebuild under new revisions, like a forced one, starts a new entries file;
its first commit switches `search.json` to that file, and the previous file is removed.
A reader keeps the file its `search.json` named open for as long as it reads, so a switch does not change what it sees.
The local store keeps no entries of an earlier build searchable:
a trail under rebuild is searched through its rebuilt prefix and counts as behind.

grep compiles the pattern to Python and visits the selected trails in order.
A trail whose search stamp is behind, older or absent is rebuilt when grep reaches it,
if the store is writable and the trail carries no active failure mark (§10.4);
otherwise it is searched as it stands.
A rebuild that outlasts the page's budget commits what it has built,
and the page ends there, to be resumed from its cursor.
A failure a retry cannot change is recorded as a failure mark.
Either way the page's coverage counts the trail as the walk left it (§9.3).

The forward-only rule (§10.3) holds for both derivations:
one stamped by newer code is served and searched as it stands and never rewritten.

The local store has no reindexer, no bound on concurrent searches and no PostgreSQL,
and it returns the same pages and coverage as §9.2 and §9.3.

## 12. Reporting

`trails index` prints `index_report()` as JSON and needs the read permission:

```json
{"revisions": {"text": 1, "projectors": {"bro": {"fold": 3, "messages": 1}, "claude": {"fold": 2, "messages": 1}}},
 "index":  {"current": 7590, "behind": 9, "older": 0, "absent": 0, "failed": 4, "rows_behind": 1208},
 "search": {"current": 7180, "behind": 3, "older": 412, "absent": 5, "failed": 3, "rows_behind": 20311},
 "reindexer": {"holder": "trails-task-1/pid 7", "trail": "01m…", "rebuilt": 412, "rows_per_second": 1650.0}}
```

`index` and `search` count the store's trails by the states of §9.3, each for its own derivation.

`trails reindex [ID…]` forces a rebuild of both derivations and needs the administer permission;
without ids it covers the whole store.
`--stale` is gone, since the reindexer covers it.
`rewind show`'s metadata block carries the per-trail state (§8).

## 13. Rollout

Two things about the hosted database are settled before release B deploys.

- Its character-type locale has to be UTF-8 (`datctype`).
  Under the `C` locale non-ASCII text yields no trigrams,
  so a search for it stays correct but reads every text.
  This is checked on the database, not assumed (§15).
- The server's role cannot create `pg_trgm`:
  it holds `CREATE` on the `public` schema, and PostgreSQL asks for `CREATE` on the database.
  Release B's deployment therefore creates the extension as the master user,
  in a database statement that the service update depends on.
  A self-managed store has an administrator create it, beside the role and the schema grant.

1. **Release A, the guard.**
   Servers apply the forward-only rule to index stamps,
   and answer message reads of a trail whose index stamp is newer with a retryable 503,
   since their messages still depend on row entries.
   They also refuse unknown parameters on `GET /v2/trails`,
   so that no server drops a newer reader's selector or time bound and answers with an unfiltered list.
   It changes no revision.
   Deploy it to both server tasks and confirm both run it before step 2;
   without it, the servers running today would rebuild trails back to the old revision while release B rolls out.
2. **Release B, everything else.**
   The deployment creates `pg_trgm` first, and the schema revision applies at startup.
   While A and B overlap, A leaves B's newer stamps alone and B rebuilds over A's.
   For those minutes, a message read that reaches an A server for a trail B has rebuilt answers 503.
   A trail whose last rows arrive through an A server in that window stays behind until the reindexer's next scan.
   Once B runs on both tasks, the reindexer rebuilds the indexes and fills the search entries,
   roughly 40 minutes of projection on one worker plus writes,
   and grep reports coverage gaps until it finishes.
3. **Readers.**
   Recorders need nothing:
   the write routes do not change, and a recorder of any release keeps working through A, through B and through a rollback.
   Readers of release B go into use once B runs on both tasks.
   Against an A server they fail openly instead of answering wrongly:
   A refuses their list parameters and has no `/v2/grep`.
   Readers older than B keep working against B for `rewind show`, `steps`, `tree` and a `list` without time bounds.
   They fail openly on `list --since` and `--until`, on cost, which finds no usage in `llm_call`,
   on `trails export`, whose header check refuses the new members, and on `trails reindex --stale`;
   updating to release B brings those back.
4. **Rollback.**
   A rollback of B, whether an operator's or the deployment's own after failed health checks,
   leaves index stamps of B's revisions behind, and A answers 503 for message reads of those trails.
   Recording is not affected.
   The recovery starts once no B server is left, which the service's steady state on A's task definition establishes.
   The master user deletes the index stamps of B's fold revisions with their row entries,
   and A's `trails reindex --stale` then rebuilds every index, without the 15-second bound of a read.
   It is done when no index stamp of B's revisions is left and `reindex --stale` finds nothing more to rebuild.
   The search tables stay in place, unused, and release B's readers go out of use again.
5. **Verification.**
   `trails index` reports every trail current;
   grep is timed with a pattern holding a literal and with one the index cannot narrow;
   the trigram index's size is read off the database;
   grep's hits are sampled against `rewind show` at their steps.

## 14. Implementation map

| Area | Change |
|---|---|
| `bro/trails/projectors.py`, `harnesses/*/trails/…/projector.py` | `messages(step, record)`; `call` in row entries; `response_id` on `llm_call`; `fold_revision` and `messages_revision` |
| `bro/trails/pattern.py` (new), `pyproject.toml` | The pattern parser, validation and the two compilers; `regex` as a dependency of core |
| `bro/trails/search_text.py` (new) | The search text rules, the text revision, the YAML renderer moved out of `display/_yaml.py`, the matcher, hits and clipping |
| `bro/trails/store.py`, `local.py`, `network.py` | The contract of §9; the selectors and time bounds; the local derivation files and grep |
| `bro/trails/model.py`, `transfer.py` | The header's `search` and `failures`; `call` in the row entry; exports without either derivation |
| `bro/trails/server/postgres.py`, `schema/0002_*.sql`, `v2.py` | Storage, the append path, the forward-only rule, chunked rebuilds, the reindexer, grep, the report and routes |
| `bro/trails/rewind.py`, `display/` | grep, list and show options; step labels; a streaming pager, since `bro/base/pager.py` takes only a complete text |
| `bro/trails/admin.py`, `cost.py`, `reading.py` | `trails index` and `trails reindex`; cost from row entries; the local projection fallback without a fold |
| `harnesses/native/harness/bro/launch/resume.py`, `harnesses/claude/harness/bro/claude/trail_recorder.py`, `bro/trails/legacy/pointers.py` | `messages(step, record)` without a fold |
| `bro/trails/legacy/conversion.py` | The comparison of a converted row with its legacy form (§3.4) |
| `benchmark/bro/benchmark/trajectory.py`, `retention.py`, `trial_store.py` | Token counts and cost from the row entries' `call`; calls counted by `response_id` |
| `oops/cdk/bro/oops/cdk/trails.py` | The database statement that creates `pg_trgm` as the master user, which the service depends on |
| `oops/trails/server/verify_routes.py`, `image_cases.json` | The image's route cases for `/v2/grep` and `/v2/index` |
| `bro/reference/trails.md`, `bro/trails/AGENTS.md` | The record scheme's stamps and messages, the commands, search, and `pg_trgm` in the self-managed setup |

## 15. Assumptions

Checked on PostgreSQL 17.11, the release the test suite runs:

- The trigram index serves patterns holding the lookaround form of `\b` and the case pairs of `-i`.
- The two compiled forms agreed on 18 constructs over 39 texts,
  among them line anchors, negated classes at a newline, bounded repeats of 255 and characters outside the basic plane.
- A role holding only `CREATE` on the schema is refused `CREATE EXTENSION pg_trgm`, and passes `CREATE EXTENSION IF NOT EXISTS` once the extension exists.
- A statement blocked in `pg_advisory_lock` holds a snapshot, and a connection idling in `LISTEN` holds none.
- A prepared search statement fell back to scanning the whole trigram index for a pattern it could not narrow.
- The JSON operators raise on a `run` document that holds an escaped U+0000, whichever member is asked for.

Checked on Python 3.12:

- `re` took 40 seconds to fail `(?:a+)+$` on 30 characters, twice as long for each character more, and no other thread ran meanwhile.
- `regex` raised its timeout on `(?:a|aa)+$`, which is slow for it too, and another thread kept running while it matched.

Still unverified:

- The hosted database's character-type locale is UTF-8.
- How long a pattern the index cannot narrow takes on the real store, and how large the trigram index grows.
  A synthetic store of 530 M characters took 8 seconds for such a pattern and up to 2 seconds for one holding a literal,
  with an index half the size of its text, but its text repeats 9 M characters of source.
- Projection speed on the server's CPU, which sets the rebuild window.
- The size of the `run` documents on the hosted store, which selector evaluation reads for every candidate trail.
- A decoder gives the same messages for a response in every release that shares a messages revision;
  the bump that §3.1 asks for when a decoder changes is a convention that nothing enforces.
- Every Claude release repeats identical usage on each record of a response;
  this was checked on 147 multi-record responses of two sessions only.
- No other response's record comes between the records of a Claude response.
  Current releases write sub-agents to files of their own, and the sessions checked held no such order;
  transcripts of older releases can, and the usage they then count twice is accepted (§3.3).
