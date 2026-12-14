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
- A launcher that is killed outright leaves no session, container or job running for long:
  each is ended by its supervisor within its grace period, or, where job control had stopped it, once it is continued (§4.5).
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
- identifying which process of a session sends a request on its channel ([#1308](https://github.com/dzhioev/bro/issues/1308)):
  a session's connections end at its launch from now on (§4.4), which is where that would be done;
- a launch whose installation declares other mission types, options or credential kinds than its broker's (§5.1):
  the owner means to allow it later, and it needs a design of its own;
- reconnecting a launch to its broker in place after their connection closed (§5.3);
- removing the records, logs and audits that brokers and launches leave (§11):
  how long they are kept is [#1576](https://github.com/dzhioev/bro/issues/1576).

Constraints:

- core imports no other workspace member, and `bro.broker` stays the consumer-neutral messaging layer (`bro/broker/AGENTS.md`);
- backward compatibility of interfaces is not a constraint (`AGENTS.md`, "Conventions"):
  a mission tree and a launch token from before this design are not kept working by the new programs,
  while a workspace from before resumes as its own root (§15);
- a violated assumption fails fast, teardown goes through context managers,
  and no outcome is inferred from the time a request takes (§5.3).

## 2. Concepts

- **Mission** — one unit of work that one worker undertakes.
  Every mission has an id, a mission type, a **parent**, which is the mission whose worker asked for it, or the operator,
  and a **request**: what whoever opened it fixed (§4.2).
  To **open** a mission is to have the broker record it from its request.
- **Mission type** — a registered kind of mission: `bro`, `webview`, `benchmark`.
  A type declares the options a request may set and says what its worker is.
  The code calls it a worker type now (`bro/worker_types.py`); this design uses the one name (§16).
- **Worker** — what undertakes a mission while it runs.
  The framework has three **worker kinds**, and starts and ends a worker of each itself (§3.4, §4.5):
  a **session**, one agent conversation in a workspace, which is a `bro` mission's worker;
  a **container** built from the runtime image, as `webview` declares one for its browser;
  and a **job**, a command on the launch's machine, as `benchmark` declares one.
  A mission that is not running has no worker, and a resumed mission gets a new one.
- **Worker supervisor** — the framework's own process in front of a worker's command:
  the session's entry program (`do-ride`) in a session, and `bro/job_supervisor.py` in a container and for a job.
  It ends its worker when the worker's launch is gone (§4.5), and does nothing else to it.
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
- **Channel** — a connection that its listening end provisions and tells apart by its secret.
  A **launcher channel** is the one connection between a launch and its broker (§5.1);
  a **mission channel** is the one a mission's worker uses (`bro/reference/ride.md`, "The broker channel"),
  which the worker's launch serves and relays over its launcher channel (§4.4);
  the **operator channel** is the one the operator's commands use to a broker.
- **Configuration snapshot**, or snapshot where the context leaves no doubt — the configuration a tree's launches on one machine work under,
  read once by the first of them (§6.1).
  It was the *reading* of the code and of the permission pages, which take this name (§16).
- **Workspace** — the directory a worker runs in, with its records, under `<runtime root>/workspaces/<name>/` (`bro/reference/ride.md`, "Workspaces").
  A session has one, and so has a container; a job has none.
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
3. starts its listener, on loopback alone: only launches and the operator's commands connect to a broker (§4.4);
4. provisions its operator channel and writes `operator.json` in its directory, mode 0600:
   the channel's address with its secret, the broker's runtime reference, its id and its process id;
5. mints the root mission's id and opens the root mission with the request of step 1 and the operator as its parent (§4.2);
6. mints a launch id and starts `ride launch <root mission id> --launch <launch id>` with the options of the launch, from the broker's runtime (§3.3),
   as the broker's child, in the broker's process group and on the broker's terminal and streams.

The broker, its root mission's launch and that launch's worker therefore share the terminal's foreground process group, as a root's process and its session do now.
For a boxed session the third is the client that attaches the terminal to its container, as now: the session's own processes are inside the container (§4.5).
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
A root mission whose launch fails before its worker started ends `failed` with reason `launch` (§4.3), and one whose launch is lost while its worker runs ends `lost`,
so neither leaves a broker waiting.

While its root mission's launch owns a terminal, the broker writes its own output to `broker.log` in its directory and forwards SIGINT to that launch, as a root's process does now.
The launch forwards it to its worker the same way, so an interrupt aimed at either process reaches the worker,
and one the terminal sends to the whole foreground group reaches a worker in that group once from the terminal and once through each of the two (§20).
A broker whose root mission's launch owns no terminal, as under a program that started `ride solo`, ends on SIGINT as it does on SIGTERM.

Ending on a signal, it ends its root mission with reason `killed` where that mission has not ended:
the launch of one that is still pending is given up (§4.3), and the worker of one that runs is ended.
A signal that arrives once the root mission has ended changes nothing: not its result, not the command's exit status, and not the wait below.
Ending in any way, it ends every mission below its root mission, which stops their workers (§4.5).
It waits until every mission of the tree is settled (§4.4), its root mission among them, for up to 60 seconds,
then closes every channel, delivers the root mission's result (§9.1), removes `operator.json`, the snapshot and the tree's artifact store, and releases its lock.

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
4. answers the broker's calls (§5.2): it prepares the mission where the broker asks, and on `start` prepares the worker's workspace, credentials and artifact directories,
   opens the address its worker reaches it at (§4.4), starts the worker and reports it started.
   Before the first call that needs configuration it loads the tree's configuration snapshot on this machine, or takes it (§6.1);
5. while the worker runs, relays what its worker and the broker send each other (§4.4),
   and serves the calls that concern its mission and the missions its worker opens;
6. when the worker has ended, reports that, after everything the worker sent, and waits for the broker to release it;
7. keeps or drops the workspace by the rules that hold now, writes the second phase of its launch record, and exits with the status §9.2 gives.

A step that fails ends the launch at step 7 with the outcome §9.2 names for it.
A launcher opens no mission, decides no permission, and does nothing to a mission the broker did not ask for.

A launcher that receives SIGTERM or SIGHUP ends its worker (§4.5), keeps or drops the workspace by the rules that hold now, writes its record and exits,
without waiting to be released.
SIGINT does the same to a launcher whose worker owns no terminal; one whose worker owns its terminal forwards it (§3.1).
To its broker a launch that ends so is lost (§5.3).
A signal therefore leaves a mission as a kill of its launcher does, and the two differ only in what the launcher itself still gets done.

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
The set of mission types is open: an installation registers them through an entry-point group (§16).
The set of worker kinds is closed (§2), and a launcher starts and ends a worker of each kind itself.
A mission type supplies, and a launcher calls:

- its option declaration, its mapping from request fields to option values, and its defaults, validity and base under a snapshot (§6.2);
- the lowering of an admitted mission into a worker of one kind on this machine:
  for a container, the files of its image, which opens from the runtime image, with its command, its environment and its published ports;
  for a job, its command and environment, which the launcher runs in a run directory;
  and for either, its **grace period**: the seconds its worker has to end once it is asked (§4.5).
  A session is the `bro` type's own worker, which `ride` lowers to a workspace and a process or a container.

A mission type brings no code that starts or ends a worker, where a type could bring a spawner of its own.
A worker that is of none of the three kinds, one on a remote machine for example, is run through a job whose command holds it,
and releases it when the job is asked to end.

A type that accepts pending summons also says how its worker is presented to an operator.
`bro` does: an interactive session runs on the launch's terminal, and a one-shot one runs without it.
`webview` and `benchmark` accept ordinary summons only, as now.

### 3.5 `ride resume` and the other commands

`ride resume [flags] <workspace>` reads the workspace's session record.
Its flags are a resume's now, `--cred`, `--grant`, `--revoke`, `--limit` and `--llm`, with `--record` for the launch and, where the command is a broker, `--result`.

- Where the record names a mission, that mission's broker is running, and the broker reports the mission suspended and last run in this workspace,
  the command replaces itself with `ride launch <mission id> --resume <workspace>` and the flags (§4.6).
- Where that broker reports the mission running, the command refuses, naming the mission's launch: the session is still open.
- Where that broker is running but refuses this `ride`, for its protocol revision or for what it declares (§5.1),
  the command refuses in turn and names the broker's runtime, whose `ride resume` is the one to run.
  It cannot ask how the mission stands, and so starts nothing in that workspace.
- Otherwise it is a broker, as `ride along` is:
  it opens a root mission with the request the record holds and the flags of the resume, and starts `ride launch <root mission id> --resume <workspace>`.
  Where the record named a mission, it says in one line why the session starts as its own root:
  that mission's broker is gone, or the mission ended, with its outcome.

A broker is running while the lock of its directory is held, and `operator.json` there names its runtime (§11).
Any `ride` reads both, whatever its revision, so a broker that is gone is never confused with one that only refuses the command.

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
Otherwise the broker records the descriptor and authority and calls `start`.

**An ordinary summon.**

1. The broker calls `prepare` on the launch of the parent, which prepares the request in full.
2. The broker checks the prepared request (§6.3).
   A failed check makes the mission refused, and the summon is answered `denied` with the check and the permission it names.
3. Otherwise the broker records the descriptor and authority and sends the `accepted` mark.
   It mints a launch id and calls `spawn` on the launch of the parent,
   which starts `ride launch <mission id> --launch <launch id>` on its machine.
4. When that launch registers, the broker calls `start` on it.
5. The launch starts the worker and reports it, and the mission is running.

A launch that could not be spawned, exited before it registered, or could not start the worker fails before its worker started, and §4.3 says what that leaves.
Each is known when it happens: from the answer to `spawn`, from the `exited` report of the launch that spawned it (§5.2), and from the answer to `start`.
The mission's record carries the exit status or signal and the output tail where there is one.

**A pending summon** carries `pending: true`.
It may set every option an ordinary summon may, except a placement of `join`, and may say that it wants a one-shot session; it gets an interactive one otherwise.

1. The broker calls `prepare` on the launch of the parent,
   which for a pending summon maps the request's fields to option values, without defaults,
   and supplies the parent context (§6.2).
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
5. Otherwise the broker records the descriptor and authority and calls `start`.

### 4.3 Which launch may register for a mission

- A root mission, and a mission an ordinary summon opened, accept the launch with the id the broker minted for them, and no other.
- A pending summon's mission that is pending and has no launch accepts a launch the operator starts.
- A suspended mission accepts a resume that names the workspace its last launch reported, or a restart (§4.6).
- A mission with a registered launch refuses another, and the refusal names that launch and its workspace.
- A running, ended or refused mission refuses a launch, and the refusal names the state.

A launch **fails before its worker started** when it cannot be spawned, exits before it registers, answers `start` with a failure, is lost before it reports `started`,
or has not reported `started` 1800 seconds after the `start` call, the one bound on starting a worker, as now.
What that leaves depends on the mission:

| Mission | What a launch that failed before its worker started leaves |
|---|---|
| a root, or the mission of an ordinary summon | the mission ended `failed`, with reason `launch` |
| a pending summon's mission that has never run | the mission pending, with no launch registered |
| a suspended mission | the mission suspended, with no launch registered |

So where a launch of a pending summon's mission failed, starting another retries it, and two launches never run one mission.
A launch that fails so neither arms nor moves the mission's deadline (§4.7).

The broker **gives a launch up** when the bound passes, or when its mission ends while `start` is under way: by a cancel, by its parent's end, or by a signal.
It calls `stop` on that launch, which ends the worker where the launch has started one and abandons the start where it has not.
The launch answers `stop` once no worker of its can appear any more and one that it had started has ended (§4.5), and the broker then calls `release`.
Until it has answered `release`, or is lost, the launch stays registered:
its mission is not settled (§4.4), and no other launch registers for it, so the same wait stands before the next attempt at a mission that stays pending or suspended.
What a given-up launch reports meanwhile, a late `started` among it, is refused,
and a launch that has a report refused, as one that is no longer registered has, ends its worker and exits.

### 4.4 Running

A worker reaches its tree through its launch, which is its proxy.
The launch gives a session `BROKER_CHANNEL`, `BROKER_MISSION` and `BROKER_TALK`, as now, and the address in `BROKER_CHANNEL` is the launch's own.
A launch listens for its worker on loopback,
and for a worker in a container on the container runtime's bridge gateway as well, where that is an address of this machine, as a root's process listens now.
Every client of the session connects there, so no proxy runs inside a session, and `BROKER_UPSTREAM` is gone.
The launch passes on what those connections send, over its launcher channel,
and passes what the broker sends for the worker to the connection it is for, as a session's proxy did.
A job has no mission channel, as now: its launch speaks for it (§8).
Nothing a session does tells it whether its mission was opened by an ordinary summon, by a pending one, or by the operator.

So one connection carries a launch's own calls and reports and its worker's traffic, and every frame on it says which of the two it is.
The launch sets that mark on what it relays, so nothing a worker sends is read as a report of its launch,
and the broker checks what is marked as a worker's against the mission's record, as it checks a worker's requests now.

The launch therefore orders what its broker sees:

- it reports `started` before it relays anything of its worker;
- it reports `ended` only after it has relayed everything its worker's connections carried up to their close.
  A result the worker delivered before it exited is therefore the mission's end (§4.5).

A mission has **ended** once its end is decided and its result has gone to its parent.
The two fall together for a session; a job's result is made only after its run is collected (§8), and its mission reads as running until then.
A mission is **settled** once no launch is registered for it.
A launch is registered from its `hello` until it has answered `release`, or is lost.
Where a launch has started a worker, or was asked to, the broker calls `release` only after the launch reported the worker ended or answered `stop` (§4.3).
So a launch that is still starting a worker counts, whatever state its mission is in.
The worker of a lost launch is ended by that launch, or by its supervisor where the launch is gone (§4.5).
The journal marks both, as now, and `release` is what a launch waits for before it finishes (§3.2).

### 4.5 Ending

A mission ends in one of these ways, and the first that happens decides:

| End | Outcome | What causes it |
|---|---|---|
| result | `ok` | its worker delivers a result: a session with `answer`, and a job by exiting with status 0, on which its run is collected (§8) |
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

After its own result or raise a worker ends by itself, as now; one that has not ended 30 seconds later is stopped.
For every other end that finds the worker running, the broker calls `stop` on its launch.

**How a worker is ended.**
A launch ends its worker in one way, whatever the worker's kind and its mission's type:

1. it asks: it sends SIGTERM to the worker's supervisor, which passes it on to the command;
2. it waits for the grace period the mission type declares (§3.4):
   30 seconds for a session and for `webview`'s container, and 10 for `benchmark`'s job.
   Those are the periods a summoned worker has now; a root's own session, which is killed at once now, gets the 30 seconds too;
3. it kills what is left of the worker: its container, or its processes (below).

A worker that has something of its own to tear down handles SIGTERM, and has the grace period for it.
By then its mission is no longer running, so the time is for what the worker itself holds, and nothing it sends is accepted.
A launch runs the same three steps on its own when it loses its broker (§5.3), when a report of its is refused (§4.3) and when a signal tells it to end (§3.2).

**A worker whose launch is gone.**
A launcher that is killed outright ends nothing, so each worker is started behind its worker supervisor (§2).
The supervisor opens a connection to its launch before it starts the worker's command, and starts nothing without one.
When that connection closes while the command runs, the launch is gone, and the supervisor does what the launch would have done:
it sends its command SIGTERM, waits for the grace period, and kills what is left.
It then removes what its launch had made on the machine for this worker alone (below).
A session's supervisor says, on a terminal the session owns, that its launch is gone, and names `ride resume <workspace>`.
The supervisor does nothing else: a launch that lives ends its worker itself.

Which processes the third step reaches is a matter of process groups, and there are two arrangements:

- for a job and for a container, `bro/job_supervisor.py` starts the command in a process group of the command's own, and adopts the descendants that leave it, as it does now.
  The kill takes that group and those descendants; in a container it is the container's end;
- for a session, a joined member's included, the supervisor is `do-ride`, and the harness runs in `do-ride`'s process group, as now.
  `do-ride` leads that group, and the kill takes it, with one exception:
  a session on the machine itself that runs on its launch's terminal shares the launch's foreground process group,
  since a command outside a terminal's foreground group is stopped at its first read of the terminal (§20).
  There the kill takes two processes by name, `do-ride` and the harness.

A boxed session's group is inside its container, with the container's terminal where it has one,
and on the launch's terminal the client that attaches it to the container stands in its place (§3.1).
A supervisor starts its command behind a gate.
It makes the command's process, which waits before it runs anything of the command,
tells its launch, over their connection, the process ids and start times of itself and of that process,
and opens the gate once the launch has acknowledged them.
A gate whose supervisor is gone closes, and the waiting process then exits without running the command.
So before a worker does any work, its launch can name every process it may have to signal, inside a container too.

A supervisor needs none of its own.
One that dies while its launch lives is, to that launch, a worker that ended, and the launch kills what is left:
the worker's process group where the worker has one to itself, and the harness by its process id and start time where the group is the launch's own.
A container ends with its first process, which its supervisor is, unless the worker is a joined member (below).

A supervisor that job control has stopped acts when it is continued.
A session on a terminal that was stopped with Ctrl+Z when its launcher was killed therefore stays stopped, with its workspace held, until its process group is continued.
`fg` in its shell continues it, and where the launcher was that group's only tie to its shell, as it is for an operator's `ride launch`,
the system hangs the group up and continues it at once (§20).
A container that was paused when its launcher was killed cannot be continued from inside, and stays until something ends it (below).

**A joined member** has neither a container nor a workspace of its own.
Its launch ends it as it ends any session, through the group that the member's `do-ride` leads,
which lies inside the container where the session it joined is boxed.
It never ends that container, which is the joined session's.
A member whose launch and supervisor are both gone ends with that container at the latest;
one joined to a session on the machine itself is then among what this design does not find (below).

**What a gone launch left.**
A launch is gone when the lock of its directory is free (§11).
Its worker may outlive it: for a time, while its supervisor ends it or is stopped, and in a paused container until something ends it.
These marks say whose a worker is:

- a container carries a label that names its launch;
- the supervisor of a session on the machine itself holds the session lock of its workspace, which its launch took and passed to it.
  That lock is therefore free only when both are gone, and its file names the launch and the supervisor's process;
- the supervisor of a member joined to such a session holds the lock of the member's record directory, taken and passed the same way.
  A member in a container holds none: it cannot outlive the container.

What a launch makes on the machine for one worker alone lies in `launches/<launch id>/private/`, which only the operator's user reads:
the credential store it hydrates for a session or a member outside a container, and what that worker's installation step writes.
The directory has a lock of its own, which the launch takes as it makes the directory, before the worker can start, and passes to the supervisor with the worker,
so that lock is held for as long as the launch or the supervisor may still use what lies there.
The launch removes the directory when its worker has ended, and the supervisor removes it after ending a worker whose launch is gone.
A launch that starts, and `ride clean`, remove the `private/` of a gone launch only once that lock is free:
at once where the launcher was killed before its supervisor started, and not while a supervisor still ends its worker, or is stopped.
Neither a launch record nor a launcher's log holds credential material.

A launch starts a session in a workspace only once nothing of an earlier session is left there.
What a living launch holds there refuses the `start`, as now.
What a gone launch left, the new launch ends or waits out:
it ends a container left on that workspace, by the three steps above, and the members joined in it end with it;
and it waits for the session lock, and for the member locks under that workspace, for as long as the session's grace period.
A lock that is still held then fails the `start`.
The failure names the process that holds the lock and says whether it is stopped: a stopped session is the operator's to continue in its terminal, or to kill.
`ride clean` ends the containers of gone launches the same way.

What this design does not find is on the machine itself:

- the processes of a session, a member or a job whose launcher and supervisor were both killed outright, which a resume of that workspace does not see either;
- what the harness of a session on its launch's terminal had started itself, where that harness was killed and did not end by itself.
  Those processes stay in the terminal's foreground group, which a launch cannot signal without signalling itself and its broker.

Apart from those, a worker outlives its launch only until its supervisor, the next launch on its workspace or `ride clean` has ended it.

When a mission ends or is suspended, every mission whose parent it is ends `orphaned`, and so on down the tree.
A broker's end is that cascade from its root mission.
The workspace of a session ended this way is kept or dropped by the rules that hold now, and a kept one resumes as its own root (§3.5).

A session that is about to exit cleanly while missions it opened still run asks for that cascade first, with the `drain` request it sends now,
since a joined member runs inside that session's container and has to finish before the container goes.
`drain {prepare: true}` bars new missions below the session;
`drain {}` ends every mission below it `orphaned`, the deepest first, and is answered when every mission below the session is settled (§4.4).
A mission with no launch registered settles as it ends.
One with a registered launch settles when that launch has been released or is lost,
whether its worker ran, was still being started, or belongs to a mission that had ended before and is still stopping.
A mission the session opened before that and whose checks are still under way ends with the rest (§4.2).

### 4.6 Suspension and resumption

Only a pending summon's mission is ever suspended: an operator launched it, so an operator can launch it again.
It becomes suspended, from running, when:

- its launch reports that its worker ended without a result and can be continued.
  For `bro` that is an interactive session whose workspace is kept and holds a session its harness can resume.
  A one-shot session cannot be continued: it ends `unanswered` or `exit`;
- or its launch is lost (§5.3), whatever kind of session it ran.

On suspension the broker records the reason, `closed` or `lost`, and sends its parent the `suspended` mark, which wakes the parent's session.
The missions below it end `orphaned` (§4.5), and its deadline keeps running (§4.7).
What its parent sends it meanwhile is journaled, and the resumed session's watch replays it, as it replays retained chat now.
Its parent reads the state with `mission check` and `mission list`, and may end it with `mission cancel` (§10).

A launch writes its mission's id and its broker's id into the workspace's session record when it starts the session.
A workspace **holds** a mission while its session record names that mission and that broker.
A suspended mission is continued by `ride resume <workspace>` on the workspace that holds it, which is the one its last launch reported (§3.5):
the new launch registers with the resume, the broker has it prepare the mission again and checks it (§6.4), and has it start the session, which is summoned as before.
The launch starts it only once nothing of the last session is left in the workspace (§4.5).
A resume is interactive, as now, whatever kind of session ran before.
Each lifetime sends its own `trail` mark, and the mission's record names the latest.

A launch that is not that resume may run a suspended mission only as a **restart**, which starts the work over in a new workspace.
`ride launch <mission id>` asks for one only when there is no session to continue:
the workspace the broker names is gone, no longer holds the mission, or holds no session its harness can continue,
as after a launch that was lost before the harness had recorded one.
Otherwise it refuses, naming `ride resume <workspace>`.
`ride resume` of a workspace that holds the mission but no session to continue refuses as it does now, and names `ride launch <mission id>`.
A restart never takes the name of a workspace that exists.

An ordinary summon's mission whose launch is lost ends `lost`, and so does a root's, which ends its tree:
`ride resume` of a root's workspace starts a new one, as before this design.

### 4.7 Deadlines

A mission's deadline is its type's `timeout` option, with the values and the default the type declares, as now:
a `bro` mission's is a number of seconds or `none`, and defaults to 1800 seconds for the mission of an ordinary summon and to `none` for a pending summon's mission and for a root;
`webview` defaults to `none` and `benchmark` to twelve hours.
The deadline is armed when the mission is first running and stays armed while it is suspended.
When it passes, the mission ends `timeout` (§4.5).

## 5. A launch's connection

### 5.1 Registering

A launcher reads `brokers/<broker id>/operator.json`, connects to the operator channel and sends `operator.attach` with its launch id.
It holds the lock the operator's commands hold for their exchanges now, since the operator channel serves one connection at a time.
The broker provisions a launcher channel and answers with its endpoint.
The launcher connects to it and sends `hello`:
its launch id, its mission, its machine, process and runtime, a digest of what its installation declares (below),
whether it is a resume and of which workspace, and the operator's overrides from its command line.
The broker answers by §4.3, and enters an accepted launch in its table.
That connection is the launch's only one to its broker: what its worker and the broker send each other travels on it too (§4.4).

Only the operator's user reads `operator.json`, and no container mounts it.
So registering a launch, and with it overriding a pending summon's options, is the operator's act, as committing a manual launch is now;
knowing a mission's id gives no right to launch it.
A launch another launch starts on `spawn` runs as the same user and reads the same file.

A broker and its launches agree on two things, and a launcher that differs in either is refused when it registers:

- the broker protocol revision, which the attach handshake of the transport compares;
- what their installations declare: the mission types, each type's options with their domains, and the credential kinds, which `hello` carries as a digest.
  A recorded authority names sets of these, `bro.add=*` every credential kind for one, so it means the same to both ends only where both declare the same.

The refusal names what differs and the broker's runtime, whose `ride` the operator runs instead.
A launch may otherwise run another runtime than its broker's.
A launch whose installation declares something else is not served by this design (§1).

### 5.2 Calls

A launcher channel carries requests in both directions, each with an id that pairs it with its one result,
and beside them what the launch relays for its worker, marked as such (§4.4).
An id is unique among the requests one end has open on the connection, and means nothing once its result has arrived.
This design bumps the broker protocol revision for it.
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
| `start` | starting its worker: the mission's record, its request's content, its parent context (§6.2) and the tree's environment additions (§3.3) |
| `stop` | ending its worker (§4.5) |
| `apply` | a credential or authority change (§7) |
| `store`, `publish`, `discard`, `materialize`, `locate` | artifact bytes (§8) |
| `release` | nothing: it carries the mission's record as it then stands, after which the launch finishes |

### 5.3 Waiting, and a closed connection

No request is sent twice.
A call stays open until its one result arrives or the connection closes, and neither end concludes anything from how long that takes:
a machine that slept through a wait, for one, answers when it wakes.
The few bounds this design sets each have an outcome of their own, named where they apply:
on a worker's start (§4.3), on a worker's end (§4.5), on the commit of a credential change in a session's store (§7) and on a broker's teardown (§3.1).

A closed connection ends the relation, on both sides:

- the broker treats the launch as lost and takes it out of its table.
  Its mission, where running, is suspended with reason `lost` if a pending summon opened it (§4.6), and otherwise ends `lost`;
  the missions below end `orphaned`, and a call that was waiting on the launch fails.
  Where its worker had not started, §4.3 says what the mission is left as.
  A broker whose root mission's launch is lost ends (§3.1).
- the launcher ends its worker (§4.5), keeps or drops the workspace by the usual rules,
  and ends with the outcome `error` and reason `broker lost` (§9.2), having recorded when the connection closed and how its worker ended.

Where the broker in fact still runs, `ride resume` runs a suspended mission again,
so a connection that closed without cause costs a resume and not the work.
Neither end reconnects in place.

The one close that is no loss follows `release`:
the broker closes a launch's channel once the launch has answered `release`, and a launch that has answered it finishes with what `release` carried.
A channel that closes in any other state is a loss to the end that sees it,
the channel of a launcher that a signal told to end among them (§3.2).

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
- for a summon, the **parent context**, which only the parent's launch knows and the new mission's launch needs to start its worker:
  the parent session's current trail id, which the new mission's provenance and the audit carry;
  the parent session's workspace, its isolation and, for a joined member, its member name, which a join needs;
  the path of the parent's tree on the machine and the path the parent's worker sees it at;
  and the attachment the new mission inherits.
  A path in the request's content that the parent's worker named as it sees it, a job's configuration for one, reaches the new launch as a path on the machine:
  the parent's launch translates it, and refuses one outside its tree.

A launch maps a bare credential kind in a request's `grant` or `revoke` to the option values that add and drop it;
the request's other `grant`, `revoke` and `limit` entries are the broker's to resolve (§6.3).
A launch that cannot prepare a request answers with the fault, a validity check that failed or a source of its snapshot it could not read or validate,
and the broker treats that as a failed check.

A launch prepares its own mission for a root and for a pending summon's mission, and prepares the missions its worker opens with ordinary summons.
For a pending summon its worker sends, it supplies the option values of the request's fields and the parent context (§4.2),
and the configured picks where the request sets both the harness and the recipe.
For a change of its mission's options it supplies the new descriptor and the operator's limits.
A launch computes these with the code that computes them in a root's process now (`ride/ride/authority_scope.py`, `ride/ride/authority_reading.py`).

### 6.3 What the broker checks and records

The broker resolves a request's `grant`, `revoke` and `limit` entries into its gift and its cap under its own declarations,
forwarding a plain grant with the parent's own recipients, as now.
Those declarations are the launch's too (§5.1), so what a launch supplies means to the broker what it meant to the launch:
a set written `*` in a base names the same members at both ends.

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

### 6.4 A mission resumed or restarted in its tree

A suspended mission that a launch runs again (§4.6) is the mission it was.
The broker's record is what it is rebuilt from, and the workspace's session record is read for none of it:
that record holds what a resume of the workspace as its own root needs (§3.5).

- Its parent, the values, gift and cap its parent set, and the operator's gift and cap from overrides (§7) stay as recorded.
- On a **resume** the operator's option values stay too, and the flags of the resume change the operator's part as an override does:
  `--cred`, a credential kind in `--grant` or `--revoke`, and `--llm` change option values,
  and a permission in `--grant`, `--revoke` or `--limit` replaces the entries of that name in the operator's gift and cap, as the flags of `ride resume` do for a root now.
  A resume continues a conversation, so the harness and the resolved recipe of the recorded descriptor stand,
  whatever the resuming launch's installation would default to: the launch computes no default for either again,
  and a launch whose installation lacks that harness fails the `prepare`.
  `--llm` replaces the recipe only where the session's harness can continue the conversation under the new one,
  which the launch checks as a resume checks it now: a session of the native harness is refused a recipe on another wire.
- On a **restart** the overrides on the `ride launch` command line are the operator's option values, as at a first launch (§4.2), in place of the recorded ones.
  A restart has no conversation to continue, and takes its harness and its recipe as a first launch does.

The broker then has the launch prepare the mission and checks it as the commit of its joint request (§6.3):
the parent's part against the parent's authority as it then stands, and the operator's part against the operator's limits the launch supplies.
A failed check leaves the mission suspended and releases the launch, which ends refused.

`bro/reference/permission_model.md` says "a resumed mission is a root".
That holds for a workspace resumed as its own root; for a mission resumed or restarted in its tree the page takes the rule of this section.

## 7. Credentials

A launch hydrates its worker's credentials from its own machine's store, for the picks in the mission's descriptor,
and checks there that they exist, after the broker admitted the mission.
A missing required instance fails the `start` call, naming it:
a root, or the mission of an ordinary summon, ends `failed` with reason `launch`, and a pending summon's mission stays pending for another launch (§4.3).

A change to a running session, `ride override <mission>`, goes like this:

1. The broker marks the mission as having a change in progress as the request arrives, before it calls anything,
   and refuses another override of that mission until this one is answered.
   What the mission's own worker asks meanwhile is checked against its authority as recorded, which the change has not touched yet.
2. The broker calls `prepare` on the mission's launch for the changed options and checks them (§6.3).
   A failed check answers the operator `failed`, with the check.
3. The broker calls `apply` on that launch, with an operation id, the deadline for the session's store to commit, 15 seconds ahead,
   and the changed option values, the operator's gift and cap, or both.
4. For a credential change the launch reads the material from its store and has the in-session step that exists now publish it into the session's store
   (`bro/reference/permissions.md`, "Credential changes and settlement").
   That step works under the store's lock, one operation at a time, and commits by replacing the store's index.
   It is the one that keeps the deadline: past the deadline and before that commit it refuses the operation and records the refusal,
   so that asking it again answers the same.
   After the commit it finishes what the change publishes beside the index, the files and the environment that a credential kind's hooks write,
   and repeats that work until it is done, as now.
   Only then does it answer `committed`, and only then does the store's lock pass to a later operation, so the work of two changes never interleaves.
   The launch asks until it has one of the two answers, committed or refused, since a client it gave up on proves nothing about the step.
   A launch that can get neither, because the session's process or container no longer answers, ends the worker (§4.5).
5. The launch answers `applied` once the step has answered `committed`, or at once for a change of authority alone, and `failed` where the step refused.
   `applied` therefore says that the session finds the new material in its store and in what its hooks publish.
   On `applied` the broker commits its record, journals the change, which the session's watch reports, and answers the operator `applied`.
   On `failed` nothing has changed, and it answers `failed` with the reason.
6. After it has answered `applied`, the launch writes the mission's values into the workspace's session record in one atomic write,
   so that a later resume of that workspace as its own root starts from them.
   It writes one record at a time, and always the values as they stand after the latest change it answered `applied`:
   a write that is repeated after a later change carries the later values, so an older change never overwrites a newer one.
   It repeats a write that fails until one succeeds or the launch ends, and a launch that ends without it says so in its launch record.
   A joined member has no session record and skips this step.
7. The broker waits for the `apply` answer as long as the launch is registered and the mission runs.
   Where the launch is lost or the mission ends first, the change is dropped, a late answer is ignored, and the operator is answered `failed`: the session is gone (§5.3).
   `ride override` waits for that one answer with no bound of its own.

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
- a launch keeps **bytes** for its worker: it stages and publishes an object when the worker mints, materializes a ref into the worker's view or private copy, and provisions the worker's mint directory and view.

A tree's objects live in one store directory per machine, `brokers/<broker id>/artifacts/` under the runtime root (§11), which every launch of the tree on that machine uses.
An object enters it only once the broker has admitted it.
Until then it is a staged copy under `artifacts/staging/<launch id>/`, which belongs to that launch:
the launch removes its staging directory when it ends, and a launch that starts removes those of launches that are gone, which their free locks show (§11).
Objects are named by their digest and published by a link or a rename from their staged copy, so launches write them without a lock.
A view, or an unboxed workspace's private copies, is written under a lock file of its own:
a joined member's launch and the launch of the session it joined materialize into one directory, and two of them placing one ref would collide.

- **Mint**: the broker calls `store` on the minting worker's launch, with the path or the mint-directory entry and the name.
  The launch stages a copy and answers its digest and size.
  The broker accounts each digest once and admits a new one's size against the cap.
  It then calls `publish`, on which the launch moves the staged copy to its object name, or drops it where that object is there already, and records the reach;
  or, past the cap, it refuses the mint and calls `discard`, on which the launch drops the staged copy.
  A launch lost between its answer and its `publish` leaves the account holding a size that may not have been published, which errs toward refusing.
- **Fetch**: the broker checks reach and calls `materialize` on the fetching worker's launch, which answers the path.
- **Locate**: the broker checks reach and calls `locate` on that launch, which answers the path where the ref is materialized already, or that it is not, and places nothing.
- **Share**, when a mission is opened or to a running one, changes reach alone.
- **A job's run**: a job delivers no result of its own, so the broker makes it, in this order.
  First the end is decided, by whichever cause of §4.5 comes first: the job's own exit, a cancel, the deadline or its parent's end.
  The broker notes that reason, and no later cause changes it.
  Then it has the launch end the job where it still runs (§4.5), and `store` and `publish` its run directory.
  Last it delivers the one result:
  `ok`, with the run's ref and size, where the job exited with status 0 of its own accord;
  `failed` otherwise, with the noted reason, `exit`, `timeout` or `cancelled` among them, and with the run's ref and size in the detail.
  Until that result is delivered the mission has not ended (§4.4): `mission check` shows it running, and nothing else is sent to its parent.
  Where the run cannot be collected, by a failed `store` or a refusal at the cap, the result is `failed`, with the noted reason, or `output` where the job itself had ended well,
  and the launch keeps the run directory, whose path the detail names.
  Where the launch is lost before the run is collected, the result is `failed` with the noted reason, or `lost` where none was noted, and its detail says that the run was not collected.
  A collected run's directory is removed by its launch when it is released.
  The ref reaches the job's parent and the missions above it, as now.
- **The operator**: `ride artifact share` does a launch's part of a mint itself:
  it stages the path's content in a staging directory it holds a lock on, asks the broker to admit it, publishes it, and reports that, on which the broker records the reach.
  `ride artifact fetch` asks the broker for a ref, which checks that the tree holds it and records the read, and then copies it out itself.

A pending summon's session therefore has a mint directory and a view, and may fetch and be shared with, like any other.
A joined member uses the mint directory and the view of the session it joined.
The broker removes the store directory when it ends.

## 9. Results and records

### 9.1 A mission's result goes to its parent

A mission's result is its outcome, its reason and detail, and its text: the answer for `ok`, the reason given for a raise, the message of a failure or refusal.
Where the parent is a session, the broker delivers it over the parent's mission channel and keeps it in the journal, as now.

Where the parent is the operator, the broker, which is the operator's own `ride along` or `ride solo` process, delivers it itself:

- it writes the **result file**, `brokers/<broker id>/result.json`, and, with `--result <path>`, the same content at `<path>`,
  in two phases, the second an atomic replace of the first, as a launch record is written (§9.3).
  `<path>` is this invocation's own: its caller names a path where no file exists.
  The command publishes the first phase there as its first act, whole and exclusively:
  it writes it to a file beside `<path>` and gives it that name by an operation that fails where a file exists,
  so the name appears with its full content or not at all, and a kill in between leaves at most the file beside it.
  It looks for `--result` on its command line before it parses the rest or resolves its runtime,
  and the runtime it then re-executes into carries on with that file, and does not create it again.
  A path where a file exists refuses the run, with reason `usage`, and leaves that file as it was.
  A file the command cannot create, or a second phase it cannot write there, makes it exit with status 70, whatever else happened.
  So whatever lies at such a path afterwards is this run's, however the command ended, a kill before its first act included:
  no file means that it did not get as far as creating one, a first phase that it was killed outright or failed too hard to write, and a second phase is its outcome;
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

The first phase holds `state: running`, `pid`, `started_at` and the command line, and gains `broker` and `mission` in a second write once the broker has minted them.
A file in its first phase whose process is gone means the command was killed outright or failed too hard to write:
the broker's directory lock shows it where the file names a broker, and the `pid` otherwise.

### 9.2 Outcomes and exit statuses

How a mission stands has one vocabulary, and the journal, the reply to a parent, the files and the exit statuses each say it in their own form:

| The mission | In the journal | To a parent session | `outcome` and `reason` in a file | Exit status |
|---|---|---|---|---|
| ended with a result, or cleanly where none was owed | `ended`, `ok` | `result{ok}` | `ok` | 0 |
| raised | `ended`, `failed`, reason `raised` | `result{failed}`, reason `raised` | `failed`, `raised` | 4 |
| ended in another way of §4.5 | `ended`, `failed`, with its reason | `result{failed}`, with its reason | `failed`, with that reason | 1 |
| was refused by a check | `refused` | `result{denied}`, with the check | `refused`, with the check and the permission | 3 |
| is suspended | `suspended`, `closed` or `lost` | the `suspended` mark | `suspended`, with that reason | 0 |

The reasons of `failed` are those of §4.5 and §8: `raised`, `unanswered`, `exit`, `launch`, `lost`, `timeout`, `cancelled`, `orphaned`, `killed` and `output`.

A command can also end in a way that is no mission's:

| What stopped the command | `outcome` and `reason` | Exit status |
|---|---|---|
| its command line was malformed, or named a `--result` or `--record` path where a file exists (§9.1) | `refused`, `usage` | 2 |
| a file it was told to write, with `--result` or `--record`, could not be created, or not be written in its second phase (§9.1) | `error`, `output file`, in the command's own directory where it has one | 70 |
| a launch could not register: no running broker lists the mission, or the mission accepts no launch (§4.3) | `refused`, `not launchable` | 3 |
| a launch failed before its worker started and left its mission pending or suspended (§4.3) | `failed`, `launch` | 1 |
| a launcher was told to end by a signal (§3.2) | `failed`, `killed` | 128 plus the signal's number |
| the framework itself failed | `error`, with `internal`, `broker error` or `broker lost` (§5.3) | 70 |

`internal` is an exception nothing handled, with its message and the log that holds its trace; `broker error` is one the broker answered with.

A root's result file carries its root mission's row, or a row of the second table.
A launch record says two things and keeps them apart (§9.3):
as `outcome` and `reason`, what happened to that launch, which is its mission's row where the launch ran the mission to that end or to its suspension, and a row of the second table otherwise;
and as `mission_state`, how the mission stood when the launch last heard from its broker.
So a launch that lost its broker records `error`, `broker lost`, whatever became of its mission,
and a failed attempt on a pending summon's mission records `failed`, `launch`, with the mission `pending`.
Each command exits by its own `outcome` and `reason`.

A broker that a signal ends before its root mission has ended ends that mission `killed`, whether it was pending or running (§3.1):
its result file carries that row, and it exits with 128 plus the signal's number, as a launcher does by the row above.
A signal that arrives once the root mission has ended changes neither the file nor the exit status, which are that end's.
`detail` carries what the reason needs: an exit code and output tail, a signal, the deadline, a run's ref, or the check and permission.

A worker that fails because of a fault in its own harness is not told from any other worker that exits with a failure:
it is `failed` with reason `exit`.

### 9.3 The launch record

Every launch writes `launches/<launch id>/record.json`: its own account of what happened to it, whoever started it.
It writes the first phase as its first act, before it looks for a broker, and replaces the file with the second phase as its last act.
`--record <path>` makes it write both phases to `<path>` as well, under the rule `--result` follows (§9.1):
the path is this invocation's own, and the launch looks for the flag and publishes the first phase there before it parses the rest or resolves its runtime.
The runtime it re-executes into carries on with that file and with its launch id.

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
- `outcome`, `reason`, `detail` and `text`, by §9.2: what happened to this launch;
- `mission_state`: the mission's state as the broker last gave it, in `release` or before, or `unknown` where the launch never heard it;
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
- **No proxy in a session.**
  A session's clients connect to its launch, at the address in `BROKER_CHANNEL` (§4.4).
  The `broxy` process a session ran and `BROKER_UPSTREAM` are gone.
- **A session ends with its launch.**
  A session whose launch has lost its broker is ended by that launch (§5.3),
  and one whose launch is gone is ended by its own supervisor, which says so on a terminal the session owns and names `ride resume <workspace>` (§4.5).
  The session watch's producer ends with the channel and is not started again, where it was restarted every second;
  a read that only timed out still reconnects, as now.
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
  artifacts/                                                                                     §8: objects, staging, views, mint directories, job runs
launches/<launch id>/    lock, record.json, launcher.log, and private/ while its worker runs (§4.5)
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
- `ride clean` ends and removes a container whose label names a launch whose lock is free, and removes the `private/` of such a launch (§4.5).
- `ride clean` also removes the working files of the layout before this design, root by root, and leaves its audits:
  a root's control record and index under `control/`, its artifact store under `artifacts/`, and the pending and claimed records of its manual summons under `launch/`.
  It removes a root's files only while that root's workspace holds no session lock.
  A root of that layout takes that lock before it creates any of them and holds it until it exits,
  so a free lock, or a workspace that is gone, means no process uses them any more, and a control record's own lock, which is taken later, is not asked.
  A tree of that layout that still runs is addressed with its own runtime's `ride`, since the commands of this design look under `brokers/` alone.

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
| a root killed outright leaves its sessions, containers and jobs running | each is ended by its supervisor, within its grace period once it runs (§4.5) |
| a session runs a proxy process of its own, `broxy` | its launch is its proxy (§4.4) |
| a mission type may bring the code that starts and kills its worker | it declares a container or a job, with a grace period (§3.4) |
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
- The proxy inside a worker: the `broxy` command, as a session's daemon and as the wrapper of a container's command (`bro/broker/broxy.py`, `bro/launch/broxy.py`),
  and `BROKER_UPSTREAM`: a launch is its worker's proxy (§4.4).
- A mission type's own spawner, the `Spawn` run (`bro/worker_types.py`), and each spawner's own way to kill what it started
  (`ride/ride/workspace/spawn.py`, `bro/broker/job.py`): a launcher ends a worker of any kind by one routine (§4.5).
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
- **Another installation.**
  A machine of its own is likely to run an installation that declares other things than the broker's, which §5.1 refuses.
  Allowing that needs a design of its own (§1).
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
a launch gets what it runs from its broker's calls and from its own machine, a worker reaches no one but its own launch (§4.4),
the launch of an ordinary summon's mission is started on its parent's machine, and the broker asks its launches for everything else.

## 15. Landings and rollout

The planning phase settles the stages; this is the order the design suggests.

1. **The boundary, in one process.**
   The root's process calls a launcher interface for everything §3.1 forbids a broker:
   preparing a request, lowering it, stopping a worker, credential material, artifact bytes, and what it reads of a workspace.
   A mission type declares a worker of one kind with its grace period, and one routine ends a worker of any kind (§3.4, §4.5).
   No behaviour changes but one: a root's own session is asked to end, and given its grace period, before it is killed.
2. **The programs.**
   `ride launch`, the launcher channel, the broker as the root command, the ids, the snapshot, the directories of §11 and the launch record,
   with the states pending, running, ended and refused and the `open` kind, which the broker's order of work rests on (§4.2).
   Every mission gets its own launch, which is its worker's proxy, and every worker runs behind its supervisor (§4.4, §4.5).
   The missions of pending summons run on such launches, a credential change is one call,
   the operator reads what its tree mints, and what §13 lists of the old launch paths is deleted.
   The permission pages and the code behind them take the words of §2.
3. **The lifecycle, the results and the session's surface.**
   Suspension and resumption, the result of a root, and the one `mission` surface (§10).

Rollout is a re-sync of each installation, with nothing to deploy: no store and no service changes.
Four rules keep apart what runs across a landing.

**A tree speaks one protocol revision.**
Every landing that changes what travels between a broker, a launch and a worker bumps the broker protocol revision:
landing 2 does, and landing 3 does again, for the `suspended` mark, the resume and what a one-shot session owes.
A launch registers only with a broker of its own revision (§5.1), and a worker runs the runtime of its launch,
so a broker, its launches and their workers are never of two revisions.
A launch of another revision is refused with the broker's runtime named, whose `ride` runs that mission.
The same holds for what an installation declares (§5.1):
a change that adds or drops a mission type, an option or a credential kind changes the digest,
so a tree that started before it refuses a launch from an installation synced across it, and names its own runtime.
Within a landing every stage leaves a whole that works:
a stage that renames a state, a request kind, a command or an entry-point group changes every reader in the repository with it,
among them the mission types that `ride`, `bench` and `browser` register and the clients in `bench/bro/bench/job.py` and `browser/bro/webview/` (§16).

**A tree started before a landing keeps its frozen runtime until it ends.**
A tree from before landing 2 relays, for a manual summon, a command that names that runtime's `ride`, which still works.
The new `ride` knows no `--summoned`, and the old one no `ride launch`;
the operator's commands of each layout reach only the trees of that layout (§11).
A session keeps the commands and tools of the runtime it started under, `quest` among them, until it ends.

**A workspace is read by the `ride` that resumes it.**
A session record that names a given runtime bundle is resumed by that bundle's own `ride`, as now, whatever its age.
Any other record is read by the invoking installation's `ride`, which from landing 2 on reads two shapes.
One is its own, in which the mission and the broker are optional and a record without them is a root's;
landing 3 keeps that shape, and so reads what landing 2 wrote.
The other is the shape before this design, which it reads once.
It settles a credential operation that record holds as pending as the old runtime would, by its receipt, the one place a receipt is still read;
it drops the `export` value, and reads the gift and cap entries that name `bro.export` by the two rules below;
and it resumes the session as its own root.
The record is rewritten in the new shape when the launch starts the session, and not before, so a resume that fails earlier leaves it as it was.
From then on an older `ride` refuses it as unreadable, as it refuses any record it does not know, and a record that predates resolved recipes stays refused, as now.
A re-sync back to an older commit therefore keeps every workspace that the newer `ride` has not resumed.
A record that names a mission is resumed by §3.5 from landing 2 on.
The `ride` of landing 2 therefore already refuses, with the broker's runtime named, where that mission's broker is running and refuses it,
so a `ride` synced back from landing 3 starts no root over a session that a newer broker holds suspended.

**`bro.export` leaves the permissions with the stage that removes the option.**
No mission sets the option from then on, so an entry that names it means what it meant for a mission that left it unset, and two kinds of entry differ:

- an entry whose permission is the option itself governed what no longer exists, and is dropped;
- an entry that conditions another permission on the option, as `@dev for bro{export}` does, still governs that permission, and is **specialized**:
  a pattern that requires the option set matches nothing and leaves its clause, and a pattern that requires it unset loses that condition.
  A clause left without a pattern supplies nothing.
  So a `limit` emptied this way still covers its permission and retains nothing of it, which is what a `revoke` of that permission says, and nothing is widened,
  as cutting the condition out of the pattern would widen it.

A workspace's record of the shape before this design is read once by both rules (above).
`~/.bro.json` is the operator's to change.
Every `ride` from that stage on refuses a layer that names the option, as it refuses one that names any option no type declares now:
at its start in the layers it validates then, the general ones, the user's and its installation home's, and in another home's layer when a mission binds it.
The refusal names the entry and its layer, says which of the two kinds it is, and gives the specialized entry to write in its place.
A tree that started before keeps its frozen runtime and the configuration it read at its start.
The rollout of that landing looks for the name in `~/.bro.json` before it re-syncs an installation.

**The benchmark adapter runs a bundle of its own commit's format.**
The adapter reuses a bundle built earlier as long as its manifest format is the adapter's (`benchmark/bro/benchmark/bundle.py`), whatever sources built it.
The stage of landing 3 that changes what `ride solo` prints and exits with changes the adapter with it and raises that format,
so a bundle built before it is stale, and is rebuilt or refused before a trial runs it.
The conformance probes run their own checkout's `ride`, and change in the same stage.

## 16. Implementation mapping

- `bro/broker/` keeps the wire, the transport, the journal and the dispatcher.
  It gains requests from the host on a channel, the mark that tells a launch's frames from its worker's, and the revision bump (§4.4, §5.2),
  the states and transitions of §4.1, the `open` kind, and one supervision shape, a mission run by a registered launch.
  A request handler may finish after a call it awaited, which `open`, `drain` and an override need (§4.2, §4.5, §7).
  The two barriers of `supervisor.py`, before `started` and at a worker's end, go: a launch orders what it sends (§4.4).
  The routing of `broxy.py` serves the worker side of a launch, and the `broxy` command goes;
  the `Spawner` and `ChildHandle` ports and `job.py` serve the launcher's side, where one routine ends a worker of any kind (§4.5).
- `bro/worker_types.py` becomes `bro/mission_types.py`, with `MissionType` and the `bro.mission_types` entry-point group, under which `ride`, `bench` and `browser` register their types:
  `pending` for `manual`, lowering called by a launcher, a `Job` or a `Container` with its grace period as a type's run, no `Expect` and no `Spawn`,
  and the names of a mission's request where `LaunchRequest` and `LaunchDenied` said launch.
- `bro/job_supervisor.py`: the worker supervisor of a job and of a container,
  with a connection to its launch as the owner's handle beside the pipe it reads now.
  `ride/ride/do_ride.py` is a session's, on the same code, and starts no proxy (`bro/launch/broxy.py` goes, and `BROKER_UPSTREAM` with it).
- `ride/ride/broker.py` (from `broker_root.py`, `launch_control.py`, `operator.py`): the broker that `ride along` and `ride solo` run,
  with opening, registration, the checks of §6.3 after the asynchronous `prepare` step, the table of launches, the mission audit and the result of a root.
- `ride/ride/launcher.py` (from `session.py`, `root.py`, `bro_worker.py`'s lowering, `worker_container.py`, `workspace/spawn.py`): `ride launch`,
  with the address its worker reaches it at and the relay behind it (§4.4).
- `ride/ride/workspace/docker.py`: the label that names a container's launch;
  `ride/ride/workspace/model.py`: a session lock that names its launch and passes to the session's supervisor (§4.5).
- `ride/ride/cli.py`: the split of §3.3, `ride launch`, `ride resume`, and finding a broker under `brokers/`;
  `ride/ride/clean.py`: the sweeps of §11.
- `ride/ride/authority_reading.py`, `authority_scope.py`, `authority_launch.py`: run in the launcher, over a snapshot it loads or takes; the broker keeps declarations and the rules.
  `Reading` and its module take the snapshot's name, and `bro/authority/rules.py` takes the words of §2 for its operations and its refusals.
- `ride/ride/artifacts.py`: split into reach and bytes, with the operator's reach and without export (§8);
  `bro/artifact.py` loses `export`.
- `ride/ride/credential_overrides.py`, `credential_applier.py`, and the in-session step in `bro/base/credential_apply.py`, which gains the deadline: §7.
- `bro/summon.py`, `bro/bro.py`, `bro/mission.py` with what `bro/quest.py` held, `bro/inbox/`, `bro/watches.py`, `bro/workspace/banner.py`, the prompts under `bro/prompts/`,
  and both harnesses' tool rosters and status lines: §10.
- The clients of other mission types follow each rename in the stage that makes it (§15):
  `bench/bro/bench/job.py` reads mission states and imports `bro.quest`, and `browser/bro/webview/cli.py` and `mcp.py` send the request kind and read states.
- Both harnesses' runners: a one-shot root's result (§9.4).
- What reads `ride solo`'s output or exit status reads the result file instead (§9.1), since a run that ends without `answer` exits 1:
  the benchmark adapter (`benchmark/bro/benchmark/harbor_agent.py`, with the manifest format of `bundle.py`, §15) and the conformance probes (`local/bro/local/conformance_test_helper.py`).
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
  one lost after it registered and before its worker started leaves a root or an ordinary summon's mission `failed`, and a pending summon's mission pending;
- a worker that answers and exits at once: the mission ends `ok`, since its launch reports `ended` after the answer;
- a boxed session summons and answers through its launch, under a broker that listens on loopback alone;
- a frame that a worker writes with its launch's mark is relayed as the worker's, and refused;
- a mission cancelled while its `start` is under way: the launch is given up, and what it started is stopped;
  a `drain` that meets such a launch is answered only when it has been released;
- a pending summon's mission launched interactively and one-shot, with options set by the summon and overridden by the operator;
- its session mints, fetches and is shared with, summons in turn, and is ended by its deadline and by its parent's cancel;
- closing it suspends the mission, the parent reads the state, `ride resume` continues it and its answer arrives;
  `ride launch` for it is refused while its workspace exists;
- two launches for one pending mission: the second is refused;
  a launch whose worker could not be started leaves the mission pending for another;
- a session that exits cleanly while missions it opened run: they end `orphaned` before its container goes;
- a launcher killed outright: its session, unboxed and boxed, its container and its job each end within their grace period;
  a pending summon's mission is suspended, an ordinary summon's ends `lost`, and the record stays in its first phase;
- a launcher sent SIGTERM ends its worker and writes its record, and its mission is left as by the kill;
- a worker that handles SIGTERM ends within its grace period, and one that ignores it is killed when the period has passed;
- a supervisor killed outright: its launch reports the worker ended, and its container is gone;
- a joined member whose launcher is killed ends alone, joined to a boxed session and to an unboxed one, and the session it joined runs on;
- a session stopped with Ctrl+Z whose launcher is killed: under an operator's `ride launch` it ends at once;
  under a root it ends when `fg` continues it, and a resume meanwhile fails, naming the stopped process;
- a launcher killed outright leaves no `private/` directory once its supervisor has ended the session,
  and `ride clean` removes one that a launcher killed before its worker started left;
- `ride resume` of a workspace whose launcher was just killed waits for the session to end and continues it;
  where its container was left paused, the resume ends the container first, and `ride clean` removes such a container;
- a broker killed outright: every launch ends its worker and records `broker lost`;
- `ride launch` for a mission of an ended broker is refused by name;
- a credential change applied, refused, refused past its deadline with a second ask answering the same, and failed by a lost launch;
  two overrides of one mission at once: the second is refused;
  two in a row while the session record cannot be written: the record ends with the second's values;
- a job that exits with status 0, one that fails, and one whose run cannot be collected, each with the result §8 gives;
  a job that is cancelled and one past its deadline: one result each, with that reason and the run's ref, and `mission check` shows it running until then;
- a ref located before and after it was fetched, and a mint whose launch is killed before it publishes: nothing of it stays in the store;
- two sessions of one party fetch one directory ref at the same moment;
- the operator lists and fetches a ref a summoned mission minted, with no step by its session;
- `mission` on a `bro` mission and on a mission of another type: text sent and printed as text,
  a value that is not text refused without `--json` and printed with it;
- a second launch of a tree reads the snapshot the first wrote, after `~/.bro.json` changed;
- a launcher of another protocol revision, and one whose installation declares another credential kind,
  are each refused when they register, with the broker's runtime named.

- a workspace of the shape before this design resumed: a pending credential operation settled by its receipt, an `export` value dropped, and the session its own root;
- `--result` and `--record` paths: the file is created before a malformed command line is refused, a path where a file exists refuses the run and leaves that file,
  a path that cannot be created gives exit status 70 before anything runs, and a command killed before its first act leaves no file;
- a resume under a `ride` whose default harness is another one keeps the session's harness and recipe;
- `ride resume` of a record whose broker runs but refuses the command refuses in turn, with the broker's runtime named;
- `~/.bro.json` with an entry that names `bro.export` refuses a new tree, naming the entry and the entry to write in its place;
  a record of the old shape whose cap conditions `@dev` on `export` resumes as a root that may not summon `@dev`;
- `do-ride` killed in an unboxed session on its launch's terminal: the launch kills the harness by its identity, and neither itself nor its broker;
  a supervisor killed before it opened its gate leaves no process of its command;
- the `private/` of a session whose launcher was killed is left alone by `ride clean` while its supervisor still ends the session, and removed after;
- SIGTERM to a broker whose root mission is still pending ends it `killed`;
  after the root's answer it changes neither the result file nor the exit status.

Unit tests cover the journal's states, the registration rules, what a launch that failed before its worker started leaves, the checks with supplied picks,
the routine that ends a worker of each kind, the digest of an installation's declarations,
the mapping of §9.2, the two phases of both files, and the sweep of the old layout beside a root whose workspace still holds its session lock.

## 18. Decision record

Decided with the owner between 2026-12-10 and 2026-12-13, in this order:

1. One broker per mission tree, with the work on a machine done by launchers, over splitting the tree into linked hosts or keeping a manual child a guest of the root's process.
2. A worker whose mission's parent ends or cancels it, or whose tree ends, is ended like any other.
3. Artifact bytes move to the launcher now.
4. No `--timeout` on `ride`; the timeout of a pending summon's mission is the one the summon sets.
5. A timed-out request is retried; a closed connection suspends the mission and ends the launcher's worker; nothing reconnects in place.
   Decision 39 replaced its first clause.
6. Every launch leaves a launch record, a general mechanism, and it has an outcome for an error of the framework itself.
7. The mechanism carries missions of any type; pending summons are turned on for `bro` alone.
8. The operator is a root mission's parent.
9. Brokers and launches have ids of their own.
10. The names: broker, launcher, launch, root mission, mission tree, launch record, pending summon (`summon --pending`), mission type, mission channel.
11. One lifecycle for every mission: pending, running, suspended, ended, refused, the last replacing `denied`.
12. A launch on a machine works under that machine's configuration, permissions included.
13. A fresh launch for a suspended mission is refused while its workspace exists.
    §19 item 37 refined this: while that workspace holds a session to continue.
14. A one-shot root delivers its result with `answer` or `raise`.
15. Registering compares the protocol revision alone; the broker refuses a request that names what it does not declare.
    Decision 40 replaced it.
16. A deadline counts from the first start and through suspension.
17. A credential change is one call that is applied or failed.
18. The session watch reports a lost channel once.
    Decision 37 replaced it.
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
36. A launch holds one connection to its broker, which carries its own calls and its worker's traffic, told apart on the wire,
    and the launch is its worker's proxy: no proxy runs in a session, and a broker listens on loopback alone (§4.4, §5).
37. A worker lives no longer than its launch.
    A launch ends a worker of any kind by one routine, SIGTERM, the grace period its type declares and a kill,
    and a worker supervisor in front of every worker's command does the same when its launch is gone (§4.5).
    This replaces decision 18: a session whose launch is gone ends, and its watch has nothing to report.
38. The framework owns three worker kinds, a session, a container and a job.
    A mission type declares a worker of one, and brings no code that starts or ends it (§2, §3.4).
39. No request is sent twice: a call waits for its result, or for its connection to close.
    This replaces the first clause of decision 5 (§5.3).
40. A launch registers only where its installation declares what its broker's does, by a digest beside the protocol revision.
    This replaces decision 15; a launch across installations that declare different things needs a design of its own (§5.1, §14).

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

The design review on the pull request added these, which follow from the decisions above:

34. What a launch that failed before its worker started leaves, the 1800 seconds counted from `start`, and how the broker gives a launch up (§4.3).
35. A launch orders what its broker sees: `started` before anything of its worker, and `ended` after everything its worker sent;
    a mission is ended, then settled, and `drain` and a broker's end wait for settled (§4.4, §4.5, §3.1).
36. A worker that has not ended 30 seconds after its own result is stopped (§4.5).
37. A restart needs that no session can be continued, not only that the directory is gone, and never takes an existing workspace's name (§4.6).
38. A mission resumed or restarted in its tree is rebuilt from the broker's record, and checked again as the commit of its joint request (§6.4).
39. Deadlines and their defaults are each type's own (§4.7).
40. A launch listens for its worker on loopback, and for one in a container on the bridge gateway where the machine has that address (§4.4).
41. An override is marked in progress as it arrives; the session's store keeps the deadline and answers the same when asked again;
    the session record is written after `applied`, and retried (§7).
42. A mint is staged, admitted and then published, and what is staged belongs to its launch; `locate` places nothing;
    a job's result is made by the broker from its end and its collected run (§8).
43. One mapping from a mission's state to the journal, the reply, the files and the exit statuses;
    a launch record says what happened to the launch and, apart, how its mission stood (§9.2, §9.3).
44. A named `--result` or `--record` file is published whole, at a path where no file exists, before anything else is parsed,
    and the runtime the command re-executes into carries on with it (§9.1, §9.3).
45. Each landing that changes the protocol bumps its revision; the session record keeps one shape from landing 2 on and the old shape is read once;
    the benchmark bundle's manifest format rises with `ride solo`'s output (§15).
46. The old layout is swept root by root, by the root workspace's session lock (§11).
47. The parent context: what the parent's launch tells the launch of a mission its worker opened (§6.2).
48. A launcher that a signal tells to end ends its worker, writes its record and exits, and is lost to its broker, as one that was killed (§3.2, §9.2).
49. The grace periods are those of now: 30 seconds for a session and for `webview`'s container, and 10 for `benchmark`'s job (§4.5).
50. A worker supervisor starts nothing without a connection to its launch, and a session's names `ride resume` when its launch is gone (§4.5, §10).
51. A container carries a label that names its launch, and the supervisor of a session on the machine holds its workspace's session lock, which names the launch.
    A launch ends a container that a gone launch left on its workspace and waits out a session lock so held, and `ride clean` ends such containers (§4.5, §11).
52. The processes of a worker on the machine whose launcher and supervisor were both killed outright are not found (§4.5).
53. A launch stays registered until it has answered `release` or is lost, and a mission is settled when none is registered, so a start under way counts (§4.3, §4.4).
54. A joined member is ended through the process group its supervisor leads, never through its container, and outside a container holds a lock of its own (§4.5).
55. A session's supervisor on a terminal stays in its launch's process group; one that job control stopped acts when it is continued,
    and a lock it still holds fails a `start` with its process named (§4.5).
56. What a launch makes on the machine for one worker lies in `launches/<launch id>/private/`,
    which the launch, its supervisor, a later launch or `ride clean` removes (§4.5, §11).
57. The in-session step finishes a credential kind's hooks before it answers `committed`, and the session record takes the latest values (§7).
58. A job's end is decided, its run collected and one result delivered, and it reads as running until then (§8).
59. A resume keeps the harness and the resolved recipe of the conversation it continues (§6.4).
60. `ride resume` refuses, naming the broker's runtime, where the mission's broker runs but refuses the command (§3.5, §15).
61. An entry of `~/.bro.json` that names `bro.export` refuses a new tree from the stage that removes the option,
    and an entry that conditions another permission on it is specialized at the option unset, there and in a record of the old shape (§15).
62. A signal ends a root mission `killed` where it has not ended, a pending one included, and changes nothing once it has (§3.1, §9.2).
63. A named file that cannot be created, or not written in its second phase, gives exit status 70, and a path where a file exists is refused (§9.1, §9.2).
64. A root's own session gets the grace period of a summoned one (§4.5, §15).
65. The two arrangements of a worker's process group, the identity a supervisor reports of its command,
    and what a launch cannot signal in its own foreground group (§4.5).
66. `private/` has a lock that passes to the supervisor, and is removed by a holder of it or once it is free (§4.5).
67. A supervisor starts its command behind a gate, and opens it once its launch has acknowledged the command's identity (§4.5).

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

Read for the decisions of 2026-12-14, at the same commit:

- A session's clients reach the broker through a proxy process inside the session, which holds one upstream connection and exits for good when it closes.
  A container's command runs under the same program's `run` wrapper, which forwards SIGTERM
  (`bro/broker/broxy.py`, `bro/launch/broxy.py`, `ride/ride/worker_container.py`).
- A root's process listens on loopback, and on the Docker bridge gateway where the machine has that address,
  and a container reaches it by a name the runtime maps to the machine (`ride/ride/broker_root.py:broker_bind_hosts`, `ride/ride/workspace/docker.py`).
- A mission type's run is a spawner of its own, a job, a container or an expected worker.
  Only `ride`'s `bro` type brings a spawner, and a container's image must open from the runtime image (`bro/worker_types.py`).
- Each spawner ends what it started in code of its own.
  A summoned worker is ended by SIGTERM, a grace period and a kill:
  30 seconds for a container, a process and a joined member, and 10 for a job's process group.
  A root's own session is killed at once: its container is removed, or its process killed (`ride/ride/workspace/spawn.py`, `bro/broker/job.py`).
- Nothing ties a worker to the process that started it:
  a container outlives its Docker client, which only attaches to it, and a summoned unboxed session and a job run in a process group of their own.
- `bro/job_supervisor.py` runs a command in a process group of its own, adopts the descendants the command leaves,
  and ends them all when its owner's handle closes; `watch-run` and the native harness's jobs run under it.
- A session's start refuses while a running container mounts its workspace, which Docker is asked,
  and the session lock is held by the process that launches a session, not by the session
  (`ride/ride/session.py`, `ride/ride/workspace/docker.py:find_container_id`, `ride/ride/workspace/model.py`).

- The in-session credential step works under the store's lock, is repeatable by its operation id,
  and after its index commit repeats the publication of a kind's hooks until it succeeds (`bro/base/credential_apply.py:apply_request`).
- A resume keeps the recorded resolved recipe, and refuses a session of the native harness a recipe on another wire (`ride/ride/session.py:resume_recipe`).
- The credential store of a session outside a container, and what its installation step writes, lie in temporary directories that the launching process removes
  (`ride/ride/session.py:_session_secret_directories`, `ride/ride/bro_worker.py`).
- A configuration layer that names an option no type declares fails validation at a root's start, used or not, in the general layers, the user's and the installation home's;
  another home's layer is not validated then (`ride/ride/authority_reading.py:Reading.validate`).
- `limit` takes qualified entries and retains only the named use and give for the atoms it covers, and a pattern's conditions are all required
  (`bro/reference/permissions.md`, "Patterns and qualified entries").
- A launcher killed while Ctrl+Z had stopped its process group, tried on a terminal under a job-control shell with a session that holds a pipe to its launcher:
  where the shell started the launcher, the session is hung up and continued at once, and sees the pipe closed;
  where a broker stands between the shell and the launcher, the session stays stopped until `fg`, and sees it then.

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
  The proxy process a session runs now, which this design drops, takes 26 megabytes resident.
- **A shared artifact store.**
  120 races of 8 processes through the store's own ingest and commit, over a file, a directory and an empty directory:
  no error, every object matching its digest, nothing left in staging.
  The same races placing one directory ref into one view without the store's in-process lock fail in most processes, on the rename,
  which is why §8 gives a view a lock file.
