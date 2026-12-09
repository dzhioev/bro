# bro-native

`harnesses/native/harness/` is the `bro-native` uv workspace member.
It publishes the framework's native LLM engine, the registered `bro` harness, and the `bro` command.
It depends on core, `bro-ride` and `bro-native-trails`;
core never imports it, and ride reaches it only by loading its `bro.harnesses` entry.
The root repository owns formatting, lint, typing, packaging policy, and the test gate.
Build this member with `uv build --package bro-native`;
regenerate its scripts and committed `bro/native/_entrypoints.py` with `sync-scripts --project harnesses/native/harness`.

## Components

- `bro/native/` — the bro-native engine, the layer above the framework core:
  registered session harness, runner, live LLM contract, loop, and diagnostic echo provider and wire.
  `harness.py:BRO` owns native recipe resolution among providers whose wires have clients, session preparation and runtime checks, and terminal service-tool delivery by raising to the runner.
  Its `Harness.facts` contributes native prompt passages, `Harness.prompt_instructions` supplies the skill-loader contract, and `Harness.own_tools` contributes `skill` and the shell-gated job tools.
  Its `Harness.serve` mounts `dev_mcp.py`, the file and search toolset whose shared output rules are `dev_reference.md`, for the `files` group.
  Path-taking dev tools consult `bro.files.access`;
  the seam owns file opens and authorizes search roots.
  It also owns the `bro run|chat …` spawn on the session's admitted recipe, its continuation with the resume notice, the registration of the lifetime's launch facts for the run log it names, and ride's launch hooks.
  It imports `bro`, never the reverse, so declaring and inspecting a persona costs nothing of the loop that runs one.
  `runner.py`'s `Runner(bro, recipe)` drives one declaration and owns the per-run LLM, observer, tracker, wake queue, job registry, broker channel and run log;
  it also owns an in-process run's temporary watch store and, outside a managed session, its temporary result store;
  it satisfies core's tool-position `bro.bro.LiveRun` and the bro harness's run contract, and injects the registered `BRO` object into `BaseBro.assemble` and `BaseBro.system_prompt_for`.
  `jobs.py`'s jobs run their commands under core's `bro.job_supervisor`, spool bounded output, and live in a lifetime-scoped registry,
  while `wake_queue.py`'s `WakeQueue` wakes the model on job news and framework notices and drains their bounded notification slices.
  A job or watch line runs in brash under the policy `Runner` writes from the bro's reach into a directory its lifetime owns, where the command list is finite, and in bash otherwise.
  `Loop` drains the wake queue's notifications after tool batches or into an idle turn, delivering them as user-role input;
  interactive owners call `wake()` when the wake queue reports news.
  In a managed session, `do-ride` owns the shared watch store and arms its `mission watch` producer;
  an in-process `bro run|chat` keeps model-started watches in the temporary store its `Runner` tears down.
  A pump hands the wake queue each watch batch as `watch_delivery` renders it.
  At each one-shot turn end, `Runner` applies the shared `bro.turn_end` rule:
  it reports running jobs as harness background work, posts notices through the wake queue, ends by returning the last reply, and otherwise idles on the wake queue until job or watch news, or a job's silence notice, wakes the next turn.
  `bro chat` uses the same wake queue to wake on watch lines while accepting a human's next message between turns (`bro/native/reference.md`, "Watches and turn ends").
  `llm.py` owns the live `LLM` ABC and diagnostic CLI, which requires complete recipe text in `--llm`.
  `loop.py` opens the recipe's wire through core's roster and owns the provider-neutral loop:
  tool execution, wake-queue drains, a notice delivered ahead of the first exchange, observer events, recorded steps, interrupted inputs and cumulative usage.
  Cancellation after a leg arrives completes its recording and answers every unanswered call with an interrupted error result.
  Results already obtained and inputs not yet exchanged remain pending ahead of the next turn.
  Capacity retries record and count every refused attempt with the same exchange indices and inputs, without advancing the wire.
  A non-completed leg is recorded with `stopped`, counted in usage, and refused with `LLMStopped` before observer events or tools run; its inputs remain pending.
  Its `restore` and `seed_chain` delegate to the wire;
  the Responses client chains on the server and Chat rebuilds history locally.
  Wire clients encode tool results; recording keeps the original object or string.
- `bro/native/reference.md` — the harness's reference, served as the `bro-harness` man page that `bro/native/references.py` declares:
  the harness's side of a managed session and the in-process surfaces, beside the runtime's `bro/reference/ride.md`.
- `bro/native/run.py` (`bro`) — lightweight CLI dispatcher shipped by `bro-native`:
  `bro run` and `bro chat` import the native launcher implementations only when selected;
  `bro list` and `bro show <name> [--system-prompt HOLD]` remain metadata paths (card renderer in core `show.py`);
  `bro --version` prints the `bro` distribution's version and the commit it runs (core `source_commit.py`)
