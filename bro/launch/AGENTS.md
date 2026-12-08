# bro/launch

`bro.launch` is core's launch vocabulary every harness uses
— the LLM flag set, session hold, and host-session broxy.
The in-process `bro run` / `bro chat` surfaces are `bro-native`'s (`harnesses/native/harness/AGENTS.md`, "In-process CLIs").
Managed workspaces belong to `bro-ride`.
Core imports no other workspace member.

## Naming the LLM

Every native run and every managed mode registers `--llm` from `llm_flags.py`.
`--llm` takes the complete recipe grammar in `bro/reference/ride.md`, “Recipe selection”.
Managed and in-process launches resolve their configured recipe through the installation's home-layer stack.
The managed launch passes its admitted recipe to the inner session verbatim.
A recipe for a provider the harness does not serve is refused, naming the installed harnesses that serve it.
Harness flags choose a recipe within the selected harness and never silently switch execution shape.

## Session support

- `hold.py` — the session hold as the environment carries it, and the interactive-session predicate over it.
- `broxy.py` — host-session wrapper around `broxy launch`, consuming `BROKER_UPSTREAM`, publishing the session-local `BROKER_CHANNEL` only after readiness, owning the session broxy-log path, and pairing setup with context-managed teardown.
