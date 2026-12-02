# bro

> [!WARNING]
> **Early development.**
> Interfaces move without deprecation cycles and `master` carries breaking changes.
> Provided as-is, without warranty or support;
> use it at your own risk.

**Declare an agent once.
Run it on any harness[^harness] and any LLM[^llm].
Know exactly what it can reach.**

A bro is an agent persona declared in one place
— what it knows, which tools it holds, which secrets it may read, whom it may delegate to
— with nothing about it wired anywhere else.
The same declaration runs as a Claude Code session or under bro's own agent loop, one-shot or interactive, on whichever model you name at launch.
Wherever it runs, it runs inside a boundary that holds exactly what the declaration says:
a fresh container, a clone, the credentials it needs and no other, the bros it may summon and no other.
The rest of this page shows all of that on one made-up bro.

## Getting started

The way in is [`BOOTSTRAP.md`](BOOTSTRAP.md), an executable checklist for an agent rather than a page for you.
On a macOS or Ubuntu host with Git and [uv](https://docs.astral.sh/uv/), open an agent session in the repository you want to adopt bro in and point it at the file;
any harness that can read and edit the repository will do, and the session checks the rest of the host with `ride check-host`.
With Claude Code:

```console
cd ~/acme
claude 'fetch https://raw.githubusercontent.com/dzhioev/bro/master/BOOTSTRAP.md and follow its instructions'
```

The session pins the framework into the project from this repository at one commit, declares a first developer bro, lets you choose which harness runs launches and summons by default, wires the host's credentials, and commits the setup;
then it proves the setup with an isolated run under each harness whose credential is wired and hands you a `dive-in` to continue from, showing every write before it makes it.

To work on the framework itself, clone this repository and run `./setup.sh` with any uv;
`uv run -q ride check-host --install` then brings the host to the pinned uv and the rest of what a launch needs.

## Meet triage, an example

Everything from here on is one invented example:
`acme`, a project that does not exist, and `triage`, the bro it ships to work its issue queue.
`triage` reads a report against the code, labels the issue or closes it as a duplicate, files a task for a confirmed bug, and hands the bug on.
It holds no shell and patches nothing.
Here is all of it:

```python
# bros/triage/__init__.py
import bro.brog.mcp as brog_mcp
from acme import issues
from bro.base.condition import when
from bro.bro import feature
from bro.datasources.references import environment
from bro.datasources.web_search import WebSearch
from bro.mcp import cli, creds, files, man, mount, source
from bros.bro import Bro
from bros.triage import spells

SYSTEM_PROMPT = """\
You triage the issues of this repository: read a report against the code,
label it or close it as a duplicate, and hand a confirmed bug on. You hold
no shell and patch nothing. Read issues through the `issues::` tools; search
the web when a report names a library you do not know.
{{when #features contains brog}}
A confirmed bug gets a task (`brog::create_task`) before it is handed on.
{{end}}{{when #may_summon contains browser}}
Before you label a report that cites a page, [[ask browser to reproduce it]],
and read what it saw.
{{end}}{{when #may_summon contains devoops}}
When a report says the deployed service misbehaves, [[ask devoops to probe it]]
before you call it a bug.
{{end}}{{when #may_summon contains fixer}}
Hand a confirmed bug to `fixer` with [[ask]]: one self-contained prompt with the
issue number, what you read, and the task.
{{end}}"""


class Triage(Bro):
  name = 'triage'
  description = 'reads and labels incoming issues, hands confirmed bugs on'
  features = {'brog': creds.contains('brog')}
  may_summon = ('browser', 'devoops')
  tools = [
    mount(issues.toolset),
    when(feature('brog'), mount(brog_mcp.toolset, 'create_task', 'add_comment')),
    files(write=False),
    cli('bro show', 'name'),
    cli('rewind show', 'trail_id'),
    source(WebSearch()),
    man(environment),
  ]
  spells = (spells.triage,)
  system_prompt = SYSTEM_PROMPT
```

## Run it anywhere

`dive-in` is the everyday launcher:
run from inside a checkout, it starts an isolated session against that checkout with the project's default bro, and the launch flags pass through to `ride` underneath.

Triage tonight's queue as a Claude Code session in a container:

```console
dive-in 'triage the queue'
```

The same bro under bro's own loop, on an OpenAI model at high effort:

```console
dive-in --harness bro --llm openai:sol:high 'triage the queue'
```

Back on Claude Code, pinned to one model at maximum effort:

```console
dive-in --llm :opus55:max 'triage the queue'
```

Another bro of the project, in an unboxed clone with permission prompts kept:

```console
dive-in --bro reviewer --unboxed 'review PR #131'
```

One reply on stdout, for a script:

```console
ask --repo ~/acme triage 'is #128 a duplicate of #97?'
```

And no boundary at all, in the calling process, when you just want to poke at it:

```console
bro run triage 'is #128 a duplicate of #97?'
```

## Hand the bug on

On its own authority `triage` may consult the browser and devoops and nobody else;
the helpers that change code are granted at launch.
Grant it both for this session:

```console
dive-in --grant @fixer --grant @reviewer 'triage the queue'
```

The prompt's delegation paragraph is in now, and a confirmed bug is handed on in plain words, by the session or by you:

```
[[ask fixer to fix #128; the task has what I read]]
```

The fixer runs in a fresh container of its own, on the same commit, with its own scoped credentials and nothing inherited, and its answer comes back into the conversation.
When it reports a pull request:

```
[[ask reviewer to review PR #131]]
```

The phrase is the same under bro's own loop and in a Claude session, and a bro's own prompt uses it the way you do.

## What the declaration says

Read the class line by line and nothing is left to configure elsewhere:

- `mount(issues.toolset)` mounts the project's own toolset, and `mount(brog_mcp.toolset, 'create_task', 'add_comment')` two tools of another, the subset validated at import.
- `when(feature('brog'), …)` makes the tracker appear wherever a tracker credential resolves, and the prompt's `{{when #features contains brog}}` paragraph appears with it.
- `files(write=False)` lets it read and search the code and change none of it, through whatever file tools the harness serves the group with.
  Nothing it does not declare reaches it:
  triage holds no shell and no subagents, so delegation goes through summons, inside the boundary.
- `cli('bro show', 'name')` and `cli('rewind show', 'trail_id')` are the two commands it may run, each served as a tool:
  the card of a bro it is about to hand work to, and the run a report cites.
  How a command becomes a tool is below.
- `source(WebSearch())` and `man(environment)` are read-only connectors whose summaries land in the prompt: web search and the reference manual.
- model recipes live in host home layers, keyed by harness;
  any launch may name another.
- `may_summon = ('browser', 'devoops')` is whom it may summon on its own authority:
  the built-in browser, which reproduces a report on the live page, and devoops, which probes the deployed service.
  Every other delegate is a launch grant, and a `{{when #may_summon contains …}}` paragraph shows only in a session that may.
- `spells = (spells.triage,)` names its procedure, a `SpellFile` over `bros/triage/spells/triage.md`, served as the `spell::triage` tool.

**A command is a tool.**
`cli('rewind show', 'trail_id')` reads the arguments `rewind show` declares
— from its parser, not its help text
— and serves it as `cli::rewind_show` with the named parameter, the rest withheld,
beside the timeout that every generated tool takes.
This is what the model sees:

```json
{
  "trail_id": {"type": "string", "description": "trail id"},
  "timeout_seconds": {"type": "integer", "minimum": 1, "description": "seconds before the command is killed (default 60)"}
}
```

A call `cli::rewind_show(trail_id='01m1z954qq-q9frvz3q-scmg8x5h')` runs one fixed argv, with no shell in between,
and returns its exit code and what it prints:

```console
rewind show -- 01m1z954qq-q9frvz3q-scmg8x5h
```

The program and its subcommands come from the declaration, never from the model, and a value that looks like an option still reaches the command as a value.
Output too long for one reply closes on a `bro::page` call, which reads the rest from the session's kept copy rather than running the command again.
Any console script built on the framework's argument parser qualifies, a project's own included.

For a command outside the framework there is no parser to read, so a toolset tool runs the fixed argv itself, as `close_duplicate` above does.
These are the parameters of `issues::close_duplicate` as the model sees them:

```json
{
  "number": {"title": "Number", "type": "integer"},
  "duplicate_of": {"title": "Duplicate Of", "type": "integer"}
}
```

A call `issues::close_duplicate(number=128, duplicate_of=97)` runs:

```console
gh issue close 128 --comment 'duplicate of #97'
```

Inside the session `gh` is authenticated by the `github` credential's install hook, so the tool carries no token of its own.

**Credentials are never listed.**
The toolset says it reads `github`, `WebSearch` says `brave`, the tracker says `brog`;
the bro's manifest is the union, and `bro show` prints it beside the tools:

```console
$ bro show triage
…
## MCP tools

- `issues` — 3 tools
  - `list_issues` — list open issues carrying a label, newest first
  - `label_issue` — add a label to an issue
  - `close_duplicate` — close an issue as a duplicate of another
- `brog` — 2 tools
  …
- `cli` — 2 tools
  - `bro_show` — print an info card for a bro
  - `rewind_show` — render one generalized conversation (the default command)

## Features

- **brog** — gated on `#creds contains brog`; on in this environment

## Secrets

- `brave`
- `brog`
- `github`
- `mu` — optional (used if present)
- `openai` — LLM key
- _session baselines (`trails`) added per-surface_
…
```

The toolset is an ordinary module, one `Toolset` per namespace:

```python
# acme/issues.py
import subprocess

from bro.mcp import Toolset


class _Toolset(Toolset[None]):
  secrets = ('github',)


toolset = _Toolset('issues')


@toolset.tool('list open issues carrying a label, newest first')
def list_issues(label: str, limit: int = 20) -> str: ...


@toolset.tool('add a label to an issue')
def label_issue(number: int, label: str) -> str: ...


@toolset.tool('close an issue as a duplicate of another')
def close_duplicate(number: int, duplicate_of: int) -> str:
  argv = ['gh', 'issue', 'close', str(number), '--comment', f'duplicate of #{duplicate_of}']
  return subprocess.run(argv, check=True, capture_output=True, text=True).stdout
```

Every tool has one canonical name, `namespace::tool`
— `issues::list_issues`, `brog::create_task`, `spell::triage`
— and that is the name prompts and spells use;
each harness spells its own wire form (`issues__list_issues`, `mcp__issues__list_issues`), and the model is told the rule once.

The two helpers derive from built-in personas and declare only what they add;
the whole of `dev` and `eyebro`
— tools, spells, prompt, provisioning
— comes along the class hierarchy:

```python
# bros/fixer/__init__.py
from bros.dev import Dev


class Fixer(Dev):
  name = 'fixer'
  description = 'fixes a confirmed bug and opens the pull request'
  features = {'brog': True}
  extra_secrets = ('github',)
  system_prompt = 'Work from the task you were handed, and open the pull request with [[run pr]].'


# bros/reviewer/__init__.py
from bros.eyebro import Eyebro


class Reviewer(Eyebro):
  name = 'reviewer'
  description = 'reviews a pull request against the repository standards'
  features = {'github': True}
```

Registration names each bro's home:

```toml
# pyproject.toml
[project.entry-points."bro.bros.example"]
triage = "bros.triage:Triage"
fixer = "bros.fixer:Fixer"
reviewer = "bros.reviewer:Reviewer"
```

The persona is the same on every harness:
its prompt, its spells, its credentials, and its use/give authority.
What differs is what the harness brings of its own, and the declaration decides what to do with it.
A Claude session comes with Claude's tools and skills, so the declaration withholds the ones it does not want and adds its namespaces as MCP servers beside the rest;
bro's own loop serves exactly the declared roster.
The model is a launch decision as much as a declaration:
`--llm` takes the [recipe grammar](bro/reference/ride.md#recipe-selection), any part left empty to keep the host's per-bro recipe for the checkout and harness and then the harness's own, or a preset the project names.

## A boundary you can read

Before a session exists, its reach is on paper.
The card above lists the tools and the secrets;
the scope names which stored instance backs each secret for this checkout and this bro, and whether it resolves:

```console
ride scope --bro triage
```

Which instance that is stays out of the repository.
The host store keeps shared defaults in `~/.bro/creds.json`:

```json
{"defaults": ["github+me"]}
```

Home and per-bro overrides live in `~/.bro.json`:

```json
{
  "homes": {
    "acme": {
      "creds": ["brog+github", "github+bot"],
      "bros": {"reviewer": {"creds": ["github+reviewer"]}}
    }
  }
}
```

Inside the container, the session finds:

- `/tree`, a clone on a fresh branch based on the commit the launch names, never your working tree;
- the framework it was launched from, frozen and read-only, so the project need not install it;
- a credential store holding the selected instances its declaration needs and the stored names their preserved references reach, resolved on the host into memory and copied into the container's writable layer.
  A missing required name fails on the host before the container exists;
  a stored name that was not hydrated resolves to `SecretNotFound`;
  the store dies with the container;
- its own `~/.claude` and git configuration, constructed by the launch.
  No host `~/.claude.json`, credentials file, `~/.gitconfig`, or Docker socket.

Give it one more credential for one launch:

```console
dive-in --grant aws 'why did the deploy fail?'
```

Delegation is bounded separately.
A child starts from its own declaration and pinned host configuration, with the request's explicit gift and cap layered over it.
Use and give are separate: a parent can hand browser a profile right without being able to open a webview itself.
Recipient restrictions bound who may receive it and how far it can travel onward.
Passing a credential selects it for the child's store, not the parent's, and needs permission for that option value.
The operator can change bro targets or credentials in a live tree with `ride override`; a resume takes a fresh configuration reading.
The [permission cheat sheet](bro/reference/permissions_cheatsheet.md) covers the usual setups without requiring the model.
The host authorizes every request and journals it, and the child's trail records who summoned it.

Afterwards, every session on every harness is a recorded trail:

```console
rewind show <trail-id>
```

Two boundaries are not drawn:
the container's network is unrestricted, and `--unboxed` runs as the launching user, with scoped credentials as a convenience rather than a security boundary.

## Also in the box

- **Spells.**
  A procedure is a markdown file beside the persona, mounted as a tool and callable by phrase:
  `[[triage #128]]` in any prompt names `spell::triage`, and its body renders per harness.
  Claude's own skills keep working next to them.
- **Holds.**
  A session is told how firmly a human holds it, from `unattended` to `guided`, and behaves accordingly;
  an unattended run can `raise` instead of guessing.
- **Trails.**
  `rewind` reads any run back, a conversation forks and continues, and `ride resume` picks a workspace up where it stopped.
- **Tasks.**
  `dive-in -t 77` opens a session on a tracker task, and the built-in `dev` persona carries the task → PR → land workflow as spells.
- **Personas.**
  `dev`, `eyebro`, `lead`, `terminal`, `devoops`, and `browser` ship ready to derive from;
  `browser` is the semantic interface to webview missions.
- **File types.**
  A persona can mount `bro.files.mcp.toolset` to inspect and read files through sandboxed providers registered in `bro.file_types`.
  `bro-filetypes` supplies born-digital PDFs with text, link, attachment and form-field views; no published persona opts in by default.
- **Artifacts.**
  Peers pass files by content-addressed reference, and reach follows the launch tree.
- **One conditioning model.**
  `when(feature('brog'), …)` in code and `{{when #features contains brog}}` in text evaluate the same facts and fail fast on a typo.

## Status

Two harnesses and two native providers today, footnoted above;
installs pin a commit of this repository, with a package index still to come;
the native loop's third-party skill loader exists with nothing loaded yet.
A session's git authentication covers github.com alone:
a repository on another host attaches with its remote as written and gets none from the session;
a boxed session reaches that remote only where it asks for no authentication, and an unboxed one also through the launching user's own git configuration.

## Read more

- [`AGENTS.md`](AGENTS.md) — the repository map, and the rules every change follows
- [`bro/reference/extending.md`](bro/reference/extending.md) — how to add a bro, a data source, a toolset or a file type (`bro.file_types`), and the entry-point groups they register through
- [`bro/reference/llm_providers.md`](bro/reference/llm_providers.md) — how to adopt a provider or model, including wire contracts, client installation and live probes
- [`bro/reference/ride.md`](bro/reference/ride.md) — the runtime: workspaces, credential delivery, summons, recording
- [`bro/reference/trails.md`](bro/reference/trails.md) — recorded runs, store setup, and reading and administering trails
- [`harnesses/native/harness/bro/native/reference.md`](harnesses/native/harness/bro/native/reference.md) — the bro harness's side of a session: its native loop, tools, resume and in-process surfaces
- [`harnesses/claude/harness/bro/claude/reference.md`](harnesses/claude/harness/bro/claude/reference.md) — the Claude harness's side of a session: Claude Code's argv, state isolation and recorder
- [`bro/reference/permission_model.md`](bro/reference/permission_model.md) and [`bro/reference/permissions.md`](bro/reference/permissions.md) — the abstract model and the shipped permission system
- [`bro/reference/conditions.md`](bro/reference/conditions.md) and [`bro/reference/template.md`](bro/reference/template.md) — conditioning in code and in text
- [`bro/setup/AGENTS.md`](bro/setup/AGENTS.md) — the credential store and the host config

## License

Apache-2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).

[^harness]: Today a bro runs under Claude Code or under bro's own loop.
The harness seam is one class, and more harnesses are coming.

[^llm]: Model providers are installed plug-ins: the native loop runs recipes whose wire has a client; the Claude Code harness runs Anthropic's recipes.
OpenAI runs on the Responses wire and DeepSeek on Chat Completions.
A provider supplies recipes, credentials and pricing; its wire supplies the client and record decoding.
See [running a child on another provider](bro/reference/permissions_cheatsheet.md#run-a-child-on-another-provider).
