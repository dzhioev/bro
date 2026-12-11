# Design: one broker per mission tree, and one launcher for every launch

This file is the specification of [#1304](https://github.com/dzhioev/bro/issues/1304).
It lives on the branch `design/1304-broker-and-launchers`, which is never merged:
the pull request that carries it is its design review only.

Sections 2 to 12 define the system.
Section 13 lists what it removes, and section 14 what it leaves for a launcher on another machine.
Sections 15 to 17 say how it may be built, where it lands in the code and how it is tested.
Sections 18 to 20 record the decisions, the details this file fixed on its own, and the evidence it rests on.

## 1. Goal, scope and constraints

Goal: every worker is started the same way, whoever asked for it.
A mission tree is served by one **broker** process, which launches nothing,
and every worker in the tree is run by a **launcher** process attached to that broker.
The `ride` commands only compose the two:
for a root they start a broker around a launcher,
and for a mission that a summon left pending they attach a launcher to the broker that holds it.
The launcher cannot tell the two cases apart.
A root differs from any other mission only in its parent, which is the operator and not a session.
A summon that leaves its mission to the operator, the earlier *manual summon*, needs nothing of its own:
no pending file, no second connection, no supervision shape, no refused options.
Every launch leaves one typed record of how it ended.
The same mechanism is to let a launcher run on another machine than its broker later (§14);
this design builds it for launchers on the broker's machine.

What it enables, for example:

- Closing an interactive session that answers a summon suspends the mission instead of failing it,
  and `ride resume` continues it as the same summoned session ([#363](https://github.com/dzhioev/bro/issues/363)).
- A launch for a mission whose broker has ended is refused by name, and no file is left behind to run against ([#1000](https://github.com/dzhioev/bro/issues/1000)).
- No session is left retrying a broker that is gone, and no launcher writes over a session's terminal ([#1190](https://github.com/dzhioev/bro/issues/1190)).
- A summon that leaves its mission to the operator takes every option an ordinary summon takes ([#1187](https://github.com/dzhioev/bro/issues/1187)),
  and its session gets what every other session has: an artifact view, a mint directory, shared artifacts and a deadline.
- A credential change is one call to the launcher that runs the session, which succeeds or fails ([#1021](https://github.com/dzhioev/bro/issues/1021)).
- A program that starts `ride solo` reads one record, from a path it names,
  and tells an answer from a raise, a failure, a refusal and an error of the framework itself ([#1317](https://github.com/dzhioev/bro/issues/1317)).
- [#1288](https://github.com/dzhioev/bro/issues/1288) can record a session from its launcher and serve its reads from its broker:
  for every session these are two processes in one relation.

Out of scope, each with where it belongs:

- a launcher on another machine than its broker: §14 lists what that needs, and none of it is built here;
- moving trail recording out of the session, and a session's own trail reads (#1288):
  the session recorders stay where they are;
- the `raise` object and the usage report in a result (#1317):
  the launch record (§9) is where they would be added;
- keeping a mission tree alive while its root is away:
  a broker ends with its root mission (§3.1), so a resumed root starts a new tree, as before this design;
- a broker that serves several missions opened by the operator: every broker has one root mission;
- pending summons of mission types other than `bro`:
  the mechanism carries any type (§3.5), and this design turns it on for `bro`;
- identifying which process of a session sends a request on its channel ([#1308](https://github.com/dzhioev/bro/issues/1308));
- reconnecting a launcher to its broker in place after their connection closed (§5.3).

Constraints:

- core imports no other workspace member, and `bro.broker` stays the consumer-neutral messaging layer (`bro/broker/AGENTS.md`);
- backward compatibility of interfaces is not a constraint (`AGENTS.md`, "Conventions"),
  and mission trees, workspaces and launch tokens from before this design are not kept working by the new programs (§15);
- a violated assumption fails fast, teardown goes through context managers,
  and no outcome is inferred from a request that timed out (§5.3).

## 2. Concepts

- **Mission** — one unit of work that one worker undertakes.
  Every mission has an id, a **parent**, which is the mission whose worker asked for it, or the operator,
  and a **mission type**, fixed when the mission is opened or, for a broker's root mission, when it is taken (§4.3).
- **Mission type** — a registered kind of mission (`bro.worker_types`): `bro`, `webview`, `benchmark`.
  A type declares the options a start may set and says what its worker is.
- **Worker** — what undertakes a mission:
  a **session**, one agent conversation in a workspace, for a `bro` mission;
  a browser container for a `webview` mission; a job for a `benchmark` mission.
- **Operator** — the party that runs the programs of this design from outside any session:
  a person at a terminal, or a program acting for one.
- **Summon** — a request a worker sends to open a mission, by the `launch` request kind;
  the worker's mission becomes the new mission's parent.
- **Session channel** — the connection a worker's processes use to reach their broker,
  one per mission, which the broker provisions and tells apart by its secret (`bro/reference/ride.md`, "The broker channel").
- **Mission tree** — a root mission and every mission below it.
- **Broker** — the process that serves one mission tree (§3.1).
  It records every mission, routes the messages between a mission's parent and its worker, checks every permission, and launches nothing.
  A broker has a **broker id**.
- **Launcher** — the program that runs workers (§3.2).
  One run of it is a **launch**, and a launch has a **launch id**.
- **Root mission** — of a broker, the mission it is born with, whose parent is the operator;
  of a launch, the mission the launch was started for.
  The launch that the wrapper of a root starts has the broker's root mission as its own.
- **In place** — a mission is run in place when the launch that runs its parent's worker runs it too (§3.4).
- **Pending summon** — a summon that opens a mission and leaves it for a launch of its own,
  which the operator starts: on this machine or, later, another one, by hand or from a program.
  It replaces the *manual summon*.
- **Reading** — the snapshot of configuration that a launcher takes once when it starts (§6.1):
  the machine's `~/.bro.json`, the credential store's default picks, the home settings and the installation.
- **Workspace** — the directory a worker runs in, with its records, under `<runtime root>/workspaces/<name>/` (`bro/reference/ride.md`, "Workspaces").
  A session and a worker container have one; a job has none.
  A workspace's **session record** is the file that holds what a resume needs (`resume.json`).
- **Launch record** — the file a launch leaves, saying how it ended (§9).
- **Runtime root** — `$XDG_DATA_HOME/ride`, or `~/.local/share/ride` (`bro/workspace/paths.py`).

The terms of the permission model are those of `bro/reference/permission_model.md`:
option, descriptor, authority, base, gift, cap, the use rule, the gift rule, admission checks and joint start.
**The operator's limits** are the authority that model checks every act of the operator against, read from the `operator` entry of `~/.bro.json`.
Placement, harness, recipe, hold, talk, joined member, summon allowance and artifact ref are those of `bro/reference/ride.md`.

A mission is in one of five **states**, defined in §4.1: pending, running, suspended, ended, refused.

## 3. The three programs

### 3.1 `broker`

`broker` is an executable of the `bro-ride` distribution with two forms:

- `broker run -- <command…>` serves a mission tree for as long as `<command…>` runs;
- `broker serve` serves one until its root mission ends, for a program that starts launchers itself.

When it starts, a broker does this, in order:

1. mints its broker id;
2. creates its directory `brokers/<broker id>/` under the runtime root and takes that directory's lock, which it holds until it exits (§11);
3. starts its listener, on loopback and on the Docker bridge gateway where that is an address of this machine, as a root's listener binds now;
4. provisions its **operator channel** and writes `operator.json` in its directory, mode 0600:
   the channel's address with its secret, the broker's runtime reference, its id and its process id;
5. opens its root mission: a new mission id, the operator as parent, state pending, and no type or value;
6. for `run`, starts `<command…>` as its child, with `LAUNCHER_BROKER` set to its id and `LAUNCHER_MISSION` to its root mission's id in the child's environment;
   for `serve`, prints `<broker id> <root mission id>` on one line of stdout.

A broker holds, for its tree:
the journal of missions and their chat, each mission's record (§6.3), deadlines (§4.7), which worker may read which artifact (§8), the operator channel, and the launch and artifact audits.
It holds the declarations of its own installation: the mission types, their options, and the credential kinds.

A broker never reads or writes a workspace, a credential store, `~/.bro.json` or a trail,
never talks to a container runtime, and never starts a worker.
Whatever of that a mission needs, the broker asks of the launch that runs the mission (§5.2).

A broker ends when the first of these happens:

- its root mission has ended (§4.5), or the launch that runs it is lost (§5.3);
- for `run`, its command has exited;
- it receives SIGTERM or SIGHUP.

Ending, it ends its root mission with reason `killed` where that is still running, and with it every mission below (§4.5).
It asks every attached launch to stop its workers and waits for their reports up to 60 seconds,
closes every channel, removes `operator.json`, its mission index and the tree's artifact store, and releases its lock.
A root mission that no launch took stays pending to that end, and nothing was run.
`broker run` exits with its command's exit status, or with 128 plus the signal's number when a signal ended it.
While its command owns a terminal, `broker run` writes its own output to `broker.log` in its directory and forwards SIGINT to the command, as a root's process does now.

### 3.2 `launcher`

`launcher` is an executable of the `bro-ride` distribution.
It reads the broker's id from `LAUNCHER_BROKER` and its root mission's id from `LAUNCHER_MISSION`, and takes the command line the `ride` mode verbs take now:

- `launcher along|solo [flags] <bro> [prompt]` runs a `bro` mission, interactively or one-shot;
- `launcher resume [flags] <workspace>` continues the session a workspace holds.

A launch does this, in order:

1. mints its launch id, creates `launches/<launch id>/` under the runtime root, takes that directory's lock and writes the first phase of its launch record (§9.1);
2. takes its reading (§6.1);
3. attaches to its broker (§5.1);
4. takes its root mission (§4.3);
5. prepares the worker's workspace, credentials and artifact directories, starts the worker, and reports it started;
6. serves the broker's calls for every mission it runs (§3.4, §5.2);
7. when its root mission's worker has ended, reports that, stops the workers of the missions below, and waits for the broker to release it;
8. keeps or drops the workspace by the rules that hold now, writes the second phase of its launch record, and exits with the status §9.3 gives.

A step that fails ends the launch at step 8 with the outcome §9.3 names for it;
a launcher started without both variables ends refused, with reason `usage`.
A launcher opens no mission and decides no permission.

Its streams:
for an interactive launch the worker owns the terminal, and the launcher writes its own output to `launcher.log` in its directory;
for a one-shot launch stdout carries its root mission's result text and nothing else (§9.4), and stderr its log lines.

### 3.3 The `ride` commands

`ride along`, `ride solo` and `ride resume` become wrappers: they start no worker and hold no state.
Each resolves its runtime bundle and re-executes into it, as now, and then replaces itself:

- `ride along|solo [flags] <bro> [prompt]` without `--mission` replaces itself with `broker run -- launcher along|solo [flags] <bro> [prompt]`;
- with `--mission <id>` it finds the broker that lists `<id>` (§11), sets `LAUNCHER_BROKER` and `LAUNCHER_MISSION`,
  and replaces itself with `launcher along|solo [flags] <bro> [prompt]`, passing every other flag through.
  Exactly one live broker must list the id.
  When none does, the refusal is `no running broker lists mission <id>`,
  and when an ended broker's directory lists it, `mission <id> belonged to broker <broker id>, which has ended`;
- `ride resume [flags] <workspace>` reads the workspace's session record.
  Where the record names a mission, that mission's broker is running, and the broker reports the mission suspended and last run in this workspace,
  it replaces itself with `launcher resume [flags] <workspace>` on that broker and mission (§4.6).
  Otherwise it replaces itself with `broker run -- launcher resume [flags] <workspace>`;
  where the record named a mission, the launcher then says in one line why the session starts as its own root:
  its broker is gone, or the mission ended, with its outcome.

`ride missions`, `ride override` and `ride artifact` find their broker under `brokers/` (§11) and reach it over its operator channel, as they reach a root's now.
`ride missions <name>` takes a broker id, a mission id, or the workspace name of a broker's root mission.
The other verbs are unchanged.

### 3.4 Which launch runs which mission

- A launch runs its root mission.
- A mission opened by an ordinary summon is run in place: by the launch that runs its parent's worker.
  A joined member, a worker container and a job are run in place too.
- A mission opened by a pending summon is run by the launch that takes it (§4.3).

So every launch runs a subtree:
its root mission and everything below it, down to and without the missions of pending summons.
Launches form no chain of their own: every launcher is attached to the broker alone, however deep its root mission sits.

> **Example.** `lead` is a root and summons `dev` with a pending summon; `dev` summons `eyebro` ordinarily and `verify` with a pending summon.
> The tree has one broker and three launches:
> L1, started by `broker run`, runs `lead`;
> L2, which the operator starts with `dev`'s mission id, runs `dev` and `eyebro`;
> L3, started with `verify`'s id, runs `verify`.
> L3 is started exactly as L2 is, and neither knows of the other.

### 3.5 What a mission type gives a launcher

The mechanism is not specific to sessions.
A mission type supplies, and a launcher calls:

- its option declaration, its mapping from request fields to option values, and its defaults, validity and base under a reading (§6.2);
- the lowering of an admitted mission into the worker to start on this machine:
  a session's workspace and process or container, a worker container, or a job with its run directory.

A type that accepts pending summons also says how a launch presents the mission as its root mission.
`bro` does: `along` runs the session on the launcher's terminal, and `solo` runs it one-shot.
`webview` and `benchmark` accept ordinary summons only, as now;
a launch that takes one of their missions as its root would run the worker attached to its own streams until it ends, and is not built here.

## 4. A mission's life

### 4.1 States

| State | Meaning | Entered |
|---|---|---|
| pending | recorded, and no worker of it has started | when the broker records it |
| running | its worker runs | when its launch reports the worker started |
| suspended | no worker runs, and a launch may take it again | when its worker ended without a result and can be continued, or its launch was lost (§4.6) |
| ended | over, with outcome `ok`, or `failed` and a reason | by a result, or one of the ends of §4.5 |
| refused | over without ever having run | when a check refuses its opening (§4.2) |

Every mission is pending first, one run in place for the moment its launch needs to prepare the worker.
Only a mission whose parent is a worker is ever suspended (§4.6).
A mission that was refused, or whose worker could not be started, has no running state in its history, which is how the journal shows that it never ran.
Whether a launch holds a pending mission is a field of its record, not a state.
A session frozen by Ctrl+Z is running: its worker exists.

The journal records these transitions of a mission:
`opened` when it is recorded, `accepted` when its opening passed its checks, `started` each time it becomes running,
`suspended`, `ended` and `refused` as it enters those states, and `trail`, `listening`, `override` and `share` as now.
Where the parent is a worker, the broker sends it the marks `accepted`, `started`, `trail`, `listening` and `suspended`, and the result.
A chat message the broker would not route is journaled as `rejected`, which was `refused`;
the reply to any request the broker does not carry out keeps the outcome `denied`.

### 4.2 Opening

A worker opens a mission with a `launch` request on its session channel, and the broker opens its own root mission (§3.1).
The broker records the mission as pending before it checks anything.

**An ordinary summon.**

1. The broker asks the launch that runs the parent to prepare the start (§6.2).
   Where that launch is gone, the mission is refused.
2. The broker checks the prepared start (§6.3).
   A failed check makes the mission refused, and the request is answered `denied` with the check and the permission it names.
3. Otherwise the broker records the mission's descriptor and authority, sends the `accepted` mark,
   provisions the mission's session channel and calls `start` on that launch (§5.2).
4. The launch starts the worker and reports it, and the mission is running.
   A worker not reported started within 1800 seconds, or one the launch could not start, ends the mission `failed` with reason `launch`.

**A pending summon** carries `pending: true`.
It may set every option an ordinary summon may, except a placement of `join`:
target, placement, harness, recipe, hold, timeout, talk, credential picks and kinds, gift and cap, export, `into`, and `share`.

1. The broker calls `prepare` on the launch that runs the parent,
   which for a pending summon maps the request's fields to option values, without defaults,
   and supplies what the parent's side contributes: the parent session's current trail id, and the attachment a child inherits with the path of the parent's tree.
2. The broker runs the prepare-time checks of a joint start (`bro/reference/permission_model.md`, "Joint starts"):
   the start atom and the values the request set, matched with conditions on unset options counted as met, and the gift's recipients against the parent's own.
   It checks that the parent may read every `share` ref.
   A failed check makes the mission refused.
3. Otherwise the broker keeps the request with the mission and sends the `accepted` mark.
   The mission stays pending, without a bound, until a launch takes it.

The summon's reply names the mission id and the command that starts a launch for it:
`<runtime>/venv/bin/ride along --mission <id> <target>`, with the summoning session's own runtime.

### 4.3 Taking

A launch takes its root mission with a `take` request on its launcher channel (§5.1).
The request names the mission, says whether the launch is interactive, and for a resume names the workspace.

1. The broker checks that the mission can be taken:
   - pending, opened by a pending summon and accepted, or the broker's root mission, and held by no launch: yes;
   - suspended: only by a resume that names the workspace its last launch reported, or by a restart (§4.6);
   - held by a launch: no, and the refusal names that launch and its workspace;
   - running, ended or refused: no, and the refusal names the state.
2. The broker marks the mission held by this launch and answers with what its parent fixed:
   the type, the option values the parent set, the gift and cap, and the prompt, talk, `into`, `share` refs, trail id, inherited attachment and environment additions.
   For a broker's root mission it answers that nothing is fixed.
3. The launch combines that with the operator's command line.
   A mission that has a parent has its target, prompt, talk, gift and cap, attachment and base, and environment additions fixed by it,
   and the launch refuses a command line that sets any of them:
   a bro other than the target, a prompt, `--repo`, `--into`, `--from-trail`, `--env`, or a permission in `--grant`, `--revoke` or `--limit`.
   For each of placement, harness, recipe and hold the value is the operator's flag where given, else the parent's value, else the launch's own default,
   which is what a root's command line gives now;
   credential picks and kinds follow the same order.
   The timeout is the parent's value, else none.
   It normalizes the result under its reading and sends `commit` with what §6.2 lists.
4. The broker checks the commit (§6.3).
   A failed check releases the hold and leaves the mission as it was, and the launch ends refused (§9.3).
   Otherwise the broker records the mission, provisions its session channel, and answers with the channel's endpoint.
5. The launch starts the worker and reports it, and the mission is running.

A launch that ends, or whose connection closes, between steps 2 and 5 releases the hold.
So a failed launch is retried by starting another, and two launches never run one mission.

A broker's root mission has no parent's side:
its type and every value are the operator's, its gift and cap are the operator's `--grant`, `--revoke` and `--limit`, and the checks are those of a start by the operator.
Its commit carries the operator's `--env` additions, which the broker keeps for the tree:
every session of the tree carries them, as now, and every later answer to a take includes them.

### 4.4 Running

A session reaches its broker over its session channel exactly as now:
the launcher gives it `BROKER_UPSTREAM`, `BROKER_MISSION` and `BROKER_TALK`, and the session's proxy publishes `BROKER_CHANNEL`.
Nothing a session does tells it whether its mission was opened by an ordinary summon, by a pending one, or by the operator.

While a mission runs, the broker calls its launch to start the missions opened in place below it, to stop a worker, to apply a credential change (§7) and to store or materialize an artifact (§8).

### 4.5 Ending

A mission ends in one of these ways, and the first that happens decides:

| End | Outcome | What causes it |
|---|---|---|
| result | `ok` | its worker delivers a result; a session does with `answer` |
| raise | `failed`, reason `raised` | its session calls `raise` |
| clean exit, nothing owed | `ok`, without a result | its worker owes no result (§9.4) and exits with status 0 |
| unanswered | `failed`, reason `unanswered` | its worker owes a result, exits with status 0 without one, and cannot be continued (§4.6) |
| exit | `failed`, reason `exit` | its worker exits with another status or by a signal, without a result, and cannot be continued; the record carries the status or signal and the output tail |
| launch | `failed`, reason `launch` | its worker could not be started |
| deadline | `failed`, reason `timeout` | §4.7 |
| cancel | `failed`, reason `cancelled` | its parent's `cancel` request |
| parent gone | `failed`, reason `orphaned` | its parent ended or was suspended |
| signal | `failed`, reason `killed` | the broker received a signal; this ends its root mission |

After its own result or raise a worker ends by itself, as now.
For every other end that finds the worker running, the broker calls `stop` on its launch, which ends the worker as a root's teardown ends a child now:
a request to end, a grace period, then a kill.
This holds for every mission alike; no worker is left running without a mission.

When a mission ends or is suspended, every mission whose parent it is ends `orphaned`, and so on down the tree.
A broker's end is that cascade from its root mission.
The workspace of a session ended this way is kept or dropped by the rules that hold now, and a kept one resumes as its own root (§3.3).

### 4.6 Suspension and resumption

A running mission whose parent is a worker becomes suspended when:

- its launch reports that its worker ended without a result and can be continued.
  For `bro` that is an interactive session whose workspace is kept and holds a session its harness can resume.
  A one-shot session cannot be continued: it ends `unanswered` or `exit`;
- or the launch that runs it as its root mission is lost (§5.3), whatever its kind.

A broker's root mission is never suspended: nobody waits for it, and its broker ends with its launch (§3.1).

On suspension the broker records the reason, `closed` or `lost`, sends its parent the `suspended` mark, which wakes the parent's session, and closes the mission's session channel.
The missions below it end `orphaned` (§4.5).
Its deadline keeps running (§4.7).
What its parent sends it meanwhile is journaled, and the resumed session's watch replays it, as it replays retained chat now.
Its parent reads the state with `quest check` and `quest list`, and may end it with `quest cancel`.

A launch writes its root mission's id and its broker's id into the workspace's session record when it starts the session.
A suspended mission is run again by `ride resume <workspace>` on the workspace its last launch reported (§3.3):
the new launch takes it with the resume, commits under its own reading with the operator values the session record holds and the flags of the resume, and starts the session, which is summoned as before.
Each lifetime sends its own `trail` mark, and the mission's record names the latest.

A launch that is not that resume may take a suspended mission only as a **restart**, which starts the work over in a new workspace.
The wrapper asks for one only when the workspace the broker names does not exist under its runtime root;
where it exists, the wrapper refuses, naming `ride resume <workspace>`.

`ride resume` of a root's workspace starts a new tree, as before this design.

### 4.7 Deadlines

A mission's `timeout` option is a number of seconds or `none`.
The deadline is armed when the mission is first running and stays armed while it is suspended.
When it passes, the mission ends `timeout` (§4.5).
An ordinary summon defaults to 1800 seconds, as now;
a pending summon's mission and a root default to `none`.
A pending mission has no bound before its first start, and the 1800 seconds of §4.2 bound only the start of a mission run in place.

## 5. The launcher's connection

### 5.1 Attaching

A launcher reads `brokers/<broker id>/operator.json`, connects to the operator channel and sends `operator.attach` with its launch id.
The broker provisions a **launcher channel**, a channel of its own with its own secret, and answers with its endpoint.
The launcher connects to it and sends `hello` with its launch id, runtime, machine name and process id.

Only the operator's user reads `operator.json`, and no container mounts it.
So attaching a launcher, and with it taking a mission, is the operator's act, as committing a manual launch is now;
knowing a mission's id gives no right to take it.

The attach handshake of the transport compares the broker protocol revision of both ends.
A launcher of another revision is refused, and the refusal names both revisions and the broker's runtime, whose `ride` the operator runs instead.
Nothing else is compared when a launcher attaches (§6.3).

### 5.2 Calls

A launcher channel carries requests in both directions, each with an id and answered by exactly one result.
This design bumps the broker protocol revision for it.
A repeated request, by its id, is answered with the first result.

From the launcher to the broker:

| Request | Says |
|---|---|
| `hello` | §5.1 |
| `take`, `commit` | §4.3 |
| `started` | a worker started: the mission, and its workspace, isolation, member name and published ports where it has them |
| `ended` | a worker ended: the mission, its exit code or signal, its output tail, and whether it can be continued |

From the broker to the launcher:

| Request | Asks for |
|---|---|
| `prepare` | what §6.2 lists: for a start the launch would run, for a pending summon sent by a worker it runs, or for a change of a running mission's options |
| `start` | starting the worker of an admitted mission: its record, its content and its session channel's endpoint |
| `stop` | ending a worker |
| `apply` | a credential or authority change (§7) |
| `store`, `materialize` | artifact bytes (§8) |
| `release` | nothing: it carries the final record of the launch's root mission, after which the launch finishes |

### 5.3 Timeouts, and a closed connection

A request that is not answered within its bound is sent again, with its id, for as long as the connection is open.
Neither end concludes anything from a timeout:
a machine that slept through a wait, for one, answers when it wakes.

A closed connection ends the relation, on both sides:

- the broker treats the launch as lost.
  A mission it held is released; its root mission, where running, is suspended with reason `lost` (§4.6), and the missions below end `orphaned`;
  a call that was waiting on it fails.
  A broker whose own root mission's launch is lost ends (§3.1).
- the launcher stops every worker it runs, keeps or drops their workspaces by the usual rules,
  and ends with the outcome `error` and reason `broker lost` (§9.3), having recorded when the connection closed and how each worker ended.

Where the broker in fact still runs, `ride resume` takes the suspended mission again,
so a connection that closed without cause costs a resume and not the work.
Neither end reconnects in place.

## 6. Readings and permission checks

### 6.1 Readings

Every launcher takes one reading when it starts, after its runtime re-exec, and never reads its sources again.
The reading governs every mission the launch runs:
their defaults, their base authorities, the operator's limits, and what exists.
A broker takes no reading.

So a pending summon's mission, and the missions run in place below it, follow the reading of the launch that took it,
where they followed the root's.
On one machine the two differ only by what was edited in between.
`bro/reference/permission_model.md` states the rule as "a root starts with a new reading, and every other mission carries its starter's";
it becomes "a mission carries the reading of the launch that runs it".

### 6.2 What a launch supplies

For a start it would run, in its `prepare` answer or its `commit` request, a launch supplies:

- the **descriptor**: the request's option values with every default filled in and validity checked, under its reading;
- the **resolved recipe**;
- the **base** of the new mission: what its reading's configuration and the target's declaration grant, as serialized entries,
  without the entries that permit a bro its own configured credentials;
- the **configured picks** of this start: for each credential kind the target holds under the descriptor's harness and provider, the instance its configuration picks;
- the **operator's limits** of its reading;
- the **allowance cap** its configuration sets for the target, and for a root the root allowance;
- whether the target is attachable;
- the parent session's current trail id, which the child's provenance and the audit carry.

For a pending summon sent by a worker it runs, it supplies the option values of the request's fields, that trail id, and the attachment a child inherits (§4.2).
For a change of a running mission's options it supplies the new descriptor and the operator's limits.
A launch computes these with the code that computes them in a root's process now (`ride/ride/authority_scope.py`, `ride/ride/authority_reading.py`).

### 6.3 What the broker checks and records

The broker checks what a launch supplies against its own declarations first.
A descriptor, base, gift or cap that names a mission type, an option, a credential kind or a value the broker's installation does not declare is refused, and the refusal names it.
Nothing else of the two installations is compared, so a launcher may run a different runtime as long as the starts it sends stay within what the broker declares.

Then it runs the rules of the permission model, unchanged:

- for an ordinary summon, the use rule and the gift rule against the parent's authority, and the admission checks, the summon allowance among them;
- for a take of a pending summon's mission, the commit of a joint start:
  the start atom and every option the operator did not set against the parent's authority as it stands,
  the options the operator set against the operator's limits the launch supplied,
  the gift rule on the final descriptor, and the parent's allowance;
- for a broker's root mission, a start by the operator: everything against the operator's limits;
- for `ride override`, the override's checks, against the operator's limits supplied by the launch that runs the mission.

The entries that permit a bro its own configured credentials are evaluated with the configured picks supplied for the start being checked:
`bro.cred=<kind>+<instance>` is usable in that start when the picks give `<kind>` the instance `<instance>`.

A mission's allowance is its parent's less one, lowered to the cap the launch supplied; a root's is the root allowance.

The broker records, per mission: its descriptor and who set each value, its gift and cap, its base, the operator's later gift and cap, its authority, its allowance, and the launch that runs it.
It answers a session's `authority` request from that record.

## 7. Credentials

A launcher hydrates a worker's credentials from its own machine's store, for the picks in the mission's descriptor,
and checks there that they exist, after the broker admitted the mission.
A missing required instance fails the start, naming it:
a mission run in place ends `failed` with reason `launch`, and a launch's own root mission is released for another launch (§4.3).

A change to a running session, `ride override <mission>`, goes like this:

1. The broker asks the launch that runs the mission to `prepare` the changed options, checks them (§6.3), and marks the mission as having a change in progress.
   A second override of that mission meanwhile is refused.
2. The broker calls `apply` on that launch, with an operation id and the changed option values or the operator's gift and cap.
3. For a credential change the launch reads the material from its store, publishes it into the session's store with the in-session step that exists now (`bro/reference/permissions.md`, "Credential changes and settlement"),
   and then writes the new values into the workspace's session record in one atomic write.
   For a change of authority alone it only writes the session record.
   That write is the commit point.
   The launch gives up, with the session unchanged, when it has not reached the point where the session's store commits within 15 seconds.
4. The launch answers `applied` or an error.
   On `applied` the broker commits its record, journals the change, which the session's watch reports, and answers the operator `applied`.
   On an error it answers `failed` with the reason.
5. The broker waits for that answer as long as the launch is attached.
   When the launch is lost first, the session has been ended (§5.3), and the operator is answered `failed`:
   the session is gone, and the workspace's session record may already hold the change, which the next `ride resume` reports among what changed.

The answer is `applied` or `failed`; there is no third.
No receipt is written, and a workspace is not kept after a clean exit for the sake of one.

## 8. Artifacts

What an artifact ref is, who may read one, and the `artifact` commands and tools do not change (`bro/reference/ride.md`, "Sharing artifacts between peers").
The work divides:

- the broker keeps **reach**: which worker may read which ref, the tree's byte account and its cap, the operator's reach, and the audit;
- a launcher keeps **bytes**: it stores an object when one of its workers mints, materializes a ref into a worker's view or private copy, and provisions the mint directory and the view of every worker it starts.

A tree's objects live in one store directory per machine, `artifacts/<broker id>/` under the runtime root (§11), which every launch of the tree on that machine uses.
Objects are named by their digest and written by rename, so launches share the directory without a lock.

- **Mint**: the broker calls `store` on the launch that runs the minting worker, with the path or the mint-directory entry and the name.
  The launch ingests it and answers its digest and size.
  The broker admits the size against the cap and records the reach; past the cap it refuses, and the launch removes the object it added.
- **Fetch**: the broker checks reach and calls `materialize` on the launch that runs the fetching worker, which answers the path.
- **Share**, at a start or to a running mission, and **export** change reach alone.
- **The operator**: `ride artifact share` stores a path's content itself and then asks the broker to record it;
  `ride artifact fetch` asks the broker whether the operator may read the ref and then copies it out itself.

A pending summon's session therefore has a mint directory and a view, and may fetch and be shared with, like any other.
The broker creates the store directory when it starts and removes it when it ends.

## 9. The launch record

### 9.1 Place and phases

Every launch writes `launches/<launch id>/record.json`.
It writes the first phase as its first act, before it reads its configuration or reaches a broker, and replaces the file with the second phase as its last act.
`--record <path>` on a launcher, which the `ride` wrappers pass through, makes it write both phases to `<path>` as well, each by an atomic replace.

The record is no part of a workspace, so it outlives one that is dropped, and exists for a mission that has none.

A launch that is killed outright, or fails too hard to write, leaves the first phase.
A record in its first phase whose launch no longer holds its directory's lock is that case;
a program that started the launch and saw it exit reads it the same way.

### 9.2 Content

The first phase:

```json
{
  "launch": "<launch id>",
  "state": "running",
  "pid": 4242,
  "started_at": "2026-12-10T18:32:38Z",
  "command": ["launcher", "solo", "bro-dev", "fix the build"],
  "broker": "<broker id>",
  "mission": "<root mission id>"
}
```

The second phase has `"state": "ended"`, and adds:

- `ended_at`;
- `type` and `workspace`, where the launch got that far;
- `outcome`, `reason` and `detail`, by §9.3;
- `text`: the result's text for `ok`, the reason given for `raised`, and the refusal or error message otherwise;
- `trail`: the root mission's latest trail id, where it had one;
- `resume`: the command that continues the session, where its workspace is kept;
- `workers`: one entry for every worker the launch started, its root mission's first,
  with the mission id, type, workspace, how it ended, and its exit code or signal;
- `log`: the path of `launcher.log`.

### 9.3 Outcomes and exit statuses

| Outcome | Means | Reasons | Exit status |
|---|---|---|---|
| `ok` | the root mission ended with a result, or cleanly where none was owed | | 0 |
| `suspended` | the root mission is suspended and can be resumed | `closed` | 0 |
| `raised` | its session raised | | 4 |
| `failed` | the root mission ended without a result, or its worker could not be prepared or started | `unanswered`, `exit`, `launch`, `timeout`, `cancelled`, `orphaned`, `killed` | 1 |
| `refused` | a check kept this launch from running the root mission | `usage`; `not takeable`; the check and permission a refusal names | 3, and 2 for `usage` |
| `error` | the framework itself failed | `internal`: an exception nothing handled, with its message and the log that holds its trace; `broker error`: the broker answered with one; `broker lost` (§5.3) | 70 |

A launcher ended by a signal stops its workers, writes its record with the outcome its root mission then has, and exits with 128 plus the signal's number.
`detail` carries what the reason needs: an exit code and output tail, a signal, the deadline, or the check and permission.

A worker that fails because of a fault in its own harness is not told from any other worker that exits with a failure:
it is `failed` with reason `exit`.

### 9.4 The result of a root

The operator is a root mission's parent, and reads its result in the launch record.

A one-shot root's session owes that result as a summoned one-shot session does:
it is given the contract of a session that owes a result, worded for the operator,
`answer` is mounted for it, and a run that ends cleanly without calling it ends `unanswered`.
An interactive root owes none: the person is in the session.
So a worker owes its parent a result unless it is an interactive session whose parent is the operator.

A one-shot launch prints its root mission's result text on stdout when the mission ends `ok`, followed by a newline, whoever the parent is.
`ride solo` therefore prints the answer and nothing before it, where it printed every turn's reply.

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
- **The launcher's output** never reaches a terminal a session owns (§3.2).
- **The `broker` command** that sends raw requests from inside a session is removed;
  its name is the broker executable's.
  Sessions use `summon`, `quest`, `mission` and `artifact`, which do not go through it.
- **Summons.**
  `manual` becomes `pending` on the `launch` request, the `summon` tool and the `summon` command (`summon --pending`),
  and the options a manual summon refused are accepted (§4.2).
  The summon's reply carries the state `pending`, the mission id and the command of §4.2.
  A parent sees a child's `suspended` state in `quest check` and `quest list`, which exit and render as for a running quest with the state named,
  and as a waking line of its session watch.

## 11. State on disk

Under the runtime root:

```
workspaces/<name>/       a worker's tree and records, as now, without the launcher's log
brokers/<broker id>/     lock, operator.json, missions/, broker.log, launch.jsonl, artifacts.jsonl
launches/<launch id>/    lock, record.json, launcher.log
artifacts/<broker id>/   the tree's artifact store on this machine: objects, views, mint directories, job runs
runtime/, repos/, trails/, image-locks/ and the harnesses' own directories, unchanged
```

- A directory's `lock` is held by its process for its whole life, so a free lock means the process is gone.
- `missions/` is the index of the mission ids a broker has recorded, one marker per id, which the wrappers and operator commands search to find a mission's broker.
  It replaces the index beside a root's control record.
- `launch.jsonl` and `artifacts.jsonl` are the launch and artifact audits, which were `launch/<root>.jsonl` and `artifacts/<root>.jsonl`.
  They, both logs and every launch record stay after their process ends.
- A broker removes `operator.json`, `missions/` and `artifacts/<broker id>/` when it ends.
  `ride clean` removes them for a broker whose lock is free, and removes the leftovers of the layout before this design:
  `control/`, `launch/pending/` and `launch/claimed/`.

`control/`, `launch/` and the launcher's log inside a workspace (`session.log`) are gone.

## 12. What changes for a user

| Before | After |
|---|---|
| `summon --manual`, `manual: true` | `summon --pending`, `pending: true`; every option accepted |
| `ride along\|solo --summoned <token> <bro>` | `ride along\|solo --mission <id> <bro>` |
| a manual launch runs the root's runtime | a launch runs its own; the relayed command still names the summoner's |
| closing a manual child fails its summon | it suspends it; `ride resume <workspace>` continues it |
| a manual child's summons are started by the root's process | by its own launch, under that launch's reading |
| a manual child has no artifact view, no mint directory, no deadline | it has all three |
| a manual child keeps running, without a channel, when its summoner cancels it or its root ends | its session is ended, its workspace kept; `ride resume` continues it as its own root |
| `ride solo` prints every reply and exits 0 or 1 | it prints the answer; exit statuses by §9.3; `--record <path>` |
| a mission is `accepted`, `started`, `ended` or `denied` | pending, running, suspended, ended or refused |
| `ride override` may answer `uncertain` | `applied` or `failed` |
| `broker request …` inside a session | removed |
| `BROKER_DISABLED` runs a root without a broker | removed: a launcher runs only against a broker |

## 13. What goes away

- The pending and claimed records of a manual launch (`ride/ride/pending_launch.py`):
  a pending mission lives in its broker.
- The operator's `commit`, `claim` and `applier` requests, and the `credentials.attach`, `work`, `acknowledge` and `close` requests,
  with the lifetime pipe and the staged request files (`ride/ride/manual_credentials.py`, `ride/ride/credential_overrides.py`):
  §4.3 and §7 replace them.
- `ExpectedSupervisor`, the `expect` primitive and the `Expect` run (`bro/broker/supervisor.py`, `bro/broker/dispatcher.py`, `bro/worker_types.py`):
  the broker supervises every mission through the launch that runs it, and holds no process.
- `run_manual_started_party` and the broker-less `_run_direct` (`ride/ride/root.py`), the re-exec into a root's runtime for a token (`ride/ride/cli.py`), and the two branches of `_prepare_session` (`ride/ride/session.py`):
  one launcher takes one mission.
- Every branch on an expected worker: in peer facts, with the claimed-workspace lookups (`ride/ride/peer_facts.py`), in artifacts (`ride/ride/artifacts.py`) and in credential overrides.
- The broker reading workspaces: their metadata, their trail pointers and their trees.
  A launch reports what the broker lists (§5.2) and supplies a parent's trail id (§4.2).
- Credential receipts, their settlement at a resume, and the rule that keeps a spawned workspace with credential-operation records after a clean exit.
- The outcomes `detached` and `uncertain`, and the journal state `denied`.
- The `broker` client command (`bro/broker/cli.py`) and `BROKER_DISABLED`.

## 14. For a launcher on another machine

Not built here, and needed before a launcher can run on another machine than its broker:

- **Reaching the broker.**
  `operator.json` is found on the broker's machine.
  The operator would carry the broker's address and a secret to the other machine, and the broker's listener would accept connections from it.
- **Relaying session channels.**
  A session on the other machine cannot reach the broker's port.
  Its launcher would accept its sessions' connections locally and pass them on over its own.
- **Moving artifact objects.**
  The two machines have separate store directories, so an object missing where a worker fetches it would be sent across.
- **Moving an inherited checkout.**
  A child's clone is made from its parent's, which is a local path;
  between machines the commits would be sent across.
  Until then a launch takes a mission whose parent's tree it cannot read only where the mission is detached.
- **Reconnecting in place.**
  Between machines a closed connection is no evidence that the other end is gone, so both ends would keep their state for a time and the launcher would attach again.
- **The operator's commands.**
  `ride missions`, `ride override` and `ride artifact` reach a broker on the machine they run on.

Nothing in §3 to §9 assumes one machine except where these items say so:
a launcher gets what it runs from its broker's answers and from its own machine, and the broker asks its launchers for everything else.

## 15. Landings and rollout

The planning phase settles the stages; this is the order the design suggests.

1. **The boundary, in one process.**
   The root's process calls a launcher interface for everything §3.1 forbids a broker:
   preparing a start, lowering it, stopping a worker, credential material, artifact bytes, and what it reads of a workspace.
   No behaviour changes.
2. **The programs.**
   `broker` and `launcher` become executables, with the launcher channel, the wrappers, the ids, the directories of §11 and the launch record.
   Pending summons run on them, and what §13 lists is deleted.
3. **The lifecycle.**
   The states of §4.1, suspension and resumption, the one-shot root's result, and the session watch's lost channel.

Rollout is a re-sync of each installation, with nothing to deploy: no store and no service changes.
A mission tree started before landing 2 keeps its frozen runtime until it ends, and the command it relays for a manual summon names that runtime's `ride`, which still works.
The new `ride` knows no `--summoned`, and the old one no `--mission`.
A workspace from before resumes as its own root.

## 16. Implementation mapping

- `bro/broker/` keeps the wire, the transport, the journal and the dispatcher.
  It gains requests from the host on a channel and the revision bump (§5.2), the states and transitions of §4.1, and one supervision shape, a mission run by an attached launch;
  the `Spawner` and `ChildHandle` ports and `job.py` serve the launcher's side.
- `ride/ride/broker.py` (from `broker_root.py`): the `broker` executable, composing the dispatcher with launch control, artifact reach and the operator channel.
- `ride/ride/launcher.py` (from `session.py`, `root.py`, `bro_worker.py`'s lowering, `worker_container.py`): the `launcher` executable.
- `ride/ride/cli.py`: the wrappers, `--mission`, and finding a broker under `brokers/` (from `operator.py`).
- `ride/ride/launch_control.py`: opening, taking and the checks of §6.3, with the asynchronous `prepare` step.
- `ride/ride/authority_reading.py`, `authority_scope.py`, `authority_launch.py`: run in the launcher; the broker keeps declarations and the rules.
- `ride/ride/artifacts.py`: split into reach and bytes (§8).
- `ride/ride/credential_overrides.py`, `credential_applier.py`: §7.
- `bro/worker_types.py`: `pending` for `manual`, lowering called by a launcher, no `Expect`.
- `bro/summon.py`, `bro/bro.py`, `bro/quest.py`, `bro/mission.py`, `bro/watches.py`, `bro/prompts/summoned.md`, `bro/workspace/banner.py`: §10.
- Both harnesses' runners: a one-shot root's result (§9.4).
- Docs: `bro/reference/ride.md`, `permissions.md`, `permission_model.md`, `permissions_cheatsheet.md`, the `ask` and `orchestrate` spells, and the `AGENTS.md` files of `bro/broker`, `ride` and `ride/workspace`.

## 17. Testing

End to end, on one machine and both harnesses where a session is involved:

- a root: `ride solo` answered, raised, killed mid-run and refused, each told apart from its record after the workspace is dropped, with the exit statuses of §9.3;
- a pending summon taken interactively and one-shot, with options set by the summoner and overridden by the operator;
- its session mints, fetches and is shared with, summons in place, and is ended by its deadline and by its parent's cancel;
- closing it suspends the mission, the parent reads the state, `ride resume` continues it and its answer arrives;
  a fresh launch for it is refused while its workspace exists;
- two launches for one mission: the second is refused;
  a launch whose worker could not be started leaves the pending mission for another launch;
- a launcher killed outright: the mission is suspended, and its record stays in its first phase;
- a broker killed outright: every launcher ends its workers and records `broker lost`, and a session without a launcher reports the lost channel once;
- a launch for a mission of an ended broker is refused by name;
- a credential change applied, refused, and failed by a lost launch;
- a launcher of another protocol revision is refused when it attaches, and a start that names an undeclared credential kind is refused alone.

Unit tests cover the journal's states, the take and hold rules, the checks with supplied picks, and the record's phases.

## 18. Decision record

Decided with the owner on 2026-12-10, in this order:

1. One broker per mission tree and separate launchers, over splitting the tree into linked hosts or keeping a manual child a guest of the root's process.
2. A child whose parent ends or cancels it, or whose tree ends, is ended like any other worker.
3. Artifact bytes move to the launcher now.
4. No `--timeout` on `ride`; a pending summon's timeout is its summoner's.
5. A timed-out request is retried; a closed connection suspends the mission and ends the launcher's workers; nothing reconnects in place.
6. Every launch leaves a launch record, a general mechanism that covers #1317's goal.
7. The mechanism carries missions of any type.
8. The broker is a process of its own that launches nothing, the launcher an executable of its own, and `ride` a wrapper; the operator is a root mission's parent.
9. The broker is not detached: `broker run` lives as long as the launcher it runs.
10. No ticket: a launch takes a mission by its id.
11. Brokers and launches have ids of their own.
12. The names: broker and launcher, for the roles and their executables, launch, root mission, mission tree, launch record, pending summon (`summon --pending`), `--mission`,
    and the directories `brokers/` and `launches/`.
13. One lifecycle for every mission: pending, running, suspended, ended, refused, the last replacing `denied`.
14. Each launcher's reading governs the missions it runs, permissions included.
15. A fresh launch for a suspended mission is refused while its workspace exists.
16. A one-shot root delivers its result with `answer` or `raise`.
17. Attaching compares the protocol revision alone; the broker refuses a start that names what it does not declare.
18. A deadline counts from the first start and through suspension.
19. A credential change is one call that is applied or failed.
20. The session watch reports a lost channel once.
21. Pending summons are turned on for `bro` alone.
22. The `broker` client command is dropped.
23. The launch record has an outcome for an error of the framework itself.

## 19. Details this file fixes beyond that discussion

1. The chat transition `refused` becomes `rejected`, since a mission's state takes the word; the reply outcome `denied` stays (§4.1).
2. A mission that suspends ends the missions below it, as one that ends does (§4.5).
3. A lost launch suspends its root mission whatever its kind, and a one-shot session that exits without a result fails (§4.6).
4. No commit generations: a take holds the mission until its launch reports the worker started or goes away (§4.3).
5. `LAUNCHER_BROKER` and `LAUNCHER_MISSION` carry the broker and the mission to a launcher (§3.1, §3.3).
6. A launcher attaches through `operator.json`, so only the operator's user can (§5.1).
7. The broker takes no reading; the launch that runs a mission supplies the operator's limits (§6).
8. The exit statuses, and `--record <path>` (§9).
9. A one-shot launch prints its root mission's result text on stdout, whoever the parent is (§9.4).
10. Audits and logs live in the broker's and the launch's directories and stay after them; `ride clean` sweeps what a dead broker left (§11).
11. `BROKER_DISABLED` is removed (§12).
12. `broker serve`, and the 60 seconds a broker waits for its launchers when it ends (§3.1).
13. `ride missions` takes a broker id, a mission id or a root's workspace name (§3.3).
14. The operator's `ride artifact` commands store and copy bytes themselves (§8).
15. The landings of §15.
16. A mission whose worker owes no result ends `ok` on a clean exit, a broker's root mission is never suspended,
    and a worker that cannot be continued ends `unanswered` after a clean exit and `exit` otherwise (§4.5, §4.6).
17. A launch that cannot prepare or start the worker of its own root mission leaves that mission for another launch,
    and its record says `failed` with reason `launch` (§7, §9.3).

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
- Reading-dependent work is three functions of a type's declaration, its defaults, validity and base (`bro/authority/rules.py:Rules.normalize`, `_mission`),
  and the entries for configured credentials are predicates over a reading (`ride/ride/authority_scope.py:_configured_entries`).
- An authority round-trips through its recorded form except for predicates, which render by name alone (`bro/authority/records.py`, `bro/authority/syntax.py`).
- `answer` is mounted for a summoned session only, and a root's one-shot run completes with no result (`bro/bro.py`, `harnesses/claude/harness/bro/claude/runner.py`).
- The `broker` client command is used by one line of `bro/reference/ride.md` and by tests.
- The transport already hands a channel to a later connection that opens with its secret (`bro/broker/transports/tcp.py`), and requests travel from a peer to the host alone (`bro/broker/brotocol.py`).

Assumed, and for the planning phase to verify against the real system:

- a broker and its command share a terminal's foreground group as a root and its session do now, with Ctrl+Z handling unchanged;
- the launcher's asynchronous `prepare` step fits the dispatcher's one-request-at-a-time order, the checks running after it against the authorities as they then stand;
- stores written by several launches of one tree need no lock beyond the rename each object is published with.