- `bro/native/launch/` — the in-process one-shot and interactive launch surfaces ("In-process CLIs" below)
- `bro/native/fork.py` — continuation of a local run-log chain through its selected consistent point.
  It checks every replayed call's wire, retains the recorded prompt when its session part matches the launch, and seeds a server chain or restores the prefix.
  A replay prefix keeps each ancestor's own step numbers.
- `bro/native/restoring.py` — bounded trails as native run logs and their map entries, with record and replay validation before publication.
- `bro/native/run_log.py` — the format-2 append-only run log, tracker, bounded validating reader, snapshots and bounded ancestor chains.
- `bro/native/trail_recorder.py` (`bro.native.trail-recorder`) — mapped lifetime trails, predecessor completion, bounded step-line recording, health and trail publication.
- `bro/native/recorder.py` — recorder readiness and context-managed lifetime.

## The run

What `Runner` owns around one run, beyond the loop itself.

### Observing

A run renders only through the `bro.llm.observer.Observer` its caller passes
— the default is `NullObserver`, so an embedding application never gets terminal output it did not ask for;
the launch surfaces pass a trails-display observer per their preset ("Display and holds" below).
Providers emit only model and tool activity (`bro/llm/AGENTS.md`, `observer.py`);
`Runner.run()` / `send()` own the turn boundaries and emit the exact returned completion once, including provider fallback extraction.
A missing-credential refusal is a failed one-shot run and a terminal interactive reply.

### Usage publishing

The runner's LLM construction passes `agent=bro.agent` (the `bro//<name>` surface identity), so the provider publishes its cumulative per-model usage under that identity to the env-pointed usage file (`bro.llm.usage`) after every LLM call.
Tool subprocesses inherit the pointer, which is how `bro.workflow.commit_footer` credits a native bro run's commits;
the file carries the agent identity itself because an in-process run's `RIDE_BRO` is the launcher's, not the bro's.

### Recording

Each `Runner.run()` or first `.send()` opens a run through `bro.llm.tracker.Tracker`, whose default is `bro.native.run_log.RunLog`;
a per-run `tracker=` replaces it.
The runner's context-managed lifetime ends the run once, while the loop records its steps and touches the activity file (`--activity-file`).
`run()` supplies its own lifetime, while interactive owners keep one around the conversation.
`run()`, `send()`, and `bro.native.fork.fork()` require the caller to name the driving `surface`.
Run-log locations, session recording and resume behavior are in `bro/native/reference.md`, "Recording and usage".

## In-process CLIs

`bro/native/launch/` holds the in-process `bro run` / `bro chat` surfaces;
they execute the selected bro in the calling process with ambient credentials.

- `run.py` — parser and execution for `bro run <bro> <input>`.
  It accepts the `--llm` recipe text and `--hold`, and `--fork [RUN_LOG] [--at STEP_ID]` to continue local history for one input.
  It creates the bro under the resolved native recipe, runs it under the ask display preset, and writes a run log with surface `ask`.
- `call.py` — parser and UI for `bro chat <bro> [what]`.
  An omitted message opens an empty REPL.
  The stream UI owns stdin through one daemon reader and races its line queue against the run wake queue without abandoning a read.
  The Textual UI awaits the same wake queue in a worker;
  either calls `Runner.wake()` when background news arrives while idle.
  Its fork renders the bounded chain as history.
  The suppressed `--resolved-recipe` (here and on `bro run`) is the managed bro harness's exact-recipe contract:
  it carries the resolved-recipe record the launch admitted and excludes `--llm`.
- `call_tui.py` — Textual `ChatApp`, turn cancellation, message input, and the display-session integration.
- `resume.py` — shared fork options, run-log selection and chain projection for the two launchers.

Core's `llm_flags.py` registers `--llm` with complete recipe text.
Recipe resolution belongs to `ride.authority_scope.resolve_recipe`.
`bro/native/run.py` is the lightweight dispatcher;
it imports `run.py` or `call.py` only after selecting a launch verb, so metadata commands do not pull in the launcher stack.

The public verbs deliberately accept no runtime shaping flags (`--summon`, `--cred`, `--grant`, `--revoke`, `--into`, `--no-trails`) and have no in-container refusal.

### Display and holds

`bro run` uses the ask preset:
live activity on stderr and one undecorated reply on stdout.
Its omitted hold is `unattended`.
Its one-shot process follows the ordered verdict in `bro.turn_end.settle` (`bro/native/reference.md`, "Watches and turn ends").

`bro chat` defaults to `guided`.
Its Textual mode uses the chat preset;
its text mode, taken when stdin or stdout is not a terminal, uses the ask preset as `bro run` does, and renders a forked history on stderr under the chat preset.
Between user turns, both text and Textual modes wait on the run wake queue and call `Runner.wake()` when a watch reports news.
Both modes can interrupt a running turn and render `call.INTERRUPTED_NOTICE`;
the TUI prevents concurrent sends.
The opening banner is a trusted surface notice rendered by `bro.workspace.banner.render_banner`, not conversation input.
The exit notice names the conversation's saved run log.

The human aliases are not part of `bro-native`:
`bro-ride` declares `ask` as `ride solo` and `call` as `ride along`.
They add no implied recipe or other defaults.
