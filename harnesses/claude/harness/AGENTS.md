# Claude Code harness

`bro-claude` supplies Claude Code's harness themed with the session's bro.
It is a uv workspace member, with formatting, linting, typing and the test gate owned by the repository root.
Build it with `uv build --package bro-claude`; regenerate its scripts with `sync-scripts --project harnesses/claude/harness`.
The package `bro.claude` imports nothing from its `__init__.py`.

## Modules

- `harness.py`
  — `ClaudeHarness`, its prompt facts, own service tools, private `ScopeRecipe`, auth preflight, Claude recipe delivery, terminal service-tool delivery and managed-session termination, and host-cache cleanup.
  Its workspace session reads and launch hooks supply the runner, Claude state mounts and env for a container, and the private state dir and auth for a host runner.
  Its `serve` mounts nothing, since Claude's own tools serve every group.
- `credentials.py` — the literal `claude_code` credential kind and its install hook.
- `setup_token.py` (`claude-setup-token`) — mints that kind's token through the pinned release's `setup-token`, run under a throwaway Claude config, and stores the token pasted at a hidden prompt;
  the host needs no Claude Code install of its own.
- `assembly.py` — the Claude composition over core `BaseBro.assemble`:
  a session selects the Claude harness, mounting the bro's servers and data sources beside Claude Code's own tools under the session's hold.
  It contributes the `persona:` resolver through `bro.mcp.targets`, which reads that hold off `BRO_HOLD` and refuses to resolve outside a managed session.
- `runner.py` — the Claude harness run under `ride/do_ride.py`:
  pinned absolute binary selection per isolation, the refusal of a Claude configuration the session cannot run under, the brash policy of a finite command list,
  resume-id lookup, the lifetime's restored lines, hold and kill wiring, session MCP server, recorder, usage publisher, readiness gate, the Bash tool's shell prefix, MCP backstops, and Claude process lifetime.
- `refused_configuration.py` — where the pinned Claude Code loads a session's own configuration, and what in it the session refuses to start under:
  a `PreToolUse` hook that could rewrite a gated tool's call after its gate, a hook that runs an agent, and a skill or command that runs in a subagent.
- `interrupt.py` — the two ways the runner runs Claude, and how each is ended so its last turn reaches the transcript.
  Print mode runs over stream-json as the harness's `bro.turn_end` port, settling each turn end and ended by SIGINT;
  a TUI runs on a runner-owned pty that proxies the session's terminal and is claude's controlling terminal, ended by the interrupt keypress.
  A session a service tool ended is not interrupted:
  its stop waits for the turn the session-end hook stopped, which a print session's stream ends at and a TUI quits after.
  Either stop stands the watch waiter down first.
- `controlling_terminal.py` — the exec a TUI claude starts through, taking its stdin as its controlling terminal.
- `claude_argv.py`
  — the argv builder, including solo print mode, settings, status line, MCP config under `--strict-mcp-config`, the append prompt, and the permission mode a hold and isolation select;
  the `--tools` allowlist, the command gate on a finite command list, and the read gate without files;
  and model/effort/fast delivery, prompt, and the resumed session.
- `native_tools.py` — Claude Code's own tool names per reach group on the pinned release, the subagent starters no session gets, the loop tools every session gets,
  the gated `Read` of a persona without files, and the command tools a finite command list gates;
  `native_tools_llm_test.py` holds them against that release (`reference.md`, "The claude argv").
- `claude_auth.py` — the setup-token environment.
- `reference.md` — the harness's reference, served as the `claude-harness` man page that `references.py` declares:
  the harness's side of a managed session, beside the runtime's `bro/reference/ride.md`.
- `provisioning.py` and `image/` — the Claude Code pin, Docker instructions for the binary, and standalone binary/checksum installation into a relocatable runtime.
  `image/bump-claude-code.sh` updates the pin and remains checkout-only;
  the procedure around it is the `bump-claude-code` playbook (`local/bro/local/bump_claude_code.md`).
- `claude_release.py` — the host-wide standalone-release cache:
  a pinned version and platform's binary, its recorded manifest checksum, lifetime/download/removal locks, offline verification, seeding from another checksum-recorded copy, and cleanup.
- `shell_prefix.py` — the shell claude's Bash commands run in, pinned, and the prefix script through which each of them gets the session's PATH.
- `claude_config.py` — the config root a session names through `CLAUDE_CONFIG_DIR` and the `claude/` state dir under a workspace:
  settings, the project-dir encoding and transcript paths, subject reads, provisioning, and the container mount and env that carry it in.
- `transcripts.py` — reading a session's transcript files as they grow:
  the transcripts of the subagents a segment started, the complete lines a file holds past an offset, and a `watchfiles` watch that wakes a reader on every transcript write;
  the record format a trail holds a line in, and the one test of a line that carries a `uuid` and of the `timestamp` it is ordered by, which every reader of a transcript shares.
