# Design: a broker that manages one launch per mission

This file is the specification of [#1304](https://github.com/dzhioev/bro/issues/1304).
It lives on the branch `design/1304-broker-and-launchers`, which is never merged:
the pull request that carries it is its design review only.

Sections 2 to 12 define the system.
Section 13 lists what it removes, and section 14 what it leaves for a launch on another machine.
Sections 15 to 17 say how it may be built, where it lands in the code and how it is tested.
Sections 18 to 20 record the decisions, the details this file fixed on its own, and the evidence it rests on.

Commands carry the names they have at `5c56e4d6`:
`ride` is the command of the managed-workspace runtime, and `bro` the native engine's.
Swapping those two names is [#1577](https://github.com/dzhioev/bro/issues/1577), which follows this work and changes nothing else here.

## 1. Goal, scope and constraints

Goal: every mission is launched the same way, whoever asked for it.
A mission tree is served by one **broker**, which records every mission and manages the launches that run them.
Every mission is first recorded and pending, and is then run by a **launch** of its own: one run of `ride launch <mission id>`, registered with that broker.
What differs between missions is only who opened the mission and who starts its launch:
the operator opens a root and the broker starts its launch at once;
a session opens a mission with a summon, and either the launch of that session starts the new mission's launch, or, for a pending summon, the operator does, when and where they choose.
The launcher cannot tell these cases apart.
A summon that leaves its mission to the operator, the earlier *manual summon*, needs nothing of its own:
no pending file, no second connection, no supervision shape, no refused options.
A mission's result goes to its parent, which for a root is the operator, and every launch leaves one typed record of what happened to it.
The same mechanism is to let a launch run on another machine than its broker later (§14);
this design builds it for launches on the broker's machine.

What it enables, for example:

- Closing an interactive session that a pending summon opened suspends its mission instead of failing it,
  and `ride resume` continues it as the same summoned session ([#363](https://github.com/dzhioev/bro/issues/363)).
- A launch for a mission whose broker has ended is refused by name, and no file is left behind to run against ([#1000](https://github.com/dzhioev/bro/issues/1000)).
- No session is left retrying a broker that is gone, and no launcher writes over a session's terminal ([#1190](https://github.com/dzhioev/bro/issues/1190)).
- A pending summon takes every option an ordinary summon takes, and says whether it wants an interactive session ([#1187](https://github.com/dzhioev/bro/issues/1187));
  the session of its mission gets what every other session has: an artifact view, a mint directory, shared artifacts and a deadline.
- A credential change is one call to the launch that runs the session, which is applied or fails ([#1021](https://github.com/dzhioev/bro/issues/1021)).
- A program that starts `ride solo` reads one result, from a path it names,
  and tells an answer from a raise, a failure, a refusal and an error of the framework itself ([#1317](https://github.com/dzhioev/bro/issues/1317)).
- [#1288](https://github.com/dzhioev/bro/issues/1288) can record a session from its launch and serve its reads from its broker:
  for every session these are two processes in one relation.

Out of scope, each with where it belongs:

- a launch on another machine than its broker: §14 lists what that needs, and none of it is built here;
- moving trail recording out of the session, and a session's own trail reads (#1288):
  the session recorders stay where they are;
- the `raise` object and the usage report in a result (#1317): the result of §9.1 is where they would be added;
- keeping a mission tree alive while its root is away:
  a broker ends with its root mission (§3.1), so a resumed root starts a new tree, as before this design;
- pending summons of mission types other than `bro`:
  the mechanism carries any type (§3.4), and this design turns it on for `bro`;
- the operator talking to a root mission as a session talks to a mission it opened;
- identifying which process of a session sends a request on its channel ([#1308](https://github.com/dzhioev/bro/issues/1308));
- reconnecting a launch to its broker in place after their connection closed (§5.3);
- removing the records, logs and audits that brokers and launches leave (§11):
  how long they are kept is [#1576](https://github.com/dzhioev/bro/issues/1576).

Constraints:

- core imports no other workspace member, and `bro.broker` stays the consumer-neutral messaging layer (`bro/broker/AGENTS.md`);
- backward compatibility of interfaces is not a constraint (`AGENTS.md`, "Conventions"):
  a mission tree and a launch token from before this design are not kept working by the new programs,
  while a workspace from before resumes as its own root (§15);
- a violated assumption fails fast, teardown goes through context managers,
  and no outcome is inferred from a request that timed out (§5.3).

## 2. Concepts

- **Mission** — one unit of work that one worker undertakes.
  Every mission has an id, a mission type, a **parent**, which is the mission whose worker asked for it, or the operator,
  and a **request**: what whoever opened it fixed (§4.2).
  To **open** a mission is to have the broker record it from its request.
- **Mission type** — a registered kind of mission: `bro`, `webview`, `benchmark`.
  A type declares the options a request may set and says what its worker is.
  The code calls it a worker type now (`bro/worker_types.py`); this design uses the one name (§16).
- **Worker** — what undertakes a mission while it runs:
  a **session**, one agent conversation in a workspace, for a `bro` mission;
  a browser container, which the `webview` type declares, for a `webview` mission;
  a job for a `benchmark` mission.
  A mission that is not running has no worker, and a resumed mission gets a new one.
- **Operator** — the party that runs `ride` commands from outside any session:
  a person at a terminal, or a program acting for one.
- **Summon** — a request a worker sends to open a mission; the worker's mission becomes the new mission's parent.
  The mission an **ordinary summon** opens is launched at once, on the machine of its parent's launch.
  A **pending summon** leaves its mission for a launch the operator starts:
  on this machine or, later, another one, by hand or from a program.
  It replaces the *manual summon*.
- **Mission tree** — a root mission and every mission below it.
- **Broker** — the process that serves one mission tree: the `ride along` or `ride solo` process of the tree's root (§3.1).
  It records every mission, routes the messages between a mission's parent and its worker, checks every permission, and manages the tree's launches.
  A broker has a **broker id**.
- **Launch** — one run of `ride launch <mission id>`, the **launcher** (§3.2).
  A launch runs the worker of exactly one mission, and has a **launch id**.
  To **launch** a mission is to start a launch for it;
  a mission has no launch while it waits for one, and a resumed mission has had several.
- **Channel** — a connection to a broker, which the broker provisions and tells apart by its secret.
  A **mission channel** is the one a mission's worker uses (`bro/reference/ride.md`, "The broker channel");
  a **launcher channel** is a launch's (§5.1);
  the **operator channel** is the one the operator's commands use.
- **Configuration snapshot**, or snapshot where the context leaves no doubt — the configuration a tree's launches on one machine work under,
  read once by the first of them (§6.1).
  It was the *reading* of the code and of the permission pages, which take this name (§16).
- **Workspace** — the directory a worker runs in, with its records, under `<runtime root>/workspaces/<name>/` (`bro/reference/ride.md`, "Workspaces").
  A session has one, and so has a `webview` mission's browser container; a job has none.
  A session placed with `join`, a **joined member**, runs in the workspace of its parent's session and keeps its own records under it.
  A workspace's **session record** is the file that holds what a resume needs (`resume.json`); a joined member has none.
- **Result** — how a mission ended, with its text; it goes to the mission's parent (§9.1).
- **Launch record** — the file a launch leaves, saying what happened to it (§9.3).
- **Mission audit** — the broker's durable log of every mission's events, which was the launch audit.
- **Runtime root** — `$XDG_DATA_HOME/ride`, or `~/.local/share/ride` (`bro/workspace/paths.py`).

The terms of the permission model are those of `bro/reference/permission_model.md`:
option, descriptor, atom, authority, base, gift, cap, the use rule, the gift rule and admission checks.
That page takes this file's words for four of its own (§16):

- a principal **opens** a mission with a request, where the page said *starts* and *start request*;
- the principal that opens a mission is its **parent**, where the page said *starter*;
- the atom that permits opening a mission of a type is the type's **type atom**, where the page said *start atom*;
- a request that a mission sends and the operator completes is a **joint request**, where the page said *joint start*.
  Its two steps keep their names, *prepare* and *commit*.

**The operator's limits** are the authority that model checks every act of the operator against, read from the `operator` entry of `~/.bro.json`.
Placement, harness, recipe, hold, talk, summon allowance and artifact ref are those of `bro/reference/ride.md`.

A mission is in one of five **states**, defined in §4.1: pending, running, suspended, ended, refused.

This file, and every surface this design rewrites, keeps four verbs to one meaning each:

- a mission is **opened**, by the operator's root command or by a summon;
- a summon is **sent** by a worker and checked by the broker;
- a mission is **launched**, each time a launch is started for it;
- a worker is **started**, by the launch that runs its mission.

So a summon is never launched, and what a summon opens is a mission and nothing else:
not "a summon", not "a launch", and not a quest, a word this design retires (§10).

## 3. The programs

### 3.1 The broker: `ride along` and `ride solo`

`ride along [flags] <bro> [prompt]` and `ride solo [flags] <bro> <prompt>` start a mission tree and are its broker.
The process resolves its runtime bundle and re-executes into it, as now, and then does this, in order:

1. splits its command line into the root mission's request and the options of the launch (§3.3), refusing a malformed one;
2. mints its broker id, creates its directory `brokers/<broker id>/` under the runtime root and takes that directory's lock, which it holds until it exits (§11);
3. starts its listener, on loopback and on the Docker bridge gateway where that is an address of this machine, as a root's listener binds now;
4. provisions its operator channel and writes `operator.json` in its directory, mode 0600:
   the channel's address with its secret, the broker's runtime reference, its id and its process id;
5. mints the root mission's id and opens the root mission with the request of step 1 and the operator as its parent (§4.2);
6. mints a launch id and starts `ride launch <root mission id> --launch <launch id>` with the options of the launch, from the broker's runtime (§3.3),
   as the broker's child, in the broker's process group and on the broker's terminal and streams.

The broker, its root mission's launch and that launch's worker therefore share the terminal's foreground process group, as a root's process and its session do now.
Ctrl+Z stops the three together and `fg` continues them, whether the terminal sends the stop, an unboxed session's program stops its own group,
or the launch stops its group after a boxed session's detach key (`bro/reference/ride.md`, "Ctrl+Z: suspend and resume").

A broker holds, for its tree:
the journal of missions and their chat, each mission's record (§6.3), its table of launches, deadlines (§4.7), which worker may read which artifact (§8), the operator channel, and the mission and artifact audits.
It holds the declarations of its own installation: the mission types, their options, and the credential kinds.
Its table of launches names, for each launch, its id, its machine and process, its mission and its state.

A broker never reads or writes a workspace, a credential store, `~/.bro.json` or a trail, never talks to a container runtime, and never starts a worker.
The one process it starts is its root mission's launch.
Whatever else a mission needs on a machine, the broker asks of a launch (§5.2).

A broker ends when its root mission has ended or was refused (§4.5), or when it receives SIGTERM or SIGHUP.
A root mission whose launch exits without registering ends `failed` with reason `launch`, and one whose launch is lost ends `lost`,
so neither leaves a broker waiting.

While its root mission's launch owns a terminal, the broker writes its own output to `broker.log` in its directory and forwards SIGINT to that launch, as a root's process does now.
A broker whose root mission's launch owns no terminal, as under a program that started `ride solo`, ends on SIGINT as it does on SIGTERM.

Ending on a signal, it ends its root mission with reason `killed` where that is still running.
Ending in any way, it ends every mission below its root mission (§4.5).
It asks every registered launch to stop its worker and waits for their reports up to 60 seconds,
closes every channel, delivers the root mission's result (§9.1), removes `operator.json`, the snapshot and the tree's artifact store, and releases its lock.

### 3.2 The launcher: `ride launch`

`ride launch <mission id> [options]` runs one mission.
It names no bro and no prompt: the mission's request holds them.
A launch does this, in order:

1. takes the launch id of `--launch`, or mints one, creates `launches/<launch id>/` under the runtime root where what started it has not (below),
   takes that directory's lock and writes the first phase of its launch record (§9.3);
2. finds the broker that lists the mission (§11).
   Exactly one live broker must list it.
   When none does, the launch ends refused with `no running broker lists mission <id>`,
   and when an ended broker's directory lists it, with `mission <id> belonged to broker <broker id>, which has ended`;
3. registers with the broker (§5.1), saying which mission it is for and what its command line asks (§3.3);
4. answers the broker's calls (§5.2): it prepares the mission where the broker asks, and on `start` prepares the worker's workspace, credentials and artifact directories, starts the worker and reports it started.
   Before the first call that needs configuration it loads the tree's configuration snapshot on this machine, or takes it (§6.1);
5. while the worker runs, serves the calls that concern its mission and the missions its worker opens;
6. when the worker has ended, reports that and waits for the broker to release it;
7. keeps or drops the workspace by the rules that hold now, writes the second phase of its launch record, and exits with the status §9.2 gives.

A step that fails ends the launch at step 7 with the outcome §9.2 names for it.
A launcher opens no mission, decides no permission, and does nothing to a mission the broker did not ask for.

A launch is started in one of three ways, and is the same program in each:

- by the broker, for its root mission (§3.1);
- by another launch, when the broker calls `spawn` on it for a mission an ordinary summon opened (§4.2).
  The starting launch creates the new launch's directory with its `launcher.log`,
  and starts the new launch from the runtime it runs itself (§3.3), with no terminal and in a process group of its own;
- by the operator, for a mission a pending summon opened, or to resume a suspended one (§4.6).

Whoever starts a launch learns of its exit: the broker for its root mission's launch, a launch for those it started on `spawn`, which it reports (§5.2).

Its streams:

- an interactive launch, whose worker owns its terminal, writes its own output to `launcher.log` in its directory.
  Before the worker starts and after it has ended it writes to the terminal as well,
  so that the progress of what it prepares, an image build among it, and the resume hint stay on the screen;
- a launch started on `spawn` reads no input and has that `launcher.log` as its output,
  so that what a launcher prints before it fails is kept;
- any other launch writes its log lines to stderr and to `launcher.log`, and nothing to stdout.

A worker that owns no terminal has its output read by its launch, which keeps the tail it reports (§5.2).
A launch that has a stderr of its own, the last kind above, copies that worker's error stream to it as it arrives, where a harness's diagnostics land now.

### 3.3 What a command line fixes

A mission's request holds what the mission is; a launch's options say how this run of it is carried out.

| On `ride along` and `ride solo` | Goes to |
|---|---|
| the bro, the prompt, `--boxed`, `--unboxed`, `--hold`, `--llm`, `--harness`, `--cred`, `--grant`, `--revoke`, `--limit`, `--repo`, `--into`, `--env`, `--session-log` | the root mission's request |
| `along` or `solo` | the request: an interactive session, or a one-shot one |
| `--workspace`, `--tree`, `--drop`, `--keep`, `--no-trails`, `--from-trail`, `--at`, `--record` | the launch, as options of `ride launch` |
| `--runtime-bundle` | the command and the launch it starts (below) |
| `--result` | the command itself (§9.1) |

Five of these need more than a column:

- `--tree`, like `--workspace`, names a place on the launch's machine, so whoever starts the launch gives it.
  It needs an unboxed session without an attachment, which the launch checks when it prepares the mission.
- `--repo` enters the request as the operator gave it, a path made absolute or a URL.
  The launch resolves it to a checkout or a managed mirror, and to its base;
  a path that names no checkout fails the mission with reason `launch` (§4.5).
- `--env NAME=VALUE` additions are the tree's.
  The broker gives the root mission's additions to the launch of every session of the tree, at `start`.
  `--session-log LEVEL` is the addition `BRO_LOG_LEVEL=LEVEL`, as now.
- `--from-trail` and `--at` are the launch's, which alone reads a trail,
  but the trail supplies two defaults of the request:
  in its `prepare` answer (§6.2) the launch takes the harness and the recipe the trail declares where the request sets none,
  and refuses a request whose bro or harness is not the trail's.
- `--runtime-bundle` names the runtime of the command it is given to, `ride along`, `ride solo` or `ride launch`.
  A launch that the broker or another launch starts runs the runtime of what started it,
  which runs that runtime's own `ride` and passes the flag on where its runtime is a given one.

`ride launch <mission id>` takes the options of the launch and `--runtime-bundle`,
and, for a mission a pending summon opened, the operator's overrides of what the summon set:
`--interactive` or `--one-shot`, `--boxed` or `--unboxed`, `--hold`, `--llm`, `--harness`, `--cred`, a credential kind in `--grant` or `--revoke`,
and `--session-log`, which sets that session's own level in place of the tree's.
It refuses every other part of a request, since the mission's parent fixed it,
and `--from-trail`, since a summoned mission continues no trail.
For a mission that no pending summon opened it takes the options of the launch and `--runtime-bundle` alone.

### 3.4 What a mission type gives a launcher

The mechanism is not specific to sessions.
A mission type supplies, and a launcher calls:

- its option declaration, its mapping from request fields to option values, and its defaults, validity and base under a snapshot (§6.2);
- the lowering of an admitted mission into the worker to start on this machine:
  a session's workspace and process or container, a browser container, or a job with its run directory.

A type that accepts pending summons also says how its worker is presented to an operator.
`bro` does: an interactive session runs on the launch's terminal, and a one-shot one runs without it.
`webview` and `benchmark` accept ordinary summons only, as now.

### 3.5 `ride resume` and the other commands

`ride resume [flags] <workspace>` reads the workspace's session record.
Its flags are a resume's now, `--cred`, `--grant`, `--revoke`, `--limit` and `--llm`, with `--record` for the launch and, where the command is a broker, `--result`.

- Where the record names a mission, that mission's broker is running, and the broker reports the mission suspended and last run in this workspace,
  the command replaces itself with `ride launch <mission id> --resume <workspace>` and the flags (§4.6).
- Where that broker reports the mission running, the command refuses, naming the mission's launch: the session is still open.
- Otherwise it is a broker, as `ride along` is:
  it opens a root mission with the request the record holds and the flags of the resume, and starts `ride launch <root mission id> --resume <workspace>`.
  Where the record named a mission, it says in one line why the session starts as its own root:
  that mission's broker is gone, or the mission ended, with its outcome.

`ride missions`, `ride override` and `ride artifact` find their broker under `brokers/` (§11) and reach it over its operator channel, as they reach a root's now.
`ride missions <name>` takes a broker id, a mission id, or the workspace name of a broker's root mission, and lists each mission with its launch.
The other verbs are unchanged.

## 4. A mission's life

### 4.1 States

| State | Meaning | Entered |
|---|---|---|
| pending | recorded, and no worker of it has started | when the broker records it |
| running | its worker runs | when its launch reports the worker started |
| suspended | no worker runs, and a launch may run it again | §4.6 |
| ended | over, with outcome `ok`, or `failed` and a reason | by a result, or one of the ends of §4.5 |
| refused | over without ever having run | when a check refuses it (§4.2) |

Every mission is pending first, the mission of an ordinary summon for the moment it takes to start its launch and prepare its worker.
A mission that was refused, or whose worker could not be started, has no running state in its history, which is how the journal shows that it never ran.
Which launch is registered for a pending mission is a field of its record, not a state.
A session frozen by Ctrl+Z is running: its worker exists.

The journal records these transitions of a mission:
`opened` when it is recorded, `accepted` when the checks made at its opening passed, `started` each time it becomes running,
`suspended`, `ended` and `refused` as it enters those states, and `trail`, `listening`, `override` and `share` as now.
Where the parent is a worker, the broker sends it the marks `accepted`, `started`, `trail`, `listening` and `suspended`, and the result.
A chat message the broker would not route is journaled as `rejected`, which was `refused`;
the reply to any request the broker does not carry out keeps the outcome `denied`.

### 4.2 Opening, checking and starting

The request kind that opens a mission is `open`, which was `launch`.
A mission's request holds its type, the option values whoever opened it set, its gift and cap,
and content no permission governs: the prompt, whether the session is interactive, `into`, `share` refs, the attachment and the environment additions.
A session's default hold follows from that content and its placement:
`unattended` for a one-shot session, and for an interactive one `attended` when boxed and `guided` when unboxed.
The broker records a mission as pending before it checks anything.
A mission is checked in full as soon as its options are complete.

The broker waits for a launch's `prepare` answer without holding back its other requests.
A check that follows one therefore runs against the tree as it then stands:
the mission's own state, which a cancel or the end of its parent may have changed, in which case nothing more is done for it,
and the authorities, which an override may have changed.

**A root.**
The broker opens it from its command line (§3.1) and starts its launch.
When that launch registers, the broker calls `prepare` on it (§6.2) and checks the result as a request by the operator (§6.3).
A failed check makes the mission refused.
Otherwise the broker records the descriptor and authority, provisions the mission channel and calls `start`.

**An ordinary summon.**

1. The broker calls `prepare` on the launch of the parent, which prepares the request in full.
2. The broker checks the prepared request (§6.3).
   A failed check makes the mission refused, and the summon is answered `denied` with the check and the permission it names.
3. Otherwise the broker records the descriptor and authority and sends the `accepted` mark.
   It mints a launch id and calls `spawn` on the launch of the parent,
   which starts `ride launch <mission id> --launch <launch id>` on its machine.
4. When that launch registers, the broker provisions the mission channel and calls `start` on it.
5. The launch starts the worker and reports it, and the mission is running.

A launch that could not be spawned, exited before it registered, or could not start the worker ends the mission `failed` with reason `launch`.
Each is known when it happens: from the answer to `spawn`, from the `exited` report of the launch that spawned it (§5.2), and from the answer to `start`.
The mission's record carries the exit status or signal and the output tail where there is one.
A launch that has not reported its worker started within 1800 seconds ends the mission the same way;
that is the one bound on starting a worker, as now.

**A pending summon** carries `pending: true`.
It may set every option an ordinary summon may, except a placement of `join`, and may say that it wants a one-shot session; it gets an interactive one otherwise.

1. The broker calls `prepare` on the launch of the parent,
   which for a pending summon maps the request's fields to option values, without defaults,
   and supplies what the parent's side contributes: the parent session's current trail id, and the attachment the new mission inherits with the path of the parent's tree.
2. The broker runs the prepare-time checks of a joint request (`bro/reference/permission_model.md`, "Joint requests"):
   the type atom and the values the request set, matched with conditions on unset options counted as met, and the gift's recipients against the parent's own.
   It checks that the parent may read every `share` ref.
   A failed check makes the mission refused.
3. Otherwise the broker keeps the request and sends the `accepted` mark.
   The mission stays pending, without a bound, until the operator starts a launch for it.
   The summon's reply names the mission id and the command, `<runtime>/venv/bin/ride launch <mission id>`:
   the `ride` of the runtime the parent's launch runs, with its `--runtime-bundle` where that runtime is a given one.
4. When a launch registers for it (§4.3), the broker combines the request with the operator's overrides the launch brought:
   for each of them the operator's value replaces the summon's.
   It calls `prepare` on that launch and checks the result as the commit of the joint request (§6.3).
   A failed check leaves the mission pending and releases the launch, which ends refused (§9.2).
5. Otherwise the broker records the descriptor and authority, provisions the mission channel and calls `start`.

### 4.3 Which launch may register for a mission

- A root mission, and a mission an ordinary summon opened, accept the launch with the id the broker minted for them, and no other.
- A pending summon's mission that is pending and has no launch accepts a launch the operator starts.
- A suspended mission accepts a resume that names the workspace its last launch reported, or a restart (§4.6).
- A mission with a registered launch refuses another, and the refusal names that launch and its workspace.
- A running, ended or refused mission refuses a launch, and the refusal names the state.

A registered launch that ends, or whose connection closes, before it reports its worker started is no longer registered.
So where a launch of a pending summon's mission failed, starting another retries it, and two launches never run one mission.

### 4.4 Running

A session reaches its broker over its mission channel exactly as now:
its launch gives it `BROKER_UPSTREAM`, `BROKER_MISSION` and `BROKER_TALK`, and the session's proxy publishes `BROKER_CHANNEL`.
Nothing a session does tells it whether its mission was opened by an ordinary summon, by a pending one, or by the operator.

### 4.5 Ending

A mission ends in one of these ways, and the first that happens decides:

| End | Outcome | What causes it |
|---|---|---|
| result | `ok` | its worker delivers a result; a session does with `answer` |
| raise | `failed`, reason `raised` | its session calls `raise` |
| clean exit, nothing owed | `ok`, without a result | its worker owes no result (§9.4) and exits with status 0 |
| unanswered | `failed`, reason `unanswered` | its worker owes a result, exits with status 0 without one, and cannot be continued (§4.6) |
| exit | `failed`, reason `exit` | its worker exits with another status or by a signal, without a result, and cannot be continued; the record carries the status or signal and the output tail |
| launch | `failed`, reason `launch` | its launch or its worker could not be started (§4.2) |
| lost | `failed`, reason `lost` | its launch is lost, and it is not a pending summon's mission (§5.3) |
| deadline | `failed`, reason `timeout` | §4.7 |
| cancel | `failed`, reason `cancelled` | its parent's `cancel` request |
| parent gone | `failed`, reason `orphaned` | its parent ended, was suspended, or drained its missions (below) |
| signal | `failed`, reason `killed` | the broker received a signal (§3.1); this ends its root mission |

After its own result or raise a worker ends by itself, as now.
For every other end that finds the worker running, the broker calls `stop` on its launch, which ends the worker as a root's teardown ends a child now:
a request to end, a grace period, then a kill.
This holds for every mission alike; no worker is left running without a mission.

When a mission ends or is suspended, every mission whose parent it is ends `orphaned`, and so on down the tree.
A broker's end is that cascade from its root mission.
The workspace of a session ended this way is kept or dropped by the rules that hold now, and a kept one resumes as its own root (§3.5).

A session that is about to exit cleanly while missions it opened still run asks for that cascade first, with the `drain` request it sends now,
since a joined member runs inside that session's container and has to finish before the container goes.
`drain {prepare: true}` bars new missions below the session;
`drain {}` ends every mission below it `orphaned`, the deepest first, and is answered when the launch of each has reported its worker ended.
A mission the session opened before that and whose checks are still under way ends with the rest (§4.2).

### 4.6 Suspension and resumption

Only a pending summon's mission is ever suspended: an operator launched it, so an operator can launch it again.
It becomes suspended, from running, when:

- its launch reports that its worker ended without a result and can be continued.
  For `bro` that is an interactive session whose workspace is kept and holds a session its harness can resume.
  A one-shot session cannot be continued: it ends `unanswered` or `exit`;
- or its launch is lost (§5.3), whatever kind of session it ran.

On suspension the broker records the reason, `closed` or `lost`, sends its parent the `suspended` mark, which wakes the parent's session, and closes the mission channel.
The missions below it end `orphaned` (§4.5), and its deadline keeps running (§4.7).
What its parent sends it meanwhile is journaled, and the resumed session's watch replays it, as it replays retained chat now.
Its parent reads the state with `mission check` and `mission list`, and may end it with `mission cancel` (§10).

A launch writes its mission's id and its broker's id into the workspace's session record when it starts the session.
A suspended mission is run again by `ride resume <workspace>` on the workspace its last launch reported (§3.5):
the new launch registers with the resume, the broker has it prepare the mission again with the operator values the session record holds and the flags of the resume, checks it as in §4.2, and has it start the session, which is summoned as before.
Each lifetime sends its own `trail` mark, and the mission's record names the latest.

A launch that is not that resume may run a suspended mission only as a **restart**, which starts the work over in a new workspace.
`ride launch <mission id>` asks for one only when the workspace the broker names does not exist under its runtime root;
where it exists, it refuses, naming `ride resume <workspace>`.

An ordinary summon's mission whose launch is lost ends `lost`, and so does a root's, which ends its tree:
`ride resume` of a root's workspace starts a new one, as before this design.

### 4.7 Deadlines

A mission's `timeout` option is a number of seconds or `none`.
The deadline is armed when the mission is first running and stays armed while it is suspended.
When it passes, the mission ends `timeout` (§4.5).
The mission of an ordinary summon defaults to 1800 seconds, as now;
a pending summon's mission and a root default to `none`.

## 5. A launch's connection

### 5.1 Registering

A launcher reads `brokers/<broker id>/operator.json`, connects to the operator channel and sends `operator.attach` with its launch id.
It holds the lock the operator's commands hold for their exchanges now, since the operator channel serves one connection at a time.
The broker provisions a launcher channel and answers with its endpoint.
The launcher connects to it and sends `hello`:
its launch id, its mission, its machine, process and runtime, whether it is a resume and of which workspace, and the operator's overrides from its command line.
The broker answers by §4.3, and enters an accepted launch in its table.

Only the operator's user reads `operator.json`, and no container mounts it.
So registering a launch, and with it overriding a pending summon's options, is the operator's act, as committing a manual launch is now;
knowing a mission's id gives no right to launch it.
A launch another launch starts on `spawn` runs as the same user and reads the same file.

The attach handshake of the transport compares the broker protocol revision of both ends.
A launcher of another revision is refused, and the refusal names both revisions and the broker's runtime, whose `ride` the operator runs instead.
Nothing else is compared when a launch registers (§6.3).

### 5.2 Calls

A launcher channel carries requests in both directions, each with an id and answered by exactly one result.
This design bumps the broker protocol revision for it.
A repeated request, by its id, is answered with the first result.
After `hello`, a launch only answers and reports: the broker decides what it does.

From the launch to the broker:

| Request | Says |
|---|---|
| `hello` | §5.1 |
| `started` | its worker started: its workspace, isolation, member name and published ports where it has them |
| `ended` | its worker ended: its exit code or signal, its output tail, and whether it can be continued |
| `exited` | a launch it started on `spawn` exited: that launch's id, its exit code or signal, and the tail of its `launcher.log` |

The broker acts on `exited` only for a launch that never registered (§4.2);
the end of a registered launch reaches it as that launch's own reports, or as its closed connection (§5.3).

From the broker to the launch:

| Request | Asks for |
|---|---|
| `prepare` | what §6.2 lists: for its own mission, for a summon its worker sent, or for a change of its mission's options |
| `spawn` | starting `ride launch` for a mission its worker opened, with the launch id given |
| `start` | starting its worker: the mission's record, its request's content, the tree's environment additions (§3.3) and its mission channel's endpoint |
| `stop` | ending its worker |
| `apply` | a credential or authority change (§7) |
| `store`, `materialize`, `discard` | artifact bytes (§8) |
| `release` | nothing: it carries the mission's final record, after which the launch finishes |

### 5.3 Timeouts, and a closed connection

A request that is not answered within its bound is sent again, with its id, for as long as the connection is open.
Neither end concludes anything from a timeout:
a machine that slept through a wait, for one, answers when it wakes.

A closed connection ends the relation, on both sides:

- the broker treats the launch as lost and takes it out of its table.
  Its mission, where running, is suspended with reason `lost` if a pending summon opened it (§4.6), and otherwise ends `lost`;
  the missions below end `orphaned`, and a call that was waiting on the launch fails.
  A broker whose root mission's launch is lost ends (§3.1).
- the launcher stops its worker, keeps or drops the workspace by the usual rules,
  and ends with the outcome `error` and reason `broker lost` (§9.2), having recorded when the connection closed and how its worker ended.

Where the broker in fact still runs, `ride resume` runs a suspended mission again,
so a connection that closed without cause costs a resume and not the work.
Neither end reconnects in place.

## 6. Configuration and permission checks

### 6.1 The configuration snapshot

A tree has one configuration snapshot on each machine it has launches on.
The first launch of the tree that needs configuration on a machine reads the machine's sources once,
`~/.bro.json` and the credential store's default picks,
and writes them as it read them to `brokers/<broker id>/snapshot.json`, created exclusively.
Every later launch of that tree on that machine loads the file and reads neither source.
Each launch interprets the snapshot with what its own installation declares:
the bros, harnesses, providers, mission types and credential kinds of the runtime it runs, and that installation's home settings, which ship in it.
The file holds the sources unparsed, so launches that run different runtimes read one snapshot, each with its own code.

So a configuration edit never reaches a running tree on the machine the tree started on, as now,
and a launch on another machine works under that machine's configuration.
The snapshot governs every mission launched under it:
its defaults, its base authority, the operator's limits its launch is checked against, and what exists.
A broker takes no snapshot.

`bro/reference/permission_model.md` states the rule as "a root starts with a new reading, and every other mission carries its starter's";
it becomes "a mission carries the configuration snapshot its tree has on the machine its launch runs on".

### 6.2 What a launch supplies

For a request, in its `prepare` answer, a launch supplies:

- the **descriptor**: the request's option values with every default filled in and validity checked, under its snapshot;
- the **resolved recipe**;
- the **base** of the new mission: what the snapshot's configuration and the target's declaration grant, in the recorded form of an authority.
  An entry that permits a bro its own configured credentials stays where it stands in the base and travels by the name of its condition, `configured=<kind>+<instance>`,
  so a `revoke` or a `limit` of a configuration layer bounds it as now;
- the **configured picks** of this request: for each credential kind the target holds under the descriptor's harness and provider, the instance its configuration picks;
- the **operator's limits** of its snapshot;
- the **allowance cap** its configuration sets for the target, and for a root the root allowance;
- whether the target is attachable;
- for a summon, the parent session's current trail id, which the new mission's provenance and the audit carry,
  and the attachment the new mission inherits, with the path of the parent's tree.

A launch maps a bare credential kind in a request's `grant` or `revoke` to the option values that add and drop it;
the request's other `grant`, `revoke` and `limit` entries are the broker's to resolve (§6.3).
A launch that cannot prepare a request answers with the fault, a validity check that failed or a source of its snapshot it could not read or validate,
and the broker treats that as a failed check.

A launch prepares its own mission for a root and for a pending summon's mission, and prepares the missions its worker opens with ordinary summons.
For a pending summon its worker sends, it supplies the option values of the request's fields, that trail id and that attachment (§4.2),
and the configured picks where the request sets both the harness and the recipe.
For a change of its mission's options it supplies the new descriptor and the operator's limits.
A launch computes these with the code that computes them in a root's process now (`ride/ride/authority_scope.py`, `ride/ride/authority_reading.py`).

### 6.3 What the broker checks and records

The broker resolves a request's `grant`, `revoke` and `limit` entries into its gift and its cap under its own declarations,
forwarding a plain grant with the parent's own recipients, as now.
It checks what a launch supplies against those declarations first.
A descriptor, base, gift or cap that names a mission type, an option, a credential kind or a value the broker's installation does not declare is refused, and the refusal names it.
Nothing else of the two installations is compared, so a launch may run a different runtime as long as the requests it prepares stay within what the broker declares.

Then it runs the rules of the permission model, unchanged:

- for an ordinary summon, the use rule and the gift rule against the parent's authority, and the admission checks, the summon allowance among them;
- for a pending summon's mission at its launch, the commit of the joint request:
  the type atom and every option the operator did not override against the parent's authority as it stands,
  the options the operator overrode against the operator's limits the launch supplied,
  the gift rule on the final descriptor, and the parent's allowance;
- for a root, a request by the operator: everything against the operator's limits;
- for `ride override`, the override's checks, against the operator's limits supplied by the mission's launch.

An entry conditioned on `configured=<kind>+<instance>` holds for the request being checked when the configured picks supplied for that request give `<kind>` the instance `<instance>`.
At the prepare-time check of a pending summon for which no picks were supplied it counts as met, as a condition on an unset option does.

A mission's allowance is its parent's less one, lowered to the cap the launch supplied; a root's is the root allowance.

The broker records, per mission: its request, its descriptor and who set each value, its gift and cap, its base, the operator's later gift and cap, its authority, its allowance, and its launch.
It answers a session's `authority` request from that record.

## 7. Credentials

A launch hydrates its worker's credentials from its own machine's store, for the picks in the mission's descriptor,
and checks there that they exist, after the broker admitted the mission.
A missing required instance fails the `start` call, naming it:
a root, or the mission of an ordinary summon, ends `failed` with reason `launch`, and a pending summon's mission stays pending for another launch (§4.3).

A change to a running session, `ride override <mission>`, goes like this:

1. The broker calls `prepare` on the mission's launch for the changed options, checks them (§6.3), and marks the mission as having a change in progress.
   A second override of that mission meanwhile is refused.
2. The broker calls `apply` on that launch, with an operation id and the changed option values or the operator's gift and cap.
3. For a credential change the launch reads the material from its store, publishes it into the session's store with the in-session step that exists now (`bro/reference/permissions.md`, "Credential changes and settlement"),
   and then writes the new values into the workspace's session record in one atomic write.
   For a change of authority alone it only writes the session record.
   That write is the commit point.
   A joined member has no session record: its credential change commits where its store commits, and its change of authority alone in the broker's record.
   The launch gives up, with the session unchanged, when it has not reached the point where the session's store commits within 15 seconds.
4. The launch answers `applied` or an error.
   On `applied` the broker commits its record, journals the change, which the session's watch reports, and answers the operator `applied`.
   On an error it answers `failed` with the reason.
5. The broker waits for that answer as long as the launch is registered.
   When the launch is lost first, the session has been ended (§5.3), and the operator is answered `failed`:
   the session is gone, and the workspace's session record may already hold the change, which the next `ride resume` reports among what changed.

The answer is `applied` or `failed`; there is no third.
No receipt is written, and a workspace is not kept after a clean exit for the sake of one.

## 8. Artifacts

What an artifact ref is, and how one passes between missions, do not change (`bro/reference/ride.md`, "Sharing artifacts between peers"):
a mint reaches the minter and every mission above it, and a share hands a ref down to a mission the sharer opened.
The operator is the root mission's parent (§9.1), and the same two rules serve it:
a mint reaches the operator too, so `ride artifact list` names every ref minted in the tree and `ride artifact fetch` copies any of them out,
and `ride artifact share` hands a path or a ref down to any mission of the tree, as now.
Publishing a ref to the operator is therefore no act of a session's:
the `bro.export` option, the `--export` flags, the `export` field of the `summon` tool and `artifact export` go away.

The work divides:

- the broker keeps **reach**: which worker may read which ref, the tree's byte account and its cap, and the audit;
- a launch keeps **bytes** for its worker: it stores an object when the worker mints, materializes a ref into the worker's view or private copy, and provisions the worker's mint directory and view.

A tree's objects live in one store directory per machine, `brokers/<broker id>/artifacts/` under the runtime root (§11), which every launch of the tree on that machine uses.
Objects are named by their digest and published by a link or a rename from a staging name of their own, so launches write them without a lock.
A view, or an unboxed workspace's private copies, is written under a lock file of its own:
a joined member's launch and the launch of the session it joined materialize into one directory, and two of them placing one ref would collide.

- **Mint**: the broker calls `store` on the minting worker's launch, with the path or the mint-directory entry and the name.
  The launch ingests it and answers its digest and size.
  The broker accounts each digest once, admits its size against the cap and records the reach;
  past the cap it refuses the mint and calls `discard` on that launch, which removes the object.
- **Fetch**: the broker checks reach and calls `materialize` on the fetching worker's launch, which answers the path.
- **Share**, when a mission is opened or to a running one, changes reach alone.
- **A job's run**: when a job ends, the broker calls `store` on its launch for the run directory.
  The ref is the mission's result and reaches the job's parent and the missions above it, as now.
- **The operator**: `ride artifact share` stores a path's content itself and then asks the broker to record it;
  `ride artifact fetch` asks the broker for a ref, which checks that the tree holds it and records the read, and then copies it out itself.

A pending summon's session therefore has a mint directory and a view, and may fetch and be shared with, like any other.
A joined member uses the mint directory and the view of the session it joined.
The broker removes the store directory when it ends.

## 9. Results and records

### 9.1 A mission's result goes to its parent

A mission's result is its outcome, its reason and detail, and its text: the answer for `ok`, the reason given for a raise, the message of a failure or refusal.
Where the parent is a session, the broker delivers it over the parent's mission channel and keeps it in the journal, as now.

Where the parent is the operator, the broker, which is the operator's own `ride along` or `ride solo` process, delivers it itself:

- it writes the **result file**, `brokers/<broker id>/result.json`, and, with `--result <path>`, the same content at `<path>`.
  It writes a first phase when it starts and replaces it when it ends, each by an atomic replace, as a launch record is written (§9.3);
- for a one-shot root that ended `ok` it prints the result's text on stdout, followed by a newline, and nothing else ever;
  the text of any other outcome goes to stderr;
- it exits with the status §9.2 gives for the root mission's outcome.

So `ride solo` prints the answer and nothing before it, where it printed every turn's reply.

The result file, in its second phase:

```json
{
  "broker": "<broker id>",
  "state": "ended",
  "mission": "<root mission id>",
  "type": "bro",
  "outcome": "failed",
  "reason": "timeout",
  "detail": {"timeout": 3600},
  "text": "the mission passed its deadline of 3600 seconds",
  "trail": "<trail id>",
  "workspace": "ride-bro-dev-1a2b3c4d",
  "launch": "<launch id>",
  "resume": "ride resume ride-bro-dev-1a2b3c4d",
  "started_at": "2026-12-10T18:32:38Z",
  "ended_at": "2026-12-10T19:32:40Z"
}
```

The first phase holds `broker`, `state: running`, `mission`, `pid`, `started_at` and the command line.
A file in its first phase whose broker no longer holds its directory's lock means the broker was killed outright or failed too hard to write.

### 9.2 Outcomes and exit statuses

The same outcomes describe a root mission's result and a launch's record, and both commands exit by them:

| Outcome | Means | Reasons | Exit status |
|---|---|---|---|
| `ok` | the mission ended with a result, or cleanly where none was owed | | 0 |
| `suspended` | the mission is suspended and can be resumed; a launch's record only | `closed` | 0 |
| `raised` | its session raised | | 4 |
| `failed` | the mission ended without a result, or its worker could not be prepared or started | `unanswered`, `exit`, `launch`, `lost`, `timeout`, `cancelled`, `orphaned`, `killed` | 1 |
| `refused` | a check kept the mission from running | `usage`; `not launchable` (§4.3); the check and permission a refusal names | 3, and 2 for `usage` |
| `error` | the framework itself failed | `internal`: an exception nothing handled, with its message and the log that holds its trace; `broker error`: the broker answered with one; `broker lost` (§5.3) | 70 |

A broker or a launcher ended by a signal finishes as §3.1 and §5.3 say, writes its file with the outcome the mission then has, and exits with 128 plus the signal's number.
`detail` carries what the reason needs: an exit code and output tail, a signal, the deadline, or the check and permission.

A worker that fails because of a fault in its own harness is not told from any other worker that exits with a failure:
it is `failed` with reason `exit`.

### 9.3 The launch record

Every launch writes `launches/<launch id>/record.json`: its own account of what happened to it, whoever started it.
It writes the first phase as its first act, before it looks for a broker, and replaces the file with the second phase as its last act.
`--record <path>` makes it write both phases to `<path>` as well, each by an atomic replace.

The record is no part of a workspace, so it outlives one that is dropped, and exists for a mission that has none.
A record in its first phase whose launch no longer holds its directory's lock means the launch was killed outright or failed too hard to write;
a program that started the launch and saw it exit reads it the same way.

The first phase:

```json
{
  "launch": "<launch id>",
  "state": "running",
  "pid": 4242,
  "started_at": "2026-12-10T18:32:38Z",
  "command": ["ride", "launch", "<mission id>"],
  "mission": "<mission id>"
}
```

The second phase has `"state": "ended"`, and adds:

- `ended_at`, and `broker`, `type` and `workspace` where the launch got that far;
- `outcome`, `reason`, `detail` and `text`, by §9.2: the mission's, as the broker's `release` gave them, or the launch's own refusal or error;
- `worker`: whether the worker started, its exit code or signal, and whether the launch stopped it and why;
- `trail`: the mission's latest trail id, where it had one;
- `resume`: the command that continues the session, where its workspace is kept;
- `log`: the path of `launcher.log`.

A launch that lost its broker records when the connection closed and what it then did to its worker (§5.3).

### 9.4 Who owes a result

A worker owes its parent a result unless it is an interactive session whose parent is the operator: there the person is in the session.

So a one-shot root's session owes one, as a summoned one-shot session does:
it is given the contract of a session that owes a result, worded for the operator,
`answer` is mounted for it, and a run that ends cleanly without calling it ends `unanswered`.

## 10. What changes inside a session

- **Who waits.**
  The fact a session reads to know whether it owes a result has three values: nobody, a summoning session, the operator.
  The banner's `summoned` row and the contract text name which.
- **A lost channel.**
  When a session's channel refuses connections or has closed, its session watch says so in one waking line,
  `the broker is gone: this session can no longer summon, answer or use artifacts`, and its producer is not started again.
  A read that only timed out still reconnects, as now.
  A session whose launch is alive is ended by it at that point (§5.3);
  the rule matters for a session whose launcher is gone too.
- **The launcher's output** never reaches a terminal while a session owns it (§3.2).
- **The `broker` command** that sends raw requests from inside a session is removed.
  Sessions use `summon`, `mission` and `artifact`, which do not go through it.
- **Summons.**
  `manual` becomes `pending` on the `open` request, the `summon` tool and the `summon` command (`summon --pending`),
  the options a manual summon refused are accepted, and `--one-shot`, `interactive: false` on the tool, asks for a one-shot session (§4.2).
  The summon's reply carries the state `pending`, the mission id and the command of §4.2.
- **One surface for missions.**
  A *quest* was a `bro` mission as the session that opened it sees it, with a command and a set of tools of its own beside the `mission` command.
  The word, the `quest` command and the `bro::quest_*` tools go, and `mission` serves every mission by one rule, which never asks the mission's type:
  - a message is **text** unless the verb is given `--json`.
    Text travels as the object `{"text": …}`, the form a `bro` mission's messages have now, with the `about` member a counter-question adds;
    a value is text when it is such an object or, for a result, a string.
    `memo`, `notice`, `reply` and `ask` take their message as text, and with `--json` as a JSON object, which they send as given;
  - a verb that prints one value, `check` a mission's result and `ask --wait` the reply, prints text.
    Where the value is not text the verb fails, naming `--json`, and exits 2;
    with `--json` it prints the value as JSON, whatever it is;
  - `history` and `list` print JSON, as now: they are views of several values;
  - `check` and `history` take `--wait` and `--timeout`, and `history` takes `--seq`.
    `check` exits 0 with the result of a mission that ended `ok`;
    3 with the state of one that has not ended and 4 with the questions that await the caller, each as a JSON view;
    and 1 for a mission that failed or was refused, with the reason on stderr and, under `--json`, its result on stdout;
  - `mission list` lists the missions of every type, as now, and `--type bro` gives what `quest list` gave;
  - the tools become `bro::mission_check`, `mission_history`, `mission_memo`, `mission_notice`, `mission_reply`, `mission_ask`, `mission_share`, `mission_list`, `mission_cancel` and `mission_watch`,
    each with the parameters and the result of the `quest_` tool it replaces and `mission_id` for `quest_id`.
    They serve a mission of any type and speak text:
    a tool that would return a value that is not text fails, naming `mission … --json`,
    while `mission_history` and `mission_list` return their views as they are;
  - `summon` answers with a mission id, and `self` names the session's own mission on every verb and tool;
  - what a session reads says *mission*: its prompts, the spells, the tool descriptions, the session watch's lines and the status line.
- **A mission's state** reaches its parent as `mission check` and `mission list` show it, and as a line of the session watch.
  A pending or a suspended mission exits and renders as a running one does, with its state named, and `suspended` arrives as a waking line.
- **Artifacts.**
  `artifact export` and the `export` field of the `summon` tool are gone: the operator reads what a session mints (§8).

## 11. State on disk

Under the runtime root:

```
workspaces/<name>/       a worker's tree and records, as now, without the launcher's log
brokers/<broker id>/     what a tree has on this machine
  lock, operator.json, missions/, broker.log, result.json, missions.jsonl, artifacts.jsonl      the broker's own
  snapshot.json                                                                                  §6.1
  artifacts/                                                                                     §8: objects, views, mint directories, job runs
launches/<launch id>/    lock, record.json, launcher.log
runtime/, repos/, trails/, image-locks/ and the harnesses' own directories, unchanged
```

- A directory's `lock` is held by its process for its whole life, so a free lock means the process is gone.
- `missions/` is the index of the mission ids a broker has recorded, one marker per id, which `ride launch` and the operator's commands search to find a mission's broker.
  It replaces the index beside a root's control record.
- `missions.jsonl` is the mission audit and `artifacts.jsonl` the artifact audit, which were `launch/<root>.jsonl` and `artifacts/<root>.jsonl`.
  They, the index, the result file, both logs and every launch record stay after their process ends, and nothing removes them:
  how long they are kept is [#1576](https://github.com/dzhioev/bro/issues/1576).
  The index of an ended broker is what lets a launch for one of its missions be refused by the broker's name (§3.2).
- A broker removes `operator.json`, `snapshot.json` and `artifacts/` when it ends, and `ride clean` removes them for a broker whose lock is free.
- `ride clean` also removes the working files of the layout before this design, and leaves its audits:
  the control records and indexes under `control/`, the pending and claimed records under `launch/`, and the stores under `artifacts/`.
  It does so only once no root of that layout is alive, which a control record that still holds its lock shows.
  Such a tree is addressed with its own runtime's `ride`, since the commands of this design look under `brokers/` alone.

The launcher's log inside a workspace (`session.log`) is gone.
A launch started on `spawn` finds its directory and its `launcher.log` made by the launch that started it (§3.2).

## 12. What changes for a user

| Before | After |
|---|---|
| `summon --manual`, `manual: true` | `summon --pending`, `pending: true`; every option accepted, and one-shot or interactive stated |
| `ride along\|solo --summoned <token> <bro>` | `ride launch <mission id>` |
| a manual launch runs the root's runtime | a launch runs its own; the relayed command still names the runtime of the summoning session's launch |
| closing a manual child fails its mission | it suspends the mission; `ride resume <workspace>` continues it |
| the missions a manual child opens are launched by the root's process | by the child's own launch, on its machine |
| a manual child has no artifact view, no mint directory, no deadline | it has all three |
| a manual child keeps running, without a channel, when its parent cancels it or its root ends | its session is ended, its workspace kept; `ride resume` continues it as its own root |
| missions ended by their parent's exit, or by a root's, read `killed` or `detached` | `orphaned` |
| `ride solo` prints every reply and exits 0 or 1 | it prints the answer; exit statuses by §9.2; `--result <path>` |
| a mission is `accepted`, `started`, `ended` or `denied` | pending, running, suspended, ended or refused |
| `ride override` may answer `uncertain` | `applied` or `failed` |
| `quest …` and the `bro::quest_*` tools | `mission …` and `bro::mission_*` (§10) |
| `--export`, `artifact export` and `bro.export` let a session publish a ref to the operator | removed: the operator reads every ref minted in its tree (§8) |
| the permission pages say *reading*, *start*, *starter*, *start atom* and *joint start* | *configuration snapshot*, *open*, *parent*, *type atom* and *joint request* (§2) |
| `broker request …` inside a session | removed |
| `BROKER_DISABLED` runs a root without a broker | removed: `ride along` and `ride solo` are the broker |

## 13. What goes away

- The pending and claimed records of a manual launch (`ride/ride/pending_launch.py`):
  a pending mission lives in its broker.
- The operator's `commit`, `claim` and `applier` requests, and the `credentials.attach`, `work`, `acknowledge` and `close` requests,
  with the lifetime pipe and the staged request files (`ride/ride/manual_credentials.py`, `ride/ride/credential_overrides.py`):
  §4.2 and §7 replace them.
- `ExpectedSupervisor`, the `expect` primitive and the `Expect` run (`bro/broker/supervisor.py`, `bro/broker/dispatcher.py`, `bro/worker_types.py`):
  the broker supervises every mission through its launch, and holds no worker's process.
- `run_manual_started_party` and the broker-less `_run_direct` (`ride/ride/root.py`), the re-exec into a root's runtime for a token (`ride/ride/cli.py`), and the two branches of `_prepare_session` (`ride/ride/session.py`):
  one launcher runs one mission.
- The root's process spawning every session of its tree (`ride/ride/bro_worker.py:SummonSpawner`, `ride/ride/workspace/spawn.py` as the broker's spawners),
  and its registry of each party's joined members (`PartyMembers`):
  every joined member is a mission below the session it joined, has a launch of its own, and ends with that session by §4.5.
- Every branch on an expected worker: in peer facts, with the claimed-workspace lookups (`ride/ride/peer_facts.py`), in artifacts (`ride/ride/artifacts.py`) and in credential overrides.
- The broker reading workspaces: their metadata, their trail pointers and their trees.
  A launch reports what the broker lists (§5.2) and supplies a parent's trail id (§6.2).
- Credential receipts, their settlement at a resume, and the rule that keeps a spawned workspace with credential-operation records after a clean exit.
- The outcomes `detached` and `uncertain`, the journal state `denied`, and the request kind `launch`.
- The `broker` client command (`bro/broker/cli.py`) and `BROKER_DISABLED`.
- The `quest` command, the `bro::quest_*` tools and the word (`bro/quest.py`): `mission` serves a `bro` mission as they did (§10).
- The `bro.export` option, `--export` on `ride` and on `summon`, the `export` field of the `summon` tool, `artifact export` and the `artifact.export` request kind (§8).
- The words *reading*, *start*, *starter*, *start atom* and *joint start* in the permission pages and in the code that implements them (§2).
- The names that say *launch* for opening a mission, with the code that carries them:
  `LaunchControl`, `LaunchRequest`, `LaunchDenied` and the launch audit become names of a mission, its request and its audit (§16).

## 14. For a launch on another machine

Not built here, and needed before a launch can run on another machine than its broker:

- **Reaching the broker.**
  `ride launch` finds its broker under the runtime root of the broker's machine.
  The operator would carry the broker's address and a secret to the other machine, and the broker's listener would accept connections from it.
- **Relaying mission channels.**
  A session on the other machine cannot reach the broker's port.
  Its launch would accept its session's connections locally and pass them on over its own.
- **Moving artifact objects.**
  The two machines have separate store directories, so an object missing where a worker fetches it would be sent across.
- **Moving an inherited checkout.**
  A summoned mission's clone is made from its parent's, which is a local path;
  between machines the commits would be sent across.
  Until then a launch runs a mission whose parent's tree it cannot read only where the mission is detached.
- **Reconnecting in place.**
  Between machines a closed connection is no evidence that the other end is gone, so both ends would keep their state for a time and the launch would register again.
- **The operator's commands.**
  `ride missions`, `ride override` and `ride artifact` reach a broker on the machine they run on.

Nothing in §3 to §9 assumes one machine except where these items say so:
a launch gets what it runs from its broker's calls and from its own machine, the launch of an ordinary summon's mission is started on its parent's machine, and the broker asks its launches for everything else.

## 15. Landings and rollout

The planning phase settles the stages; this is the order the design suggests.

1. **The boundary, in one process.**
   The root's process calls a launcher interface for everything §3.1 forbids a broker:
   preparing a request, lowering it, stopping a worker, credential material, artifact bytes, and what it reads of a workspace.
   No behaviour changes.
2. **The programs.**
   `ride launch`, the launcher channel, the broker as the root command, the ids, the snapshot, the directories of §11 and the launch record,
   with the states pending, running, ended and refused and the `open` kind, which the broker's order of work rests on (§4.2).
   Every mission gets its own launch, the missions of pending summons run on them, a credential change is one call,
   the operator reads what its tree mints, and what §13 lists of the old launch paths is deleted.
   The permission pages and the code behind them take the words of §2.
3. **The lifecycle, the results and the session's surface.**
   Suspension and resumption, the result of a root, the session watch's lost channel, and the one `mission` surface (§10).

Rollout is a re-sync of each installation, with nothing to deploy: no store and no service changes.
A mission tree started before landing 2 keeps its frozen runtime until it ends, and the command it relays for a manual summon names that runtime's `ride`, which still works.
The new `ride` knows no `--summoned`, and the old one no `ride launch`;
the operator's commands of each reach only the trees of their own layout (§11).
A workspace from before resumes as its own root: a session record that names no mission is read as one.
A session keeps the commands and tools of the runtime it started under, `quest` among them, until it ends.

## 16. Implementation mapping

- `bro/broker/` keeps the wire, the transport, the journal and the dispatcher.
  It gains requests from the host on a channel and the revision bump (§5.2), the states and transitions of §4.1, the `open` kind, and one supervision shape, a mission run by a registered launch.
  A request handler may finish after a call it awaited, which `open` and `drain` need (§4.2, §4.5);
  the `Spawner` and `ChildHandle` ports and `job.py` serve the launcher's side.
- `bro/worker_types.py` becomes `bro/mission_types.py`, with `MissionType` and the `bro.mission_types` entry-point group, under which `ride`, `bench` and `browser` register their types:
  `pending` for `manual`, lowering called by a launcher, no `Expect`, and the names of a mission's request where `LaunchRequest` and `LaunchDenied` said launch.
- `ride/ride/broker.py` (from `broker_root.py`, `launch_control.py`, `operator.py`): the broker that `ride along` and `ride solo` run,
  with opening, registration, the checks of §6.3 after the asynchronous `prepare` step, the table of launches, the mission audit and the result of a root.
- `ride/ride/launcher.py` (from `session.py`, `root.py`, `bro_worker.py`'s lowering, `worker_container.py`, `workspace/spawn.py`): `ride launch`.
- `ride/ride/cli.py`: the split of §3.3, `ride launch`, `ride resume`, and finding a broker under `brokers/`;
  `ride/ride/clean.py`: the sweeps of §11.
- `ride/ride/authority_reading.py`, `authority_scope.py`, `authority_launch.py`: run in the launcher, over a snapshot it loads or takes; the broker keeps declarations and the rules.
  `Reading` and its module take the snapshot's name, and `bro/authority/rules.py` takes the words of §2 for its operations and its refusals.
- `ride/ride/artifacts.py`: split into reach and bytes, with the operator's reach and without export (§8);
  `bro/artifact.py` loses `export`.
- `ride/ride/credential_overrides.py`, `credential_applier.py`: §7.
- `bro/summon.py`, `bro/bro.py`, `bro/mission.py` with what `bro/quest.py` held, `bro/inbox/`, `bro/watches.py`, `bro/workspace/banner.py`, the prompts under `bro/prompts/`,
  and both harnesses' tool rosters and status lines: §10.
- Both harnesses' runners: a one-shot root's result (§9.4).
- What reads `ride solo`'s output or exit status reads the result file instead (§9.1), since a run that ends without `answer` exits 1:
  the benchmark adapter (`benchmark/bro/benchmark/harbor_agent.py`) and the conformance probes (`local/bro/local/conformance_test_helper.py`).
- Docs: `bro/reference/ride.md`, `permissions.md`, `permission_model.md`, `permissions_cheatsheet.md`, `extending.md`, `BOOTSTRAP.md`,
  the spells of `bros/bro` and of `dev` that name a quest, a manual summon or `--summoned`,
  and the `AGENTS.md` files of `bro`, `bro/broker`, `ride`, `ride/workspace`, `benchmark` and `local`.

## 17. Testing

End to end, on one machine and both harnesses where a session is involved:

- a root: `ride solo` answered, raised, killed mid-run, interrupted from its terminal and refused,
  each told apart from its result file after the workspace is dropped, with the exit statuses of §9.2;
- an interactive root stopped with Ctrl+Z and continued with `fg`, unboxed and boxed, on a terminal the test owns;
- a root under `--runtime-bundle`: its launch and the launches below it run the given runtime;
- the mission of an ordinary summon runs under a launch of its own, which its parent's launch started, and leaves a launch record;
  so does a joined member, in the workspace of the session it joined;
- a launcher that exits before it registers fails its mission at once, with its output tail;
- a pending summon's mission launched interactively and one-shot, with options set by the summon and overridden by the operator;
- its session mints, fetches and is shared with, summons in turn, and is ended by its deadline and by its parent's cancel;
- closing it suspends the mission, the parent reads the state, `ride resume` continues it and its answer arrives;
  `ride launch` for it is refused while its workspace exists;
- two launches for one pending mission: the second is refused;
  a launch whose worker could not be started leaves the mission pending for another;
- a session that exits cleanly while missions it opened run: they end `orphaned` before its container goes;
- a launcher killed outright: a pending summon's mission is suspended, an ordinary summon's ends `lost`, and the record stays in its first phase;
- a broker killed outright: every launch ends its worker and records `broker lost`, and a session without a launch reports the lost channel once;
- `ride launch` for a mission of an ended broker is refused by name;
- a credential change applied, refused, and failed by a lost launch;
- two sessions of one party fetch one directory ref at the same moment;
- the operator lists and fetches a ref a summoned mission minted, with no step by its session;
- `mission` on a `bro` mission and on a mission of another type: text sent and printed as text,
  a value that is not text refused without `--json` and printed with it;
- a second launch of a tree reads the snapshot the first wrote, after `~/.bro.json` changed;
- a launcher of another protocol revision is refused when it registers, and a request that names an undeclared credential kind is refused alone.

Unit tests cover the journal's states, the registration rules, the checks with supplied picks, the two phases of both files,
and the sweep of the old layout beside a control record that still holds its lock.

## 18. Decision record

Decided with the owner between 2026-12-10 and 2026-12-13, in this order:

1. One broker per mission tree, with the work on a machine done by launchers, over splitting the tree into linked hosts or keeping a manual child a guest of the root's process.
2. A worker whose mission's parent ends or cancels it, or whose tree ends, is ended like any other.
3. Artifact bytes move to the launcher now.
4. No `--timeout` on `ride`; the timeout of a pending summon's mission is the one the summon sets.
5. A timed-out request is retried; a closed connection suspends the mission and ends the launcher's worker; nothing reconnects in place.
6. Every launch leaves a launch record, a general mechanism, and it has an outcome for an error of the framework itself.
7. The mechanism carries missions of any type; pending summons are turned on for `bro` alone.
8. The operator is a root mission's parent.
9. Brokers and launches have ids of their own.
10. The names: broker, launcher, launch, root mission, mission tree, launch record, pending summon (`summon --pending`), mission type, mission channel.
11. One lifecycle for every mission: pending, running, suspended, ended, refused, the last replacing `denied`.
12. A launch on a machine works under that machine's configuration, permissions included.
13. A fresh launch for a suspended mission is refused while its workspace exists.
14. A one-shot root delivers its result with `answer` or `raise`.
15. Registering compares the protocol revision alone; the broker refuses a request that names what it does not declare.
16. A deadline counts from the first start and through suspension.
17. A credential change is one call that is applied or failed.
18. The session watch reports a lost channel once.
19. The `broker` client command is dropped.
20. The broker is the central entity: it manages launches, which register with it and are driven by it; nothing is detached, and it runs no arbitrary command.
21. `ride launch <mission id>` is the launcher, and names no bro or prompt; a root mission carries the operator's whole request, so every launch is for a recorded, pending mission.
22. A pending summon states whether its session is interactive, and the operator may override it.
23. One launch per mission: the launch of an ordinary summon's mission is started by its parent's launch on the broker's request.
24. One configuration snapshot per tree per machine.
25. A root's result goes to the root command, which is the broker; the launch record is each launch's own account.
26. The request that opens a mission is `open`, and the launch audit is the mission audit.

Decided with the owner in the review of this file, on 2026-12-13 and 2026-12-14:

27. One launch per mission stands at its measured cost, about 1.2 seconds and 50 megabytes a launch (§20).
28. The flags of §3.3: `--session-log` goes with `--env` into the request, `--tree` to the launch, and `--runtime-bundle` to `ride launch` too and down to the launches it starts.
29. A session publishes nothing to the operator: the operator reads every ref minted in its tree, and `bro.export` goes with its flags, field and command (§8).
30. The configuration is a *configuration snapshot*, or a *snapshot* where the context is clear, in the code and the permission pages as here (§2).
31. Records, logs and audits are kept; how long is [#1576](https://github.com/dzhioev/bro/issues/1576) (§11).
32. Registering has no bound: whoever starts a launch reports its exit (§4.2, §5.2).
33. One word names one thing. Mission, summon and launch keep the meanings of §2;
    `quest` is retired for `mission`, which speaks text unless given `--json` and never asks a mission's type (§10);
    and the permission pages say *open*, *parent*, *type atom* and *joint request* (§2).
34. Commands carry the names of `5c56e4d6`; swapping `bro` and `ride` is [#1577](https://github.com/dzhioev/bro/issues/1577), after this work.
35. [#1317](https://github.com/dzhioev/bro/issues/1317) keeps `raise`'s object and the usage report, and is narrowed to them once a root's result has landed.

## 19. Details this file fixes beyond that discussion

The owner accepted items 1 to 19 on 2026-12-13.
The review of the file changed items 8, 10 and 13, which stand here as it left them, and added the items from 20 on, which the owner accepted on 2026-12-14.

1. The chat transition `refused` becomes `rejected`, since a mission's state takes the word; the reply outcome `denied` stays (§4.1).
2. A mission that suspends ends the missions below it, as one that ends does (§4.5).
3. Only a pending summon's mission is suspended: an ordinary summon's whose launch is lost ends `lost`, and a root's ends its tree (§4.6).
4. A one-shot session that exits without a result fails, `unanswered` after a clean exit and `exit` otherwise,
   and a mission whose worker owes no result ends `ok` on a clean exit (§4.5).
5. The broker mints the launch id of a launch it starts or asks for and accepts only that launch for the mission;
   a launch the operator starts mints its own (§3.1, §4.3).
6. A launch registers through `operator.json`, so only the operator's user can (§5.1).
7. The broker takes no snapshot; a mission's launch supplies the operator's limits it is checked against (§6).
8. The snapshot holds the machine's configuration sources as they were read, `~/.bro.json` and the store's default picks, and is written to the broker's directory;
   each launch brings its own installation, home settings included (§6.1).
9. The mission of an ordinary summon is prepared and checked in full at its opening, by its parent's launch, before any launch is started for it (§4.2).
10. The bounds: 60 seconds for a broker's teardown and 1800 seconds for a worker to start (§3.1, §4.2).
11. The split of a root command's flags between the mission's request and the launch (§3.3).
12. The exit statuses, the result file with `--result <path>`, and `--record <path>` for a launch record (§9).
13. The tree's artifact store and its audits live in the broker's directory, and the index, audits, logs and records stay after their process;
    `ride clean` removes the working files a dead broker left (§11).
14. `BROKER_DISABLED` is removed (§12).
15. `ride missions` takes a broker id, a mission id or a root's workspace name (§3.5).
16. The operator's `ride artifact` commands store and copy bytes themselves (§8).
17. `ride resume` of a suspended mission's workspace becomes `ride launch <mission id> --resume <workspace>` (§3.5).
18. The code's worker type is renamed mission type, with its module and entry-point group (§16).
19. The landings of §15.
20. `drain` stays, and the missions it ends read `orphaned` (§4.5).
21. SIGINT ends a broker whose root mission's launch owns no terminal (§3.1).
22. A base travels whole, its configured-credential entries by the name of their condition, and the broker resolves a request's gift and cap itself (§6.2, §6.3).
23. A view is written under a lock file, a mint refused at the cap is removed by `discard`, and a job's run is stored by its launch (§8).
24. `ride clean` leaves the old layout alone while one of its roots lives, and keeps its audits (§11).
25. A joined member has a launch of its own, and commits a credential change where its store commits (§2, §7).
26. An interactive launch writes to its terminal before its worker starts and after it ends, and a launch started on `spawn` writes to its log (§3.2).
27. A launch registers before it takes the snapshot, so a source at fault refuses the mission (§3.2, §6.2).
28. `ride resume` of a workspace whose mission is running refuses (§3.5).
29. The root mission's launch stays in the broker's process group, and a launch started on `spawn` has no terminal and a process group of its own (§3.1, §3.2).
30. After a `prepare` the broker reads the mission's state again, with the authorities (§4.2).
31. A session's default hold follows from its kind and its placement, for a pending summon's mission as for a root (§4.2).
32. `--repo` enters the request as given and the launch resolves it; `--env` additions are the tree's;
    the launch takes a trail's harness and recipe as defaults (§3.3).
33. A workspace from before this design resumes as its own root (§15).

## 20. Assumptions and evidence

Read at `5c56e4d6`:

- A root's process is the broker and the launcher of its whole tree:
  `ride/ride/broker_root.py:run_root_via_broker` composes the dispatcher, launch control, artifacts and the operator channel, and spawns the session as its first worker.
- A manual launch is a second process that commits and claims over the operator channel and runs its session against the summoner's channel:
  `ride/ride/session.py:_prepare_session`, `ride/ride/operator.py:commit_launch`, `ride/ride/root.py:run_manual_started_party`.
- A manual summon refuses placement, harness, hold, timeout, recipe and `share`: `ride/ride/authority_scope.py:option_values`, `ride/ride/launch_control.py:_request`.
- The pending record is a file that nothing removes when its root is killed, and `ride clean` does not sweep it: `ride/ride/pending_launch.py`, `ride/ride/clean.py`.
- An expected worker's disconnect is its death: `bro/broker/supervisor.py:ExpectedSupervisor`.
- The session watch's producer is restarted every second when it is gone, whatever ended it: `bro/watches.py:Store.kept_alive`;
  the reconnect that exists follows a read that timed out (`7d2c48d8`), and the session's proxy exits for good when its upstream closes (`bro/broker/broxy.py`).
- The broker reads workspaces now: `ride/ride/peer_facts.py` opens them for isolation, tree and trail pointer, and `ride/ride/artifacts.py` ingests from a worker's tree.
- Configuration-dependent work is three functions of a type's declaration, its defaults, validity and base (`bro/authority/rules.py:Rules.normalize`, `_mission`),
  and the entries for configured credentials are predicates over a reading (`ride/ride/authority_scope.py:_configured_entries`).
- A reading is a parsed `~/.bro.json`, the store's default picks, the home settings and the installation (`ride/ride/authority_reading.py:Reading.take`);
  the first three are data.
- An authority round-trips through its recorded form except for predicates, which render by name alone (`bro/authority/records.py`, `bro/authority/syntax.py`).
- A summon's mission id is the id of its request, which the requester mints (`bro/broker/AGENTS.md`, "Vocabulary and protocol").
- `answer` is mounted for a summoned session only, and a root's one-shot run completes with no result (`bro/bro.py`, `harnesses/claude/harness/bro/claude/runner.py`).
- The `broker` client command is used by one line of `bro/reference/ride.md` and by tests.
- Requests travel from a peer to the host alone (`bro/broker/brotocol.py`).
- The permission model already calls a worker type a mission type (`bro/reference/permission_model.md`, "Mission types and options").

Read for the review of this file, at the same commit:

- A session that exits cleanly from an interactive run drains the missions it opened, which end `killed`:
  `ride/ride/do_ride.py:_drain_owned_work`, `bro/broker/dispatcher.py:Dispatcher.drain`.
- `--session-log` is the environment addition `BRO_LOG_LEVEL` (`ride/ride/cli.py:_start_mode`),
  and a root's additions reach every session it summons (`ride/ride/launch_control.py`, `ride/ride/bro_worker.py:BroType.launch`).
- Home settings are a package resource of the installation (`bro/workspace/settings.py:home_settings`).
- A configuration layer's caps meet everything beneath them, the configured-credential entries among it
  (`bro/authority/syntax.py:ResolvedLayer.apply`, `ride/ride/authority_scope.py:base`),
  and a plain gift is forwarded through the giver's authority (`bro/authority/syntax.py:Syntax.forward`).
- The operator's commands hold a lock while they use the operator channel, since an accepted attach supersedes the one before it (`ride/ride/operator.py:_operator_client`).
- `quest` is a text view of `bro` missions over the functions of `bro/mission.py` (`bro/quest.py`).
- A session record whose fields are not the loader's is refused (`ride/ride/session.py:SessionSpec.load`).
- The operator reads only what a session exported or the operator shared, while a mint reaches every mission above the minter (`ride/ride/artifacts.py:ArtifactStore`).

The four assumptions the first version of this file left to the planning phase, as that phase found them:

- **A shared terminal.**
  A broker, a launcher and a session chained as §3.1 has them, run under a job-control shell on a terminal of their own:
  Ctrl+Z from the terminal, a session that stops its own process group, and a launcher that stops its group after its session detached
  each stop the three, the shell reports the job stopped, and `fg` continues them.
  A launcher started in a process group of its own has its session stopped at its first read of the terminal, for good.
  An interrupt from the terminal reaches a session that reads it in cooked mode three times, once from the terminal and once from each process that forwards it, where it is twice now.
- **The broker's order of work.**
  The dispatcher's handlers are synchronous and answer through the request in hand (`bro/broker/dispatcher.py:Dispatcher.invoke`, `_supervise`),
  and a read already answers later, through `defer`.
  `open` takes that shape: it records the mission, awaits `prepare`, and checks and records in one step.
  A `cancel`, a `drain` or the parent's end may come between, which §4.2 and §4.5 settle.
- **A launch's cost.**
  A process that imports `ride`'s launch modules and reads the installation takes 1.15 seconds and 50 megabytes resident, in a boxed session on an eight-core host;
  0.65 seconds of it are imports.
  This file had assumed half a second.
  A session's own start still costs several times that.
- **A shared artifact store.**
  120 races of 8 processes through the store's own ingest and commit, over a file, a directory and an empty directory:
  no error, every object matching its digest, nothing left in staging.
  The same races placing one directory ref into one view without the store's in-process lock fail in most processes, on the rename,
  which is why §8 gives a view a lock file.
