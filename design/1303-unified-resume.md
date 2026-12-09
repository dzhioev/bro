# Design: a resume continues from local records, and every resume forks a trail

This file is the specification of [#1303](https://github.com/dzhioev/bro/issues/1303).
It lives on the branch `design/1303-unified-resume`, which is never merged:
the pull request that carries it is its design review only.

Sections 2 to 5 describe what is built, and say where trail resume adds to it:
landings 1 and 2 of this design, the follow-up [#1407](https://github.com/dzhioev/bro/issues/1407),
and the trail store as [#1375](https://github.com/dzhioev/bro/issues/1375) redesigned it.
Section 6, trail resume, is what remains to build.

## 1. Goal, scope and constraints

Goal: a resumed session continues its conversation from the local record its harness wrote, on either harness, and reads no trail to do so.
What a resume does to trails is one rule for both harnesses:
every lifetime records what it adds into a trail of its own, forked from the trail that holds its history.
The trail store no longer decides how one trail continues another:
the session recorder decides from the session's local records and names the edge to the store.
A conversation can also be continued from a trail alone, in a new workspace, on the harness that recorded it:
a *trail resume* (§6) first writes the local record from the trail, and is then the same resume.

The work has three parts, in this order (§9):
landings 1 and 2 of this design, which are built;
then the trail store's own redesign and its move to PostgreSQL, a task of its own, which is done (#1375);
then trail resume, on the store that task left, which remains.

What it enables, for example:

- `ride resume` of a native session works with the write-only trails token every session holds by default, with `--no-trails`, and during a trails-server outage.
  Before this design it failed with `403 trails token 'sessions' may not read`, since the resume read the trail back inside the session.
- A trail is one lifetime:
  its header's recipe, hold, `git` base, launch line, outcome and usage are that lifetime's,
  so the sum of a run's trails ([#1331](https://github.com/dzhioev/bro/issues/1331)) counts that run alone.
- A resumed session's model is told that it was resumed and what changed around it (§3.5),
  where before it went on believing the session facts, watches and children in its history.
- No recorder asks the store to decide anything,
  so the store's redesign built no lineage resolver, attach path or lineage index,
  and [#1288](https://github.com/dzhioev/bro/issues/1288) moves a writer that asks the store to decide nothing.
- With trail resume, a conversation is continued where its workspace cannot serve (§6):
  a `ride solo` run or a summoned child, whose workspace is dropped after a clean exit, is asked a follow-up from its trail;
  a session is taken over on another host that reads the store;
  and `--at` starts a new session from an earlier step of any recorded conversation, a running one included, without touching the original.
  Today nothing continues a conversation without the workspace that recorded it.

Out of scope, each with where it belongs:

- continuing a session or a workspace from before landing 2:
  none is migrated, recovered or kept working (§8);
- continuing a trail on another harness than the one that recorded it,
  or on the bro harness through another provider's API format than its calls were recorded in:
  a trail resume refuses both (§6.2), and nothing here prepares for either;
- history on a summon, that is a child continuing an earlier child's conversation:
  not designed here, and §6's mechanism is what it would use;
- recording more than one record of a session at a time:
  a background session Claude's `/fork` starts, and subagent transcripts ([#528](https://github.com/dzhioev/bro/issues/528));
- recording a rewind inside Claude Code as a fork ([#1541](https://github.com/dzhioev/bro/issues/1541)):
  until then a rewound session's trail holds both branches in the order they were written (§10);
- declaring a lifetime's launch facts on its trail ([#1542](https://github.com/dzhioev/bro/issues/1542)):
  until then a trail resume's notice compares nothing (§6.5);
- recorder resilience within one lifetime:
  a recorder that died stays dead until the next lifetime ([#1189](https://github.com/dzhioev/bro/issues/1189)),
  the Claude recorder's readiness and partly kept batches ([#1320](https://github.com/dzhioev/bro/issues/1320)),
  and the two recorders' shared helper ([#1356](https://github.com/dzhioev/bro/issues/1356));
- defaulting a trail resume's attachment from the trail header's `git` block, which [#1341](https://github.com/dzhioev/bro/issues/1341) reshapes;
- continuing a trail inside a workspace that exists, or with a copy of one's tree:
  a trail resume creates its workspace (§6.1),
  and what a new session in an existing workspace does to that workspace's session records is a task of its own ([#1546](https://github.com/dzhioev/bro/issues/1546));
- moving the recorder and the recording map to the host, and a session's own trail reads (#1288).

Constraints:

- core imports no other workspace member;
  the run log is `bro-native`'s own format and the transcript is Claude Code's;
- a session's `trails` token may hold the `write` permission alone (`bro/reference/trails.md`, "Running the service"),
  so nothing a session's processes do may need the `read` permission;
- backward compatibility of interfaces is not a constraint (`AGENTS.md`, "Conventions"),
  but the trails already stored are data:
  they stay readable, and nothing here changes one;
- existing sessions and workspaces are not data to keep:
  no earlier format of a session's own records is recognised or migrated (§8), as [#1338](https://github.com/dzhioev/bro/issues/1338) decided for workspace records,
  and no route is kept open for a runtime older than landing 2 (§8);
- the hosted trails-server serves installations on different revisions at once (§9);
- a violated assumption fails fast, teardown goes through context managers,
  and no outcome depends on one process's write landing before another's read unless a signal establishes the order.

## 2. Concepts

- **Lifetime** — one run of a session's harness program in a workspace, from `do-ride`'s start to its exit.
  A root start, a `ride resume` and a summoned child's run are each one lifetime;
  a resume is a new root with a fresh mission id (`bro/reference/ride.md`, "Lifecycle verbs").
- **Local record**, or record — a file a harness writes to hold a conversation, in a format the harness owns:
  a Claude Code transcript, `<session id>.jsonl` in the projects directory Claude Code keeps for the session's start directory (`harnesses/claude/harness/bro/claude/reference.md`, "Claude state"),
  or a native run log, `<run id>.jsonl` under `<session dir>/bro/runs/`,
  `<session dir>` being the session's state directory among the workspace's records (`bro/reference/ride.md`, "Workspaces").
  A record's **id** is its file name without the suffix.
- **Item** — the unit a record is recorded in:
  a transcript line, numbered from 0 by its position in the file,
  or a run log step, by its step number.
  A transcript line **carries a `uuid`** when it parses as an object whose `uuid` member is a string:
  one test, which every reader of a transcript shares (§4.4, §6.4).
- **Conversation** — on Claude, one transcript;
  on native, a run log together with the chain of run logs it continues (§3.3).
- **History** of a lifetime — the conversation as it stood when the lifetime started.
- **Stretch** — the items one lifetime adds to one record without the session switching to another record in between.
- **Trail** — the recording of one stretch: a header and an ordered stream of rows (`bro/reference/trails.md`).
  A lifetime that writes to one record records one trail;
  a Claude lifetime whose user switches records inside the TUI records one trail per stretch (§4.4).
- **Row** — one stored line of a trail:
  its `record` is the text of one item, unchanged, and its `step` is the row's ordinal in the trail, from 0.
- **Edge** — a trail's `forked_from`, `{trail_id, step, kind}`:
  the trail and step that hold the last item of the trail's history, and how the trail came to continue it (§4.1).
  A trail without an edge is a **root**.
- **Trail chain** — a trail preceded by the chain of the trail its edge names.
  The step an edge names is the **bound** of the trail it names: the chain includes that trail's rows through it.
- **Session recorder**, or recorder — the daemon beside a managed session that writes its trails:
  `bro.native.trail-recorder` and `bro.claude.trail-recorder`.
  It is what #1288 and the task text call the trails writer.
- **Recording map**, or map — the recorder's file in the session records that says which trail holds which items of which record (§4.2).
- **Held** — an item is held when the map lists it in a trail's spans and the store holds that trail's row for it (§4.3).
- **Restored record** — a record that `ride` wrote from recorded trails for a trail resume (§6.4).
  The trails it was written from are **restored trails**: the session never writes to them.
- **Restored lines** of a Claude transcript — the lines a lifetime takes as written from trails:
  those the map listed in a restored trail's spans when the lifetime started (§6.5).
- **Regular resume** — `ride resume <workspace>`: the same workspace continues from its own records.
- **Trail resume** — a start whose history is read from a trail (§6).
- **Start** a trail — create it in the store (`TrailsStore.start_trail`, §5.1).
- **Wire** — the API format a recipe's calls travel in, which the recipe names (`Recipe.WIRE`; `bro/reference/llm_providers.md`):
  `responses` for OpenAI, `chat` for DeepSeek, `messages` for Anthropic.
- **Session part** of a system prompt — the text `bro.prompts.session_fragment` renders for a launch, which the prompt ends with:
  the contracts of a party member, of a run that may summon and of a summoned run, their turn-end contract, and the hold text.
  It describes the run itself.
  What precedes it is the **persona part**.
- **Launch facts** — what `do-ride` records about the launch of each lifetime (§3.5).
- **Resume notice**, or notice — the text a resumed lifetime's model is given ahead of its first input (§3.5).

## 3. Local records and the regular resume

### 3.1 `ride resume`

`ride resume <workspace>` replays the workspace's recorded session spec as a new root, interactive whatever the first mode was, on the installation's current runtime,
in the workspace's tree as the last lifetime left it, with its recorded attachments.
`--llm` replaces the recipe, and `--cred`, `--grant`, `--revoke` and `--limit` adjust the scope.

The one question the launcher asks the harness, `SessionHarness.session_exists`, is the same question on both harnesses:
does the workspace hold a local record to continue.

| Harness | A session exists when | It is refused with |
|---|---|---|
| `claude` | the projects directory of the workspace's start directory holds a transcript | `no claude session found for <workspace> in <directory>` |
| `bro` | the session has a continuable log, defined below | `cannot resume bro harness workspace '<name>': it holds no session run log`, or §8's refusal when its records predate format 2 |

A native session's **continuable log** is found by reading the run logs under `<session dir>/bro/runs/` newest first, by name.
A file without a complete `open` entry, and a log of format 2 (§3.3) without a step 0, are the debris of a start that died before its first step, and are passed over.
The first other log is the continuable log when it is of format 2;
when it is of another format, the session's records predate this design (§8).

The trail pointer is not read:
a session that ran with `--no-trails`, or whose recorder never started a trail, resumes like any other.

### 3.2 Claude

The runner passes `--resume <session id>` for the workspace's most recently modified transcript,
and Claude Code appends to that transcript, in the TUI and in print mode alike (§15).
The runner never passes `--fork-session`:
a resume continues the record in place, and only its trail forks (§4.4).

### 3.3 Native: one run log per lifetime, naming the one it continues

A native lifetime writes a new run log.
Run logs are of **format 2** (`harnesses/native/harness/bro/native/run_log.py`), which differs from format 1 in its `open` entry and in one field of its first step:

- `open.format` is `2`;
- `open.forked_from`, present on a run that continues another, is `{"run": <run id>, "step": <step number>}`:
  the run log it continues, which lies in the same directory, and the last step of that log its conversation includes;
- `open.interactive` is `false` for a one-shot run, continued or not, and `true` for a conversation;
- `open.restored` is present, and `true`, on a log a trail resume wrote (§6.4);
- the `system_prompt` step carries `session_at`, the character offset in its `body` at which the session part begins (§2):
  an integer from 0 to the body's length, the length itself naming a prompt without a session part.

A run therefore knows no trail id.
The reader reads format 2 alone and refuses any other, naming the file.
A trail declares the format number once, as its record version (§4.5).

The **chain** of a run log is the log itself preceded by the chain of the log its `forked_from` names.
The `step` a log's `forked_from` names is the **bound** of the log it continues: the chain includes that log's steps through it.
A `forked_from` naming a file its directory lacks, or a step that file does not hold, is refused, naming both.

For example, a session started fresh, resumed once after a clean stop, and resumed again after it was killed in the middle of a tool call:

```text
01m7a.jsonl  open {format 2}                                    steps 0..9    end ok
01m7b.jsonl  open {format 2, forked_from {run 01m7a, step 9}}   steps 0..14   (no end: killed after step 14, an llm_call making a tool call)
01m7c.jsonl  open {format 2, forked_from {run 01m7b, step 13}}  steps 0..
```

A run that continues a log rebuilds its conversation from the chain (`bro.native.fork`):

- **The fork step.**
  Unless the caller names one, it is the continued log's *latest consistent step*, the newest step after which no tool call is unanswered:
  a `user_input` or `notification` recorded while none is pending,
  an `llm_call` not marked `stopped` whose response makes no tool call,
  the `tool_result` that answers the last pending call,
  and, in a log that itself continues another, its `system_prompt` step, so that a log holding nothing else continues through the log before it.
  A log with no such step is refused.
  In the example, `01m7b`'s step 14 left a call unanswered, so `01m7c` continues it at step 13.
- **The prefix.**
  The conversation is the chain's steps in order, root first, each log up to its bound, without their `system_prompt` steps.
- **The prompt.**
  The run keeps the continued log's system prompt, byte for byte, when that prompt's session part
  — its `body` from `session_at` on —
  equals the session part composed for this launch.
  Otherwise the whole prompt is composed again for the launch:
  the hold differs, the run's summoned state or talk rights differ, whether it may summon differs, or the session texts themselves changed.
  The persona part alone never decides:
  a run whose session part is unchanged keeps the persona part it started with, and learns of what changed around it from the resume notice (§3.5).
  The new log's step 0 holds the prompt the run uses.
- **The wire.**
  Every `llm_call` of the prefix must have been made over the target recipe's wire, or the run is refused before it opens, naming the recorded wire.
  A server-chained wire seeds its chain from the fork step when that step is a completed `llm_call` carrying a response id, the recipe's provider and model are the continued log's, the prompt is unchanged,
  and the continued log is not a restored one (§6.4);
  every other case restores the wire's state from the prefix's own records.

### 3.4 `bro chat --fork` and `bro run --fork`

- `bro chat <bro> [what] --fork [RUN_LOG] [--at N]` opens a conversation that continues the run log at path `RUN_LOG`, at step `N` as given or else at its latest consistent step,
  and renders the earlier exchanges from the chain as history.
- `bro run <bro> <input> --fork [RUN_LOG] [--at N]` continues the run log for the one input, under the one-shot turn-end and result rules of any `bro run`.
  Its new log's `open.interactive` is `false`, and its prompt is composed for a one-shot run,
  so the session part of a conversation's log differs from it and the prompt is composed again (§3.3).
  `Runner.run()` accepts a runner that `bro.native.fork.fork` preseeded, as `Runner.send()` does.
- With the value omitted, `RUN_LOG` is the bro's newest run log in the default directory, `<runtime root>/bro/runs/`:
  the newest by name among its 200 newest files whose `open` names the bro.
- The new run log is created in `RUN_LOG`'s directory;
  a `--run-log PATH` naming another directory is refused with `--fork`.
- The run uses `RUN_LOG`'s recorded recipe, with source `run log <run id>`, unless `--llm` or the managed `--resolved-recipe` replaces it;
  `RUN_LOG`'s `open` must name the bro given.
- `--fork` takes no trail id:
  `bro.native.fork.fork` takes a run log path and a step, `bro.native.launch.resume` reads run logs,
  and nothing in `bro-native` reads a trail store.

The session runner (`BroHarness.run_session`) uses the same flag.
On `do-ride … --resume` it takes the session's continuable log (§3.1),
and runs `bro chat` for an interactive session, or `bro run` for a one-shot one (§6.5), with `--fork <that log> --run-log <a new name beside it>` and no `--at`.
The new name must sort after the continued log's, since the session's continuable log is its newest by name (§3.1):
where it would not, the runner refuses to start with `cannot continue run log <continued>: the new run log <new> would not sort after it`.
A run id follows the clock of the process that mints it,
and after a trail resume the host's clock named the restored logs while the session's names the next (§6.4).
It hands the run the resume notice (§3.5) through the suppressed `--resume-notice TEXT`, which requires `--fork`.

`bro chat --fork` is built.
`bro run --fork`, with its `--resume-notice`, and the runner's check of the new name are built with trail resume (§9):
`ride solo --from-trail` is the first launch that continues a record in one-shot mode, a `ride resume` being always interactive.

### 3.5 What a resumed lifetime is told

A resumed lifetime's model carries a history that states facts of an earlier lifetime:
a banner, watches it armed, children it summoned, spell and reference texts it loaded.
The lifetime therefore opens with a **resume notice**, on both harnesses,
which states what is certain, compares what each launch registers, and says "may" for the rest.

**Launch facts.**
At every start of a managed session, once the session's initial authority is captured, `do-ride` computes the lifetime's launch facts
and hands them to the harness's session runner, as the second argument of `SessionHarness.run_session`:

| Fact | Its value |
|---|---|
| `runtime` | the hash of the frozen runtime bundle the lifetime runs, or null for a materialized bundle, which has none (`ride/ride/runtime_bundle.py`) |
| `llm` | the admitted recipe in the canonical text the banner prints |
| `hold` | the session's hold |
| `summoned`, `talk` | whether the run owes a summoner an answer, and its quest's talk rights, null when it has no quest |
| `may_summon`, `permits`, `may_give` | the rows of the session's initial authority, as the banner prints them; null without a broker channel |
| `credentials` | the stored name each held credential kind reads, sorted; names only, never material |

The harness **registers** them for every record the lifetime begins to write, in `<session dir>/launch-facts.json`, which is replaced atomically:

```json
{
  "format": 1,
  "launches": [
    {"record": "01m7a…", "from": 0,
     "facts": {"runtime": "b3886e68a777…", "llm": "openai:gpt-6.1-sol,effort=high", "hold": "attended",
               "summoned": false, "talk": null, "may_summon": [], "permits": ["bro for *"], "may_give": [],
               "credentials": ["github+", "mu+", "trails+"]}},
    {"record": "01m7b…", "from": 0, "facts": {"runtime": "5d0c41aa90e2…", "…": "…"}}
  ]
}
```

An entry says that a lifetime launched under `facts` began to write `record` at its item `from`.
Entries are in the order they were registered.

| Harness | It registers | `from` |
|---|---|---|
| `bro` | when the session runner names the lifetime's run log | 0 |
| `claude` | in the `SessionStart` hook of the session's settings, for the transcript the hook is told, on every source Claude Code runs the hook for: `startup`, `resume`, `clear`, `fork` (for `/branch`) and `compact` | that transcript's line count then |

Equal `runtime` hashes mean the same installed code and the same shipped texts:
persona and policy text, spells, reference pages, tool descriptions, and the Claude Code pin.
What a session is served of them is rendered at the launch:
a spell body from the hold, the credentials and `may_summon` (`BaseBro.get_spell_body`), a reference page from no fact.

**The baseline.**
A resumed lifetime's notice compares its launch facts with those of the newest lifetime that left an item in the history it continues.
That lifetime's own notice, or its first input when it was a fresh start, is in the history,
so what the notice says changed "since then" continues what the model was last told.

| Harness | The baseline is the entry of |
|---|---|
| `bro` | the newest log of the continued chain from which the conversation takes a step (§3.3: a log's `system_prompt` step is not one) |
| `claude` | the resumed transcript, with the greatest `from` below its last line carrying a `uuid`: Claude Code appends lines without one even to a session closed before any input |

A lifetime that wrote nothing the history keeps is thereby passed over, however it ended:
a start that failed before its record opened, a session closed before any input, a native log the chain takes nothing from.
A lifetime that was killed in its first turn but left items the history keeps is the baseline, since the model reads what it left.
When the baseline is the lifetime's own entry, as when a Claude session returns to a transcript it wrote earlier in the same lifetime, no notice is given.
The hook tells its own lifetime's entries by the number of entries the runner read before it launched Claude Code.
Without such an entry the lifetime has no baseline:
the file is absent or of another `format`, or the lifetime that wrote the history registered nothing.
A file of this `format` that is not of this shape fails the launch, naming the file.

**Building the notice.**

1. The notice opens with what is true of every resume, and closes with the pointer to the banner:
   `this run continues an earlier one, in a new process`,
   `Jobs, watches and summoned children of the earlier run have ended, and nothing they sent is waiting in your inbox: its earlier batches are gone`,
   `The working directory may have changed since`,
   and last `The mission and the trail are new: call bro::banner for them`.
   The working directory is never compared.
2. With a baseline, each fact that differs from it gets a line under `Changed since then:`,
   and the facts that are equal are named in one sentence after it, `Unchanged: …`;
   when no fact differs, that sentence stands alone as `Unchanged since then: …`:

   | Fact | When it differs | When it is equal |
   |---|---|---|
   | `runtime` | `the runtime was updated` | `the runtime` |
   | `llm` | `llm: <earlier> → <current>` | `the recipe` |
   | `hold` | `hold: <earlier> → <current>` | not named |
   | `summoned`, `talk` | `summoned: <earlier> → <current>`, `talk: <earlier> → <current>` | not named |
   | `credentials` | `credentials: <earlier> → <current>` | `your credentials` |
   | `may_summon`, `permits`, `may_give` | one line per differing row, `<row>: <earlier> → <current>` | `what you may summon` |
   | the texts a session is served, which follow from `runtime`, `hold`, `credentials` and `may_summon` | when any of the four differs: `spell and reference texts you loaded earlier may differ: load one again before you rely on its wording` | when all four are equal: `spell and reference texts` |

   Both lists follow the table's order.
   A change line renders an empty list as `none`, a null as `unset`, and `summoned` as `yes` or `no`.
   A null `runtime` on either side is a difference:
   a materialized bundle cannot be told from an updated one.
3. Without a baseline nothing is compared, and one sentence takes the place of both lists:
   `The runtime, the recipe, your credentials and what you may summon may have changed too: spell and reference texts you loaded earlier may differ; load one again before you rely on its wording`.

For example, a session resumed on the same runtime with nothing changed:

```text
[notice: this run continues an earlier one, in a new process.
Jobs, watches and summoned children of the earlier run have ended, and nothing they sent is waiting in your inbox: its earlier batches are gone.
The working directory may have changed since.
Unchanged since then: the runtime; the recipe; your credentials; what you may summon; spell and reference texts.
The mission and the trail are new: call bro::banner for them.]
```

and one resumed after the installation was re-synced, with `ride resume --grant @eyebro`:

```text
[notice: this run continues an earlier one, in a new process.
Jobs, watches and summoned children of the earlier run have ended, and nothing they sent is waiting in your inbox: its earlier batches are gone.
The working directory may have changed since.
Changed since then:
- the runtime was updated
- may_summon: none → @eyebro for *
- spell and reference texts you loaded earlier may differ: load one again before you rely on its wording
Unchanged: the recipe; your credentials.
The mission and the trail are new: call bro::banner for them.]
```

The baseline in three launches of one native session, A on runtime R, then B on an updated runtime S, then C:

| What B did before it ended | The history C continues | C's baseline | C on R is told | C on S is told |
|---|---|---|---|---|
| failed before its run log opened | A's log | A | the runtime is unchanged | the runtime was updated |
| opened its log and was closed before any input | B's log, which gives the conversation no step, then A's | A | the runtime is unchanged | the runtime was updated |
| read its notice, loaded a spell, and was killed before its first turn ended | B's log through the spell's result, then A's | B | the runtime was updated | the runtime is unchanged |

**Delivering the notice.**
The harness builds the text with the one function core gives both harnesses, at the point where it knows the record the lifetime continues, and puts it ahead of the lifetime's first input:

| Harness | Built by | Carrier | In the record |
|---|---|---|---|
| `bro` | the session runner, which resolves the chain and its fork step as the run will (§3.3) | `--resume-notice` (§3.4): the run delivers the text as a user-role input ahead of its first exchange | a `notification` step |
| `claude` | the `SessionStart` hook, on a resume | the hook's additional context | an `attachment` line of type `hook_additional_context`, ahead of the next user line |

The notice starts no turn of its own:
on either harness the model reads it with the first input that follows.
Both records are among the first rows of the lifetime's trail, so a conversation view shows where a lifetime began.
An in-process `bro chat --fork` or `bro run --fork` gives no notice and registers no launch facts: it is no session.
A lifetime whose history was written from a trail opens with a notice of its own wording (§6.5).

## 4. Trails: one per stretch

### 4.1 The edge and its kind

Every trail records one stretch (§2).
A stretch that continues a conversation gets a trail whose edge names where the conversation's last item is recorded, with one of three kinds:

| `kind` | The trail records | Set when |
|---|---|---|
| `resume` | the same conversation's next lifetime, continued from the session's own record | the history's last item is held by a trail a lifetime of this session wrote |
| `trail` | a conversation continued from history read out of the store | the history's last item is held by a restored trail (§6.4) |
| `branch` | a new conversation copied from another inside the harness | a new Claude transcript copies a known record, as `/branch` and `--fork-session` make one |

A copy is a `branch` whichever trail holds its history.
A trail with no history, or whose history no trail holds, is a root.
Nothing reopens a trail:
once the recorder that started it has ended it, it is final.

### 4.2 The recording map

The map is `<session dir>/recording-map.json`, among the session's records and reachable from inside the session like the trail pointer beside it.
It is replaced atomically, and one process writes it at a time:
the recorder during a lifetime, and `ride` before the first lifetime of a workspace a trail resume creates (§6.4), both under the workspace's session lock.

```json
{
  "format": 1,
  "records": {
    "5a0c1f0e-…": {
      "trails": [
        {"id": "01m7k0a…", "spans": [[0, 212]], "restored": false, "ended": true, "forked_from": null},
        {"id": "01m7q3c…", "spans": [[212, null]], "restored": false, "ended": false,
         "forked_from": {"trail_id": "01m7k0a…", "step_id": 211, "kind": "resume"}}
      ]
    }
  }
}
```

1. `records` is keyed by record id.
   Each element of a record's `trails` is one trail's **entry**, and the entries are in the order the trails were started.
2. `spans` are half-open `[start, end)` ranges of the record's items, in increasing order;
   no item lies in two spans of one record.
   Only the last span of a record's last trail may be open, with `end` null: it takes every later item.
3. The item at position p of a trail's spans, read in order, is that trail's step p.
4. `restored` marks a restored trail.
   Its `id` is the id the store holds that trail under, 1 to 64 characters of `[0-9A-Za-z-]`:
   a trail recorded before `lulid`s keeps the id it was given.
   Every other entry's `id` is a `lulid`, which the recorder minted (§4.6).
5. `ended` says a recorder ended the trail.
6. `forked_from` is the edge the trail was started with, or null for a root.
   The map spells the edge's step `step_id`.
7. A missing file is an empty map.
   A file that is not of this shape ends the recording as a refusal (§4.8).

Restored entries are written by a trail resume alone, into the map of the workspace it creates (§6.4).
Until it is built, the map's reader accepts their shape, though it requires a `lulid` of every entry, and a recorder refuses a map that carries one.
That reader also accepts a top-level `restoring` list, which nothing writes and trail resume removes from the map's shape.
With trail resume a recorder reads restored entries (§4.3 to §4.5),
and the runner of a Claude lifetime reads the map as well (§6.5).

A native run log has one trail, whose one span starts at step 0.
A Claude transcript has one trail per stretch.

### 4.3 What the store holds

The map stores no progress.
How far a trail got is the count of its rows in the store the recorder writes to, its **extent**,
which the recorder reads with the `write` permission alone:
an append of no records at an offset is answered with the extent when the offset equals it, and refused with the actual extent otherwise;
a trail the store does not hold is answered as not found.
Every statement below is about that store, whichever store an earlier lifetime or a restore used.

- **Held.**
  An item at position p of a trail's spans is held when p is below that trail's extent.
- **Verified.**
  Before the recorder relies on a trail an earlier lifetime of the session wrote, to fork from it or to complete it,
  it sends the trail's last held item again as an append at the offset before the extent,
  and requires the store's duplicate answer, which the store gives only when the row it holds has the digest of that item's text.
  A restored trail is another session's:
  the recorder never appends to it, and reads its extent alone.
- **Settling a record's entries.**
  Before the recorder relies on a record the map knows, it settles the record's last entry, and the one before it whenever it removes one, until an entry stands or none is left:
  the entry of a restored trail stands when the store holds that trail and its extent is at least the number of items the entry's spans hold, the sum of their lengths
  — a restored trail whose spans are `[[212, 300]]` must hold 88 rows, not 300;
  when it does not, the session records to a store its history was not read from, and every entry of the record is removed;
  an entry whose trail the store does not hold was never started, and is removed;
  an entry whose trail holds no row is removed too, leaving an empty trail the store reads as unreported;
  the recorder logs either as dropped;
  an entry that verifies stands;
  an entry that does not verify, or whose extent exceeds the items its spans can name, means the record is no longer what was recorded:
  every entry of the record is removed, and the recorder logs the trails it gave up.
  A record left without entries is one the map does not know.

### 4.4 Starting a trail on Claude

The recorder follows one record at a time.
It starts with the most recently modified transcript among those modified since it started, and "Switching and ending" below says when it moves.
When it follows a record, it settles the record's entries and then starts a trail that takes **every item of the record no trail holds, from the first such item on**.
What the session wrote of a conversation is the record's lines carrying a `uuid`:
Claude Code also writes bookkeeping lines without one (`cost-state`, `last-prompt`, `mode`), and writes some to the transcript it leaves just after it starts writing the one it enters.
Every wait below is therefore for a `uuid` line.

**A record the map knows.**
The trail's spans are `[[first, null]]`, `first` being the item after the last held one,
and the open span of the record's last trail is closed there.
Its edge names the record's last trail and that trail's last held step, with kind `resume`, or `trail` when that trail is restored.
A restored trail's last held step is the last its spans name, whatever rows the trail holds beyond them.
The recorder waits while the record holds no `uuid` line from `first` on.
So when the previous lifetime's recorder fell behind, the lines it missed are the new trail's first rows.

**A record the map does not know.**
The recorder looks for the record it copies, its **origin**, among the records the map knows whose files exist:
the one a `forkedFrom.sessionId` on the record's first `uuid`-carrying line names,
and otherwise the one whose file carries that line's `uuid`, the one sharing the longest run of the record's leading `uuid` lines when several do.

- Without an origin, the trail is a root with the spans `[[0, null]]`.
  The recorder waits until the record carries a `uuid` line.
- With an origin, the recorder waits until the record carries a `uuid` line the origin's file lacks, its first own record;
  until then the copy may still be being written.
  Let `c` be the record's first `uuid` line and `m` that first own one.
  A copied line, one in `[c, m)` whose `uuid` the origin carries, is held when the origin's line with that `uuid` is held,
  through the origin's own origin where the origin copied it in turn.
  With `a` the last held copied line, the trail's spans are `[[0, c], [a + 1, null]]`, without the first when `c` is 0,
  and its edge names the trail and step holding that line's original, with kind `branch`.
  When no copied line is held, the trail is a root with the spans `[[0, null]]`.

The origin's line for a `uuid` is found by reading the origin's file,
and "through the origin's own origin" is the same lookup in the record that has the trail the edge of the origin's first trail names.

**Switching and ending.**
The recorder moves to another record once that record has a trail to start by the waits above
and holds a line whose `timestamp` is newer than any `uuid` line of the record it follows,
a copied line keeping its original's,
and once the followed record is quiet or Claude Code has exited.
It switches by records and not by file times,
since a bookkeeping line can leave the record the session left the most recently modified.
Before it moves, it records what the followed record is owed:
a pending start, its new lines, or the end of a trail it shrank below.
It then ends the trail it was writing, with `ok`, or with `raised` when the recorded lines end in a `raise` call,
marks it `ended`, and clears the pointer;
the record it turns to is followed by the rules above, a record it recorded earlier in the same lifetime included.
Lines without a `uuid` that the recorder had not read when it moved away from a record, or that a lifetime wrote without any `uuid` line, open that record's next trail.
A transcript that shrank below what its trail holds ends that trail, and its entries are removed.
At shutdown the recorder makes its final pass and ends the trail it is writing.

For example, on the pinned Claude Code (§15):

| The user | Claude Code writes | The recorder starts |
|---|---|---|
| runs `ride resume` | appends to transcript `A` | a trail for `A`'s new lines, edge `{A's last trail, its last step, resume}` |
| types `/clear` | a new transcript `B`, sharing no record with `A` | a root for `B` |
| types `/resume` and picks `A` | appends to `A` | another trail for `A`, edge `{A's last trail, its last step, resume}` |
| types `/branch` | a new transcript `C` whose head copies `A`'s records, each carrying `forkedFrom` | a trail for `C`'s own lines, edge `{the trail holding A's last copied line, that step, branch}` |

### 4.5 Starting a trail on native

The recorder follows the session run's log `L`.
When it reads `L`'s `open`:

1. Without a `forked_from`, `L`'s trail is a root.
2. With one, the recorder first makes sure the continued log `P` is recorded, then starts `L`'s trail with the edge `{P's trail, forked_from.step, kind}`,
   kind `trail` when `P`'s trail is restored and `resume` otherwise.

Making sure `P` is recorded:

- `P`'s entry is restored and stands (§4.3): nothing to do.
- `P` has an entry an earlier lifetime wrote, which settles (§4.3):
  the recorder appends `P`'s steps from the trail's extent on, in the batches and with the tool lists of a live recording,
  and, when `P` holds an `end` entry and the trail is not marked `ended`, ends the trail with it and marks it.
- `P` has no entry, or its entry was removed:
  the recorder first makes sure of the log `P` itself continues, if it continues one, so that logs are recorded oldest first,
  then starts a trail for `P`, records it whole, and ends it from `P`'s `end` entry when `P` holds one.
  That trail carries what `P`'s `open` says, the bro, version, recipe, `interactive`, `surface` and hold, and the session's `location`;
  it carries no `git`, no launch line and no `summoned_by`, which were its own lifetime's facts and are not in the log.
  Its edge follows the same rules.

Every step of `L` is then recorded, step n of the log as step n of its trail, and `L`'s trail is ended from `L`'s `end` entry and marked.

A step is recorded as its line, unchanged: the row's record is the step line's text.
The trail declares its record once, in its header:
the format `bro`, the log's `open.format` as the version, and the run id (`bro/reference/trails.md`).
A log's other entries are not rows:
`open` gives the start its `run` members, a `tools` entry travels as a tool list attached to the append of the first step that names it, and `end` ends the trail.

In §3.3's example, with a store that was down while `01m7b` ran:
the recorder of `01m7c` finds `01m7b`'s trail holding steps 0 to 3, appends steps 4 to 14, leaves it unended since `01m7b` has no `end`,
and starts `01m7c`'s trail with the edge `{01m7b's trail, 13, resume}`.
Steps 4 to 14 keep their own times, since a row is the step line, which carries its own `at`.

### 4.6 Trail ids the recorder names

The recorder mints each trail's id, a `lulid`, writes the trail's entry to the map, and only then sends the start request, which carries the id (§5.1).
A start whose reply was lost is sent again on the next pass with the same id and answered with the trail it already started,
so a lost reply strands no empty trail, on either harness.

### 4.7 Pointer, trail mark and health

- The recorder publishes the trail pointer when a trail's start is answered.
  The pointer is what summon control reads for `summoned_by` and what the banner shows; a resume does not read it.
- The native session runner removes the pointer before it starts the recorder, and does not put it back when the run never opens.
- The trail mark and the recording health file are what `bro/reference/ride.md` describes.

### 4.8 Failures

- A store error fails the pass, and the next pass attempts again what is owed: a probe, a completion, a start, an append.
  The session's run is never held up: it reads and writes local records alone.
- A refusal no later attempt can change ends the recording:
  an invalid request, a denied permission, a collision on a trail id (§5.1), a run log that breaks its rules, a map that is not of §4.2's shape.
- A trail the recorder gave up while settling (§4.3) is logged with its id and left as it is.

## 5. The store

The trail store is the one #1375 built (`bro/reference/trails.md`);
its specification is `design/1375-trails-record-scheme.md` on the branch `design/1375-trails-record-scheme`.
This section states what this design relies on, in that store's terms.

### 5.1 `start_trail`

A start request is `{id, record, forked_from?, summoned_by?, run}` (`TrailsStore.start_trail`):

- `id` — the id the recorder minted (§4.6), a `lulid`.

  | The id | The store |
  |---|---|
  | is free | creates the trail and answers `{id, started_at, extent: 0, created: true}` |
  | holds a trail whose declared members, `record`, `forked_from`, `summoned_by` and `run`, are the request's | creates nothing and answers that trail, with its extent and `created: false` |
  | holds any other trail | refuses the request as a collision, which ends the recording (§4.8) |

  A start whose reply was lost is therefore sent again and answered with the trail it started.
- `forked_from` — the edge, `{trail_id, step, kind}`, absent on a root.
  `kind` is one of `resume`, `trail` and `branch` (§4.1), and the store requires it.
  The store does not check the trail an edge names, which may live in another store.

Landing 1 brought this contract to the store of the time as an optional `id`, kept with a digest of the request, and an optional `kind`.
#1375 carried both over and made them required;
it decides a repeated start by the stored trail's declared members, so it keeps no digest.

### 5.2 What the store's move left out

Landings 1 and 2 left the earlier store its lineage machinery, since a recorder older than landing 2 depended on it:
the start request's `lineage` evidence and its verdict, the resolver, attach, the lineage indexes and the folded `lineage_head`.
#1375 built none of it.
It survives only in the earlier store's own code, `bro/trails/legacy/` and the trail formats that serve it,
behind the `/v1` adapter that answers installations not yet re-synced,
and is retired with that adapter (`bro/trails/AGENTS.md`, "Dual-store transition").

### 5.3 Readers

Chain walks (`bro.trails.lineage.fork_ancestors`), the `forked_from` list selector and the refusal to delete a trail that has forks read the edge.
`rewind tree` shows each edge's kind beside its step, and `rewind show --chain` names the kind at each boundary between the trails of a chain.
A trail resume reads a history through the same contract (§6.3):
a header with `get_trail`, its rows with `get_rows`, and a tool list with `get_tool`.

## 6. Trail resume

A trail resume continues a recorded conversation from its trail, in a workspace it creates for the purpose.
The host writes the harness's local record from the trail's rows, which are that record's lines, and the session is then resumed as any other (§3).
Sections 3 to 5 already carry what it needs of them:
the edge kind `trail`, and restored entries in the map.

### 6.1 The command

`ride along` and `ride solo` take `--from-trail TRAIL_ID` and `--at STEP`:

```text
ride along --from-trail 01m7k0a… --repo git@github.com:me/project.git --into fix-branch dev
ride solo  --from-trail 01m7k0a… --at 41 -w follow-up dev 'why did you drop the retry?'
```

- The history is the named trail's conversation through `STEP`, a step of that trail, or through its last row without `--at`.
  `--at` requires `--from-trail`.
  The session continues that history as any resume continues a record:
  the bro harness at its latest consistent step (§3.3), and Claude Code by its own loading of the transcript.
- The named trail gives the launch two defaults:
  - without `--harness`, the launch runs the harness the trail declares, `run.harness`;
  - without `--llm`, the launch runs the recipe the trail declares, `run.recipe`, with the source `trail <id>`.
    It is checked for admission and for the harness's support, as `ride resume` checks a recorded recipe (`bro/reference/ride.md`, "Lifecycle verbs").

  `--harness` and `--llm` replace them, within what §6.2 admits.
- The launch creates its workspace and never starts in one that exists:
  `-w NAME` names the new workspace, and a `NAME` a workspace already holds is refused (§6.2).
  The session spec and the record a workspace holds are then never two launches' (§6.4).
- It is an ordinary start in every other respect:
  the tree and its attachments, the hold, the credentials and the authority resolve as for any `ride along` or `ride solo`,
  and the trail contributes nothing else.
  A trail is data a session wrote into a shared store, so it decides neither what a launch may do nor which credentials it holds.
- `--from-trail` is refused with `--summoned`.
  `ride resume` takes neither flag.
- The launch line the session runs under (`RIDE_COMMAND`) carries both flags, so the first trail's header shows them.
  The session spec recorded for `ride resume` carries neither:
  the next `ride resume` of the workspace is a regular one, under the harness and the recipe this launch resolved.

### 6.2 Checks before a workspace exists

The launcher reads the history (§6.3) from the store the `ride` command's host picks name:
`user.creds` and `user.tools.ride.cli.creds`, a command being keyed by its canonical script name (`bro/setup/AGENTS.md`),
or the local store where they select no `trails` credential.
It selects those picks by that name, whichever of `ride`, `ask` and `call` started the launch,
and not by the name its own process runs under, which stays the alias's where the launch already runs from its runtime bundle (§15).
A service needs a token that holds the `read` permission.
It reads the named trail's header first, which resolves the launch's harness and recipe (§6.1), and the rest of the history once the launch's scope is resolved.
With the launch's other preconditions, and before a workspace is created, it refuses the launch when:

1. the store refuses the read, or holds no such trail;
2. the chain is broken or still arriving:
   an edge names a trail the store does not hold, or a step that trail does not hold;
   the chain returns to a trail it has passed;
   or a trail of it is being imported, its header carrying an import mark (`importing`):
   its rows may still be arriving, and until the import is sealed the store answers a recorder's probe of its extent (§4.3) as a collision;
3. `STEP` is not a step the named trail holds, or the named trail holds no row.
   A trail without a row records a lifetime that started and left nothing, and is no conversation to continue:
   where it forks from another, the refusal names the command that continues what it forked from;
4. a trail of the chain declares another harness than the launch's:
   the named trail, where `--harness` names another than it declares, or an earlier trail of its chain;
5. the named trail declares no `run.bro`, or one that is not the launch's bro;
   or, while the launch gives no `--llm`, it declares no `run.recipe`, or one the launch cannot run (§6.1):
   a recipe the installation does not read, a model it does not admit, or a provider the launch's harness does not serve.
   A trail that declares no `run.recipe` is first put to the harness without a recipe (`history_refusal`, §6.4), and for that the launcher reads the whole history at once:
   `--llm` is named as the way out only where the harness can write the history without the member, which the bro harness cannot;
6. the session would record to another store than the one the history was read from, unless it runs with `--no-trails`,
   since the first trail it records forks from a trail of the history.
   Two `trails` configurations name the same store when their backend is the same and its location agrees, whatever token each carries:
   the `base_url` of a service;
   the `host`, `hostaddr`, `port` and `dbname` of a PostgreSQL connection, a connection that names no port being on libpq's default;
   and the root directory of a local store.
   A local store's root is no part of its configuration.
   The launcher's own is the one its environment resolves, and the session's is the one the launch gives it,
   and the two differ where the launcher's environment names a root of its own (`RIDE_TRAILS_ROOT`) and the session is unboxed (§15).
   The check compares configurations, and assumes that one configuration reaches one store from the launcher and from the session.
   It cannot see where that fails:
   a loopback service address, which is another endpoint inside a boxed session,
   or a PostgreSQL connection that some other keyword or a service file redirects.
   The recorder then decides, as for a later lifetime that records to another store after all (§4.3):
   where its store does not hold the restored trails, the first trail it starts is a root and no `trail` edge is recorded (§10),
   and where it reaches no store, the recording fails as with any unreachable store (§4.8);
7. the harness refuses the history (`SessionHarness.history_refusal`, §6.4);
8. `-w` names a workspace that exists (§6.1).

The whole history is read and checked here.
A refused trail resume therefore leaves no workspace behind.
The launch then creates the workspace, and is refused as under check 8 where another launch created that name in between.
From there until the session spec is recorded, the launch fails only where the tree cannot be prepared or a file cannot be written, and removes the workspace.
A launch that fails after the spec is recorded keeps the workspace and the session it holds: §6.4 draws that one line.

Each refusal names what it met:

| Check | Message |
|---|---|
| 1 | `trail <id> not found in <store>`, or `cannot read trail <id> from <store>: the trails token lacks the read permission` |
| 2 | `trail <id> forks from step <n> of trail <parent>, which <store> does not hold`, `… of trail <parent>, which holds <extent> rows`, `the chain of trail <id> returns to trail <other>`, or `trail <id> is being imported into <store>: continue it once the import is sealed` |
| 3 | `trail <id> holds no step <STEP>: it holds <extent> rows`, `trail <id> holds no row: it forks from step <n> of trail <parent>, which --from-trail <parent> --at <n> continues`, or for a root `trail <id> holds no row to continue from` |
| 4 | `trail <id> was recorded by the <recorded> harness: a trail resume runs the harness that recorded the trail, so drop --harness <given>`, or `trail <earlier> in the chain of trail <id> was recorded by the <recorded> harness, not <harness>: a trail resume continues a chain one harness recorded` |
| 5 | `trail <id> declares no run.bro`, `trail <id> was recorded as bro <recorded>, not <given>`, `trail <id> declares no run.recipe: pass --llm`, or `trail <id> declares a recipe this launch cannot run: <reason>; pass --llm` |
| 6 | `trail <id> was read from <store>, and this session would record to <other store>: select the same store or pass --no-trails` |
| 8 | `workspace <name> exists: a trail resume starts in a workspace of its own` |

`<store>` reads `the local store at <root>`, `service <base_url>` or `postgres <host>:<port>/<dbname>`,
the last followed by `hostaddr <address>` where the connection names one,
and `<reason>` is the refusing check's own text.

### 6.3 Reading the history

The history is the named trail's chain (§2), root first:
each trail with its header and its rows through its bound, and the named trail through `STEP`.
The launcher reads it through `TrailsStore` alone (§5.3):
a header with `get_trail`, the rows with `get_rows`, and each tool list a header attaches (`tools`) with `get_tool`.
A trail still being recorded is read as far as its header counted rows when it was read;
a stored row never changes, so the history is one state of each trail.
That holds while no administrator deletes or replaces a trail of the chain between the read of its header and the read of its rows, which are separate requests:
a trail that then holds fewer rows than the history takes of it, through its bound or through `STEP`, fails the launch, naming it,
and one replaced by a trail that holds that many is read as a mix of the two (§10).
Core carries it to the harness as one value (`bro/trails/history.py`):
for each trail of the chain its header, its rows' steps and record texts, and its tool lists by digest.

For example, `--from-trail T3 --at 41`, where `T3` forked from `T2` at step 17 with kind `resume` and `T2` from the root `T1` at step 211 with kind `branch`:
the history is `T1`'s rows 0 to 211, then `T2`'s rows 0 to 17, then `T3`'s rows 0 to 41.

### 6.4 Writing the records

The harness seam (`ride/ride/harness.py`) gains two operations, neither of which writes a file:

| Operation | Called | It answers |
|---|---|---|
| `history_refusal(history, recipe)` | by the launcher, among §6.2's checks | why the harness cannot write the history as its record or continue it under the launch's recipe, or nothing |
| `restored_records(workspace, history)` | by the launcher, under the session lock of the workspace it created | the record files that hold the history, oldest first: for each its path relative to the workspace's records, its lines, and the map entries of its record |

Every trail of a history contributes rows:
an earlier trail through its bound, which it holds (§6.2, check 2), and the named trail by check 3.

The launcher creates the workspace (§6.2) so that it appears under its name with its session lock already held.
It does so under the lock that serializes workspace creation, which it takes first and holds throughout:

- it makes the workspace's directory under another name, one that is no workspace's and that no enumeration of the workspaces takes,
  writes the workspace's own record there, and takes the session lock in it;
- it gives the directory its name where no workspace holds that name,
  and where one does it removes the directory and is refused as under check 8.

From the moment the workspace can be seen it is therefore this launch's, and stays so until the session ends:
no other start can enter it, and no `ride clean`, of this runtime or an earlier one, can claim it, since both go through that session lock.
A launcher that dies before it names the directory leaves it under the other name, with or without its record.
`ride clean` takes the creation lock before it looks for such directories and removes each one it finds:
while it holds that lock no launcher is creating a workspace, so every such directory is one a launcher left.
The launcher then brings the launch's tree and the history into the workspace in this order:

1. It prepares the workspace's tree as the launch resolved it: an attachment's clone at the launch's base (`--into`), which the session spec does not carry.
2. The **restore**, one routine of core (`bro/trails/record/restoring.py`), writes each file `restored_records` answered, creating the directories it lies in.
   It writes every file whole under another name, the file's own followed by `.restoring`, and then gives the files their names, the newest record first.
3. The restore writes the workspace's map, which holds the restored entries and nothing else.
4. The launcher records the session spec `ride resume` replays (§3.1), by replacing the file atomically.

A workspace holds a session once step 4 has happened, and none before it:
`ride resume` refuses a workspace without a session spec, on this runtime and on every earlier one (`no session recorded for <name>; start a new one instead`).
So no `ride resume` continues a restore that did not complete, and the unit needs no marker and no later settling.
And the session spec is recorded only once the tree it names exists at the launch's base,
so a resume of the workspace never pairs the restored conversation with another checkout.

Step 2's order is for the workspace a launcher leaves when it dies there.
What it holds of a record is then the whole record or nothing a harness continues:
a transcript is in place or not, and of a chain of run logs the newest are in place without the older ones,
so that the oldest of them names a log its directory lacks, which every runtime refuses to continue (§3.3).
A shorter chain, which would read as an earlier point of the conversation, is never in place.

- A failure in one of the four steps removes the workspace, which holds nothing else, and fails the launch.
- A launcher that dies before step 4 has happened leaves a workspace that holds no session.
  A trail resume refuses its name like that of any workspace that exists (§6.2, check 8),
  and the operator removes it like any workspace (`ride clean`, with `--force` where it has an attachment, no session having ended in it).
  A start without `--from-trail` that names it with `-w` is an ordinary start in an existing workspace, with that start's own rules (#1546, §10).
- A launch that fails after step 4, as where its container does not start, leaves a workspace that holds the restored session and its tree.
  `ride resume` continues it as a regular resume, whose notice is the trail resume's (§6.5).

No session has run in the workspace when the restore writes into it,
so every directory it writes into is one the launcher created, and no file in it was written by a session.
The restore creates each file anew, never replaces one, and leaves what it creates readable by the user alone, as a native run log is.
The record the session's first lifetime continues is the only one its harness could select:
the workspace holds one transcript, or the restored run logs alone, the last of which is the newest by name (§3.1).

For example, a launcher is killed after it put two of a chain's three run logs in place.
The workspace holds the two newest logs, the third under its other name, no map and no session spec:
`ride resume` refuses it, the same `ride along --from-trail … -w <name>` is refused because the workspace exists,
and once `ride clean` has removed it that command restores the chain from the start.

**Native.**
The bro harness answers one run log per trail of the chain, root first, under `<session dir>/bro/runs/`, each under a fresh run id.
The ids are minted in chain order and sort in it, so the last restored log is the session's continuable log (§3.1).
Each log holds:

- `open` from the trail's header:
  `format` from `record.version`;
  `version`, `bro`, `recipe`, `interactive`, `surface` and `hold` from the `run` members of those names;
  the header's `started_at` as `at`;
  `restored: true`;
  and, for every trail but the root, `forked_from` naming the run log written for its parent and the header's `forked_from.step`;
- a `tools` entry for each tool list an `llm_call` step of the log names, once, ahead of the first step that names its digest and with that step's `at`;
  a tool list the trail attaches and no step through its bound names is left out;
- one step per row through the trail's bound, the row's record as the line, so that step n of the log is step n of the trail;
- no `end` entry.

Each log's map entry is `{"id": <the trail>, "spans": [[0, <steps written>]], "restored": true, "ended": true, "forked_from": <the header's edge in the map's spelling, or null>}`.

`open.restored` marks a log that no run of this workspace wrote.
A run that continues one seeds no server chain (§3.3),
since the provider account that holds the recorded responses need not be this session's,
and its notice is the trail resume's (§6.5).

The bro harness's `history_refusal` first asks whether the history can be written as run logs, and refuses:

- a trail whose `record.format` is not `bro`, or whose `record.version` the run log reader does not read, which is 2 alone, naming both;
- a header without a `run` member `open` requires, `version`, `bro`, `hold` or `recipe`, naming it:
  a trail recorded before #1375 may lack them;
- a row whose record is not one line, since it holds a line feed, naming the trail and the step;
- rows that are not the sequence a run log holds, by the reader's own rules (§3.3),
  as a first row that is no `system_prompt`, naming the trail and the step;
- an `llm_call` row that names a tool list its trail's header does not attach.

Given the launch's recipe, it then asks whether the session's run can continue those logs.
It prepares the continuation as that run will (§3.3), calling no provider:
the chain of the logs, the fork step, the prefix, the wire check, and the wire's own state restored from the prefix.
Whatever that preparation refuses or fails on is the refusal, with the trail and the step at fault where it has one:

- an `llm_call` of the prefix made over another wire than the launch recipe's, naming the recorded wire.
  A call beyond the fork step is not replayed and is not looked at, here as in §3.3;
- a history with no step to continue from, by the rule for the fork step;
- a step the wire cannot read back, as a `tool_result` that names no call.

Two refusals go beyond what a run prepares, since a run continues logs the harness wrote and a history's rows are whatever the store holds.

- **An empty prefix.**
  A history in which every log is bounded at its `system_prompt` step has a fork step, the last log being a continuation, and no step to replay.
  It is refused: it would start a conversation with a recorded prompt and nothing else, and no log of it is one the conversation takes a step from (§6.5).
- **Calls and results that do not pair.**
  The refusal walks the prefix in the order the wire replays it, across the logs, leaving out the calls marked `stopped`, which no wire replays.
  A completed `llm_call` opens the calls its response makes.
  A `tool_result` must name a call that is open, and closes it:
  a result that names none, one already closed or one no call of the prefix made is refused.
  No call may be open when the next `llm_call` begins, nor at the fork step.
  A call a trail's bound leaves open is therefore refused unless the very next steps of the prefix answer it,
  wherever in the chain it lies, with the trail and the step named.

This preparation shows that the history can be handed to the wire and that its calls and results pair up.
Whether the provider accepts the conversation is known only at the first exchange (§6.6).

Asked without a recipe (§6.2, check 5), it answers the first question alone.

**Claude.**
The Claude harness answers one transcript, `<a new session id>.jsonl`, in the projects directory of the workspace's start directory:
the rows' records of every trail of the chain in order, each through its bound, one record per line.
Its map entry lists one restored trail per chain trail, in chain order, each with the span of the lines written from it.
For the example of §6.3:

```json
"8c1d7e44-…": {"trails": [
  {"id": "T1", "spans": [[0, 212]], "restored": true, "ended": true, "forked_from": null},
  {"id": "T2", "spans": [[212, 230]], "restored": true, "ended": true,
   "forked_from": {"trail_id": "T1", "step_id": 211, "kind": "branch"}},
  {"id": "T3", "spans": [[230, 272]], "restored": true, "ended": true,
   "forked_from": {"trail_id": "T2", "step_id": 17, "kind": "resume"}}
]}
```

The Claude harness's `history_refusal` refuses:

- a trail whose `record.format` is not `claude`, or whose `record.version` is not 1, naming both;
- a row whose record is not one line holding a JSON object, naming the trail and the step:
  a record that holds a line feed would shift every later line against the map's spans,
  and the session's own readers of a transcript, the hook, the recorder and the usage publisher, read each line as an object;
- a line that carries a `uuid` (§2) and no `timestamp` the recorder can order, an ISO 8601 time that names its offset, naming the trail and the step:
  the recorder compares those times when the session turns from one transcript to another (§4.4);
- a history that holds no line carrying a `uuid`, which gives Claude Code no conversation to resume.

These are what the session's own readers need of a line, and the three of them share the one test of §2 for a line that carries a `uuid`.
The refusal checks nothing else of the lines, and nothing under the launch's recipe:
what a transcript written from rows resumes as is Claude Code's own reading of it (§6.6).

### 6.5 The start

The launcher starts `do-ride` with `--resume`, which means: continue the workspace's newest record.
The harness's session runner does what it does for a regular resume:
Claude Code is passed `--resume <the new session id>`, with the prompt when the launch has one, in print mode for `ride solo`;
the bro harness runs `bro chat --fork` or `bro run --fork` over the session's continuable log, which is the last restored one, with the prompt.
The first trail the recorder starts for the restored record has the kind `trail`:
§4.4's and §4.5's rules find the history's last item held by a restored trail.
On the bro harness that is the session's first trail.
On Claude it is the first stretch the session adds to the restored transcript:
a session that turns to another transcript before it adds a line there starts its trails by §4.4's rules for that transcript,
a root after `/clear` and a `branch` for a copy, and a session that adds no line starts none.
The run decides its prompt by §3.3's rule like any continuation:
it keeps the recorded prompt when the launch's session part is the recorded one, and composes it for the launch otherwise.

**What a lifetime takes as restored.**
A native lifetime reads it off its logs:
a restored log carries `open.restored` (§6.4), which nothing rewrites.
A transcript is Claude Code's and carries no such mark, so a Claude lifetime reads it off the map:
a transcript's restored lines (§2) are those the map lists in a restored trail's spans.
The Claude runner reads the map for them once, before it starts the recorder,
and hands them to the `SessionStart` hook and to the usage publisher (§6.7), neither of which reads the map.
A recorder may remove restored entries while the lifetime runs (§4.3), and what the lifetime takes as restored does not follow:
neither the notice nor the usage file depends on which of the three processes came first.
A map that is not of §4.2's shape fails the start of a Claude lifetime, naming the file.

**The notice.**
A lifetime's notice is the trail resume's when the last item of the history it continues belongs to a restored record:

| Harness | The history's last item is restored when |
|---|---|
| `bro` | the newest log of the continued chain from which the conversation takes a step (§3.5) carries `open.restored` |
| `claude` | the resumed transcript's last line carrying a `uuid` is one of its restored lines |

That holds for a later lifetime too, when the lifetimes between wrote nothing the history keeps.
The notice compares nothing:
no lifetime of this workspace wrote the history, and a trail declares no launch facts (§1).
It reads:

```text
[notice: this run continues a conversation recorded by another session, in a new process.
Jobs, watches and summoned children of that session are not this run's, and nothing they sent is waiting in your inbox.
The working directory is this run's own and may hold none of that session's files.
The runtime, the recipe, your credentials and what you may summon may differ from that session's: spell and reference texts you loaded earlier may differ; load one again before you rely on its wording.
The mission, the trail and the other session facts are this run's own: call bro::banner for them.]
```

It is delivered as any resume notice is (§3.5), and the lifetime registers its launch facts as any lifetime does.

Nothing else differs from a regular resume, and every later lifetime of the workspace is one.

### 6.6 Limits

- A trail is continued on the harness that recorded it, and on the bro harness over the wire its calls were recorded in:
  a Claude trail cannot continue under the bro harness, nor the reverse, nor an OpenAI conversation on DeepSeek.
- What Claude Code keeps beside a transcript does not come back: subagent transcripts, the files holding oversized tool results, and file checkpoints.
- The tree is the launch's: the trail restores no file, and uncommitted work of the recorded session is in no trail.
  The workspace is always a new one, so the files of a workspace that exists are not carried either (§6.1, #1546).
- A native trail cannot be restored when its header lacks a member its run log's `open` requires,
  or when its rows are not the sequence a run log holds, as those of the trails recorded in June and July 2026 that open with a user input.
- The whole history is sent to the provider again on the first exchange, at the launch model's price and within its context window.
  The checks before a workspace exists show that it can be sent (§6.4), not that the provider takes it:
  a refusal of the conversation itself arrives with that exchange, in a session that already runs.
- A transcript written from rows is what Claude Code makes of it.
  In particular a trail whose session rewound holds both branches (§10):
  Claude Code continues the branch of the last line written, so an `--at` inside the abandoned part continues that part.

### 6.7 The usage file

A Claude session's usage file counts what the session itself spent.
The usage publisher (`harnesses/claude/harness/bro/claude/usage_publisher.py`) counts no restored line (§6.5),
and no line of another transcript that carries the `uuid` of one:
a transcript `/branch` wrote opens with copies of the lines it continues, each keeping its original's `uuid` (§15).
Commit footers after a trail resume therefore do not credit the session with the recorded conversation's tokens.
The native usage file counts per process and needs nothing.

## 7. What changes for users

Since landings 1 and 2:

| Situation | Before | Since |
|---|---|---|
| `ride resume` of a native session with default credentials | fails: `403 trails token 'sessions' may not read` | resumes; no trail is read |
| `ride resume` of a native session that ran with `--no-trails` | refused: no trail pointer | resumes |
| `ride resume` of a native session while the store is down | fails | resumes, and its trails catch up once the store is back |
| what a resumed session's model knows of the resume | nothing: its history still states the earlier lifetime's facts | a resume notice ahead of its first input (§3.5) |
| a resumed native session's system prompt | the earlier run's, unless the hold differs | the earlier run's, unless its session part differs (§3.3) |
| a resumed Claude session's trail | the transcript's trail, reopened | a new trail, edge kind `resume` |
| a resumed native session's trail | a new trail forked from the pointer's trail, its history read from the store | a new trail, edge kind `resume`, forked from the trail of the run log it continues |
| steps the previous lifetime's recorder did not record | Claude: appended to the reopened trail; native: missing from the resumed conversation | Claude: the new trail's first rows; native: appended to the previous run log's trail |
| Claude's `/branch` | a fork the store's resolver decides | a fork of kind `branch` the recorder decides |
| returning to an earlier transcript with `/resume` inside one Claude lifetime | not recorded during that lifetime | recorded as a further trail |
| `bro chat <bro> --fork <trail>` | forks a trail read from the store | gone: `--fork` takes a run log |
| `bro chat <bro> --fork` with no value | the bro's newest trail recorded as a conversation | the bro's newest run log, whatever surface wrote it |
| continuing a conversation from its trail | native alone, in-process on the host | not possible until trail resume is built (below) |
| `ride resume` of a native workspace from before landing 2 | resumes through its trail, given the read permission | refused (§8) |
| a start whose reply is lost | Claude converges on the trail; native strands an empty one | neither strands one |
| `rewind tree` | forks | forks with their kinds |
| the store operation that creates a trail | `blaze` | `start` |

With trail resume:

| Situation | Before it | After |
|---|---|---|
| continuing a conversation whose workspace is gone, or on another host | not possible | `ride along` or `ride solo` with `--from-trail`, on the harness that recorded the trail |
| starting a new session from an earlier step of a recorded conversation | not possible outside the session that holds it | `--from-trail <trail> --at <step>`, in a workspace of its own |
| a one-shot continuation | none | `ride solo --from-trail`, and `bro run --fork` in-process |

## 8. Existing workspaces

Existing sessions and workspaces are not kept working:
no code recognises or migrates an earlier format of a session's records, and no route is added to continue one.
The trails they recorded stay in the store, readable as before.

- **Native.**
  A workspace whose records predate format 2 (§3.1) is refused by `ride resume`:
  `cannot resume bro harness workspace '<name>': its session records predate run log format 2`.
  One that never wrote a run log is refused as holding none (§3.1).
  Format-1 logs stay on disk, unread.
  A trail resume continues such a workspace's conversation from its trail in the hosted store, where that trail restores (§6.6);
  nothing reads a trail it recorded to a local store of that time.
- **Claude.**
  A workspace resumes as before.
  Its transcript is a record the map does not know, so the first lifetime that writes to it records it from its first line into a new root (§4.4).
  The lines earlier lifetimes recorded are then stored twice, in the old trail and in the new root, with no edge between them,
  and the new root's usage counts them again.
- The refusal `ride resume` gives for a session record that predates resolved recipes no longer names `bro chat <bro> --fork <trail>`:
  it says to start a new session.

## 9. Landings and rollout

| Part | Carries | State |
|---|---|---|
| Landing 1 — the store accepts | the rename of `blaze` to `start`, a start under a given id, and `forked_from.kind`, in the store of the time | merged, and its server deployed |
| Landing 2 — local resume | run log format 2, `--fork` over run logs, the native session runner and `session_exists` (§3), the prompt rule and the resume notice (§3.3, §3.5), the map and both recorders (§4), §8's refusals | merged |
| Follow-up #1407 | one trail for a return to an earlier transcript, and the settling log (§4.3, §4.4) | merged |
| The store's move — #1375 | the record scheme on PostgreSQL, without §5.2 | done |
| Trail resume | `--from-trail` and `--at` with their defaults and checks, the workspace a trail resume creates, the history value, both harnesses' `history_refusal` and `restored_records`, the restore, restored entries in both recorders, the trail resume's notice, the usage file's count, `bro run --fork` and the check of a continued log's new name (§3.4, §6) | to build |

Trail resume changes no store and no wire.
Its rollout is a re-sync of each installation, and nothing is deployed.

**Mixed versions.**

- The launcher and the `do-ride` of one launch come from one runtime bundle (`bro/reference/ride.md`, "The launcher↔session contract"),
  so the runtime that restores a history also runs the session's first lifetime.
- A later lifetime of a workspace a trail resume created runs a runtime from before trail resume only where the installation was rolled back
  and the workspace's session spec names no runtime bundle:
  that spec was recorded by a runtime that knows trail resume, and a bundle it names is re-entered whatever the installation runs (§15).
  What the earlier runtime does there depends on what the workspace holds by then:

  | Where | A runtime from before trail resume |
  |---|---|
  | the map lists a restored entry, as it does until a recorder gives the record up (§4.3) | records no trail, since its recorder refuses the map |
  | the last item of the history it continues is a restored one (§6.5) | gives the regular notice without a baseline; a native run that continues the restored log itself may seed a server chain from it, whose first exchange fails where the provider account is another |
  | a lifetime of the workspace has added to that history | gives the regular notice against that lifetime's launch facts, and a native run continues that lifetime's log, whose stored response is the session's own |
  | a Claude transcript holds restored lines | counts them in the usage file |

  Back on a runtime that knows trail resume, a lifetime records what the earlier one left unrecorded in the records it continues or writes to,
  as after any recording that fell behind (§4.4, §4.5).
  A Claude transcript the session does not return to is not recorded after the fact.
- A restore that died left a workspace without a session spec (§6.4), which a runtime from before trail resume refuses to resume, as this one does.
  Nothing more is promised of such a workspace.
  A start that names it with `-w` and no `--from-trail` is an ordinary start in an existing workspace on either runtime, under that start's own rules (#1546):
  it records its spec before its session exists, so one that fails there leaves that spec over what the restore left (§10).
- A trail a trail resume starts is an ordinary trail to every reader, and its kind `trail` has been served since landing 1.

**Rollback.**
An installation rolls back by re-syncing to the commit before trail resume.
Its `ride` then knows no `--from-trail`, and a workspace a trail resume created resumes as the table above says.

## 10. Known approximations

- After a recording that fell behind, a Claude trail's first rows were written by the lifetime before it (§4.4), so that trail's usage includes theirs.
- A native trail recorded for a log no trail held (§4.5) carries the session's `location` and none of that lifetime's `git`, launch line or `summoned_by`, and its times are the recorder's.
- While the recorder completes or records earlier logs (§4.5), the session run's trail is not started:
  the pointer is absent and a summon carries no `summoned_by`, as before any trail starts.
- A lifetime that writes nothing to its record starts no trail, so lines an earlier recorder missed stay unrecorded until a later lifetime writes.
- A trail given up while settling (§4.3) and an empty trail whose entry was removed stay in the store, unended, read as unreported.
- A recorder that dies mid-lifetime stops the recording until the next lifetime (#1189).
- Verification checks a trail's last row alone; a record changed before that row and unchanged at it goes unnoticed.
- A server-chained wire's stored response can have expired when a conversation is continued much later;
  the first exchange then fails.
- A continued native run keeps the persona part of the prompt it started with (§3.3):
  policy text a newer runtime ships reaches it only when its session part differs too.
  The notice tells it that the runtime was updated.
- The notice compares launch facts alone (§3.5).
  The working directory, whatever lies behind a tool, and a credential whose material changed under the same stored name are never compared,
  and the first resume after landing 2 compares nothing.
- The launch facts hold a lifetime's initial authority.
  A grant an operator made during the earlier lifetime with `ride override` is therefore named as a change at the next resume, though the model saw it happen.
- A run log forked in place inside a session's directory, with `bro chat --fork <a session's log>` from the host, becomes that session's newest record:
  the next `ride resume` continues it.
- A Claude session that rewinds stays in its transcript:
  Claude Code keeps the abandoned lines and appends the new exchange, whose first line names an earlier line as its parent (§15).
  The recorder records lines in the order they were written, so the trail holds both branches,
  and `rewind show` renders them one after the other, until #1541 records a rewind as a fork.
- A trail resume's notice compares nothing (§6.5), until a trail declares its lifetime's launch facts (#1542).
- When a recorder gives up a record's restored entries, because the session records to another store than its history was read from (§4.3),
  the record is recorded whole as the session's own, so its trail's usage counts the restored lines.
  The lifetime in which that happens still takes them as restored (§6.5).
  From the next lifetime on the map lists them no more:
  a Claude usage file (§6.7) counts them, and a Claude lifetime that would have been given the trail resume's notice is given the regular one without a baseline.
- A restored record keeps what its lines say of the session that wrote them:
  a run log's steps their recorded times, and a transcript's lines that session's id, working directory and Claude Code release.
- A history is read as one state of each trail only while no administrator deletes or replaces a trail of its chain meanwhile (§6.3):
  a replacement that holds the rows the history takes of the trail is read as a mix of the two.
  A restored trail an administrator later replaces by import answers a recorder's probe of its extent as a collision until the import is sealed, which ends that lifetime's recording (§4.8).
- A launcher that dies while it brings a history into the workspace it created leaves that workspace behind without a session (§6.4), for the operator to remove.
  Until then an ordinary start can name it with `-w`.
  Such a start records its session spec before its session exists (#1546):
  where it fails after that, `ride resume` finds that spec over what the restore left,
  which is a chain it refuses or a whole restored record it continues under that other launch's spec (§6.4).
- Check 6 of §6.2 compares `trails` configurations, not the endpoints they reach.
  Where one configuration reaches another store from inside the session, the recorder finds the restored trails missing and records the restored record whole as a root, with no `trail` edge (§4.3).

## 11. Implementation mapping

Landings 1 and 2 and #1407 are in the tree.
What remains is trail resume:

- `ride/ride/cli.py`, `session.py`, `do_ride.py` — the two flags on the mode verbs, the header read that resolves the harness and the recipe, §6.2's checks,
  the restore ahead of the recorded session spec, the removal of a workspace whose restore failed, and `--resume` on the `do-ride` command of a trail resume.
- `ride/ride/workspace/model.py`, `clean.py` — a workspace created under another name with its session lock held and then given its name, only where none holds that name,
  and the removal, under the creation lock, of such a directory a dead launcher left (§6.1, §6.4).
- `ride/ride/harness.py` — `history_refusal` and `restored_records` on `SessionHarness`.
- `bro/trails/history.py` (new) — the history value, and its read through `TrailsStore`.
- `bro/trails/store.py` — whether two `trails` configurations name one store, and how a refusal names a store (§6.2).
- `bro/trails/record/recording_map.py`, `settling.py` — restored entries read and settled (§4.2, §4.3), and the `restoring` list gone from the map's shape.
- `bro/trails/record/restoring.py` (new) — what a harness answers for a restored record, and the restore (§6.4).
- `harnesses/native/harness/bro/native/harness.py`, `run_log.py`, `fork.py` — the bro harness's two operations, `open.restored`, no server chain from a restored log,
  the notice of a restored history, and the check of a continued log's new name (§3.4).
- `harnesses/native/harness/bro/native/launch/run.py`, `runner.py` — `bro run --fork` and its `--resume-notice`.
- `harnesses/native/harness/bro/native/trail_recorder.py` — a predecessor whose entry is restored: never appended to, and the kind `trail` (§4.5).
- `harnesses/claude/harness/bro/claude/harness.py` — the Claude harness's two operations.
- `harnesses/claude/harness/bro/claude/trail_recorder.py` — the kind `trail` after a restored trail, which is never appended to (§4.3, §4.4).
- `harnesses/claude/harness/bro/claude/runner.py` — the one read of the map for the restored lines, ahead of the recorder (§6.5).
- `harnesses/claude/harness/bro/claude/session_start.py` — the notice of a restored history, told from the restored lines the runner hands it,
  and the recorder's test of a line that carries a `uuid` in place of its own (§2).
- `harnesses/claude/harness/bro/claude/usage_publisher.py` — no count of a restored line or of a copy of one (§6.7).
- `bro/workspace/launch_facts.py` — the trail resume's notice text.

Documentation, with trail resume:
`bro/reference/ride.md` (the mode verbs' flags, "Lifecycle verbs", "Harness seam", "Workspaces", "The session executable", "Session recording"),
`harnesses/native/harness/bro/native/reference.md` ("The session runner", "Recording and usage", "Resume", "In-process surfaces"),
`harnesses/claude/harness/bro/claude/reference.md` ("The session runner", "Claude state", "Session recording"),
`bro/reference/extending.md` for the harness seam,
and the maps of the subsystems it touches
— `bro/trails/AGENTS.md`, `harnesses/native/harness/AGENTS.md`, `harnesses/claude/harness/AGENTS.md`, `ride/AGENTS.md` and `bro/workspace/AGENTS.md`.

## 12. Testing

Landings 1 and 2 and #1407 carry their tests in the tree.
For trail resume:

- **The checks.**
  Each refusal of §6.2 and of §6.4's `history_refusal`, with no workspace created:
  a missing trail and a denied read; a chain broken in each of its three ways, and a trail of it under import;
  a `STEP` past the extent, and a named trail without a row, as a root and as a fork;
  another harness, given with `--harness` and declared by an earlier trail of the chain;
  another bro, a trail without `run.bro`, and a `run.recipe` the launch cannot run, in each of its three ways;
  a trail without `run.recipe` on each harness, refused by the bro harness and answered with `pass --llm` on Claude;
  another store, with and without `--no-trails`, for each pair of backends, and two local stores whose roots differ under `RIDE_TRAILS_ROOT`;
  the history read under `ride.cli`'s picks from a launch started as `ask`, where the alias's own picks name another store;
  a `-w` that names a workspace that exists;
  each refusal of the bro harness, among them a record holding a line feed, a `tool_result` that names no call,
  one that names a call no step of the prefix made, a second result for one call,
  a call left open in a trail before the named one, and a chain whose logs are all bounded at their `system_prompt` step;
  a call on another wire beyond the fork step, which is not refused;
  and on Claude a record that is no single line holding an object, a line whose `uuid` is a string and whose `timestamp` is absent or names no offset,
  a line whose `uuid` member is null, which carries none, and a history without a line that carries one.
- **The defaults.**
  A launch without `--harness` and `--llm` runs the trail's harness and recipe, with the source `trail <id>`;
  `--llm` replaces the recipe; a `--harness` other than the trail's is refused.
- **The history.**
  Over a real `LocalStore`: a chain of three trails read through their bounds; `--at`; a trail still open, read through the extent its header counted.
- **Restoring.**
  A native chain restored into logs the run log reader accepts, with `open.restored` and names in chain order;
  a log cut by a bound ahead of a later tool list, carrying only the lists its steps name;
  a Claude chain restored into a transcript whose lines are the rows' records in order;
  the map entries of both, one of them naming a trail whose id is no `lulid`;
  a file that cannot be written, leaving no workspace;
  a restore interrupted before the session spec is recorded, leaving a workspace `ride resume` refuses and a second trail resume refuses by name;
  one interrupted between two run logs, leaving the newest in place and a chain `ride resume` would refuse;
  a `ride clean` and another start that reach the workspaces directory while the workspace is being created, neither of which finds it before its lock is held,
  and a `ride clean` at the moment it gets its name, which finds it active;
  a `ride clean` that arrives while a launcher has made the directory and not yet locked it, which waits for the creation lock and removes nothing of that launcher's;
  a launcher that dies before it writes the record, and one that dies before it names the directory, whose leftovers `ride clean` removes;
  a launch with `--into` at a commit other than the repository's `HEAD` that fails after the session spec is recorded,
  whose `ride resume` runs in the tree at that commit, boxed and unboxed.
- **The start.**
  The first trail's edge and kind on both harnesses, over a real store;
  a restored entry whose trail the store holds short or not at all, given up by the recorder (§4.3);
  a restored trail never appended to, a `/branch` copy of restored lines included;
  a run that continues a restored log seeding no server chain;
  `bro run --fork`, its log's `open.interactive`, and its notice;
  a new run log whose name would not sort after the continued log's, refused;
  on Claude, a session that clears before it adds a line to the restored transcript, whose trail is a root.
- **The notice.**
  The trail resume's text on both harnesses;
  the same text for a later lifetime when the first wrote nothing the history keeps;
  the regular notice once a lifetime of the workspace has;
  the trail resume's text in a Claude lifetime whose recorder gives the restored entries up.
- **The usage file.**
  A Claude usage file after a trail resume counts none of the restored lines,
  nor the copies of them in a transcript `/branch` wrote,
  nor any of them in a lifetime whose recorder gives the restored entries up.
- **End-to-end routes**, each run through `ride` as an operator runs it, on each harness:
  1. a `ride solo` run whose workspace was dropped is asked a follow-up with `ride solo --from-trail`:
     the reply draws on the recorded conversation, and the new trail's edge names the recorded trail with kind `trail`;
  2. `ride along --from-trail --at` continues a conversation from an earlier step in a new workspace, while the session that recorded it still runs;
  3. the next `ride resume` of that workspace is a regular one, with a `resume` edge.
- **Live probes against the pinned Claude Code**, with the repository's other `*_llm_test.py`:
  a transcript written from rows under a new session id, in another working directory, resumes with its history, in print mode and in the TUI;
  one written from a chain's rows, a `/branch` child's among them, resumes with the whole history;
  one whose lines hold a rewind resumes on the branch of its last line.
- A test waits on the signal that establishes the state it needs, never on a sleep.

## 13. Decision record

The owner settled these in the design discussion, from 2026-11-16 to 2026-11-24:

1. A resume uses local data alone and never depends on trails (the task's seed; §3).
2. Every resume forks: a lifetime's stretch is a trail of its own, on both harnesses (§4).
3. The edge carries a `kind`: `resume`, `trail` or `branch` (§4.1).
4. A trail resume writes the local record from the trail on the host and is then a regular resume (§6).
5. A trail resume's tree comes from the launch's own flags (§6.1).
6. Trail resume is designed here and built as a landing of its own (§9).
7. `--from-trail` works in both modes, and `bro run` learns to continue a run log (§3.4, §6.1).
8. `blaze` is renamed `start` (§5.1).
9. The remaining points of the proposal the owner approved on 2026-11-23:
   Claude continues its transcript in place and native writes a run log per lifetime (§3.2, §3.3);
   `--fork` over run logs (§3.4);
   the map (§4.2), the extent as progress and the verification (§4.3);
   completing and recording earlier logs (§4.5);
   trail ids the recorder names (§4.6);
   the pointer (§4.7);
   what the store gains and loses, with no format bump (§5);
   an ordinary start constrained by the trail (§6.1, §6.2);
   no migration (§8);
   the four landings (§9).

The owner settled these in the design review, on 2026-11-24 and 2026-11-25.
Where one differs from the list above, it replaces it:

10. The order of the work (§9):
    landings 1 and 2 on the store of the time;
    then the store's redesign and its move to PostgreSQL, as a task of its own that builds no lineage machinery and whose window is the cut-off for older recorders;
    then trail resume, on the new scheme.
    This replaces the four landings of point 9, whose last had that store shed lineage (§5.2).
11. Existing sessions and workspaces are throwaway, and the trails already stored are the data that matters:
    a native workspace from before landing 2 is refused plainly, and no recovery route or compatibility path is kept for an older session or runtime (§1, §8).
12. A line row's tag is the trail format's own version of a step line and stays 1 (§4.5).
13. A continued native run keeps its recorded prompt unless the session part differs,
    and a resumed lifetime's model is given a resume notice on both harnesses (§3.3, §3.5).
14. The notice compares the runtime, the recipe, the hold, the summoned state, the authority and the credential names,
    and says of the working directory only that it may have changed (§3.5).

The work that followed changed some of these, and the task's design changelog records each change as it happened:

15. #1375 replaced the store of points 8 to 10.
    It kept the start under an id the recorder names and the edge's kind,
    decides a repeated start by the stored trail's declared members instead of a digest,
    and stores a row as the line itself, so point 12's tag is gone (§4.5, §5).
16. The departures of stages #1369, #1373 and #1407 are folded into §3.5, §4.3, §4.4 and §5.1.

The owner settled these on 2026-12-08, when this file was revised for trail resume.
Where one differs from the lists above, it replaces it:

17. Trail resume is built now, on the store #1375 left (§9).
18. A trail resume's harness and recipe default from the trail, and everything else of the launch is the launch's own (§6.1).
    This narrows point 9's ordinary start for those two.
19. A trail is continued on the harness that recorded it, and on the bro harness over the wire its calls were recorded in.
    Continuing one on another harness or provider is not built, and nothing prepares for it (§1, §6.6).
20. A launch shows no outlook on the provider's prompt cache.
21. A trail's declared launch facts (#1542) and a rewind recorded as a fork (#1541) are tasks of their own (§1).

The owner settled these on 2026-12-09, in the review before the stages were planned.
Where one differs from the lists above, it replaces it:

22. A trail resume always creates a workspace of its own and never starts in one that exists:
    `-w` names the new workspace, and no tree is copied from another (§6.1).
    This narrows point 9's ordinary start once more.
    What a new session in an existing workspace does to that workspace's session records is a task of its own (#1546).
23. A named trail that holds no row is refused:
    it records a launch that left nothing, and is no conversation to continue (§6.2).

## 14. Details this file fixes beyond that proposal

Each follows from a decision above.
The owner approved these with the written file on 2026-11-24:

- the map's path and JSON shape (§4.2);
- how a copied Claude record's held lines and edge are found (§4.4);
- a run log continues only a log in its own directory, and the new log is created there (§3.3, §3.4);
- `--fork` without a value picks the bro's newest run log of any surface (§3.4);
- a native trail recorded late carries no `git`, launch line or `summoned_by` (§4.5);
- a start naming an id is retried by `NetworkStore` (§5.1);
- `--from-trail` is refused with `--summoned` (§6.1);
- the wire check before a workspace exists reads the chain's recorded recipes (§6.2);
- a restored native log carries no `end` (§6.4);
- an entry whose trail the store does not hold, or holds empty, is removed alone, the record's earlier entries standing (§4.3);
- a trail resume continues at the latest consistent step of the history `--at` bounds (§6.1);
- a trail that contributes no row is skipped when records are written (§6.4);
- the wording of the refusals (§3.1).

The review added these, which the owner approved with the revised file on 2026-11-25:

- `session_at` on a run log's first step, as how a recorded prompt names its session part (§3.3);
- the launch facts, registered for each record at the item a lifetime begins to write, the baseline as the newest lifetime with an item in the continued history, and the notice's wording (§3.5);
- the notice's carriers: `--resume-notice` on the bro harness and a `SessionStart` hook on Claude (§3.4, §3.5);
- `start_sha256` as what decides a repeated start, and a collision for every other trail under a named id (§5.1);
- a restored trail is checked against the recorder's own store before a trail forks from it (§4.3);
- a restore is committed by the map's `restoring` list, and settled by the next launch (§4.2, §6.4);
- two `trails` configurations name one store by backend and location (§6.2);
- `bro run --fork` is built with trail resume (§3.4);
- the wording of §8's refusals.

#1375 made two of the details above the store's own:
a repeated start is decided without `start_sha256`, and every start names its id (§5.1).

The revision for trail resume added these, which the owner approved with the revised file on 2026-12-08:

- every refusal a history can cause is found before a workspace is created, the whole history being read first (§6.2, §6.4);
- the wording of §6.2's refusals;
- a PostgreSQL store is told by its connection's `host`, `port` and `dbname`, and a host has one local store (§6.2);
- a trail that declares no `run.bro` is refused, and so is one without `run.recipe` when the launch gives no `--llm` (§6.2);
- a native trail whose header lacks a member `open` requires, or whose rows a run log does not hold, is refused (§6.4);
- the wire check reads the history's own calls, which the launcher holds by then, where the earlier text read the headers' recipes (§6.4);
- a restored native log carries `open.restored`, and a run that continues one seeds no server chain (§3.3, §6.4);
- restored run logs are named after every log their directory holds (§6.4);
- the trail resume's notice: its wording, and how a lifetime tells that its history was restored (§6.5);
- a Claude session's usage file counts from the first line no restored trail holds (§6.7);
- `bro run --fork` writes a one-shot log under a prompt composed for a one-shot run (§3.4).

The review before the stages were planned changed these, which the owner settled on 2026-12-09.
Where one differs from a detail above, it replaces it:

- a harness answers the record files a restore writes and writes none itself, and one routine of core writes them (§6.4);
- the launcher records the session spec last, a workspace holds no session before that,
  and a restore therefore needs no `restoring` list and no settling by a later launch (§4.2, §6.4);
- no trail of a history is skipped when records are written, since each contributes rows (§6.4);
- a restored entry names its trail by whatever id the store holds it under, a `lulid` or not (§4.2);
- a Claude lifetime takes as restored what its runner read from the map before it started the recorder,
  and its usage file counts no restored line and no copy of one (§6.5, §6.7);
- a trail of the chain under an administrative import is refused, and the history read says what it promises while one is replaced (§6.2, §6.3);
- two local stores are one store where their roots are one directory, and a refusal names a store with its root or its port (§6.2);
- the refusals of an earlier chain trail of another harness, and of a declared recipe the launch cannot run (§6.2);
- a trail that declares no `run.recipe` is put to the harness before `--llm` is named as the way out (§6.2, §6.4);
- a restored run log carries the tool lists its own steps name (§6.4);
- the bro harness refuses whatever the session run's own preparation of the continuation would refuse,
  and a call an earlier trail leaves unanswered (§6.4);
- both harnesses refuse a row whose record is not one line, and the Claude harness one that holds no JSON object (§6.4);
- the session runner refuses a new run log whose name would not sort after the log it continues (§3.4);
- the `ride` command's host picks are keyed `ride.cli` (§6.2);
- what a runtime from before trail resume does with a workspace a trail resume created, by what the workspace holds (§9);
- a trail resume's workspace appears under its name with its session lock already held (§6.4);
- the tree is prepared before the records are written, so the session spec is recorded only once the tree exists at the launch's base (§6.4);
- a restore writes each file whole under another name and puts the newest record in place first (§6.4);
- the history is read under the `ride` command's picks whichever alias started the launch (§6.2);
- check 6 compares configurations under the assumption that one configuration reaches one store, with `hostaddr` among a PostgreSQL connection's location (§6.2, §10);
- the bro harness refuses a prefix that holds no step, and one whose calls and results do not pair (§6.4);
- a line carries a `uuid` by one test for every reader, and the Claude harness refuses such a line without a time the recorder can order (§2, §6.4);
- the `trail` edge is that of the first trail started for the restored record (§6.5).

## 15. Assumptions and evidence

- **Claude Code 2.1.322**, the pinned release, probed live in an isolated config directory on 2026-11-16:
  `--resume <id>` appends to `<id>.jsonl` in print mode and in the TUI;
  the in-TUI `/resume` appends to the transcript it switches to;
  `/compact` stays in its file;
  `/clear` opens a new transcript sharing no record with the old one;
  `/branch` opens a new transcript whose copied records keep their `uuid` and each carry `forkedFrom {sessionId, messageUuid}`;
  `--fork-session` opens one whose copied records keep their `uuid`, with `sessionId` rewritten and no `forkedFrom`, after head lines that carry no `uuid`;
  a transcript copied verbatim under a new session id, into another config directory and working directory, resumes with its history.
- The same release, probed in print mode on 2026-11-24 and 2026-11-25:
  `--resume` appends to the transcript, and `--fork-session` writes the file described above, its copy dropping the lines without a `uuid`;
  a transcript composed under a new session id, in another config directory and working directory,
  from one transcript's lines followed by the head lines and own lines of a `--fork-session` copy of it,
  resumes with the whole history and is appended to in place, its new lines carrying the new session id;
  a history cut after an unanswered tool call, or after a prompt with no reply, is repaired by Claude Code when it resumes;
  a `SessionStart` hook matching `resume` that prints `hookSpecificOutput.additionalContext` has that text written as an `attachment` line of type `hook_additional_context` ahead of the next user line, and sent in the request.
- The same release, as the stages of landing 2 and #1407 met it:
  a TUI resume closed before any input still appends lines without a `uuid` (`cost-state`, `mode`, `permission-mode`, `file-history-snapshot`);
  it writes lines without one (`cost-state`, `last-prompt`) to the transcript it leaves just after it starts writing the one it enters;
  and it runs the `SessionStart` hook for the sources `startup`, `resume`, `clear`, `fork` and `compact`.
- The same release, probed on 2026-12-08 in an isolated config directory:
  a transcript copied line for line under a new session id, into another config directory and working directory, resumes in print mode and is appended to in place,
  and its first request read the conversation from the provider's prompt cache;
  `/rewind` with "Restore conversation" in the TUI keeps the session in its transcript,
  keeps the lines of the exchange it removed, and appends the next prompt with the last line before the removed message as its parent;
  the `claude` projector renders such a trail's lines in the order they were written, the removed exchange among them;
  and a copy of that transcript, line for line under a new session id, resumes on the branch of its last line.
- The same release, probed in the TUI on 2026-12-09:
  an assistant record `/branch` copies carries its original's `message.id` and `message.usage` unchanged,
  so a publisher that counts the copy counts the original's tokens.
- An append of no records is answered with the extent at a matching offset and refused with the actual extent otherwise,
  a batch sent again over rows with its digests is answered as a duplicate,
  and an append to a trail the store does not hold is answered as not found
  (`prepare_append` and `duplicate_append` in `bro/trails/store.py`; `design/1375-trails-record-scheme.md`, §5.2).
- An append does not look at a trail's `end`, and a later end replaces an earlier one (`design/1375-trails-record-scheme.md`, §5.2 and §5.3).
- `rewind show --chain` stops a chain at an edge whose step its parent does not hold, with a notice (`bro/trails/display/recorded.py`),
  which is why §4.5 completes a trail before forking from it.
- A start requires the `run` members `harness`, `interactive`, `surface`, `version`, `bro`, `hold` and `recipe`, keeps any other member as sent, and checks only the shape of `forked_from`;
  a header imported from before #1375 may lack `version`, `bro`, `hold` and `recipe` (`bro/trails/model.py`).
- A row's `record` is one line of the record file as text, a transcript line or a run log step line (`bro/reference/trails.md`),
  and #1375's conversion left every native record a format-2 line (`design/1375-trails-record-scheme.md`, §11.3 and §15).
- The stores a `trails` configuration can name are `local`, `service` and `postgres` (`build_store` in `bro/trails/store.py`),
  and a launch resolves a session's configuration from its scoped credentials (`ride/ride/trails.py`).
- The map's reader accepts restored entries and a `restoring` list of any non-empty strings, and both recorders refuse a map that carries either
  (`RecordingMap.load` and `settle_record` in `bro/trails/record/`).
  It requires a `lulid` of every entry (`_entry` in `bro/trails/record/recording_map.py`),
  while the hosted store holds 1,703 trails under UUIDs and upper-case ULIDs (`design/1375-trails-record-scheme.md`, §22).
- Ids minted in one process sort in the order they were minted:
  `bro.base.lulid` restyles the ids of `python-ulid`, whose default generator increments within a millisecond.
  A run id is minted by the process that names the log (`new_path` in `harnesses/native/harness/bro/native/run_log.py`):
  the launcher for a restored log, and the session runner, inside the session, for a lifetime's.
- A launch records its session spec, with a plain write, before it launches the session,
  and `ride resume` refuses a workspace that holds none with `no session recorded for <name>; start a new one instead`
  (`record_resume_spec` and `resume_session` in `ride/ride/session.py`).
  §6.4 has a trail resume record it last.
- `Workspace.ensure` creates a workspace, or reuses the one of its name after checking its isolation and attachment,
  under a lock on the workspace namespace (`ride/ride/workspace/model.py`), which is where a trail resume refuses a name that exists.
  That lock is released before a launch takes the workspace's session lock (`_start_session` in `ride/ride/session.py`).
  `ride clean` claims a workspace by its session lock alone, without the namespace lock (`hold_workspace_removal`, `clean_workspaces` in `ride/ride/clean.py`),
  and the workspaces are enumerated by the directories whose names are workspace names, a leading dot not being one (`Workspace.all`, `is_workspace_name`).
- An attachment's base is resolved apart from the attachment and held in memory by the launch (`RepositoryAttachment.resolve`, `_prepare_session`).
  The clone is made when the session is launched, after the session spec is recorded, and making it where it exists changes nothing
  (`workspace.prepare` in `ride/ride/session.py` and `ride/ride/workspace/docker.py`, `ensure_clone` in `ride/ride/workspace/clones.py`).
  The recorded spec carries no `into`, and a resume prepares a missing clone at the repository's `HEAD` (`resume_variant`, `_session_attachment`).
  A workspace in which no session ended is clean when it has no attachment and its tree is empty, and is otherwise removed with `--force` (`is_clean`).
- A boxed session's records directory is mounted into its container and writable there (`container_launch` in `ride/ride/session.py`),
  which is why §6.4 has the host write records only into a workspace no session has run in.
- The launcher's local store lies under the trails root its environment resolves, which `RIDE_TRAILS_ROOT` overrides (`local_root` in `bro/trails/store.py`, `trails_dir` in `bro/workspace/paths.py`).
  A boxed session is given that root as a mount (`local_trails_mounts` in `ride/ride/trails.py`),
  and an unboxed one the runtime root's own, whatever the launcher's environment names (`prepared_unboxed_session_launch` in `ride/ride/session.py`).
- A header carries `importing` while an import of its trail runs, and an append to such a trail, the empty append that probes its extent included, is refused as a collision (`_append` in `bro/trails/local.py`).
  A service's header and rows are separate requests (`export_snapshot` in `bro/trails/network.py`).
- A store takes any text that encodes as UTF-8 for a record and looks for no line feed in it,
  and an append may attach a tool list that none of its rows names (`prepare_append` in `bro/trails/store.py`, `_append` in `bro/trails/local.py`).
- The run log reader does not require a `tool_result` to name its call, which the `responses` wire reads when it restores a prefix,
  and the latest consistent step is found with no call pending at a log's start
  (`run_log.py` and `latest_fork_point` in `harnesses/native/harness/bro/native/`, `restore` in `wires/responses/bro/wire_responses/client.py`).
- The Claude `SessionStart` hook parses the lines of the transcript it is told as JSON,
  and counts a line whose `uuid` member is null, where the recorder takes a string alone
  (`_history_extent` in `harnesses/claude/harness/bro/claude/session_start.py`, `_record_uuid` in `trail_recorder.py`).
  The recorder reads the `timestamp` of every line that carries a `uuid` when it looks for the transcript the session turned to, and fails on one it cannot parse (`_newest_record`).
- A PostgreSQL `trails` configuration passes any libpq connection keyword through, `hostaddr` and a host list among them (`_login` in `bro/trails/server/postgres.py`),
  and a service address may be a loopback one (`NetworkStore` in `bro/trails/network.py`).
- `ride resume` runs the installation's current runtime unless the workspace's record names a runtime bundle, which it then re-enters (`recorded_runtime_reference` in `ride/ride/session.py`, `ride/ride/cli.py`);
  a frozen bundle's identity is the hash of its manifest, and a materialized one has none (`ride/ride/runtime_bundle.py`).
- `build_claude_launch` passes `--resume` in print mode too (`harnesses/claude/harness/bro/claude/claude_argv.py`).
- `bro chat --fork` accepts an initial message; `bro run` has no continuation, and `Runner.run()` always opens a fresh run where `Runner.send()` accepts a preseeded runner (`harnesses/native/harness/bro/native/runner.py`).
- A wire restores its state from `user_input` and `notification` bodies, `llm_call` responses and `tool_result` bodies with their call ids (`restore` in `wires/responses` and `wires/chat`),
  all of which a run log's step lines hold.
- A continuation seeds a server chain when the wire chains on the server, the prompt is unchanged, the provider and model are the continued log's,
  and the fork step is a completed call that carries a response id (`_server_side_eligible` in `harnesses/native/harness/bro/native/fork.py`).
- A native system prompt is the composed persona text followed by the session fragment (`BaseBro.system_prompt_parts_for`),
  and the fragment is composed from the hold, whether the run is interactive, the summoned state and talk rights, whether the run may summon, and its credentials (`bro.prompts.session_fragment`).
- A run killed in its first turn can leave steps the next continuation keeps:
  the latest consistent step lies after a completed tool result (`latest_fork_point` in `harnesses/native/harness/bro/native/fork.py`).
  The reviewer probed a notice at step 1, a tool result at step 4 and an unanswered call at step 5, which gives 4.
- A spell body is rendered when it is served, from the harness, the hold, the credentials, `may_summon` and the bro's features (`BaseBro.get_spell_body`):
  the reviewer rendered `dev/bro/dev/spells/fix.md` under `attended` and `unattended` on one runtime and got different texts.
  A reference page is rendered from no fact (`bro/prompts/AGENTS.md`).
- A session's initial authority is kept in its session directory (`initial-authority.json`, `bro/authority_view.py`),
  the banner's facts are collected in one place (`SessionFacts` in `bro/workspace/banner.py`),
  and `do-ride` knows the kinds a session holds (`BRO_INSTALL_KINDS`).
- A host command's credential picks come from `user.creds` and `user.tools.<command>.creds` (`bro/setup/AGENTS.md`).
  A command is keyed by its canonical script name, its module path with underscores dashed, which is `ride.cli` for `ride`,
  and an entry keyed by the alias `ride` is refused (`canonical_script_name` in `bro/base/args.py`, `tool_selection` in `bro/base/host_config.py`).
  The ambient credential store selects picks by the name the process runs under (`default_store` in `bro/base/credentials.py`).
  A launch asks to re-execute as its runtime bundle's `ride`, but stays the process it is where it already runs from that bundle,
  so a launch started as `ask` or `call` can read under the alias's name (`reexec_from_runtime` in `ride/ride/runtime_bundle.py`).
- The Claude usage publisher counts the session's newest transcript from its first line, whichever transcript that is (`SessionUsage` in `harnesses/claude/harness/bro/claude/usage_publisher.py`).
  The Claude runner starts the publisher and builds the `SessionStart` hook's command before it starts the recorder (`run_session` in `harnesses/claude/harness/bro/claude/runner.py`).
- The session lock admits one session per workspace (`bro/reference/ride.md`, "One session per workspace"), so one process writes the map at a time.