- `restoring.py` — a bounded trail history written as one transcript under a new session id, with a restored map entry per chain trail, and the histories the harness refuses to write so.
- `restored_lines.py` — the transcript lines a lifetime takes as restored from trails, read once off the recording map (`reference.md`, "The session runner").
- `usage_publisher.py` — the runner thread keeping the session's usage file (`BRO_USAGE_FILE`) current from its newest segment,
  billing each response once through the transcript projector's fold, leaving out restored lines and the copies of them, and failing where the segment's session started a subagent.
- `mcp.py` — session-local HTTP MCP server lifetime and Claude MCP config.
- `recorder.py` — Claude transcript recorder daemon lifetime;
  `trail_recorder.py` is the daemon itself and the `bro.claude.trail-recorder` console script;
  it records transcript lines and projects its terminal outcome.
- `system_prompt.py` — shared prompt and persona assembly.
  Prompt assets are loaded from the `bro` distribution, not relative to this package.
- `statusline.py` — the session-local projector process:
  it renders recording and every owned mission's state into an atomic file while its pid file is live, exits when its runner parent disappears, and holds a session-state lock that serializes resume;
  a runner-side monitor reaps it and clears only the live files that pid still owns, while Claude's refresh command only checks the pid and cats the projection.
- `claude_plugin.py` and `plugin/` — ride's own Claude Code plugin and the copy of it an interactive session loads;
  the plugin draws each event of a watch rewake's batch into the transcript.
  `claude_plugin_llm_test.py` holds it to the pinned release's validator, its own `*.test.ts`, and a live rewake.
- `command_gate.py`, `read_gate.py`, `watch_waiter.py`, `session_end.py`, and `session_start.py`
  — leaf modules invoked by Claude settings through the runner interpreter (`spawn.module_argv('bro.claude.<module>')`);
  the command gate rewrites each Bash and Monitor call of a finite command list into a brash call,
  the read gate holds the `Read` of a persona without files to the session's own Claude folders,
  the watch waiter is every session's `Stop` and `StopFailure` `asyncRewake` hook, waking the model with the watch store's next batch, each watch's lines kept in the session's results store,
  the session-end hook is the `PostToolUse` hook of `answer` and `raise`, stopping the turn of a call that ended the session (`reference.md`, "Turn ends and watch delivery"),
  and the session-start hook is every session's `SessionStart` hook, registering the lifetime's launch facts for each transcript it is told
  and returning the resume notice on a resume, the trail resume's where the history ends in a restored line (`reference.md`, "The session runner").
- `watch_turn.py` — the Claude-only service tool that ends a watch turn without a reply (`reference.md`, "Turn ends and watch delivery").
- `waiter_state.py` — what the waiters and the runner share under the session's `claude/` state dir:
  the current waiter's registration, the record of the rewakes waiters began with the latest one's delivery, the stand-down mark, the stdout mark that attributes a waiter's hook events,
  and the lock a waiter registers and takes a batch under and the runner settles a turn end under.
- `session_end_state.py` — what the session-end hook and the runner share:
  the service tools that end a session, and the mark naming the call whose turn the hook stopped and the transcript that turn lands in.

## Invariants

- `bro.claude.__init__` imports nothing.
  The repeated statusLine command stays shell-only;
  Python rendering runs once per session in the projector process.
- Imports point directly at leaf modules, never through the package hub.
- Broker machinery imports remain behind the framework's broker gate;
  a disabled broker must degrade before importing its implementation, while the constants-only environment module may load before the gate.
- A session scopes the bro through `harness='claude'` and requires `claude_code`.
- Settings commands that run Python use the runner's interpreter and `bro.claude` module paths;
  the statusLine command only reads its session-local projection.
- Machinery the runner spawns
  — the session MCP server, recorder daemon, and statusLine projector
  — is named by its path in the runtime the runner runs from (`bro.base.spawn.console_script`), never by bare name:
  the session PATH carries the pinned session commands, and machinery is not among them.
- The runner starts Claude by absolute path:
  `/opt/claude-code/claude` from the pinned runtime image when boxed;
  a checksum-recorded `claude/claude` carried by a materialized runtime when present;
  otherwise `claude_release.cached_binary` at the same pin when unboxed.
  A bare `claude` from the session PATH is never the harness executable.

An unboxed session holds its pinned release version's shared lock from before cache verification until the process exits.
A missing version downloads under a separate lock into unique staging, and `ride clean` keeps an exclusive version lock across removing an unused release.
Checksum-recorded releases live under `runtime_base()/claude-code/`, by pinned version and platform.
