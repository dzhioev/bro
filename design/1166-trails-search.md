# Trails search: `rewind search` over a maintained search index

Specification of [#1166](https://github.com/dzhioev/bro/issues/1166).
Every decision in it was settled with the owner;
§15 lists the assumptions, those checked and those still unverified.

## 1. Goal, scope and constraints

`rewind grep` downloads and renders every trail's conversation for each search.
Across the hosted store that takes over twenty minutes,
and a single trail that would not render used to abort the whole search.
This design has the store keep per-message search text current,
so a search runs where the data lives.
The command becomes `rewind search`:
it differs from grep in its pattern language, its bounds and its reports, and does not keep the name.

Outcomes:

- A search over the whole hosted store returns its first hits within seconds and streams the rest.
- A malformed or not yet indexed trail never aborts a search and never changes its exit status;
  the search reports such gaps instead.
- `rewind search`, `rewind list` and `rewind show` name locations the same way and select trails with the same syntax.

In scope:
the projector contract;
search text and its storage in the PostgreSQL and local stores;
the pattern language;
keeping derived data current, meaning the append path, forward-only stamps, the reindexer and reporting;
the store contract and the `/v2` wire;
the `rewind search`, `rewind list`, `rewind show`, `trails reindex` and `trails index` commands;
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
  **messages** takes one row's step and record, and no state from other rows;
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
  A process with no projector for a trail's record format has no revisions to compare with,
  and takes the trail's stamps as newer.
- **Build.**
  One derivation of a trail from step 0 under one set of revisions.
  A stamp carries its build's identifier, which no other build of any trail has had;
  a rebuild from step 0 begins a new build under a new one, and so does a trail created again under the id of a deleted one.
- **Failure.**
  A stamp's note that its build cannot go past `through`:
  the step and the error, and for a missing decoder the wire (§10.4).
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
A row the two folds credit differently, the repeated record of an interleaved response (§3.3),
stays the blocking index difference the conversion reports for it today;
the comparison is not loosened to let it pass.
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
A result with no tool name of its own and no call id, or with no such call before it, has no tool name:
its label is the bare type, and `--tool` does not select it.
The name is resolved when a search runs, not stored,
and resolving it never adds a hit or repeats one, even where a trail uses a call id twice.
The call id, the tool name and the event are kept exactly as recorded, whatever characters they hold;
only the search text goes through the rules of §4.2.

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
and so do `--type` and `--tool` of `rewind search` (§7.1).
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
`--start` has to lie before `--end`:
an empty or inverted range is a usage error, for list and for search alike.

### 6.3 What the range applies to

For `rewind list`, a trail's lifetime runs from its `started_at` to its **effective end**:
its recorded end time if it ended;
its `last_alive_at` if it is open and has been silent for at least one hour, the store's threshold for inferring `unreported`;
otherwise unbounded, since the trail is live.
A trail matches when it started before `end` and its effective end is at or after `start`.

For `rewind search`, a hit matches when its entry's `ts` lies in the range.
An entry without a `ts` matches no range;
with neither bound given it is searched like any other.

## 7. `rewind search`

`rewind search` takes the place of `rewind grep`, which is removed.

```
rewind search [options] PATTERN [TRAIL…]
  -i, --ignore-case
  -A N, -B N, -C N        context lines within the message, at most 20 (-A and -B take precedence over -C)
  -m N, --max-count N     stop after N matching lines in total
  --chain                 include each named trail's fork ancestors
  --harness SEL --bro SEL --provider SEL --model SEL
  --start TIME --end TIME
  --type SEL --tool SEL   message types and tool names
  --system-prompts        include system prompts
  --color WHEN, --no-pager
```

### 7.1 What is searched

Without trail ids, the command searches every trail matching the selectors, each over its own rows.
With trail ids, it searches the named trails that also match the selectors;
a named trail that does not exist is an error.
`--chain` adds each named trail's ancestors through their fork steps, whatever the selectors say;
without trail ids it changes nothing, since every trail is searched anyway.

A chain is followed from the named trail toward its root, and it can break on the way:
the parent a trail names does not exist,
the fork step lies past the rows the parent holds,
or a trail comes up a second time.
A break ends the chain there and nothing else.
The search covers the named trail and the ancestors reached before the break,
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
the command logs how far the search has come to stderr, as in `searched 2,048 trails, back to 2026-11-03`:
the trails it has got through and the start date of the last of them.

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
An entry shows at most 50 matching lines.
Its hits end with the 50th and the context lines that follow it, short of the next matching line,
and the last of them then says so with `truncated`.
Context is asked for in at most 20 lines either way; more is a usage error.
A hit therefore always holds the matching lines it was made for, and no entry returns more than 2,050 lines.

A line longer than 400 characters is shown through a window of 400.
For a matching line the window opens 200 characters before its first match,
or at the start of the line where the match comes sooner than that;
for a context line it opens at the start of the line.
`…` marks each cut.
Each matching line carries, for every match that covers it, the span of that match's characters within the line's text,
which the client highlights.
A span is cut at the window's edge, and a match wholly outside the window has none.
A span is empty for a match of no characters, and for one that covers only the line's closing `\n`.

### 7.4 Output

A matching line prints as `<trail>:<step>:<label>:<text>` and a context line as `<trail>-<step>-<label>-<text>`.
The label is the message type, followed after a space by the tool name for tool calls and results, or by the event for notifications.
When context is requested, `--` separates one hit from the next.

Search text keeps the control characters of its message, and labels come from recorded names.
On the way out, the command replaces every control character other than a tab with U+FFFD, in the text and in the label, one for one,
as the display does for `rewind show`.
Spans keep their positions through that, and the colours are added last.

`-m N` ends the output with the Nth matching line and the context lines that follow it in its hit,
short of the next matching line.
The command applies `-m` itself, reading pages until it has N matching lines.

```
$ rewind search -C 1 'sed -n' 01m91f09hb-zjr2fwkz-zgpkt3mt
01m91f09hb-zjr2fwkz-zgpkt3mt-143-tool_call Bash-  grep -n "def fork_chain" -A 3 bro/trails/lineage.py
01m91f09hb-zjr2fwkz-zgpkt3mt:143:tool_call Bash:  sed -n 1,20p bro/trails/reading.py
01m91f09hb-zjr2fwkz-zgpkt3mt-143-tool_call Bash-description: Read the fork chain walk
```

### 7.5 Coverage report and exit status

The command adds up the coverage of the pages it reads (§9.3).
When that sum has gaps, it writes one line to stderr after its hits, naming the nonzero counts:

```
searched 7,603 trails; 412 with text from an older revision; 3 trails (1,208 rows) not yet indexed; 1 trail failed
```

"Not yet indexed" counts the behind and absent trails, and the rows their search entries do not cover.
A search that stops early, at `-m` or when the pager quits, reports the trails it got through and the gaps among those.
The same line counts the messages that were cut at 50 matching lines (§7.3).
A trail or a message that a page skipped as too slow to search (§10.7) gets a line of its own, naming its location.

The command exits 0 when it printed at least one matching line,
1 when it printed none,
and 2 on an error:
a usage error, an unreachable store, a server that stays too busy to take the search (§10.7), a refused permission, a missing named trail.
Coverage gaps, failed trails and skipped trails do not change the status.
`run_cli` turns every `CLIError` into status 1, so the command needs an error path of its own that returns 2.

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
with the failure it carries, if any, and the failing step.

`rewind list [--harness SEL] [--bro SEL] [--provider SEL] [--model SEL] [--forked-from ID] [--start TIME] [--end TIME] [--limit N]`
lists the trails matching the selectors whose lifetime overlaps the range (§6.3), newest start first.
`--since` and `--until` are gone.

## 9. Store contract and wire

### 9.1 Contract

`TrailsStore` changes as follows.

- `list_trails` takes `harness`, `bro`, `provider`, `model`, `forked_from`, `start` and `end`, with the semantics of §6.
- `search(query, cursor=None, limit=None) -> SearchPage` searches as §7 describes and answers one page (§9.2),
  with the coverage of the trails that page got through (§9.3).
- `index_report() -> IndexReport` returns the report of §12.
- `reindex(trail_id) -> Reindexed` forces a rebuild of both derivations and answers with the outcome of each,
  `{trail_id, index, search}`:
  each member is the derivation's stamp after the attempt, which is current when the rebuild went through and carries `failed` when it did not.
  A derivation under a newer stamp is left alone, and its outcome is that stamp with `refused: true`;
  that includes a trail whose format the process has no projector for but which carries stamps.
  With neither a projector nor a stamp, `reindex` raises `NoProjector`, as it does today.
  `reindex_stale` is gone.
- The served header gains `search`, the search stamp or null.
  Either stamp carries `by`, `through` and `build`,
  and `failed` when its build has failed (§10.4): `{step, error}`, with `missing_wire` for a missing decoder.
- An exported header carries neither derivation:
  the export drops `search` as it drops `index`.

A query and a page:

```json
{"pattern": "sed -n", "ignore_case": false, "trails": ["01m91f09hb-zjr2fwkz-zgpkt3mt"], "chain": false,
 "harness": null, "bro": null, "provider": null, "model": null, "start": null, "end": null,
 "types": null, "tool": null, "system_prompts": false, "before": 1, "after": 1}
```

```json
{"hits": [{"trail_id": "01m91f09hb-zjr2fwkz-zgpkt3mt", "step": 143, "position": 1, "type": "tool_call",
           "tool_name": "Bash", "ts": "2026-12-04T21:24:02.941000Z",
           "lines": [{"text": "  grep -n …", "match": false, "spans": []},
                     {"text": "  sed -n 1,20p bro/trails/reading.py", "match": true, "spans": [[2, 8]]},
                     {"text": "description: Read the fork chain walk", "match": false, "spans": []}]}],
 "next": null, "reached": "2026-12-04T21:02:11.480112Z", "skipped": [],
 "coverage": {"trails": 1, "current": 1, "older": 0, "behind": 0, "absent": 0, "failed": 0, "rows_behind": 0}}
```

A line shown through a window (§7.3) also carries `clipped_start` and `clipped_end`,
and the last hit of an entry cut at 50 matching lines carries `truncated`.

### 9.2 Pages

A search is a walk over the trails in the order of §7.2 and, within each trail the selectors pass, over its entries.
A page is one stretch of that walk.
It ends after the first entry at which one of these holds:
it has returned the hits of `limit` entries, 100 by default and 500 at most;
its lines have passed 1 M characters;
or it has spent its time budget of 5 seconds, which covers its statements, the matching and the building of the reply.
It also ends where the walk does, and on its budget between trails.
A page never ends inside an entry, so the character threshold can be exceeded by the lines of one entry,
and only the search of a single trail can overrun the budget (§10.7).
A page can be empty and still carry a `next` cursor, meaning the search continues;
`next` is null only at the end of the walk.

The cursor is opaque to the client.
It names the place the walk goes on from:
a trail, whether the selectors passed it or not, and within a selected trail the entry after which to go on.
It also carries what the walk needs to go on from there on any server:
the size its batches have reached, and for the trail it stopped inside, the build and the state it had when the walk entered it (§9.3).
A walk resumed from it returns no entry twice.

Every page carries `reached`, the start time of the last trail the walk has passed, selected or not, or null before it has passed one,
and `skipped`, the locations this stretch gave up on as too slow to search (§10.7):
a trail, or one message of a trail.
No page says how many trails lie ahead:
counting them would take reading every header the selectors have to test.
A trail started or a row appended after a search began may or may not appear in it.

### 9.3 Coverage

A page's coverage counts the trails whose search that page completed,
each once, by the state of its search derivation against the answering store's revisions.
The pages of a search add up to the coverage of everything it searched.

A trail counts by what the walk actually read.
When it enters a trail, the walk notes the trail's build and whether the trail is older at that moment:
an older stamp, or a rebuild with entries of the earlier build still beyond its prefix.
It counts the trail as older if it was older at entering, or if its build is another one at leaving,
since in both cases some of what the walk read came from an earlier build, whatever the stamp says by then.
Otherwise the state at leaving holds:
rows indexed while the walk was inside the trail lie ahead of it and are searched like the rest.
A trail the local store rebuilt before searching it (§11) counts as what the rebuild made of it.

| Count | Trails |
|---|---|
| `failed` | The build has failed and the failure is active (§10.4); or named with `--chain` and its chain broken (§7.1) |
| `current` | Stamp current; or stamp newer and covering the trail's extent |
| `older` | Stamp older; or under rebuild with entries of an earlier build left beyond the rebuilt prefix (§10.4) |
| `behind` | Stamp of the store's revisions or of newer ones, short of the extent, with no entries of an earlier build left |
| `absent` | No stamp |

`failed` comes before the other states.
`trails` is the sum of the five,
and `rows_behind` adds up, over the behind and absent trails, the rows their search entries do not cover.
Whatever its state, a trail is searched through the entries it has.

### 9.4 `/v2` routes

| Route | Permission | Change |
|---|---|---|
| `POST /v2/list` | read | New; the body is `{harness?, bro?, provider?, model?, forked_from?, start?, end?, cursor?, limit?}` and the response one page of headers |
| `GET /v2/trails` | — | Removed. Its `harness` and `bro` meant exact names: under the same parameters an older server would read a selector as a name, and a newer one a name as a selector |
| `POST /v2/search` | read | New; the body is `{query, cursor?, limit?}` and the response one page, or a retryable 503 from a server whose search workers are all busy (§10.7) |
| `GET /v2/index` | read | New; the index report |
| `POST /v2/admin/trails/{id}/rebuild` | administer | New; rebuilds both derivations and answers with both outcomes |
| `POST /v2/admin/trails/{id}/reindex`, `POST /v2/admin/reindex` | — | Removed; the first rebuilt the index alone |

`NetworkStore` implements the contract over these routes.
It retries a search page refused with that 503, at growing delays, and fails after 30 seconds of refusals.

Listing, searching and the forced rebuild each have a route of their own.
On these, a reader and a server of different releases meet on a route one of them lacks and fail there,
instead of answering each other wrongly.
The header, row and message routes keep their paths; §13 says what an older reader finds on them.

## 10. Keeping derived data current in the PostgreSQL store

### 10.1 Storage

A new schema revision with floor 1, so that servers on revision 1 keep running against it, adds:

- the `pg_trgm` extension, by `CREATE EXTENSION IF NOT EXISTS`:
  the statement passes for any role once the extension exists,
  while creating it takes the `CREATE` privilege on the database, which the hosted server's role does not hold (§13);
- `search_entries (trail_id, step, position, type, tool_name, call_id, event, ts, text)`, keyed by `(trail_id, step, position)`,
  with a GIN trigram index on `text`
  and an index on `(trail_id, sha256(call_id))` over its `tool_call` entries, which resolves tool names (§4.3);
- `search_stamps (trail_id, by, through, build, failed)`;
- the columns `build` and `failed` on `trail_index`, for the index stamp;
- one row of reindexer progress.

`build` takes its default from a sequence the revision creates, and `failed` defaults to null.
Each existing index stamp therefore gets a build of its own when the revision applies,
and so does every stamp a release A server writes afterwards, which does not name the new columns:
A inserts a fresh row for each rebuild, so its rebuilds are new builds here too.

`tool_name`, `call_id` and `event` are stored as the bytes of their UTF-8 text, as the header's `harness` and `bro` are.
A recorded name can hold U+0000, which a `text` column refuses,
and a call id can be longer than an index key may be, which is why the index is on its digest.

`search_entries` and `search_stamps` reference `trails` with `ON DELETE CASCADE`, not `trail_index`:
deleting or replacing a trail takes its search data with it,
and rebuilding a trail's index leaves its search entries alone.

### 10.2 Creation and append

Creating a trail, by a start or by the begin of an import, writes both stamps at `through` 0, each under a new build,
with the creating process's revisions, where the process has the projector.
A replacing import deletes the trail first, so it begins the same way.
A trail that a release A server creates has an index stamp of A's revision and no search stamp;
the reindexer builds both (§10.5).

Within the append transaction, which holds the trail's lock,
the index advances over the appended rows when its stamp is current,
and the appended rows' search entries are written, advancing `through`, when the search stamp is current.
A stamp that carries a failure is not current, and the append leaves its derivation alone.
Each derivation's work runs in a savepoint of its own.
When it raises, whether in the projector, in the text rules or in the database refusing a write,
the savepoint rolls back, the rows still commit, and that derivation stays behind.
Whenever an append leaves a derivation behind, its transaction notifies the channel the reindexer listens on (`NOTIFY`).

### 10.3 Forward-only rule

For each trail and derivation, a process compares the stored stamp with its own revisions.
Over a newer stamp it never writes that derivation's data or stamp for the trail;
it serves what is stored, and searches it as it stands.
Over a behind stamp it may continue from `through`;
over an older or absent one it may rebuild from step 0.
The rule is checked inside the transaction that writes, under the trail's lock.
It governs the append path, the lazy index catch-up on reads, the reindexer and forced reindexing;
a forced reindex leaves a derivation stamped by newer code alone and says so in its outcome (§9.1).
A process without a projector for the trail's format takes its stamps as newer (§2), so it writes nothing for that trail either.
The rule belongs to the derivations rather than to PostgreSQL, and the local store obeys it too (§11).

### 10.4 Rebuilds

A rebuild from step 0 begins a new build.
Its first transaction, under the trail's lock, replaces the stamp:
the store's revisions, `through` 0, a new build identifier, and no failure.
For the index it also drops the trail's row entries,
while the search entries of the earlier build stay searchable until replaced.
Coverage counts such a trail as older rather than behind while entries of the earlier build remain.
A forced reindex begins a new build in the same way, whatever the stamp said before, short of a newer one.

The build then advances in chunks, each its own transaction under the trail's lock,
so appends to a live trail wait for at most one chunk.
A chunk is bounded in rows and in record bytes, so that it holds the lock for about a second.
A chunk of the search derivation replaces the entries of the steps it covers:
in the transaction that advances `through`, it deletes every entry of those steps and inserts the ones derived now.
A step that yields fewer entries than it did leaves none of the earlier ones inside the rebuilt prefix,
and the entries of steps at or beyond `through` are untouched.
Catching a behind stamp up continues its build from `through` in the same chunks.

A chunk that fails for a reason a retry cannot change sets `failed` on the stamp, with the step and the error:
the projector or the text rules raised, or the database refused the derived data.
The stamp keeps the `through` of the last chunk that committed.
Since a build's stamp is in place before its first chunk, a failure always has a stamp to stand on.
A transient database error, such as a timeout, a lost connection or a lock not granted in time, sets nothing,
and the work is taken up again on a later scan (§10.5).

A failure is **active** for a process whose revisions equal the stamp's.
An active failure stops automatic work on its build:
the append path leaves the derivation alone, a read does not catch the index up, and the reindexer skips it.
A failure goes with its stamp.
A rebuild under newer revisions begins a new build, and a forced reindex does so under the same ones;
a stamp of newer revisions is the newer release's to handle, failure included.

A record marked `missing_wire` (§3.1) fails the search build at its step, and the failure names the wire.
That failure is active only for a process that lacks the wire's decoder.
One that has it and whose revisions equal the stamp's takes the stamp as behind, continues the build from `through`,
and clears the failure with the chunk that gets past the record;
under other revisions the forward-only rule decides, as for any stamp.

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
It skips derivations stamped by newer code and derivations whose stamp carries an active failure.
It rebuilds each out-of-date derivation independently of the other (§10.4),
and after a failure it moves on to the next trail.
A failure under older revisions does not hold it back, so a release with new revisions retries the trail.
After each trail it records its progress:
the current trail, the trails rebuilt, the rows processed and the rate.

### 10.6 Reads

`get_trail` and `get_rows` keep catching a single trail's index up within 15 seconds, under the forward-only rule,
unless its stamp carries an active failure.
Message reads and searches never wait on the index,
and search entries are never rebuilt during a read.

### 10.7 Search

A page (§9.2) is built by walking the trails a batch at a time.
Headers are read in order, a bounded number at a time, and the trails of a batch are the next ones that pass the selectors (§6.1).
A page whose budget ends before it has found one stops with a cursor past the headers it rejected.
Each batch is one statement restricted to the batch's trails.
It returns, in order and a bounded number at a time, the keys of the next entries whose text matches,
with their types, names and call ids.
The page resolves tool names (§4.3) and applies `--tool` in the same Python code as the selectors,
then reads the texts of the entries it keeps, a few at a time,
and the Python matcher turns each into hits (§7.3).
A page therefore holds the text of the entries it is matching and little more than it returns.
One statement over the whole store would not do.
A statement that runs out of time is cancelled without returning what it had found,
and a pattern the trigram index cannot narrow makes it read every selected text.

The walk starts with a small batch, grows it while statements stay fast,
and halves it after a slow or cancelled one, down to a single trail.
Every statement is bounded by the page's remaining budget, with two exceptions:
a page runs at least one statement whatever is left of its budget,
and a single trail gets the store's whole statement timeout.
A trail whose statement is cancelled even then is skipped and named in the page's `skipped`.
A page that has keys in hand works through at least the first of those entries, whatever is left of its budget.
The cursor carries the batch size the walk has reached,
so a page that follows a slow or cancelled batch retries it with half the trails, on whichever server it lands.
Every page therefore gets past an entry, gets through a trail, passes headers the selectors reject, or halves the batch,
and the walk cannot stand still.

Matching is bounded like the statements.
The matcher runs with the interpreter lock released and gives one entry's text at most 2 seconds;
an entry it cannot finish in that time is skipped and named in `skipped` with its step.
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

- `fold.json`, the index: its stamp, the trail index and the row entries, replaced whole as `index.json` was;
- `search.json`, the commit point of the search derivation:
  its stamp, and the name and committed byte length of the entries file;
- the entries file, `search-<build>.jsonl`, one search entry per line, named for its build's identifier.

A release older than B rewrites `index.json` at its own revision whenever it reads a trail,
and nothing can stop it in a directory it shares.
Release B therefore leaves `index.json` to those releases and neither reads nor writes it.
An older reader keeps getting its messages through `index.json` as before, and never opens the files above.

Creating a trail writes `fold.json` and `search.json` at `through` 0, where the process has the projector.

`search.json` is replaced atomically, and it alone says what is committed.
An entries file is only ever appended to.
Bytes beyond the committed length are no part of the store:
a reader stops at that length, and the next writer truncates the file to it before appending.
An append, under the trail's lock and with a current stamp, writes the new rows' entries at the committed length
and then publishes `search.json` with the new `through` and length.
A new build starts a new entries file.
Its first commit switches `search.json` to that file, and the previous file is removed after the switch.
The local store keeps no entries of an earlier build searchable:
a trail under rebuild is searched through its rebuilt prefix and counts as behind.

A reader pins one snapshot of a trail in a loop.
It takes `search.json`, opens the entries file that names, and only then takes the header,
so the extent it reads is never short of the stamp's `through`,
and it keeps the entries file open for as long as it reads.
If the open finds no such file, the reader takes `search.json` again.
When that names another file, a new build has switched in, and the reader starts over from it, header included,
as often as builds keep switching.
When it still names the missing file, the store is damaged and the read fails.
A concurrent rebuild thus costs a reader another look and never the search.

A read of one trail in a store the process cannot write folds the rows in memory
when the stored index is absent, older or behind and carries no active failure,
and serves the entries of that fold.
A store opened read-only that holds only an earlier release's `index.json` is read that way,
which is how the benchmark reads the trial stores it has kept.
A reader that counts or prices calls refuses a trail whose served index does not cover its extent.

A search compiles the pattern to Python and visits the selected trails in order.
The local store reads every header to put its trails in order before a walk begins;
that scan lies outside the page budget.
A trail whose search stamp is behind, older or absent is rebuilt when the search reaches it,
if the store is writable and the stamp carries no active failure (§10.4);
otherwise it is searched as it stands.
A rebuild that outlasts the page's budget commits what it has built, and the page ends before that trail;
the next page takes the rebuild further, so each page advances the rebuild or the walk.
A failure a retry cannot change is set on the stamp.
Either way the page's coverage counts the trail as the rebuild left it (§9.3).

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
`reindexer` is null in a store that has none, as the local store.

`trails reindex [ID…]` forces a rebuild of both derivations and needs the administer permission;
without ids it covers the whole store.
It prints each trail's two outcomes (§9.1),
and exits 1 when a derivation of any trail did not end current.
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

1. **Release A, the guard alone.**
   Servers apply the forward-only rule to index stamps,
   and answer message reads of a trail whose index stamp is newer with a retryable 503,
   since their messages still depend on row entries.
   It changes no revision and no route.
   Deploy it to both server tasks and confirm both run it before step 2;
   without it, the servers running today would rebuild trails back to the old revision while release B rolls out.
2. **Release B, everything else.**
   The deployment creates `pg_trgm` first, and the schema revision applies at startup.
   While A and B overlap, A leaves B's newer stamps alone and B rebuilds over A's.
   For those minutes, a message read that reaches an A server for a trail B has rebuilt answers 503.
   A trail whose last rows arrive through an A server in that window stays behind until the reindexer's next scan.
   Once B runs on both tasks, the reindexer rebuilds the indexes and fills the search entries,
   roughly 40 minutes of projection on one worker plus writes,
   and searches report coverage gaps until it finishes.
3. **Readers.**
   Recorders need nothing:
   the write routes do not change, and a recorder of any release keeps working through A, through B and through a rollback.
   Readers of release B go into use once B runs on both tasks.
   Listing, searching and forced rebuilds have routes that only B serves (§9.4).
   A B reader therefore fails on them against an A server, and a reader older than B fails on its list and reindex routes against B,
   in the overlap and after a rollback alike; neither gets a wrong answer.
   Readers older than B keep working against B where a trail is named, for `rewind show` and `steps`.
   They lose everything that lists, `rewind list`, `tree` and `grep` among it, and cost, export and `trails reindex`;
   updating to release B brings those back, with `rewind search` where `rewind grep` was.
   A projector distribution and core upgrade together:
   one built for the earlier contract does not load under release B, and the registry names the distribution to upgrade.
4. **Rollback.**
   A rollback of B, whether an operator's or the deployment's own after failed health checks,
   leaves index stamps of B's revisions behind, and A answers 503 for message reads of those trails.
   Recording is not affected.
   The recovery starts once no B server is left, which the service's steady state on A's task definition establishes.
   The master user deletes the index stamps of B's fold revisions with their row entries,
   and `trails reindex --stale`, run from a release A installation, then rebuilds every index, without the 15-second bound of a read.
   It is done when no index stamp of B's revisions is left and `reindex --stale` finds nothing more to rebuild.
   The search tables stay in place, unused, and release B's readers go out of use again.
5. **Verification.**
   `trails index` reports every trail current;
   a search is timed with a pattern holding a literal and with one the index cannot narrow;
   the trigram index's size is read off the database;
   hits are sampled against `rewind show` at their steps.

## 14. Implementation map

| Area | Change |
|---|---|
| `bro/trails/projectors.py`, `harnesses/*/trails/…/projector.py` | `messages(step, record)`; `call` in row entries; `response_id` on `llm_call`; `missing_wire`; `fold_revision` and `messages_revision`; a registry that names a projector built for the earlier contract |
| `bro/trails/pattern.py` (new), `pyproject.toml` | The pattern parser, validation and the two compilers; `regex` as a dependency of core |
| `bro/trails/search_text.py` (new) | The search text rules, the text revision, the YAML renderer moved out of `display/_yaml.py`, the matcher, hits and clipping |
| `bro/trails/store.py`, `local.py`, `network.py` | The contract of §9; the selectors and time bounds; the local derivation files and search |
| `bro/trails/model.py`, `transfer.py` | The header's `search` stamp, and `build` and `failed` on both stamps; `call` in the row entry; exports without either derivation |
| `bro/trails/server/postgres.py`, `schema/0002_*.sql`, `v2.py` | Storage, creation and the append path, the forward-only rule, builds and their failures, the reindexer, search, the report and the routes of §9.4 |
| `bro/trails/rewind.py`, `display/` | `search` in place of `grep`, list and show options; step labels; a streaming pager, since `bro/base/pager.py` takes only a complete text; the `rewind-grep` preset goes |
| `dev/bros/lead/lead.py`, `bro/roster_test.py`, `bro/llm/cli_tool_test.py` | The lead bro's `rewind list` and `rewind search` tools with their arguments, and the roster test that expects them; the tests that take `rewind grep` as their example command |
| `bro/trails/admin.py`, `cost.py`, `reading.py` | `trails index` and `trails reindex`; cost from row entries; the local projection fallback without a fold |
| `harnesses/native/harness/bro/launch/resume.py`, `harnesses/claude/harness/bro/claude/trail_recorder.py`, `bro/trails/legacy/pointers.py` | `messages(step, record)` without a fold |
| `bro/trails/legacy/conversion.py` | The comparison of a converted row with its legacy form (§3.4) |
| `benchmark/bro/benchmark/trajectory.py`, `retention.py`, `trial_store.py` | Token counts, cost and the number of calls from the credited row entries of a fold that covers the trail; an agent step of a record that is not credited carries no metrics |
| `oops/cdk/bro/oops/cdk/trails.py` | The database statement that creates `pg_trgm` as the master user, which the service depends on |
| `oops/trails/server/verify_routes.py`, `image_cases.json`, `verify.sh`, `verify_image.sh` | The image's route cases for `/v2/search`, `/v2/index` and `/v2/list`; the readiness probes move from `GET /v2/trails` to `/v2/list` |
| `bro/reference/trails.md`, `bro/reference/extending.md`, `bro/trails/AGENTS.md` | The record scheme's stamps and messages, the projector contract, the commands, search, and `pg_trgm` in the self-managed setup |
| `dev/bro/dev/spells/reflect.md` | `rewind list --start` where it names `--since`, and `rewind search` where it names `rewind grep` |

## 15. Assumptions

Checked on PostgreSQL 17.11, the release the test suite runs:

- The trigram index serves patterns holding the lookaround form of `\b` and the case pairs of `-i`.
- The two compiled forms agreed on 18 constructs over 39 texts,
  among them line anchors, negated classes at a newline, bounded repeats of 255 and characters outside the basic plane.
- A role holding only `CREATE` on the schema is refused `CREATE EXTENSION pg_trgm`, and passes `CREATE EXTENSION IF NOT EXISTS` once the extension exists.
- A statement blocked in `pg_advisory_lock` holds a snapshot, and a connection idling in `LISTEN` holds none.
- A prepared search statement fell back to scanning the whole trigram index for a pattern it could not narrow.
- The JSON operators raise on a `run` document that holds an escaped U+0000, whichever member is asked for.
- A `text` value holding U+0000 is refused, in a search text and in a recorded call id or event name alike.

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
