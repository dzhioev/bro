"""live integration test of the broker-supervised container launch seam.

Drives the real launcher against the real docker daemon — the seam the fake
Transport/Spawner unit suites never touch. Host-only (it needs the host daemon,
so it is skipped inside a container), run as the gate's `broker_e2e` stage:

  run-tests --only broker_e2e   # or directly: pytest ride/ride/e2e_test.py [-k <scenario>]

The matrix: A — broker-enabled default launch (channel provisioning, the
session broxy on the channel, ping round-trip through it, an artifact
mint/get through the read-only view mount); B — child
lifecycle over the real ports (spawn
routing, early exit, timeout, teardown, channel-pinned identity); C — the
`BROKER_DISABLED` kill-switch; E — SIGINT handling through the attached root; F — `do-ride` as the
session runner as the container command (exit-code propagation, in-container
argv build, and a child's question and end delivered through Claude's session watch);
G — the stop interrupt, so `docker stop` lands in claude as a keypress;
H — joining a boxed party (a member `docker exec`'d into the party's running
container: the store `docker cp`'d in, the `env -i` snapshot, the pid handshake
read back through the party mount, the member lifecycle routed to the first
session, and the first session's exit tearing a live member down);
I — spawned and manual credential ownership plus the full boxed → join → unboxed → join → boxed chain through summon control;
J — summon-watch wake routes through the real broker, including a child's question and end with no model-started watch,
and a summoned native or Claude child that asks its summoner, ends its turn, and wakes on the reply;
K — a summoned child question, summoner steering and reply, and journal-backed collection;
L — cancellation of a live child;
M — a benchmark launch through its registered worker type, host job, and artifact result.

Isolation: every launch runs under a throwaway HOME, data home and project root,
so no scenario touches the user's own claude or runtime state. The
project root is a local git clone of this checkout. The launcher freezes the
current installation, materializes its container runtime volume, and resolves the
runtime image before the scenarios start; the runtime volume serves the
`broker`/`bro` code to in-container probes.

Scenario containers synchronize with the harness through files on the shared
`/tree` mount (`.e2e-ready` / `.e2e-continue` / `.e2e-report.json`) —
no tty parsing on the critical path.
"""

import asyncio
import contextlib
import json
import os
import pty
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional, cast

import pytest

import bro.workspace.paths as workspace_paths
import ride.workspace.docker as workspace_docker
import ride.workspace.host_docker_test_helper as host_docker
from bro.authority.rules import Mission
from bro.broker.brotocol import Message
from bro.broker.dispatcher import Broker, Dispatcher, ping_handler
from bro.broker.execution import spawned_execution
from bro.broker.runtime import Peer
from bro.broker.transport import Provisioned
from bro.broker.transports.tcp import Endpoint, TcpServerTransport, parse_address
from bro.mission_types import MissionType
from bro.workspace.installation import installation_home
from ride.authority_launch import request as authority_request
from ride.authority_test_helper import root_authority
from ride.bro_worker import BroType
from ride.broker_root import broker_bind_hosts
from ride.configuration_snapshot import ConfigurationSnapshot
from ride.do_ride import RESOLVED_RECIPE_ENV, encode_resolved_recipe
from ride.harness import get_harness
from ride.repo_attachment import repository_attachment
from ride.repository import Repository
from ride.runtime_bundle import resolve_runtime_bundle
from ride.workspace.docker import CONTAINER_BROKER_HOST, find_container_id
from ride.workspace.spawn import SESSION_GRACE_PERIOD, DockerLaunchSpec, DockerSpawner

pytestmark = [
  *host_docker.HOST_DAEMON_ONLY,
  pytest.mark.filterwarnings('ignore::pytest.PytestUnraisableExceptionWarning'),
]

_NAME_PREFIX = 'ride-e2e-'
_RUNTIME_PYTHON = '/var/ride/runtime/venv/bin/python'
_WEDGED_MISSION_TIMEOUT = 2
_LAUNCH_RECIPES = {'bro': 'echo:echo', 'claude': 'anthropic:claude-opus-5'}


@pytest.fixture(autouse=True)
def launch_recipes(monkeypatch, tmp_path):
  from bro.base import host_config

  path = tmp_path / 'launch-recipes.json'
  path.write_text(
    json.dumps(
      {
        'defaults': {
          'harness': 'bro',
          'summon-harness': 'bro',
          'llm': _LAUNCH_RECIPES,
        }
      }
    )
  )
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(path))


def _root_mission(
  grants=(),
  *,
  targets=(),
  placements=('boxed',),
  passes=(),
  depth: int | None = None,
  types: dict[str, type[MissionType]] | None = None,
  target: str = 'bro-dev',
  placement: str = 'boxed',
  harness: str = 'bro',
  timeout: int | None = None,
) -> Mission:
  reading = ConfigurationSnapshot.take()
  if depth is not None:
    reading = replace(
      reading,
      home_policy=replace(
        reading.home_policy, config=replace(reading.home_policy.config, summon_depth=depth)
      ),
    )
  if types is not None:
    reading = replace(
      reading,
      installation=replace(
        reading.installation,
        declarations={
          **reading.installation.declarations,
          **{
            name: worker.authority_declaration(reading.installation.credential_kinds)
            for name, worker in types.items()
          },
        },
      ),
    )
  entries = [
    *grants,
    *(f'@{name}' for name in targets),
    *(f'bro.placement={placement}' for placement in placements),
    *(f'bro.cred={name}' for name in passes),
  ]
  operator = reading.operator()
  request, _ = authority_request(
    BroType,
    {
      'target': target,
      'harness': harness,
      'llm': _LAUNCH_RECIPES[harness],
      'grant': entries,
      'placement': placement,
      'timeout': timeout,
    },
    reading,
    operator,
    forward=False,
  )
  return reading.rules.start(request, operator, reading)


def _broxy_probe(python: str, source: str) -> list[str]:
  wrapper = (
    'import sys\n'
    'from bro.launch.broxy import session_broxy\n'
    'with session_broxy():\n'
    "  exec(compile(sys.argv[1], '<e2e-probe>', 'exec'))\n"
  )
  return [python, '-c', wrapper, source]


def _session_broxy_probe(source: str, *, install_credentials: bool = False) -> list[str]:
  if install_credentials:
    source = (
      'from ride.do_ride import _install_credential_hooks\n_install_credential_hooks()\n' + source
    )
  return _broxy_probe(_RUNTIME_PYTHON, source)


def _do_ride_bro_probe(
  command: list[str],
  source: str,
  sitecustomize: str,
  runtime_python: str = _RUNTIME_PYTHON,
) -> list[str]:
  bro_script = f'#!/bin/sh\nexec {shlex.quote(runtime_python)} -c {shlex.quote(source)}\n'
  wrapper = '\n'.join(
    [
      'mkdir -p /tmp/e2e-bin /tmp/e2e-python',
      f'printf %s {shlex.quote(bro_script)} > /tmp/e2e-bin/bro',
      f'printf %s {shlex.quote(sitecustomize)} > /tmp/e2e-python/sitecustomize.py',
      'chmod +x /tmp/e2e-bin/bro',
      'export PATH="/tmp/e2e-bin:$PATH"',
      'export PYTHONPATH=/tmp/e2e-python',
      'exec "$@"',
    ]
  )
  return ['bash', '-ec', wrapper, 'ride-e2e-do-ride', *command]


# --- in-container probes (source for `python -c`; framework code comes from the runtime volume) ---

# Scenario A root: verify the live channel the session broxy published after
# consuming the host channel from BROKER_UPSTREAM,
# hand mid-run control to the harness, then run the ping round-trip over the
# exact live path — through the broxy — and an artifact mint/get proving the
# read-only view mount serves stored bytes back
_PROBE_A = """
import os, sys, time
from pathlib import Path

from bro.broker.transports.tcp import parse_address
from bro.workspace.installation import installation_home
assert installation_home() == os.environ["RIDE_E2E_HOME"]
channel = os.environ.get('BROKER_CHANNEL')
assert channel, 'the launch carried no channel'
assert os.environ.get('BROKER_UPSTREAM') is None, 'the broxy did not consume its upstream'
assert parse_address(channel)[0] == '127.0.0.1', channel  # the broxy's, not the host's
assert os.environ.get('BROKER_MISSION'), 'the launch did not carry the quest id'
from bro.run_lifecycle import RunLifecycle
channel = RunLifecycle.from_env()
assert channel is not None
channel.close()

Path('/tree/.e2e-ready').touch()
deadline = time.monotonic() + 60
while not Path('/tree/.e2e-continue').exists():
  if time.monotonic() > deadline:
    sys.exit(7)
  time.sleep(0.2)

from bro.broker.client import Client
client = Client.from_env()
assert client is not None
try:
  reply = client.request('ping', {'n': 1}, timeout=15)
except TimeoutError:
  print('RIDE_E2E_PING_TIMEOUT', flush=True)
  sys.exit(8)
assert reply.type == 'result', reply.type
assert reply.payload == {'outcome': 'ok', 'value': {'n': 1}}, reply.payload
print('RIDE_E2E_PING_OK', flush=True)

from bro.artifact import ArtifactError, fetch_artifact, mint_artifact
Path('out.bin').write_bytes(b'artifact-payload')
try:
  minted = mint_artifact('out.bin', timeout=30)
  path = fetch_artifact(minted.ref, timeout=30)
except ArtifactError as error:
  print(f'RIDE_E2E_ARTIFACT_FAILED: {error}', flush=True)
  sys.exit(9)
content = Path(path).read_bytes()
assert content == b'artifact-payload', content
try:
  Path(path).write_bytes(b'overwrite')
except OSError:
  print('RIDE_E2E_ARTIFACT_OK', flush=True)
else:
  print('RIDE_E2E_ARTIFACT_WRITABLE', flush=True)
"""

# Scenario M root: a summoned child receives benchmark launch authority by grant.
_PROBE_BENCHMARK_TYPE = """
import json
from pathlib import Path

from bro.summon import summon_and_wait

try:
  denied = summon_and_wait('bro', 'denied', llm='echo:echo', harness='bro', timeout=120)
  accepted = summon_and_wait(
    'bro',
    'accepted',
    grant=['benchmark'],
    llm='echo:echo',
    harness='bro',
    timeout=120,
  )
  Path('/tree/.benchmark-type-report').write_text(
    json.dumps({'denied': denied, 'accepted': accepted})
  )
except Exception:
  import traceback
  Path('/tree/.benchmark-type-error').write_text(traceback.format_exc())
  raise
"""


_BENCHMARK_TYPE_CHILD = """
from pathlib import Path

from bro.artifact import fetch_artifact
from bro.bench.job import JobError, run_job
from bro.run_lifecycle import RunLifecycle

channel = RunLifecycle.from_env()
assert channel is not None
channel.trail('benchmark-child')
try:
  ref = run_job('settings/smoke.json', '.', timeout=60)
except JobError as error:
  channel.completed('denied:' + str(error), 'ok')
else:
  run = Path(fetch_artifact(ref, timeout=30))
  marker = run / 'output' / 'marker'
  assert marker.read_text() == 'benchmark-e2e', marker
  channel.completed('accepted:' + ref, 'ok')
channel.close()
"""

# Scenario N root: launch a worker container and retain what it reports over chat.
_PROBE_WORKER_CONTAINER = """
import json
from pathlib import Path

from bro.broker.client import Client

client = Client.from_env()
assert client is not None
with client:
  launched = client.send('launch', {'type': 'container-e2e'})
  report = {'transitions': []}
  while True:
    message = client.receive(120)
    assert message is not None, 'worker container launch timed out'
    if message.request_id != launched.id:
      continue
    if message.type == 'mark':
      report['transitions'].append(message.payload['transition'])
    elif message.type == 'message':
      report['worker'] = message.payload
      if message.payload['cancel']:
        client.send('cancel', {'id': launched.id})
    elif message.type == 'result':
      report['result'] = message.payload
      break

Path('/tree/.worker-container-report').write_text(json.dumps(report))
"""

_WORKER_CONTAINER_SCRIPT = b"""#!/var/ride/runtime/venv/bin/python
import os
import signal
from pathlib import Path

from bro.artifact import mint_artifact
from bro.broker.client import Client

shutdown = os.environ['WORKER_SHUTDOWN']

if shutdown != 'natural':
  def term(*_):
    Path('/tree/term-received').touch()
    if shutdown == 'cooperative':
      raise SystemExit(42)

  signal.signal(signal.SIGTERM, term)

Path('/tree/worker-output').write_text('worker-container-e2e')
artifact = mint_artifact('worker-output', timeout=30)
ports = dict(
  pair.split('=', 1)
  for pair in os.environ['RIDE_PUBLISHED_PORTS'].split(',')
  if pair
)
client = Client.from_env()
assert client is not None
with client:
  ping = client.request('ping', {'worker': True}, 30)
  assert ping.payload == {'outcome': 'ok', 'value': {'worker': True}}, ping.payload
  client.message(os.environ['BROKER_MISSION'], 'memo', {
    'ref': artifact.ref, 'port': ports['8080'], 'cancel': shutdown != 'natural',
  })

if shutdown != 'natural':
  while True:
    signal.pause()
"""


# scenario B root: ping (with a forged identity claim in the payload), then spawn a
# child and record every message as received, wire-level, into a report file
_PROBE_B_ROOT = """
import json, os, sys, time, traceback
from pathlib import Path

report = {'messages': []}

def main():
  from bro.broker import brotocol
  from bro.broker.transport import connect

  deadline = float(os.environ['RIDE_E2E_DEADLINE'])
  exit_after = os.environ['RIDE_E2E_EXIT_AFTER']
  transport = connect(os.environ['BROKER_CHANNEL'])
  ping = brotocol.request('ping', {'n': 1, 'from': 'forged-peer-identity'})
  transport.send(ping)
  report['ping_id'] = ping.id
  reply = transport.receive(30)
  assert reply is not None, 'no ping reply'
  report['ping_reply'] = {
    'type': reply.type,
    'request': reply.request,
    'payload': reply.payload,
  }
  request = brotocol.request('spawn', {})
  start = time.monotonic()
  transport.send(request)
  report['request_id'] = request.id
  end = start + deadline
  while time.monotonic() < end:
    message = transport.receive(end - time.monotonic())
    if message is None:
      break
    report['messages'].append({
      'type': message.type,
      'request': message.request,
      'payload': message.payload,
      'elapsed': time.monotonic() - start,
    })
    if message.type == 'result':
      break
    if (
      exit_after == 'started'
      and message.type == 'mark'
      and message.payload.get('transition') == 'started'
    ):
      break

try:
  main()
except BaseException:
  report['error'] = traceback.format_exc()
finally:
  Path('/tree/.e2e-report.json').write_text(json.dumps(report))
sys.exit(1 if 'error' in report else 0)
"""

# scenario B clean child: emit the real lifecycle through the real consumer adapter
_CHILD_CLEAN = """
from bro.run_lifecycle import RunLifecycle
channel = RunLifecycle.from_env()
assert channel is not None
channel.trail('e2e-trail')
channel.completed('child-ok', 'ok')
channel.close()
"""

# scenario B early-exit child: die without reporting, leaving output on both streams
_CHILD_EARLY_EXIT = """
import sys
print('e2e-stdout-marker', flush=True)
print('e2e-stderr-marker', file=sys.stderr, flush=True)
sys.exit(3)
"""

# scenario B teardown child: attach, report started, then outlive the root
_CHILD_STARTED_THEN_HANG = """
import time
from bro.run_lifecycle import RunLifecycle
channel = RunLifecycle.from_env()
assert channel is not None
channel.trail('e2e-trail')
time.sleep(600)
"""

# scenario C: assert the broker-less container surface
_PROBE_NO_CHANNEL = """
import os, subprocess, sys
from pathlib import Path

assert 'RIDE_MINT_DIR' not in os.environ
assert os.environ.get('BROKER_CHANNEL') is None, os.environ.get('BROKER_CHANNEL')
assert os.environ.get('BROKER_UPSTREAM') is None, os.environ.get('BROKER_UPSTREAM')
assert not Path('/run/broker.sock').exists()
from bro.run_lifecycle import RunLifecycle
assert RunLifecycle.from_env() is None
inert = subprocess.run(['broker', 'send', 'ping', '{}'], capture_output=True, text=True)
assert inert.returncode == 0, (inert.returncode, inert.stderr)
assert 'request not sent' in inert.stderr, inert.stderr
print('RIDE_E2E_NO_CHANNEL_OK', flush=True)
"""

# scenario E root: catch SIGINT (delivered only via the container tty), else linger
_PROBE_SIGINT = """
import signal, sys, time
from pathlib import Path

def _handle(signum, frame):
  print('RIDE_E2E_SIGINT_CAUGHT', flush=True)
  sys.exit(0)

signal.signal(signal.SIGINT, _handle)
Path('/tree/.e2e-ready').touch()
time.sleep(90)
sys.exit(5)
"""

# scenarios F/G: a wrapper the entrypoint execs in place of the session command.
# the driver mounts `_FAKE_CLAUDE` over the image's absolute Claude directory,
# then this execs the runner itself ("$@", the same `do-ride solo|along …`
# invocation the started-party launcher sends). the fake records its argv/env to
# the report file, proving the argv was built in-container by the frozen runtime;
# under RIDE_E2E_QUEST_ROUTE it plays a model moving quests through the session
# watch: `summoner` summons a child and answers its question, `asker` asks its
# own summoner, ends its turn until the reply wakes it, and answers;
# under RIDE_E2E_LINGER it waits for the print-mode interrupt, SIGINT (exit 7),
# so the harness can assert `docker stop` reaches claude through tini → runner.
_FAKE_CLAUDE = (
  f'#!{_RUNTIME_PYTHON}\n'
  + """import json, os, signal, subprocess, sys
from pathlib import Path

report = {'argv': sys.argv[1:]}
argv = sys.argv[1:]
settings = {}
if '--settings' in argv:
  settings = json.loads(argv[argv.index('--settings') + 1])
  report['settings'] = settings
Path('/tree/.e2e-report.json').write_text(json.dumps(report))
quest_route = os.environ.get('RIDE_E2E_QUEST_ROUTE')
if quest_route is not None:
  from bro.quest import ask, check, history, reply
  from bro.summon import summon_detached

  def emit(**event):
    print(json.dumps(event), flush=True)

  def turn(reply):
    emit(type='result', result=reply)

  def deliver():
    hook = settings['hooks']['Stop'][0]['hooks'][0]
    completed = subprocess.run(
      hook['command'],
      shell=True,
      input=json.dumps({'hook_event_name': 'Stop'}),
      text=True,
      capture_output=True,
      check=False,
    )
    report.setdefault('deliveries', []).append(completed.stderr)
    Path('/tree/.e2e-report.json').write_text(json.dumps(report))
    emit(
      type='system',
      subtype='hook_response',
      hook_event='Stop',
      exit_code=completed.returncode,
      stdout=completed.stdout,
      stderr=completed.stderr,
    )
    assert completed.returncode == 2, completed.stderr

  sys.stdin.readline()
  if quest_route == 'summoner':
    report['model_actions'] = ['summon']
    quest_id = summon_detached(
      'bro',
      'ask through the session watch',
      talk=['worker.question'],
      llm='echo:echo',
      harness='bro',
      timeout=120,
    )
    turn('summoned')
    while True:
      deliver()
      conversation = history(quest_id)
      if conversation.awaiting:
        [question] = conversation.awaiting
        break
      turn('waiting for the question')
    report['model_actions'].append('quest_reply')
    reply(quest_id, question.id, 'approved')
    turn('answered')
    while True:
      deliver()
      outcome = check(quest_id)
      if outcome.state == 'completed':
        break
      turn('waiting for the end')
    report['model_actions'].append('quest_check')
    report['quest_id'] = quest_id
    report['answer'] = outcome.answer
    Path('/tree/.e2e-report.json').write_text(json.dumps(report))
    turn('collected the answer')
  elif quest_route == 'asker':
    from bro.run_lifecycle import RunLifecycle
    from bro.workspace.session import terminate_session

    ask('self', 'approve the change?')
    turn('asked the summoner')
    deliver()
    # what the `answer` tool does: deliver, then end the session at this turn
    channel = RunLifecycle.from_env()
    channel.completed(json.dumps(report['deliveries']), 'ok')
    channel.close()
    terminate_session(status=0)
    turn('answered')
  else:
    sys.exit(f'unknown quest route {quest_route!r}')
  sys.stdin.read()
  sys.exit(0)
if os.environ.get('RIDE_E2E_LINGER') == '1':
  signal.signal(signal.SIGINT, lambda signum, frame: sys.exit(7))
  Path('/tree/.e2e-ready').touch()
  signal.pause()
  sys.exit(8)
sys.exit(12)
"""
)

_DO_RIDE_WRAPPER = 'exec "$@"\n'

# the launcher driver: one subprocess per live-path scenario, running the exact
# `ride solo|along` seam (`run_started_party`) under the isolated HOME/project root
_DRIVER = """
import json, os, sys
from dataclasses import replace
from ride.root import run_started_party
from ride.runtime_bundle import RuntimeBundle
from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver, Launch
from bro.workspace.git import rev_parse_commit
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace
from ride.repo_attachment import repository_attachment
from contextlib import nullcontext
from bro.summon import RUNTIME_ENV
from bro.workspace.paths import BASE_SHA_ENV, BRANCH_ENV, ISOLATION_ENV, project_root, runtime_base

name = os.environ['RIDE_E2E_NAME']
workspace = Workspace.ensure(name, (repository_attachment(project_root(), name),), Isolation.BOXED)
assert workspace.attachments[0].fields["branch"] is not None
claude_dir = workspace.path / 'claude'
session_dir = workspace.path / 'session'
claude_dir.mkdir()
session_dir.mkdir()
claude_install = workspace.path / 'e2e-claude-install'
claude_install.mkdir()
claude_binary = claude_install / 'claude'
claude_binary.write_text(os.environ['RIDE_E2E_CLAUDE'])
claude_binary.chmod(0o755)
extra_mounts = [f'{claude_dir}:/home/ride/.claude',
                f'{session_dir}:/var/ride/session',
                f'{claude_install}:/opt/claude-code:ro']
if os.environ.get('RIDE_E2E_LOCAL_TRAILS') == '1':
  trails_dir = workspace.path / 'trails'
  trails_dir.mkdir()
  extra_mounts.append(f'{trails_dir}:/var/ride/trails')
runtime_hash = os.environ['RIDE_E2E_RUNTIME_HASH']
runtime_bundle = RuntimeBundle(runtime_base() / 'runtime' / runtime_hash, f'{sys.version_info.major}.{sys.version_info.minor}')
launch = Launch(name=name,
                command=json.loads(os.environ['RIDE_E2E_COMMAND']),
                env={'CLAUDE_CONFIG_DIR': '/home/ride/.claude',
                     'RIDE_E2E_HOME': os.environ['RIDE_E2E_HOME'],
                     'RIDE_BRO': 'bro-dev',
                     'RIDE_COMMAND': 'ride along bro-dev',
                     ISOLATION_ENV: workspace.isolation.value,
                     BRANCH_ENV: workspace.attachments[0].fields["branch"],
                     BASE_SHA_ENV: rev_parse_commit(project_root(), 'HEAD'),
                     'RIDE_SESSION_DIR': '/var/ride/session',
                     RUNTIME_ENV: str(runtime_bundle.host_root),
                     **{
                         key: os.environ[key]
                         for key in ('RIDE_E2E_QUEST_ROUTE', 'RIDE_RESOLVED_RECIPE')
                         if key in os.environ
                     }},
                secrets=tuple(json.loads(os.environ.get('RIDE_E2E_SECRETS', '[]'))),
                tty=True,
                image=os.environ['RIDE_E2E_IMAGE'],
                runtime_bundle_hash=os.environ['RIDE_E2E_RUNTIME_HASH'],
                extra_mounts=tuple(extra_mounts),
                attachments=workspace.attachments)
child_command = os.environ.get('RIDE_E2E_CHILD_COMMAND')
if child_command is not None:
  import ride.bro_worker as ride_spawn
  original_started_party_launch = ride_spawn.started_party_launch
  def started_party_launch(*arguments, **keywords):
    return replace(
        original_started_party_launch(*arguments, **keywords),
        command=json.loads(child_command),
    )
  ride_spawn.started_party_launch = started_party_launch
from ride.configuration_snapshot import ConfigurationSnapshot
from ride.authority_launch import request as authority_request
from ride.bro_worker import BroType
reading = ConfigurationSnapshot.take()
operator = reading.operator()
request, _ = authority_request(
    BroType,
    {'target': 'bro-dev', 'harness': 'bro', 'llm': 'echo:echo', 'timeout': None,
     'grant': ['@' + target for target in json.loads(os.environ.get('RIDE_E2E_TARGETS', '[]'))]},
    reading, operator, forward=False,
)
mission = reading.rules.start(request, operator, reading)
code = run_started_party(
    lambda: nullcontext(launch),
    workspace,
    mission=mission,
    root_allowance=reading.root_allowance('bro-dev'),
    container_runtime=ContainerRuntimeResolver.fixed(
        ContainerRuntime(
            launch.image, runtime_hash
        )
    ),
    runtime_bundle=runtime_bundle,
)
loaded = sorted(m for m in sys.modules if m == 'broker' or m.startswith('bro.broker.'))
print(f'RIDE_E2E_EXIT:{code}', flush=True)
print('RIDE_E2E_BROKER_MODULES:' + json.dumps(loaded), flush=True)
sys.exit(code)
"""


# --- harness -----------------------------------------------------------------


@dataclass(frozen=True)
class IsolatedEnv:
  root: Path
  project: Path
  home: Path
  data_home: Path
  runtime_root: Path
  image: str
  runtime_bundle_hash: str

  @property
  def workspaces_dir(self) -> Path:
    return self.runtime_root / 'workspaces'

  def tree(self, name: str) -> Path:
    return self.workspaces_dir / name / 'tree'

  def live_containers(self) -> list[str]:
    if not self.workspaces_dir.is_dir():
      return []
    live = []
    for workspace_dir in sorted(self.workspaces_dir.iterdir()):
      if find_container_id(self.tree(workspace_dir.name)) is not None:
        live.append(workspace_dir.name)
    return live

  def leaked_dirs(self, parent: Path) -> list[str]:
    if not parent.is_dir():
      return []
    return sorted(p.name for p in parent.iterdir() if p.name.startswith('broker-'))


def _remove_stray_containers(env: 'IsolatedEnv') -> None:
  if not env.workspaces_dir.is_dir():
    return
  for workspace_dir in env.workspaces_dir.iterdir():
    container_id = find_container_id(env.tree(workspace_dir.name))
    if container_id is not None:
      subprocess.run(['docker', 'rm', '-f', container_id], capture_output=True)


@pytest.fixture(scope='module')
def isolated_env() -> Iterator[IsolatedEnv]:
  with host_docker.scratch_root('broker-e2e') as root:
    project = root / 'project'
    subprocess.run(
      ['git', 'clone', '--quiet', str(host_docker.checkout()), str(project)], check=True
    )
    data_home = root / 'state'
    home = root / 'home'
    home.mkdir()
    # scenarios that exec the real runner hydrate `brog` (RIDE_E2E_SECRETS): the
    # session MCP server builds brog's backend from that secret at assembly, so
    # the health gate needs the stub a real session's scoped store would carry.
    # construction is offline — nothing contacts GitHub
    bro_dir = home / '.bro'
    credentials_dir = bro_dir / 'creds'
    credentials_dir.mkdir(parents=True)
    (credentials_dir / 'brog.cred').write_text(
      json.dumps(
        {
          'backend': 'github',
          'token': 'e2e',
          'repo': 'owner/repository',
        }
      )
    )
    (credentials_dir / 'openai+summoned.cred').write_text('summoned-openai')
    (home / '.claude.json').write_text(
      json.dumps({'oauthAccount': {'emailAddress': 'e2e@invalid'}, 'userID': 'ride-e2e'})
    )
    (home / '.gitconfig').write_text(
      '[user]\n\tname = ride e2e\n\temail = e2e@invalid\n[init]\n\tdefaultBranch = master\n'
    )
    with pytest.MonkeyPatch.context() as monkeypatch:
      monkeypatch.setenv('XDG_DATA_HOME', str(data_home))
      monkeypatch.setenv('DOCKER_HOST', host_docker.daemon_endpoint())
      runtime_root = workspace_paths.runtime_base()
      with resolve_runtime_bundle() as bundle:
        bundle.materialize_host()
        runtime = workspace_docker.ContainerRuntimeResolver(bundle).resolve()
        env = IsolatedEnv(
          root=root,
          project=project,
          home=home,
          data_home=data_home,
          runtime_root=runtime_root,
          image=runtime.image,
          runtime_bundle_hash=runtime.bundle_hash,
        )
        yield env
        _remove_stray_containers(env)


@pytest.fixture(autouse=True)
def route_environment(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, installation_environment
) -> None:
  from bro.base import configs, credentials
  from bro.workspace import installation

  monkeypatch.setattr(
    installation,
    'ENVIRONMENT',
    isolated_env.runtime_root / 'runtime' / isolated_env.runtime_bundle_hash / 'host' / 'venv',
  )
  monkeypatch.setenv('HOME', str(isolated_env.home))
  monkeypatch.setenv('XDG_DATA_HOME', str(isolated_env.data_home))
  monkeypatch.setattr(configs, 'STORE_DIR', str(isolated_env.home / '.bro'))
  monkeypatch.setattr(credentials, 'STORE_DIR', str(isolated_env.home / '.bro'))
  monkeypatch.setattr(credentials, '_default_store', None)


def _wait_until(
  predicate: Callable[[], bool], timeout: float, what: str, context: Optional[Callable[[], str]]
) -> None:
  deadline = time.monotonic() + timeout
  while not predicate():
    if time.monotonic() >= deadline:
      pytest.fail(
        f'timed out after {timeout}s waiting for {what}'
        + ('' if context is None else f'\n--- context ---\n{context()}')
      )
    time.sleep(0.2)


def _poll_gone(predicate: Callable[[], bool], timeout: float) -> bool:
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    if predicate():
      return True
    time.sleep(0.5)  # sleep: bound — an expiry is the observation the caller records
  return False


def _marker(output: str, name: str) -> Optional[str]:
  match = re.search(rf'{name}:(\S+)', output)
  if match is None:
    return None
  return match.group(1)


class _Driver:
  """the launcher subprocess under a pty (an attached session owns the terminal)."""

  def __init__(self, env: IsolatedEnv, name: str, command: list[str], extra_env: dict[str, str]):
    driver_env = {k: v for k, v in os.environ.items() if not k.startswith(('RIDE_', 'BROKER_'))}
    driver_env['HOME'] = str(env.home)
    driver_env['RIDE_E2E_NAME'] = name
    driver_env['RIDE_E2E_HOME'] = installation_home()
    driver_env['RIDE_E2E_COMMAND'] = json.dumps(command)
    driver_env['RIDE_E2E_IMAGE'] = env.image
    driver_env['RIDE_E2E_RUNTIME_HASH'] = env.runtime_bundle_hash
    driver_env['RIDE_E2E_CLAUDE'] = _FAKE_CLAUDE
    driver_env['XDG_DATA_HOME'] = str(env.data_home)
    driver_env.update(extra_env)
    master, slave = pty.openpty()
    self._master = master
    # -P keeps the driver's cwd (the isolated project clone, which carries its own copy
    # of every package) off sys.path: the launcher code under test must resolve from
    # this checkout's editable venv rather than the isolated project clone
    self.process = subprocess.Popen(
      [sys.executable, '-P', '-c', _DRIVER],
      stdin=slave,
      stdout=slave,
      stderr=slave,
      cwd=env.project,
      env=driver_env,
      start_new_session=True,
    )
    os.close(slave)
    self._chunks: list[bytes] = []
    self._reader = threading.Thread(target=self._read, daemon=True)
    self._reader.start()

  def _read(self) -> None:
    while True:
      try:
        data = os.read(self._master, 65536)
      except OSError:  # EIO once every slave fd is closed
        return
      if len(data) == 0:
        return
      self._chunks.append(data)

  def output(self) -> str:
    return b''.join(self._chunks).decode('utf-8', errors='replace').replace('\r\n', '\n')

  def write(self, data: bytes) -> None:
    os.write(self._master, data)

  def wait(self, timeout: float) -> int:
    try:
      return self.process.wait(timeout)
    except subprocess.TimeoutExpired:
      pytest.fail(f'launcher driver still running after {timeout}s\n{self.output()}')

  def close(self) -> None:
    if self.process.poll() is None:
      try:
        os.killpg(self.process.pid, signal.SIGKILL)
      except ProcessLookupError:
        pass
      self.process.wait(10)
    self._reader.join()
    os.close(self._master)


@dataclass
class LiveRun:
  """observations from one driver-launched live-path scenario."""

  exit_code: int
  output: str
  container_id: Optional[str] = None
  upstream_address: Optional[str] = None  # BROKER_UPSTREAM as the container was launched with it
  serving_after: Optional[bool] = None  # whether that channel's port still accepts
  container_gone_after: bool = False

  @property
  def reported_exit(self) -> Optional[str]:
    return _marker(self.output, 'RIDE_E2E_EXIT')

  @property
  def broker_modules(self) -> Optional[list[str]]:
    raw = _marker(self.output, 'RIDE_E2E_BROKER_MODULES')
    if raw is None:
      return None
    return json.loads(raw)


def _upstream_env(container_id: str) -> Optional[str]:
  """The BROKER_UPSTREAM the container was created with, or None for a broker-less launch."""
  inspect = subprocess.run(
    ['docker', 'inspect', '--format', '{{json .Config.Env}}', container_id],
    capture_output=True,
    text=True,
  )
  if inspect.returncode != 0:
    return None
  for entry in json.loads(inspect.stdout):
    key, _, value = entry.partition('=')
    if key == 'BROKER_UPSTREAM':
      return value
  return None


def _accepts(address: str) -> bool:
  """whether the channel's port still accepts on this host — the container-facing
  name it was handed resolves nowhere here, so loopback stands in for it."""
  _, port, _ = parse_address(address)
  with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
    probe.settimeout(2)
    try:
      probe.connect(('127.0.0.1', port))
    except OSError:
      return False
  return True


def _wait_ready(env: IsolatedEnv, name: str, driver: _Driver, timeout: float = 240) -> None:
  ready = env.tree(name) / '.e2e-ready'
  _wait_until(
    lambda: ready.exists() or driver.process.poll() is not None,
    timeout,
    f'{name} probe ready file',
    driver.output,
  )
  if not ready.exists():
    pytest.fail(f'launcher exited before the {name} probe came up\n{driver.output()}')


def _container_gone(env: IsolatedEnv, name: str, timeout: float) -> bool:
  return _poll_gone(lambda: find_container_id(env.tree(name)) is None, timeout)


# --- A: broker-enabled default launch ----------------------------------------


@pytest.fixture(scope='module')
def scenario_a(isolated_env: IsolatedEnv, request: pytest.FixtureRequest) -> LiveRun:
  env = isolated_env
  name = f'{_NAME_PREFIX}a-root'
  driver = _Driver(env, name, _session_broxy_probe(_PROBE_A), extra_env={})
  request.addfinalizer(driver.close)
  _wait_ready(env, name, driver)
  run = LiveRun(exit_code=-1, output='')
  run.container_id = find_container_id(env.tree(name))
  if run.container_id is not None:
    run.upstream_address = _upstream_env(run.container_id)
  (env.tree(name) / '.e2e-continue').touch()
  run.exit_code = driver.wait(120)
  run.output = driver.output()
  if run.upstream_address is not None:
    run.serving_after = _accepts(run.upstream_address)
  run.container_gone_after = _container_gone(env, name, 15)
  return run


class TestBrokerEnabledLaunch:
  def test_channel_provisioned_under_the_container_facing_host(self, scenario_a: LiveRun) -> None:
    assert scenario_a.container_id is not None
    assert scenario_a.upstream_address is not None
    host, port, token = parse_address(scenario_a.upstream_address)
    assert host == CONTAINER_BROKER_HOST
    assert port > 0 and len(token) > 0

  def test_teardown_after_root_exit(self, scenario_a: LiveRun) -> None:
    assert scenario_a.serving_after is False, 'the channel still accepts after the root exited'
    assert scenario_a.container_gone_after, 'session container survived the root exit'

  def test_ping_round_trip_over_live_channel(self, scenario_a: LiveRun) -> None:
    assert 'RIDE_E2E_PING_OK' in scenario_a.output and scenario_a.exit_code == 0, (
      f'a ping over the live launch path got no correlated reply — the launch-path broker '
      f'refuses typed requests (driver exit {scenario_a.exit_code})\n{scenario_a.output}'
    )

  def test_artifact_round_trip_through_the_read_only_view(self, scenario_a: LiveRun) -> None:
    # mint over the live channel, read the ref back through the /var/ride/artifacts
    # bind, and prove the mount is kernel-enforced read-only
    assert 'RIDE_E2E_ARTIFACT_OK' in scenario_a.output and scenario_a.exit_code == 0, (
      f'the artifact round trip failed over the live launch path '
      f'(driver exit {scenario_a.exit_code})\n{scenario_a.output}'
    )


# --- B: child lifecycle over the real ports ----------------------------------


@dataclass
class BrokerRun:
  """observations from one in-process Broker run over the real transport + spawner."""

  code: int
  report: dict
  root_peer: Optional[Peer]
  observed_pings: list[tuple[Peer, dict]]
  max_channels: int
  max_live: int
  channels_after: frozenset[str]
  live_after: list[str]
  workspace_leaks: list[str]


def _run_broker_scenario(
  env: IsolatedEnv,
  case: str,
  child_command: list[str],
  *,
  mission_timeout: float,
  probe_deadline: float,
  exit_after: str = 'ok',
  budget: float = 180,
) -> BrokerRun:
  name = f'{_NAME_PREFIX}b-{case}-root'
  root = DockerLaunchSpec(
    workspace_docker.Launch(
      name=name,
      command=_session_broxy_probe(_PROBE_B_ROOT),
      env={'RIDE_E2E_DEADLINE': str(probe_deadline), 'RIDE_E2E_EXIT_AFTER': exit_after},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=(repository_attachment(env.project, name),),
    )
  )
  child = DockerLaunchSpec(
    workspace_docker.Launch(
      name=f'{name}-child',
      command=child_command,
      env={},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=(repository_attachment(env.project, f'{name}-child'),),
    )
  )
  transport = TcpServerTransport(broker_bind_hosts())
  spawner = DockerSpawner()
  facade = Broker(transport)
  observed_pings: list[tuple[Peer, dict]] = []

  def recording_ping(context: Dispatcher, peer: Peer, message: Message) -> None:
    observed_pings.append((peer, dict(message.args)))
    ping_handler(context, peer, message)

  facade.on('ping', recording_ping)
  facade.on(
    'spawn',
    lambda context, peer, message: context.start_worker(
      spawned_execution(child, spawner, SESSION_GRACE_PERIOD),
      peer,
      type='test',
      talk=frozenset(),
      timeout=mission_timeout,
    ),
  )

  result: dict[str, int] = {}
  with pytest.MonkeyPatch.context() as monkeypatch:
    monkeypatch.setenv('HOME', str(env.home))
    thread = threading.Thread(
      target=lambda: result.update(
        code=facade.run_worker(spawned_execution(root, spawner, SESSION_GRACE_PERIOD), type='bro')
      )
    )
    thread.start()
    max_channels = 0
    max_live = 0
    deadline = time.monotonic() + budget
    while thread.is_alive() and time.monotonic() < deadline:
      max_channels = max(max_channels, len(transport.channels))
      max_live = max(max_live, len(env.live_containers()))
      thread.join(0.25)
    if thread.is_alive():
      _remove_stray_containers(env)
      thread.join(30)
    if thread.is_alive():
      pytest.fail(f'broker run for case {case!r} wedged past {budget}s')

  report_path = env.tree(name) / '.e2e-report.json'
  report = json.loads(report_path.read_text()) if report_path.is_file() else {}
  return BrokerRun(
    code=result['code'],
    report=report,
    root_peer=facade._dispatcher._root,
    observed_pings=observed_pings,
    max_channels=max_channels,
    max_live=max_live,
    channels_after=transport.channels,
    live_after=env.live_containers(),
    workspace_leaks=env.leaked_dirs(env.workspaces_dir),
  )


@pytest.fixture(scope='module')
def b_clean(isolated_env: IsolatedEnv) -> BrokerRun:
  return _run_broker_scenario(
    isolated_env,
    'clean',
    _session_broxy_probe(_CHILD_CLEAN),
    mission_timeout=600,
    probe_deadline=120,
  )


@pytest.fixture(scope='module')
def b_early_exit(isolated_env: IsolatedEnv) -> BrokerRun:
  return _run_broker_scenario(
    isolated_env,
    'early',
    [_RUNTIME_PYTHON, '-c', _CHILD_EARLY_EXIT],
    mission_timeout=600,
    probe_deadline=120,
  )


@pytest.fixture(scope='module')
def b_timeout(isolated_env: IsolatedEnv) -> BrokerRun:
  return _run_broker_scenario(
    isolated_env,
    'timeout',
    ['sleep', '300'],
    mission_timeout=_WEDGED_MISSION_TIMEOUT,
    probe_deadline=90,
  )


@pytest.fixture(scope='module')
def b_teardown(isolated_env: IsolatedEnv) -> BrokerRun:
  return _run_broker_scenario(
    isolated_env,
    'teardown',
    _session_broxy_probe(_CHILD_STARTED_THEN_HANG),
    mission_timeout=600,
    probe_deadline=120,
    exit_after='started',
  )


class TestChildLifecycle:
  def test_ping_reply_and_channel_pinned_identity(self, b_clean: BrokerRun) -> None:
    assert 'error' not in b_clean.report, b_clean.report.get('error')
    reply = b_clean.report['ping_reply']
    assert reply['type'] == 'result'
    assert reply['request'] == b_clean.report['ping_id']
    assert reply['payload'] == {'outcome': 'ok', 'value': {'n': 1, 'from': 'forged-peer-identity'}}
    # the dispatcher attributed the request to the socket's own channel, not the
    # forged payload claim — identity is pinned to the channel the message arrived on
    assert b_clean.root_peer is not None
    assert b_clean.observed_pings == [(b_clean.root_peer, {'n': 1, 'from': 'forged-peer-identity'})]

  def test_child_lifecycle_routed_to_parent(self, b_clean: BrokerRun) -> None:
    assert b_clean.code == 0
    request_id = b_clean.report['request_id']
    types = [m['type'] for m in b_clean.report['messages']]
    assert types == ['mark', 'mark', 'mark', 'result'], b_clean.report['messages']
    accepted, started, trail, completed = b_clean.report['messages']
    assert {message['request'] for message in b_clean.report['messages']} == {request_id}
    assert accepted['payload'] == {'transition': 'accepted'}
    assert started['payload'] == {'transition': 'started'}
    assert trail['request'] == request_id
    assert trail['payload'] == {'transition': 'trail', 'trail_id': 'e2e-trail'}
    assert completed['request'] == request_id
    assert completed['payload'] == {'outcome': 'ok', 'value': 'child-ok'}
    assert b_clean.max_channels == 2
    assert b_clean.max_live == 2
    assert b_clean.channels_after == frozenset()
    assert b_clean.live_after == []

  def test_no_workspace_dirs_leaked_after_parent_exit(self, b_clean: BrokerRun) -> None:
    assert b_clean.workspace_leaks == [], (
      'spawned child left workspace state behind after the parent exited: '
      f'{b_clean.workspace_leaks}'
    )

  def test_early_exit_child_synthesizes_failed(self, b_early_exit: BrokerRun) -> None:
    assert b_early_exit.code == 0
    types = [m['type'] for m in b_early_exit.report['messages']]
    assert types == ['mark', 'mark', 'result'], b_early_exit.report['messages']
    accepted, started, failed = b_early_exit.report['messages']
    assert accepted['payload'] == {'transition': 'accepted'}
    assert started['payload'] == {'transition': 'started'}
    assert failed['request'] == b_early_exit.report['request_id']
    assert failed['payload']['outcome'] == 'failed'
    detail = failed['payload']['detail']
    assert detail['reason'] == 'exit'
    assert detail['exit_code'] == 3
    # stdout and stderr are merged into the one output tail
    assert 'e2e-stdout-marker' in detail['output_tail']
    assert 'e2e-stderr-marker' in detail['output_tail']
    assert b_early_exit.channels_after == frozenset()
    assert b_early_exit.live_after == []

  def test_wedged_child_times_out_at_its_mission_timeout(self, b_timeout: BrokerRun) -> None:
    assert b_timeout.code == 0
    types = [m['type'] for m in b_timeout.report['messages']]
    assert types == ['mark', 'mark', 'result'], b_timeout.report['messages']
    accepted, started, failed = b_timeout.report['messages']
    assert accepted['payload'] == {'transition': 'accepted'}
    assert started['payload'] == {'transition': 'started'}
    assert failed['request'] == b_timeout.report['request_id']
    assert failed['payload']['outcome'] == 'failed'
    assert failed['payload']['detail']['reason'] == 'timeout'
    assert failed['payload']['detail']['exit_code'] != 0
    # the request timeout is armed at the supervisor's started transition;
    # the slack covers process launch and reap.
    elapsed = failed['elapsed']
    assert _WEDGED_MISSION_TIMEOUT <= elapsed <= _WEDGED_MISSION_TIMEOUT + 30, elapsed
    assert b_timeout.channels_after == frozenset()
    assert b_timeout.live_after == [], 'timed-out child container not killed'

  def test_children_torn_down_on_root_exit(self, b_teardown: BrokerRun) -> None:
    assert b_teardown.code == 0
    types = [m['type'] for m in b_teardown.report['messages']]
    assert types == ['mark', 'mark'], b_teardown.report['messages']
    assert [message['payload']['transition'] for message in b_teardown.report['messages']] == [
      'accepted',
      'started',
    ]
    assert b_teardown.channels_after == frozenset()
    assert b_teardown.live_after == [], 'live child container survived the root exit'


# --- C: BROKER_DISABLED kill-switch -------------------------------------------


@pytest.fixture(scope='module')
def scenario_c(isolated_env: IsolatedEnv, request: pytest.FixtureRequest) -> LiveRun:
  env = isolated_env
  name = f'{_NAME_PREFIX}c-root'
  driver = _Driver(
    env, name, [_RUNTIME_PYTHON, '-c', _PROBE_NO_CHANNEL], extra_env={'BROKER_DISABLED': '1'}
  )
  request.addfinalizer(driver.close)
  run = LiveRun(exit_code=-1, output='')
  run.exit_code = driver.wait(270)
  run.output = driver.output()
  return run


class TestKillSwitch:
  def test_session_launches_cleanly_without_broker(self, scenario_c: LiveRun) -> None:
    assert scenario_c.exit_code == 0, scenario_c.output
    assert 'RIDE_E2E_NO_CHANNEL_OK' in scenario_c.output

  def test_short_circuits_before_broker_machinery(self, scenario_c: LiveRun) -> None:
    assert scenario_c.broker_modules == ['bro.broker.environment']


# --- E: SIGINT through the attached root --------------------------------------


@pytest.fixture(scope='module')
def scenario_e_ctrl_c(isolated_env: IsolatedEnv, request: pytest.FixtureRequest) -> LiveRun:
  env = isolated_env
  name = f'{_NAME_PREFIX}e-ctrlc-root'
  driver = _Driver(env, name, [_RUNTIME_PYTHON, '-c', _PROBE_SIGINT], extra_env={})
  request.addfinalizer(driver.close)
  _wait_ready(env, name, driver)
  container_id = find_container_id(env.tree(name))
  address = None if container_id is None else _upstream_env(container_id)
  driver.write(b'\x03')  # ^C on the session terminal, forwarded raw into the container tty
  run = LiveRun(
    exit_code=driver.wait(60),
    output=driver.output(),
    container_id=container_id,
    upstream_address=address,
  )
  run.serving_after = None if address is None else _accepts(address)
  run.container_gone_after = _container_gone(env, name, 15)
  return run


@pytest.fixture(scope='module')
def scenario_e_targeted(isolated_env: IsolatedEnv, request: pytest.FixtureRequest) -> LiveRun:
  env = isolated_env
  name = f'{_NAME_PREFIX}e-targeted-root'
  driver = _Driver(env, name, [_RUNTIME_PYTHON, '-c', _PROBE_SIGINT], extra_env={})
  request.addfinalizer(driver.close)
  _wait_ready(env, name, driver)
  container_id = find_container_id(env.tree(name))
  address = None if container_id is None else _upstream_env(container_id)
  os.kill(driver.process.pid, signal.SIGINT)  # targeted at the launcher, not the terminal group
  run = LiveRun(
    exit_code=driver.wait(60),
    output=driver.output(),
    container_id=container_id,
    upstream_address=address,
  )
  run.serving_after = None if address is None else _accepts(address)
  run.container_gone_after = _container_gone(env, name, 15)
  if not run.container_gone_after and container_id is not None:
    subprocess.run(['docker', 'rm', '-f', container_id], capture_output=True)
  return run


class TestSigintHandling:
  def test_terminal_ctrl_c_clean_teardown(self, scenario_e_ctrl_c: LiveRun) -> None:
    assert 'RIDE_E2E_SIGINT_CAUGHT' in scenario_e_ctrl_c.output
    assert scenario_e_ctrl_c.exit_code == 0, scenario_e_ctrl_c.output
    assert 'Traceback' not in scenario_e_ctrl_c.output
    assert scenario_e_ctrl_c.serving_after is False
    assert scenario_e_ctrl_c.container_gone_after

  def test_targeted_sigint_does_not_unwind_the_loop(self, scenario_e_targeted: LiveRun) -> None:
    assert 'KeyboardInterrupt' not in scenario_e_targeted.output, scenario_e_targeted.output
    assert 'Traceback' not in scenario_e_targeted.output, scenario_e_targeted.output
    assert scenario_e_targeted.serving_after is False, 'teardown did not release the channel'

  def test_targeted_sigint_tears_down_the_container(self, scenario_e_targeted: LiveRun) -> None:
    assert scenario_e_targeted.container_gone_after, (
      'session container orphaned: the attach client died on the forwarded SIGINT but the '
      'container kept running — the launch must tear it down when the attached root dies'
    )


# --- F: do-ride as the container command --------------------------------------


def _do_ride_command(*inner: str) -> list[str]:
  return ['bash', '-ec', _DO_RIDE_WRAPPER, 'ride-e2e-wrapper', *inner]


def _admitted_recipe(harness: str, llm: Optional[str]) -> dict[str, str]:
  from bro.llm.providers import bind_recipe

  recipe = bind_recipe(_LAUNCH_RECIPES[harness] if llm is None else llm)
  get_harness(harness).check_recipe(recipe)
  record = {'recipe': recipe.dump(), 'source': 'defaults' if llm is None else '--llm'}
  return {RESOLVED_RECIPE_ENV: encode_resolved_recipe(record)}


def _report(env: IsolatedEnv, name: str) -> dict:
  path = env.tree(name) / '.e2e-report.json'
  assert path.is_file(), f'no report from the fake claude at {path}'
  return json.loads(path.read_text())


@contextlib.contextmanager
def _remote_url(repository: Path, url: str) -> Iterator[None]:
  original = subprocess.check_output(
    ['git', '-C', str(repository), 'remote', 'get-url', 'origin'], text=True
  ).strip()
  subprocess.run(['git', '-C', str(repository), 'remote', 'set-url', 'origin', url], check=True)
  try:
    yield
  finally:
    subprocess.run(
      ['git', '-C', str(repository), 'remote', 'set-url', 'origin', original], check=True
    )


@pytest.fixture(scope='module')
def scenario_f(isolated_env: IsolatedEnv, request: pytest.FixtureRequest) -> LiveRun:
  env = isolated_env
  name = f'{_NAME_PREFIX}f-root'
  # RIDE_BRO is set explicitly in the container env, as every launch surface does
  # for a persona-themed ride-session; the runner adapts that bro's spells
  driver = _Driver(
    env,
    name,
    _do_ride_command(
      'do-ride',
      'solo',
      '--workspace',
      name,
      '--harness',
      'claude',
      '--attachment',
      json.dumps(repository_attachment(env.project, name).dump()),
      '--hold',
      'unattended',
      'bro-dev',
      'e2e',
    ),
    extra_env={
      'RIDE_BRO': 'bro-dev',
      'RIDE_E2E_SECRETS': '["brog"]',
      **_admitted_recipe('claude', 'anthropic:claude-opus-5,fast_mode=true'),
    },
  )
  request.addfinalizer(driver.close)
  run = LiveRun(exit_code=driver.wait(300), output=driver.output())
  run.container_gone_after = _container_gone(env, name, 15)
  return run


class TestDoRideContainerCommand:
  def test_claude_exit_code_propagates_to_the_launcher(self, scenario_f: LiveRun) -> None:
    # fake claude exits 12: runner → entrypoint → container → docker start → launcher
    assert scenario_f.reported_exit == '12', scenario_f.output
    assert scenario_f.exit_code == 12

  def test_argv_built_in_container(self, scenario_f: LiveRun, isolated_env: IsolatedEnv) -> None:
    report = _report(isolated_env, f'{_NAME_PREFIX}f-root')
    argv = report['argv']
    assert '--append-system-prompt' in argv, argv
    assert '--add-dir' not in argv
    mcp_config = json.loads(argv[argv.index('--mcp-config') + 1])
    assert 'brog' in mcp_config['mcpServers']

  def test_fast_mode_reaches_the_merged_settings(
    self, scenario_f: LiveRun, isolated_env: IsolatedEnv
  ) -> None:
    report = _report(isolated_env, f'{_NAME_PREFIX}f-root')
    assert report['settings']['fastMode'] is True


_SESSION_WATCH_QUESTION_CHILD = """
import contextlib
from bro.quest import ask
from bro.run_lifecycle import RunLifecycle

channel = RunLifecycle.from_env()
assert channel is not None
with contextlib.closing(channel):
  channel.trail('session-watch-question-child')
  asked = ask('self', 'approve the change?', wait=120)
  assert asked.state == 'answered', asked
  channel.completed(asked.answer, 'ok')
"""


def test_claude_summoner_receives_a_child_question_and_end_through_its_session_watch(
  isolated_env: IsolatedEnv, request: pytest.FixtureRequest
) -> None:
  env = isolated_env
  name = f'{_NAME_PREFIX}f-claude-session-watch'
  driver = _Driver(
    env,
    name,
    _do_ride_command(
      'do-ride',
      'solo',
      '--workspace',
      name,
      '--harness',
      'claude',
      '--attachment',
      json.dumps(repository_attachment(env.project, name).dump()),
      '--hold',
      'unattended',
      'bro-dev',
      'exercise the session watch',
    ),
    extra_env={
      'RIDE_BRO': 'bro-dev',
      'RIDE_E2E_SECRETS': '["brog"]',
      'RIDE_E2E_QUEST_ROUTE': 'summoner',
      'RIDE_E2E_TARGETS': '["bro"]',
      'RIDE_E2E_CHILD_COMMAND': json.dumps(_session_broxy_probe(_SESSION_WATCH_QUESTION_CHILD)),
      **_admitted_recipe('claude', None),
    },
  )
  request.addfinalizer(driver.close)

  run = LiveRun(exit_code=driver.wait(300), output=driver.output())
  assert run.exit_code == 0, run.output
  report = _report(env, name)

  assert report['answer'] == 'approved'
  assert report['model_actions'] == ['summon', 'quest_reply', 'quest_check']
  delivered = '\n'.join(report['deliveries'])
  assert 'asks approve the change?' in delivered
  assert 'ended ok' in delivered
  assert all('watch' not in action for action in report['model_actions'])
  assert env.live_containers() == []


def test_a_launched_native_session_records_the_git_header(
  isolated_env: IsolatedEnv, request: pytest.FixtureRequest
) -> None:
  env = isolated_env
  name = f'{_NAME_PREFIX}f-git-header'
  recorded_origin = 'https://user:token@Example.TEST/dzhioev/bro.git?token=secret#recording'
  with _remote_url(env.project, recorded_origin):
    driver = _Driver(
      env,
      name,
      [
        'do-ride',
        'solo',
        '--workspace',
        name,
        '--harness',
        'bro',
        '--attachment',
        json.dumps(repository_attachment(env.project, name).dump()),
        '--hold',
        'unattended',
        'bro',
        'record the git header',
      ],
      extra_env={
        'RIDE_BRO': 'bro',
        'RIDE_E2E_LOCAL_TRAILS': '1',
        **_admitted_recipe('bro', 'echo:echo'),
      },
    )
    request.addfinalizer(driver.close)
    run = LiveRun(exit_code=driver.wait(300), output=driver.output())

  assert run.exit_code == 0, run.output
  from bro.native.run_log import read
  from bro.trails.local import LocalStore

  workspace = env.workspaces_dir / name
  with LocalStore(workspace / 'trails' / 'store') as store:
    [header] = list(store.iter_trails(harness='bro'))
    snapshot = read(workspace / 'session' / 'bro' / 'runs' / f'{header["record"]["id"]}.jsonl')
    rows = store.collect_rows(header['id'], extent=header['extent'])
    assert [row['record'] for row in rows] == [
      entry.line for entry in snapshot.entries if entry.step_number is not None
    ]
  base_sha = subprocess.check_output(
    ['git', '-C', str(env.project), 'rev-parse', 'HEAD'], text=True
  ).strip()
  assert header['run'].get('git') == {
    'repo': str(env.project),
    'url': 'https://example.test/dzhioev/bro.git',
    'branch': f'workspace-{name}',
    'base_sha': base_sha,
  }


# --- G: the stop interrupt — `docker stop` lands in claude ---------------------


@pytest.fixture(scope='module')
def scenario_g(isolated_env: IsolatedEnv, request: pytest.FixtureRequest) -> LiveRun:
  env = isolated_env
  name = f'{_NAME_PREFIX}g-root'
  driver = _Driver(
    env,
    name,
    _do_ride_command(
      'env',
      'RIDE_E2E_LINGER=1',
      'do-ride',
      'solo',
      '--workspace',
      name,
      '--harness',
      'claude',
      '--attachment',
      json.dumps(repository_attachment(env.project, name).dump()),
      '--hold',
      'unattended',
      'bro-dev',
      'e2e',
    ),
    extra_env={'RIDE_E2E_SECRETS': '["brog"]', **_admitted_recipe('claude', None)},
  )
  request.addfinalizer(driver.close)
  _wait_ready(env, name, driver)
  container_id = find_container_id(env.tree(name))
  assert container_id is not None
  subprocess.run(['docker', 'stop', container_id], capture_output=True, check=True)
  run = LiveRun(exit_code=driver.wait(60), output=driver.output(), container_id=container_id)
  run.container_gone_after = _container_gone(env, name, 15)
  return run


class TestDockerStopReachesClaude:
  def test_the_interrupt_reaches_claude_and_the_exit_code_propagates(
    self, scenario_g: LiveRun
  ) -> None:
    # docker stop SIGTERMs pid 1 (tini), which forwards to the exec'd runner,
    # which interrupts print-mode claude with SIGINT — the fake's handler exits
    # 7. an 8 means it was woken some other way, and a SIGKILL after the grace
    # period would surface as 137/143.
    assert scenario_g.reported_exit == '7', scenario_g.output
    assert scenario_g.exit_code == 7

  def test_container_torn_down(self, scenario_g: LiveRun) -> None:
    assert scenario_g.container_gone_after


# --- H: joining a boxed party over the live daemon ----------------------------

# The party's first session: consume the channel, hand mid-run control to the
# harness, then send a spawn request and record the member's lifecycle marks as
# received. EXIT_AFTER decides whether it waits for the member's result (a clean
# join) or exits once the member is up (so the party end tears a live member
# down). On the clean path it then holds the party alive until released, so the
# member's own clean settle — not the party teardown — decides its records.
_PROBE_PARTY_ROOT = """
import json, os, sys, time
from pathlib import Path

from bro.broker import brotocol
from bro.broker.transport import connect

report = {'messages': []}

def _wait_for(path, timeout=60):
  deadline = time.monotonic() + timeout
  while not Path(path).exists():
    if time.monotonic() > deadline:
      sys.exit(7)
    time.sleep(0.2)

def main():
  exit_after = os.environ['RIDE_E2E_EXIT_AFTER']
  transport = connect(os.environ['BROKER_CHANNEL'])
  request = brotocol.request('spawn', {})
  transport.send(request)
  report['request_id'] = request.id
  end = time.monotonic() + 90
  while time.monotonic() < end:
    message = transport.receive(end - time.monotonic())
    if message is None:
      break
    report['messages'].append({'type': message.type, 'payload': message.payload})
    if message.type == 'result':
      break
    if (
      exit_after == 'started'
      and message.type == 'mark'
      and message.payload.get('transition') == 'started'
    ):
      break
  # keep the party (this session) alive past a clean member's result so the
  # member's own exit and settle run before teardown; the teardown case exits
  # here with the member still live, on purpose
  if exit_after == 'ok':
    Path('/tree/.member-reported').touch()
    _wait_for('/tree/.party-release')

# ready before continue before the spawn, so the joined member sees the shared
# tree the party's first session already touched
Path('/tree/.e2e-ready').touch()
_wait_for('/tree/.e2e-continue')
try:
  main()
finally:
  Path('/tree/.e2e-report.json').write_text(json.dumps(report))
"""

# the joined member, exec'd into the party's running container: prove it runs
# inside that container beside the first session (the shared /tree tree and
# the party mount), that its process record landed under the party mount (the
# started handshake reads it host-side), then emit the real lifecycle.
_MEMBER_CLEAN = """
import os, sys
from pathlib import Path

assert os.environ.get('BROKER_UPSTREAM') is None, 'the broxy did not consume its upstream'
assert Path('/tree/.e2e-ready').is_file(), 'the member does not share the party tree'
session = Path(os.environ['RIDE_SESSION_DIR'])
assert session == Path('/var/ride/party/ride-e2e-member/session'), session
assert (session / 'runner.pid').is_file(), 'the exec wrapper wrote no process record'
assert os.environ['BRO_STORE'] == '/home/ride/.bro-party/ride-e2e-member/store', os.environ['BRO_STORE']

from bro.run_lifecycle import RunLifecycle
channel = RunLifecycle.from_env()
assert channel is not None
channel.trail('member-trail')
channel.completed('member-ok', 'ok')
channel.close()
"""

# the member that reports started then outlives the party's first session
_MEMBER_HANG = """
import time
from bro.run_lifecycle import RunLifecycle
channel = RunLifecycle.from_env()
assert channel is not None
channel.trail('member-trail')
time.sleep(600)
"""

_MEMBER_NAME = 'ride-e2e-member'


@dataclass
class BoxedJoinRun:
  code: int
  report: dict
  member_records_exist: bool
  member_ran_in_party: bool
  channels_after: frozenset[str]
  live_after: list[str]


def _run_boxed_join_scenario(
  env: IsolatedEnv,
  case: str,
  member_probe: str,
  *,
  exit_after: str,
  budget: float = 200,
) -> BoxedJoinRun:
  from bro.monitor import party_member_dir, workspace_session_dir
  from ride.workspace.docker import MEMBER_BASELINE_ENV, MemberExec
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace
  from ride.workspace.spawn import (
    ExecLaunchSpec,
    ExecSpawner,
    PartyMembers,
  )

  name = f'{_NAME_PREFIX}h-{case}-party'
  workspace = Workspace.ensure(name, (repository_attachment(env.project, name),), Isolation.BOXED)
  party_dir = workspace.path / 'party'
  party_dir.mkdir(parents=True, exist_ok=True)
  records = party_member_dir(workspace.path, _MEMBER_NAME)
  workspace_session_dir(records).mkdir(parents=True, exist_ok=True)

  root = DockerLaunchSpec(
    workspace_docker.Launch(
      name=name,
      command=_session_broxy_probe(_PROBE_PARTY_ROOT),
      env={'RIDE_E2E_EXIT_AFTER': exit_after},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=(repository_attachment(env.project, name),),
      extra_mounts=(f'{party_dir}:/var/ride/party',),
    )
  )

  ran_in_party: dict[str, bool] = {}

  def spawn_member(context: Dispatcher, peer: Peer, _message: Message) -> None:
    container_id = find_container_id(env.tree(name))
    assert container_id is not None, 'the party container is not running at spawn time'
    ran_in_party['id'] = True
    member = ExecLaunchSpec(
      launch=MemberExec(
        container=container_id,
        member=_MEMBER_NAME,
        command=_session_broxy_probe(member_probe),
        env={
          **MEMBER_BASELINE_ENV,
          'RIDE_SESSION_DIR': f'/var/ride/party/{_MEMBER_NAME}/session',
        },
        secrets=(),
        cwd='/tree',
      ),
      party_workspace=name,
      records_directory=str(records),
    )
    context.start_worker(
      spawned_execution(member, exec_spawner, SESSION_GRACE_PERIOD),
      peer,
      talk=frozenset(),
      type='bro',
      timeout=600,
    )

  party_members = PartyMembers()
  transport = TcpServerTransport(broker_bind_hosts())
  docker_spawner = DockerSpawner(party_members=party_members)
  exec_spawner = ExecSpawner(party_members)
  facade = Broker(transport)
  facade.on('ping', ping_handler)
  facade.on('spawn', spawn_member)

  result: dict[str, int] = {}
  with pytest.MonkeyPatch.context() as monkeypatch:
    monkeypatch.setenv('HOME', str(env.home))
    thread = threading.Thread(
      target=lambda: result.update(
        code=facade.run_worker(
          spawned_execution(root, docker_spawner, SESSION_GRACE_PERIOD), type='bro'
        )
      )
    )
    thread.start()
    ready = env.tree(name) / '.e2e-ready'
    _wait_until(
      lambda: ready.exists() or not thread.is_alive(),
      budget,
      f'{name} party ready file',
      None,
    )
    if not ready.exists():
      _remove_stray_containers(env)
      thread.join(30)
      pytest.fail(f'party for case {case!r} exited before it came up')
    (env.tree(name) / '.e2e-continue').touch()
    if exit_after == 'ok':
      # the party holds after the member reports; wait for the member's own clean
      # settle to remove its records (not the party teardown), then release it
      _wait_until(
        lambda: (env.tree(name) / '.member-reported').exists() or not thread.is_alive(),
        budget,
        f'{name} member reported',
        None,
      )
      _wait_until(
        lambda: not records.is_dir() or not thread.is_alive(),
        60,
        f'{name} member clean settle removing its records',
        None,
      )
      (env.tree(name) / '.party-release').touch()
    thread.join(budget)
    if thread.is_alive():
      _remove_stray_containers(env)
      thread.join(30)
    if thread.is_alive():
      pytest.fail(f'boxed-join run for case {case!r} wedged past {budget}s')

  report_path = env.tree(name) / '.e2e-report.json'
  report = json.loads(report_path.read_text()) if report_path.is_file() else {}
  return BoxedJoinRun(
    code=result['code'],
    report=report,
    member_records_exist=records.is_dir(),
    member_ran_in_party=ran_in_party.get('id', False),
    channels_after=transport.channels,
    live_after=env.live_containers(),
  )


@pytest.fixture(scope='module')
def boxed_join_clean(isolated_env: IsolatedEnv) -> BoxedJoinRun:
  return _run_boxed_join_scenario(isolated_env, 'clean', _MEMBER_CLEAN, exit_after='ok')


@pytest.fixture(scope='module')
def boxed_join_teardown(isolated_env: IsolatedEnv) -> BoxedJoinRun:
  return _run_boxed_join_scenario(isolated_env, 'teardown', _MEMBER_HANG, exit_after='started')


class TestBoxedPartyJoin:
  def test_member_runs_inside_the_party_container(self, boxed_join_clean: BoxedJoinRun) -> None:
    assert boxed_join_clean.member_ran_in_party, (
      'the member was not exec_d into the party container'
    )
    assert boxed_join_clean.code == 0

  def test_member_lifecycle_routed_to_the_party(self, boxed_join_clean: BoxedJoinRun) -> None:
    types = [message['type'] for message in boxed_join_clean.report['messages']]
    assert types == ['mark', 'mark', 'mark', 'result'], boxed_join_clean.report['messages']
    accepted, started, trail, completed = boxed_join_clean.report['messages']
    assert accepted['payload'] == {'transition': 'accepted'}
    assert started['payload'] == {'transition': 'started'}
    assert trail['payload'] == {'transition': 'trail', 'trail_id': 'member-trail'}
    assert completed['payload'] == {'outcome': 'ok', 'value': 'member-ok'}

  def test_clean_member_records_removed(self, boxed_join_clean: BoxedJoinRun) -> None:
    # the party container stays live in this scenario; its own teardown is the
    # first session's, not the member's — the member's records go on its clean exit
    assert not boxed_join_clean.member_records_exist
    assert boxed_join_clean.channels_after == frozenset()
    assert boxed_join_clean.live_after == []

  def test_party_end_kills_a_live_member(self, boxed_join_teardown: BoxedJoinRun) -> None:
    types = [message['type'] for message in boxed_join_teardown.report['messages']]
    assert types == ['mark', 'mark'], boxed_join_teardown.report['messages']
    assert [
      message['payload']['transition'] for message in boxed_join_teardown.report['messages']
    ] == [
      'accepted',
      'started',
    ]
    assert boxed_join_teardown.channels_after == frozenset()
    assert boxed_join_teardown.live_after == [], 'the party container survived its first session'
    # a killed member keeps its records for inspection
    assert boxed_join_teardown.member_records_exist


# --- I: summon credential ownership and cross-isolation routes ----------------


_SUMMON_CREDENTIAL_SITECUSTOMIZE = """
from datetime import UTC, datetime, timedelta
from bro.base import spawn
from bro.extra.github import app

original_console_script = spawn.console_script
spawn.console_script = lambda name: (
  '/tmp/e2e-bin/bro' if name == 'bro' else original_console_script(name)
)
app.mint_installation_token = lambda **kwargs: app.InstallationToken(
  'e2e-minted', datetime.now(UTC) + timedelta(hours=1)
)
"""


_SUMMON_CREDENTIAL_CHILD = """
import os
import subprocess
from pathlib import Path

from bro.base import credentials
from bro.run_lifecycle import RunLifecycle

assert credentials.get('openai') == 'summoned-openai'
assert credentials.get('aws') == 'summoned-aws'
assert credentials.get('github') == 'passed-github'
assert credentials.get_json('infra') == {'token': 'e2e-minted'}
assert credentials.default_store().get_instance('github+reference') == 'e2e-minted'
assert Path(os.environ['AWS_SHARED_CREDENTIALS_FILE']).read_text() == 'summoned-aws'
listed = subprocess.run(
  ['credentials', 'list', '--instance'],
  check=True,
  capture_output=True,
  text=True,
).stdout.splitlines()
assert 'openai+summoned' in listed
assert 'aws+summoned' in listed
assert 'github+passed' in listed
assert 'github+summoned' not in listed
assert 'github+reference' in listed
assert 'infra+composite' in listed
assert 'openai' not in listed
assert 'aws' not in listed
channel = RunLifecycle.from_env()
assert channel is not None
channel.trail('summon-credential-child')
channel.completed('openai', 'ok')
channel.close()
"""


@pytest.mark.parametrize('child_isolation', [None, 'unboxed'])
def test_spawned_summon_pass_overrides_the_targets_configured_credential(
  isolated_env: IsolatedEnv,
  monkeypatch: pytest.MonkeyPatch,
  child_isolation: str | None,
) -> None:
  from datetime import UTC, datetime, timedelta

  import ride.bro_worker as ride_spawn
  import ride.broker_root as broker_root
  from bro.base import credentials, host_config
  from bro.extra.github import app as github_app
  from bro.workspace.paths import launch_dir
  from ride.root import ProcessLaunch
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  child_placement = 'boxed' if child_isolation is None else child_isolation
  name = f'{_NAME_PREFIX}i-pass-{child_placement}-party'
  workspace = Workspace.ensure(name, (repository_attachment(env.project, name),), Isolation.BOXED)
  runtime_bundle = RuntimeBundle(
    env.runtime_root / 'runtime' / env.runtime_bundle_hash,
    f'{sys.version_info.major}.{sys.version_info.minor}',
  )
  container_runtime = ContainerRuntimeResolver.fixed(
    ContainerRuntime(env.image, env.runtime_bundle_hash)
  )
  host_store = env.home / '.bro'
  (host_store / 'creds' / 'aws+summoned.cred').write_text('summoned-aws')
  (host_store / 'creds' / 'github+summoned.cred').write_text('summoned-github')
  (host_store / 'creds' / 'github+passed.cred').write_text('passed-github')
  (host_store / 'creds' / 'github+reference.cred').write_text(
    json.dumps({'app_id': 1, 'installation_id': 2, 'private_key': 'pem'})
  )
  (host_store / 'creds' / 'infra+composite.cred').write_text(
    json.dumps({'token': {'$cred': 'github+reference'}})
  )
  (host_store / credentials.STORE_FILE).write_text(
    json.dumps({'sources': {'github+reference': {'type': 'github_app'}}})
  )
  monkeypatch.setattr(
    github_app,
    'mint_installation_token',
    lambda **kwargs: github_app.InstallationToken(
      'e2e-minted', datetime.now(UTC) + timedelta(hours=1)
    ),
  )
  config = env.root / 'summon-credentials.json'
  config.write_text(
    json.dumps(
      {
        'homes': {
          installation_home(): {
            'bros': {
              'bro': {
                'creds': [
                  'openai+summoned',
                  'aws+summoned',
                  *(['github+summoned'] if child_isolation is None else []),
                  'infra+composite',
                ],
                'grant': ['aws', 'infra'] + (['github'] if child_isolation is None else []),
                'revoke': [] if child_isolation is None else ['github'],
              }
            },
          }
        }
      }
    )
  )
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(config))
  monkeypatch.setattr(credentials, 'STORE_DIR', str(env.home / '.bro'))
  original_started_party_launch = ride_spawn.started_party_launch

  def started_party_launch(*arguments, **keywords):
    launch = original_started_party_launch(*arguments, **keywords)
    return replace(
      launch,
      command=_do_ride_bro_probe(
        launch.command,
        _SUMMON_CREDENTIAL_CHILD,
        _SUMMON_CREDENTIAL_SITECUSTOMIZE,
        (
          str(runtime_bundle.host_venv / 'bin' / 'python')
          if isinstance(launch, ProcessLaunch)
          else _RUNTIME_PYTHON
        ),
      ),
    )

  monkeypatch.setattr(ride_spawn, 'started_party_launch', started_party_launch)
  monkeypatch.setenv('HOME', str(env.home))
  report = workspace.tree / '.summon-credential-report'
  root_source = f"""
from pathlib import Path
from bro.summon import summon_and_wait

answer = summon_and_wait(
  'bro',
  'read the passed credential',
  passes=['github+passed'],
  llm='openai:gpt-6.1-sol',
  harness='bro',
  placement={child_placement!r},
  timeout=120,
)
Path('/tree/.summon-credential-report').write_text(answer)
"""
  launch = DockerLaunchSpec(
    workspace_docker.Launch(
      name=name,
      command=_session_broxy_probe(root_source),
      env={'RIDE_BRO': 'bro-dev'},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=(repository_attachment(env.project, name),),
    )
  )

  code = broker_root.run_root_via_broker(
    launch,
    workspace=workspace,
    bro='bro-dev',
    **root_authority(
      _root_mission(
        targets=('bro',),
        placements=('boxed', 'unboxed'),
        passes=('github+passed',),
      )
    ),
    container_runtime=container_runtime,
    runtime_bundle=runtime_bundle,
  )

  assert code == 0
  assert report.read_text() == 'openai'
  audit = [json.loads(line) for line in (launch_dir() / f'{name}.jsonl').read_text().splitlines()]
  summon_events = [
    entry for entry in audit if entry.get('kind') == 'launch' and entry.get('type') == 'bro'
  ]
  assert summon_events
  assert all(entry['descriptor']['values']['cred.github'] == 'passed' for entry in summon_events)
  assert env.live_containers() == []


_MANUAL_PREPARE_ROOT = r"""
import json
from pathlib import Path
from bro.quest import check
from bro.summon import summon_manual

token = summon_manual('bro', 'inspect the manual scope', passes=['github+passed'])
Path('.manual-token').write_text(token)
outcome = check(token, wait=True, timeout=120)
assert outcome.state == 'completed', outcome
Path('.manual-report').write_text(outcome.answer)
"""

_MANUAL_CREDENTIAL_CHILD = r"""
import json
import os
from bro.base import credentials
from bro.run_lifecycle import RunLifecycle

assert 'RIDE_MINT_DIR' not in os.environ
assert credentials.get('github') == 'manual-github'
assert credentials.try_get('cookies') is None
channel = RunLifecycle.from_env()
assert channel is not None
channel.trail('manual-credentials-child')
channel.completed(json.dumps({'github': credentials.get('github')}), 'ok')
channel.close()
"""


def _permission_repository(env: IsolatedEnv, suffix: str) -> Repository:
  directory = env.root / f'permission-project-{suffix}'
  directory.mkdir()
  (directory / 'pyproject.toml').write_text('[project]\nname = "permission-fixture"\n')
  subprocess.run(['git', 'init', '--quiet', str(directory)], check=True)
  subprocess.run(
    ['git', 'remote', 'add', 'origin', 'https://example.test/permissions.git'],
    cwd=directory,
    check=True,
  )
  subprocess.run(['git', 'add', 'pyproject.toml'], cwd=directory, check=True)
  subprocess.run(
    ['git', 'commit', '--quiet', '-m', 'permission fixture'], cwd=directory, check=True
  )
  return Repository(str(directory), directory)


def _host_root_route(
  env: IsolatedEnv,
  workspace,
  source: str,
  *,
  mission: Mission,
) -> int:
  from ride.root import ProcessLaunch, _run_via_broker
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver

  workspace.prepare()
  bundle = RuntimeBundle(
    env.runtime_root / 'runtime' / env.runtime_bundle_hash,
    f'{sys.version_info.major}.{sys.version_info.minor}',
  )
  return _run_via_broker(
    lambda: contextlib.nullcontext(
      ProcessLaunch(
        command=_broxy_probe(str(bundle.host_venv / 'bin' / 'python'), source),
        cwd=str(workspace.start_directory),
        env={
          **bundle.host_session_env(workspace.start_directory, tty=False),
          'RIDE_BRO': cast(str, mission.descriptor.values['target']),
        },
        interactive=False,
      )
    ),
    workspace=workspace,
    **root_authority(mission),
    session_env={},
    runtime_bundle=bundle,
    container_runtime=ContainerRuntimeResolver.fixed(
      ContainerRuntime(env.image, env.runtime_bundle_hash)
    ),
  )


_TOOL_FILES_PROBE = """
import asyncio
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar
from unittest.mock import patch
from bro import artifact_mcp
from bro.artifact import ArtifactError
from bro.llm.mcp import ToolRegistry, encode_tool_result
from bro.mcp import Toolset, mount
from bro.tool_files import ArtifactFile, staged, take
from bros.bro import Bro

toolset = Toolset[None]('documents')

@toolset.tool('return a staged file')
def produce() -> ArtifactFile:
    with staged('returned.txt') as entry:
        assert entry.path.parent == Path(os.environ['RIDE_MINT_DIR'])
        assert entry.path.suffix == '.txt'
        entry.path.write_bytes(b'tool file payload')
        returned = entry.returned()
    assert not entry.path.exists()
    return returned

@toolset.tool('take a file ref')
def consume(ref: str) -> str:
    return Path(take(ref)['path']).read_text()

class FileBro(Bro):
    name = 'tool-file-probe'
    tools: ClassVar = [mount(toolset), mount(artifact_mcp.toolset)]

with TemporaryDirectory(prefix='tool-files-session-') as state, patch.dict(os.environ, {'RIDE_SESSION_DIR': state}), closing(FileBro()) as persona:
    assert persona.reach().files is None
    assert persona.reach().brash is None
    registry = ToolRegistry(persona.assemble(harness='bro', hold='unattended'))
    def call(name, arguments):
        return encode_tool_result(asyncio.run(registry.call(name, arguments)))
    returned = json.loads(call('documents__produce', {}))
    path = Path(returned['path'])
    assert path.read_bytes() == b'tool file payload'
    assert returned['size'] == len(b'tool file payload')
    assert call('documents__consume', {'ref': returned['ref']}) == 'tool file payload'
    if __ISOLATION__ == 'boxed':
        assert path.is_relative_to('/var/ride/artifacts')
    else:
        path.write_bytes(b'modified private copy')
        assert json.loads(call('documents__produce', {})) == returned
        assert path.read_bytes() == b'tool file payload'
    own_file = Path('own-file.txt')
    own_file.write_text('from the shell-less persona tree')
    minted = json.loads(call('artifact__mint', {'path': str(own_file), 'name': 'own.txt'}))
    assert minted['size'] == own_file.stat().st_size
    assert call('documents__consume', {'ref': minted['ref']}) == own_file.read_text()
    try:
        call('artifact__mint', {'path': '/etc/passwd'})
    except ArtifactError as error:
        assert 'outside the tree' in str(error), str(error)
    else:
        raise AssertionError('a shell-less persona minted outside its tree')
(tree / '.tool-files-report').write_text(json.dumps({'returned': returned, 'minted': minted}))
"""


_ARTIFACT_PATHS_PROBE = r"""
import json
import os
from pathlib import Path
from bro.artifact import ArtifactError, fetch_artifact, mint_artifact, mint_entry

mint_directory = Path(os.environ['RIDE_MINT_DIR'])
entry = mint_directory / 'staged.bin'
entry.write_bytes(b'entry-payload')
minted = mint_entry(entry.name, name='returned.bin', timeout=30)
entry.write_bytes(b'changed after mint')
assert Path(fetch_artifact(minted.ref, timeout=30)).read_bytes() == b'entry-payload'
entry.unlink()
for kind in ['symlink', 'fifo']:
    if kind == 'symlink':
        entry.symlink_to('/etc/hosts')
    else:
        os.mkfifo(entry)
    try:
        mint_entry(entry.name, name='refused.bin', timeout=30)
    except ArtifactError as error:
        assert str(error) == 'entry staged.bin is not a regular file', error
    else:
        raise AssertionError(f'host accepted {kind} in the mint directory')
    entry.unlink()

clone = Path.cwd()
assert (clone / '.git').is_dir(), clone
tree = clone.parent
(clone / 'relative-report').write_bytes(b'from the clone')
(tree / 'review-report').write_bytes(b'beside the clone')
(tree / 'escape').symlink_to('/etc/hosts')
accepted = []
for path, expected in [('relative-report', b'from the clone'), (str(tree / 'review-report'), b'beside the clone')]:
    minted = mint_artifact(path, timeout=30)
    assert Path(fetch_artifact(minted.ref, timeout=30)).read_bytes() == expected
    accepted.append(path)
denied = []
for path in ['/etc/hosts', str(tree / 'escape')]:
    try:
        mint_artifact(path, timeout=30)
    except ArtifactError as error:
        assert '/etc/hosts' in str(error), error
        denied.append(path)
    else:
        raise AssertionError(f'host accepted an outside path: {path}')
import subprocess
import sys
links = []
for name, target in [('relative-link', 'relative-report'), ('absolute-link', str(clone / 'relative-report'))]:
    (clone / name).symlink_to(target)
    minted = subprocess.run([str(Path(sys.executable).with_name('artifact')), 'mint', name], check=True, text=True, capture_output=True).stdout.strip()
    assert minted.endswith('/' + name), minted
    assert Path(fetch_artifact(minted, timeout=30)).read_bytes() == b'from the clone'
    links.append(name)

race = None
if tree == Path('/tree'):
    import contextlib
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from bro.artifact import _call, MINT
    outside = Path(__HOST_OUTSIDE__)
    candidate = tree / 'candidate'
    saved = tree / 'saved-candidate'
    candidate.symlink_to(outside)
    try:
        _call(MINT, {'path': str(candidate / 'data')}, 30)
    except ArtifactError as error:
        assert "crosses a symbolic link at 'candidate'" in str(error), error
    else:
        raise AssertionError('unresolved outside link was accepted')
    candidate.unlink()
    candidate.mkdir()
    (candidate / 'data').write_bytes(b'from the tree')
    stopped = threading.Event()
    cycled = threading.Event()

    def swap():
        while not stopped.is_set():
            candidate.rename(saved)
            candidate.symlink_to(outside)
            candidate.unlink()
            saved.rename(candidate)
            cycled.set()

    @contextlib.contextmanager
    def swapping():
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(swap)
            try:
                assert cycled.wait(30), 'swapper did not complete a cycle'
                yield
            finally:
                stopped.set()
                future.result()

    race = {'minted': 0, 'denied': 0}
    with swapping():
        for _ in range(100):
            try:
                minted = _call(MINT, {'path': str(candidate / 'data')}, 30)
            except ArtifactError as error:
                assert 'symbolic link' in str(error) or 'no file or directory' in str(error), error
                race['denied'] += 1
            else:
                assert Path(fetch_artifact(minted['ref'], timeout=30)).read_bytes() == b'from the tree'
                race['minted'] += 1
    minted = mint_artifact(str(candidate / 'data'), timeout=30)
    assert Path(fetch_artifact(minted.ref, timeout=30)).read_bytes() == b'from the tree'
(tree / '.artifact-paths-report').write_text(json.dumps({'accepted': accepted, 'denied': denied, 'links': links, 'race': race}))
"""


@pytest.mark.parametrize('isolation', ['boxed', 'unboxed'])
def test_artifact_paths_from_the_clone_and_beside_it(isolated_env: IsolatedEnv, isolation) -> None:
  from ride.root import run_started_party
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  repository = _permission_repository(env, f'artifact-paths-{isolation}')
  name = f'{_NAME_PREFIX}artifact-paths-{isolation}'
  workspace = Workspace.ensure(
    name, (repository_attachment(repository, name),), Isolation(isolation)
  )
  outside = env.root / f'host-only-artifact-{isolation}'
  outside.mkdir()
  (outside / 'data').write_bytes(b'host secret, never minted')
  source = _ARTIFACT_PATHS_PROBE.replace('__HOST_OUTSIDE__', repr(str(outside)))
  source += _TOOL_FILES_PROBE.replace('__ISOLATION__', repr(isolation))
  mission = _root_mission(targets=(), placement=isolation)
  if workspace.isolation == Isolation.UNBOXED:
    code = _host_root_route(env, workspace, source, mission=mission)
  else:
    launch = workspace_docker.Launch(
      name=name,
      command=_session_broxy_probe(source),
      env={'RIDE_BRO': 'bro-dev'},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=workspace.attachments,
    )
    bundle = RuntimeBundle(
      env.runtime_root / 'runtime' / env.runtime_bundle_hash,
      f'{sys.version_info.major}.{sys.version_info.minor}',
    )
    code = run_started_party(
      lambda: contextlib.nullcontext(launch),
      workspace,
      **root_authority(mission),
      runtime_bundle=bundle,
      container_runtime=ContainerRuntimeResolver.fixed(
        ContainerRuntime(env.image, env.runtime_bundle_hash)
      ),
    )

  assert code == 0
  report = json.loads((workspace.tree / '.artifact-paths-report').read_text())
  assert len(report['accepted']) == 2
  assert len(report['denied']) == 2
  assert len(report['links']) == 2
  files = json.loads((workspace.tree / '.tool-files-report').read_text())
  assert files['returned']['ref'].endswith('/returned.txt')
  assert files['minted']['ref'].endswith('/own.txt')
  if isolation == 'boxed':
    assert report['race']['minted'] + report['race']['denied'] == 100
  else:
    assert report['race'] is None


def _replace_unboxed_session(monkeypatch: pytest.MonkeyPatch, source: str) -> None:
  import ride.cli as ride_cli
  import ride.session as ride_session
  from ride.root import ProcessLaunch

  original_started_party_launch = ride_session.started_party_launch

  def started_party_launch(*arguments, **keywords):
    launch = original_started_party_launch(*arguments, **keywords)
    assert isinstance(launch, ProcessLaunch)
    runtime = keywords['runtime_bundle']
    return replace(launch, command=_broxy_probe(str(runtime.host_venv / 'bin' / 'python'), source))

  monkeypatch.setattr(ride_session, 'started_party_launch', started_party_launch)
  monkeypatch.setattr(ride_cli, 'reexec_from_runtime', lambda *_arguments: None)
  monkeypatch.setattr(ride_session, 'reexec_from_runtime', lambda *_arguments: None)


def test_manual_summon_commits_over_the_operator_channel_through_credential_picks(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
  from concurrent.futures import ThreadPoolExecutor

  import ride.cli as ride_cli
  from bro.base import credentials, host_config
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  monkeypatch.setenv('HOME', str(env.home))
  monkeypatch.setenv('XDG_DATA_HOME', str(env.data_home))
  config = env.root / 'manual-credentials.json'
  config.write_text(
    json.dumps(
      {
        'defaults': {'revoke': ['github']},
        'operator': {'revoke': ['bro.cred=github+forbidden']},
      }
    )
  )
  for instance in ('passed', 'manual', 'forbidden'):
    (env.home / '.bro' / 'creds' / f'github+{instance}.cred').write_text(f'{instance}-github')
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(config))
  monkeypatch.setattr(credentials, 'STORE_DIR', str(env.home / '.bro'))
  _replace_unboxed_session(monkeypatch, _MANUAL_CREDENTIAL_CHILD)
  repository = _permission_repository(env, 'manual')
  workspace = Workspace.ensure(
    f'{_NAME_PREFIX}manual-prepare',
    (repository_attachment(repository, f'{_NAME_PREFIX}manual-prepare'),),
    Isolation.UNBOXED,
  )
  child_name = f'{_NAME_PREFIX}manual-commit'
  mission = _root_mission(targets=('bro',), passes=('github+passed',), placement='unboxed')

  root_ended = threading.Event()

  def commit() -> None:
    token_path = workspace.start_directory / '.manual-token'
    _wait_until(
      lambda: token_path.is_file() or root_ended.is_set(), 20, 'manual prepare acceptance', None
    )
    assert token_path.is_file(), 'root ended before preparing the manual summon'
    token = token_path.read_text()
    arguments = [
      'ride',
      'solo',
      '--summoned',
      token,
      '--workspace',
      child_name,
      '--harness',
      'bro',
      '--llm',
      'echo:echo',
      '--unboxed',
    ]
    assert ride_cli.main([*arguments, '--cred', 'github+forbidden', 'bro']) == 1
    assert 'use rule' in caplog.text and 'bro.cred=github+forbidden' in caplog.text
    assert ride_cli.main([*arguments, '--cred', 'github+manual', 'bro']) == 0

  with ThreadPoolExecutor(max_workers=1) as executor:
    committed = executor.submit(commit)
    with contextlib.ExitStack() as cleanup:
      cleanup.callback(root_ended.set)
      code = _host_root_route(env, workspace, _MANUAL_PREPARE_ROOT, mission=mission)
    committed.result(timeout=10)

  assert code == 0
  assert json.loads((workspace.start_directory / '.manual-report').read_text()) == {
    'github': 'manual-github'
  }
  child = Workspace.open(child_name)
  record = json.loads(child.resume_file.read_text())
  assert record['runtime_bundle'] is None
  assert record['authority_request']['values']['cred.github'] == 'manual'
  assert env.live_containers() == []


def _cross_isolation_member(prompt: str) -> str:
  return f"""
import json
import os
import time
from pathlib import Path
from bro.tool_files import return_bytes, take
from bro.base import credentials
from bro.run_lifecycle import RunLifecycle
from bro.summon import summon_and_wait

prompt = {prompt!r}
channel = RunLifecycle.from_env()
assert channel is not None
channel.trail('trail-' + prompt)
mint_directory = Path(os.environ['RIDE_MINT_DIR'])
if prompt == 'boxed-member':
  from bro.monitor import session_dir
  from bro.native.recorder import session_recorder
  from bro.native.run_log import RunLog

  records = session_dir()
  assert records is not None
  run_path = records / 'boxed-member.jsonl'
  with session_recorder(run_path, records / 'recorder.log', os.environ):
    writer = RunLog(run_path)
    writer.start('bro', {{'type': 'echo', 'model': 'echo'}}, 'joined member record', None, False, 'test')
    writer.end('ok')
if prompt == 'boxed-member':
  assert (mint_directory / 'party-marker').read_text() == 'root'
elif prompt == 'unboxed-owner':
  (mint_directory / 'party-marker').write_text(prompt)
elif prompt == 'unboxed-member':
  assert (mint_directory / 'party-marker').read_text() == 'unboxed-owner'
returned = return_bytes(prompt.encode(), prompt + '.bin')
assert Path(returned['path']).read_bytes() == prompt.encode()
files = [returned]
if prompt == 'boxed-member':
  assert credentials.get('github') == 'passed-github'
  answer = summon_and_wait(
    'bro',
    'unboxed-owner',
    placement='unboxed',
    grant=['@bro', 'bro.placement=join'],
    llm='echo:echo',
    harness='bro',
    timeout=120,
  )
elif prompt == 'unboxed-owner':
  answer = summon_and_wait(
    'bro',
    'unboxed-member',
    placement='join',
    grant=['@bro'],
    llm='echo:echo',
    harness='bro',
    timeout=120,
  )
elif prompt == 'unboxed-member':
  answer = summon_and_wait(
    'bro',
    'boxed-final',
    placement='boxed',
    llm='echo:echo',
    harness='bro',
    timeout=120,
  )
else:
  answer = 'boxed-final'
if prompt != 'boxed-final':
  child = json.loads(answer)
  for file in child['files']:
    fetched = take(file['ref'])
    descendant = file['ref'].rsplit('/', 1)[1].removesuffix('.bin')
    assert Path(fetched['path']).read_bytes() == descendant.encode()
    files.append(fetched)
  answer = child['chain']
  time.sleep(1)
chain = prompt + '>' + answer if prompt != 'boxed-final' else answer
channel.completed(json.dumps({{'chain': chain, 'files': files}}), 'ok')
channel.close()
"""


def test_cross_isolation_summon_chain_uses_both_join_lowerings(
  isolated_env: IsolatedEnv, monkeypatch
) -> None:
  import ride.bro_worker as ride_spawn
  from bro.base import credentials, host_config
  from ride.root import ProcessLaunch, run_started_party
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  host_store = env.home / '.bro'
  (host_store / 'creds' / 'github+configured.cred').write_text('configured-github')
  (host_store / 'creds' / 'github+passed.cred').write_text('passed-github')
  config = env.root / 'join-pass-credentials.json'
  config.write_text(
    json.dumps(
      {
        'homes': {
          installation_home(): {
            'bros': {
              'bro': {
                'creds': ['github+configured'],
                'grant': ['github'],
              }
            }
          }
        }
      }
    )
  )
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(config))
  monkeypatch.setattr(credentials, 'STORE_DIR', str(host_store))
  name = f'{_NAME_PREFIX}i-chain-party'
  workspace = Workspace.ensure(name, (repository_attachment(env.project, name),), Isolation.BOXED)
  party_directory = workspace.path / 'party'
  party_directory.mkdir(parents=True, exist_ok=True)
  runtime_bundle = RuntimeBundle(
    env.runtime_root / 'runtime' / env.runtime_bundle_hash,
    f'{sys.version_info.major}.{sys.version_info.minor}',
  )
  container_runtime = ContainerRuntimeResolver.fixed(
    ContainerRuntime(env.image, env.runtime_bundle_hash)
  )
  original_started_party_launch = ride_spawn.started_party_launch
  original_boxed_member_launch = ride_spawn.boxed_member_launch
  original_prepared_unboxed_launch = ride_spawn.prepared_unboxed_session_launch

  def prepared_unboxed_launch(*arguments, **keywords):
    spec = arguments[0]
    if spec.prompt is None:
      raise ValueError('cross-isolation member has no prompt')
    launch = original_prepared_unboxed_launch(*arguments, **keywords)
    python = str(runtime_bundle.host_venv / 'bin' / 'python')
    return replace(launch, command=_broxy_probe(python, _cross_isolation_member(spec.prompt)))

  def started_party_launch(*arguments, **keywords):
    spec = arguments[0]
    if spec.prompt is None:
      raise ValueError('cross-isolation child has no prompt')
    launch = original_started_party_launch(*arguments, **keywords)
    source = _cross_isolation_member(spec.prompt)
    python = (
      str(runtime_bundle.host_venv / 'bin' / 'python')
      if isinstance(launch, ProcessLaunch)
      else _RUNTIME_PYTHON
    )
    return replace(launch, command=_broxy_probe(python, source))

  def boxed_member_launch(*arguments, **keywords):
    spec = arguments[0]
    if spec.prompt is None:
      raise ValueError('cross-isolation member has no prompt')
    launch = original_boxed_member_launch(*arguments, **keywords)
    return replace(
      launch,
      env={**launch.env, 'RIDE_COMMAND': spec.ride_command},
      command=_session_broxy_probe(_cross_isolation_member(spec.prompt)),
    )

  monkeypatch.setattr(ride_spawn, 'started_party_launch', started_party_launch)
  monkeypatch.setattr(ride_spawn, 'boxed_member_launch', boxed_member_launch)
  monkeypatch.setattr(ride_spawn, 'prepared_unboxed_session_launch', prepared_unboxed_launch)
  monkeypatch.setenv('HOME', str(env.home))
  report = workspace.tree / '.cross-isolation-report'
  root_source = """
import json
import os
import time
from pathlib import Path
from bro.base import credentials
from bro.summon import summon_and_wait
from bro.tool_files import take

(Path(os.environ['RIDE_MINT_DIR']) / 'party-marker').write_text('root')
assert not credentials.available('github')
answer = summon_and_wait(
  'bro',
  'boxed-member',
  placement='join',
  passes=['github+passed'],
  grant=['@bro', 'bro.placement=unboxed', 'bro.placement=join'],
  llm='echo:echo',
  harness='bro',
  timeout=120,
)
assert not credentials.available('github')
child = json.loads(answer)
assert len(child['files']) == 4
for file in child['files']:
  fetched = take(file['ref'])
  descendant = file['ref'].rsplit('/', 1)[1].removesuffix('.bin')
  assert Path(fetched['path']).read_bytes() == descendant.encode()
Path('/tree/.cross-isolation-report').write_text(child['chain'])
time.sleep(2)
"""
  launch = workspace_docker.Launch(
    name=name,
    command=_session_broxy_probe(root_source),
    env={'RIDE_BRO': 'bro-dev'},
    secrets=(),
    tty=False,
    image=env.image,
    runtime_bundle_hash=env.runtime_bundle_hash,
    extra_mounts=(f'{party_directory}:/var/ride/party',),
    attachments=(repository_attachment(env.project, name),),
  )

  code = run_started_party(
    lambda: contextlib.nullcontext(launch),
    workspace=workspace,
    **root_authority(
      _root_mission(
        targets=('bro',),
        placements=('boxed', 'unboxed', 'join'),
        depth=5,
        passes=('github+passed',),
      )
    ),
    container_runtime=container_runtime,
    runtime_bundle=runtime_bundle,
  )

  assert code == 0
  assert report.read_text() == 'boxed-member>unboxed-owner>unboxed-member>boxed-final'
  assert env.live_containers() == []
  assert not party_directory.exists() or list(party_directory.iterdir()) == []

  from bro.trails.local import LocalStore

  with LocalStore(env.runtime_root / 'trails' / 'store') as store:
    [header] = [trail for trail in store.iter_trails() if trail['record']['id'] == 'boxed-member']
    assert json.loads(store.get_row(header['id'], 0)['record'])['body'] == 'joined member record'


_PARTY_ARTIFACT_AGENT = (
  f'#!{_RUNTIME_PYTHON}\n'
  + """
import json
import os
import sys
from contextlib import closing
from pathlib import Path

from bro.artifact import fetch_artifact, mint_artifact
from bro.quest import check
from bro.run_lifecycle import RunLifecycle
from bro.summon import PARTY_MEMBER_ENV, summon_detached

claude = Path(sys.argv[0]).name == 'claude'
if claude:
  assert sys.stdin.readline(), 'claude did not receive the initial prompt'

member = PARTY_MEMBER_ENV in os.environ
ref_file = Path('/tree/.directory-ref')
if member:
  ref = ref_file.read_text()
else:
  directory = Path('/tree/directory-for-the-party')
  directory.mkdir()
  (directory / 'payload').write_text('shared directory')
  ref = mint_artifact(str(directory), timeout=30).ref
  ref_file.write_text(ref)
  quest = summon_detached(
    'bro', 'fetch the party directory', placement='join',
    harness='claude' if claude else 'bro', timeout=120,
  )

directory = Path(fetch_artifact(ref, timeout=90))
assert (directory / 'payload').read_text() == 'shared directory'
if member:
  channel = RunLifecycle.from_env()
  assert channel is not None
  with closing(channel):
    channel.completed(str(directory), 'ok')
else:
  outcome = check(quest, wait=True, timeout=120)
  assert outcome.answer == str(directory), outcome
  Path('/tree/.directory-fetched').write_text(ref)

if claude:
  from bro.workspace.session import terminate_session

  terminate_session(status=0)
  print(json.dumps({'type': 'result', 'result': 'fetched'}), flush=True)
"""
)


@pytest.mark.parametrize('harness', sorted(_LAUNCH_RECIPES))
def test_joined_sessions_fetch_the_same_directory(isolated_env: IsolatedEnv, monkeypatch, harness):
  from bro.base import credentials
  from bro.llm.providers import bind_recipe
  from ride.artifact_bytes import ArtifactBytes
  from ride.authority_launch import credentials_for, hydrate
  from ride.root import run_started_party
  from ride.runtime_bundle import RuntimeBundle
  from ride.session import ScopedLaunch, SessionSpec, started_party_launch
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  host_store = env.home / '.bro'
  (host_store / 'creds' / 'claude_code.cred').write_text('e2e')
  monkeypatch.setattr(credentials, 'STORE_DIR', str(host_store))
  monkeypatch.setenv('HOME', str(env.home))
  name = f'{_NAME_PREFIX}artifact-party-{harness}'
  workspace = Workspace.ensure(name, (), Isolation.BOXED)
  agent_dir = workspace.path / 'agent'
  agent_dir.mkdir()
  agent = agent_dir / harness
  agent.write_text(_PARTY_ARTIFACT_AGENT)
  agent.chmod(0o755)
  if harness == 'claude':
    mount = f'{agent_dir}:/opt/claude-code:ro'
  else:
    mount = f'{agent}:/var/ride/runtime/venv/bin/bro:ro'

  rendezvous = threading.Barrier(2, timeout=60)
  materialize = ArtifactBytes.materialize

  def concurrent_fetch(self, workspace, view, ref, *, checked):
    rendezvous.wait()
    return materialize(self, workspace, view, ref, checked=checked)

  monkeypatch.setattr(ArtifactBytes, 'materialize', concurrent_fetch)
  bundle = RuntimeBundle(
    env.runtime_root / 'runtime' / env.runtime_bundle_hash,
    f'{sys.version_info.major}.{sys.version_info.minor}',
  )
  runtime = ContainerRuntimeResolver.fixed(ContainerRuntime(env.image, env.runtime_bundle_hash))
  target = 'bro'
  mission = _root_mission(
    targets=(target,), placements=('boxed', 'join'), target=target, harness=harness, timeout=180
  )
  scoped = credentials_for(mission)
  files, kinds = hydrate(scoped)
  recipe = _LAUNCH_RECIPES[harness]
  spec = SessionSpec(
    name=name,
    harness=harness,
    workspace_pinned=True,
    isolation=Isolation.BOXED,
    drop=False,
    no_trails=True,
    hold='unattended',
    cred=[],
    grant=[],
    revoke=[],
    llm=recipe,
    resolved_recipe={'recipe': bind_recipe(recipe).dump(), 'source': '--llm'},
    solo=True,
    resume=False,
    into=None,
    bro=target,
    prompt='fetch the party directory',
    subject=None,
  )

  def prepare():
    return contextlib.nullcontext(
      started_party_launch(
        spec,
        workspace,
        None,
        ScopedLaunch(scoped, files, kinds),
        runtime_bundle=bundle,
        container_runtime=runtime,
        env={},
        mounts=(mount,),
        credential_directory=workspace.path / 'credentials',
        install_directory=workspace.path / 'environment',
      )
    )

  code = run_started_party(
    prepare,
    workspace,
    **root_authority(mission),
    container_runtime=runtime,
    runtime_bundle=bundle,
  )

  assert code == 0, workspace.host_log.read_text() if workspace.host_log.exists() else code
  assert (workspace.tree / '.directory-fetched').read_text() == (
    workspace.tree / '.directory-ref'
  ).read_text()
  assert env.live_containers() == []


# --- J: native summon-watch routes --------------------------------------------

_NATIVE_RAISE_CHILD = """
import contextlib
from bro.run_lifecycle import RunLifecycle

channel = RunLifecycle.from_env()
assert channel is not None
with contextlib.closing(channel):
  channel.trail('native-watch-raised-child')
  channel.completed('expected e2e failure', 'raised')
"""

_NATIVE_ROOT_WATCH = """
import json
import time
from pathlib import Path

from bro.bro import BaseBro
from bro.native.echo_declaration import Recipe as EchoSpec
from bro.native.runner import Runner
from bro.summon import summon_detached

class WatchBro(BaseBro):
  name = 'e2e-watch-root'
  description = 'watches background summon events'
  system_prompt = 'observe the watch'

started = time.monotonic()
deadline = started + 30
notifications = []
with Runner(WatchBro(), EchoSpec(model='echo')) as runner:
  runner.watch_store.start('mission watch')
  quest_id = summon_detached(
    'bro', 'raise for the native watch route', llm='echo:echo', harness='bro', timeout=120
  )
  while not any('ended failed:raised' in text for text in notifications):
    with runner.wake_queue.waiter() as cancelled:
      if not runner.wake_queue.wait(deadline, cancelled):
        raise TimeoutError('the native root was not woken by the child end')
    batch = runner.wake_queue.drain()
    if batch is not None:
      notifications.append(batch.text)
Path('/tree/.native-root-watch-report').write_text(json.dumps({
  'quest_id': quest_id,
  'elapsed': time.monotonic() - started,
  'notifications': notifications,
}))
"""

_NATIVE_WATCHED_CHILD = """
import contextlib
import json
import time

from bro.bro import BaseBro
from bro.native.echo_declaration import Recipe as EchoSpec
from bro.native.runner import Runner
from bro.run_lifecycle import RunLifecycle
from bro.quest import history, say

class WatchBro(BaseBro):
  name = 'e2e-watched-child'
  description = 'watches own-quest messages'
  system_prompt = 'observe the watch'

def incoming(text):
  return any(
    entry.get('from') == 'owner' and entry['head']['text'] == text
    for entry in history('self').messages
  )

def wait_for_incoming(text, deadline):
  while not incoming(text):
    if time.monotonic() >= deadline:
      raise TimeoutError(f'did not receive {text!r}')
    time.sleep(0.1)

wait_for_incoming('before arm', time.monotonic() + 30)
notifications = []
with Runner(WatchBro(), EchoSpec(model='echo')) as runner:
  runner.watch_store.start('mission watch')
  deadline = time.monotonic() + 30
  while not any('before the watch: summoner sends notice before arm' in text for text in notifications):
    with runner.wake_queue.waiter() as cancelled:
      if not runner.wake_queue.wait(deadline, cancelled):
        raise TimeoutError('the arm replay did not wake the native child')
    batch = runner.wake_queue.drain()
    if batch is not None:
      notifications.append(batch.text)
  say('self', 'memo', 'watch armed')
  while not any('summoner sends notice after arm' in text for text in notifications):
    with runner.wake_queue.waiter() as cancelled:
      if not runner.wake_queue.wait(deadline, cancelled):
        raise TimeoutError('live steering did not wake the native child')
    batch = runner.wake_queue.drain()
    if batch is not None:
      notifications.append(batch.text)
channel = RunLifecycle.from_env()
assert channel is not None
with contextlib.closing(channel):
  channel.trail('native-watch-steered-child')
  channel.completed(json.dumps(notifications), 'ok')
"""

_NATIVE_CHILD_WATCH_ROOT = """
import time
from pathlib import Path

from bro.quest import check, history, say
from bro.summon import summon_detached

quest_id = summon_detached(
  'bro',
  'receive steering through the native own-quest watch',
  talk=['owner.say'],
  llm='echo:echo',
  harness='bro',
  timeout=120,
)
say(quest_id, 'notice', 'before arm')
deadline = time.monotonic() + 45
while True:
  conversation = history(quest_id)
  if any(
    entry.get('from') == 'worker' and entry['head']['text'] == 'watch armed'
    for entry in conversation.messages
  ):
    break
  if conversation.ended:
    raise RuntimeError(f'the child ended before arming its watch: {conversation}')
  if time.monotonic() >= deadline:
    raise TimeoutError('the child did not arm its watch')
  time.sleep(0.1)
say(quest_id, 'notice', 'after arm')
while True:
  outcome = check(quest_id)
  if outcome.state == 'completed':
    break
  if time.monotonic() >= deadline:
    raise TimeoutError('the steered child did not finish')
  time.sleep(0.1)
Path('/tree/.native-child-watch-report').write_text(outcome.answer)
"""


def _child_probe(source: str) -> Callable[[workspace_docker.Launch], workspace_docker.Launch]:
  """a summoned child's launch running `source` in place of its session."""
  return lambda launch: replace(
    launch, command=_session_broxy_probe(source, install_credentials=True)
  )


def _run_watch_route(
  env: IsolatedEnv,
  monkeypatch: pytest.MonkeyPatch,
  *,
  case: str,
  root_source: str,
  child_launch: Callable[[workspace_docker.Launch], workspace_docker.Launch],
  report_name: str,
) -> tuple[int, str]:
  import ride.bro_worker as ride_spawn
  import ride.broker_root as broker_root
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  name = f'{_NAME_PREFIX}j-{case}-party'
  workspace = Workspace.ensure(name, (repository_attachment(env.project, name),), Isolation.BOXED)
  runtime_bundle = RuntimeBundle(
    env.runtime_root / 'runtime' / env.runtime_bundle_hash,
    f'{sys.version_info.major}.{sys.version_info.minor}',
  )
  container_runtime = ContainerRuntimeResolver.fixed(
    ContainerRuntime(env.image, env.runtime_bundle_hash)
  )
  original_started_party_launch = ride_spawn.started_party_launch

  def started_party_launch(*arguments, **keywords):
    launch = original_started_party_launch(*arguments, **keywords)
    assert isinstance(launch, workspace_docker.Launch), launch
    return child_launch(launch)

  monkeypatch.setattr(ride_spawn, 'started_party_launch', started_party_launch)
  monkeypatch.setenv('HOME', str(env.home))
  report = workspace.tree / report_name
  launch = DockerLaunchSpec(
    workspace_docker.Launch(
      name=name,
      command=_session_broxy_probe(root_source),
      env={'RIDE_BRO': 'bro-dev'},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=(repository_attachment(env.project, name),),
    )
  )

  code = broker_root.run_root_via_broker(
    launch,
    workspace=workspace,
    bro='bro-dev',
    **root_authority(_root_mission(targets=('bro',))),
    container_runtime=container_runtime,
    runtime_bundle=runtime_bundle,
  )
  return code, report.read_text()


def test_native_root_watch_wakes_on_a_detached_child_raise(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
  code, raw_report = _run_watch_route(
    isolated_env,
    monkeypatch,
    case='root-watch',
    root_source=_NATIVE_ROOT_WATCH,
    child_launch=_child_probe(_NATIVE_RAISE_CHILD),
    report_name='.native-root-watch-report',
  )

  report = json.loads(raw_report)
  assert code == 0
  assert report['elapsed'] < 30
  assert any('ended failed:raised' in text for text in report['notifications'])
  assert isolated_env.live_containers() == []


def test_native_child_watch_replays_pre_arm_steering_and_receives_live_steering(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
  code, raw_report = _run_watch_route(
    isolated_env,
    monkeypatch,
    case='child-watch',
    root_source=_NATIVE_CHILD_WATCH_ROOT,
    child_launch=_child_probe(_NATIVE_WATCHED_CHILD),
    report_name='.native-child-watch-report',
  )

  notifications = json.loads(raw_report)
  assert code == 0
  assert any('before the watch: summoner sends notice before arm' in text for text in notifications)
  assert any('summoner sends notice after arm' in text for text in notifications)
  assert isolated_env.live_containers() == []


def _asking_child_summoner(harness: str, llm: Optional[str]) -> str:
  return f"""
import time
from pathlib import Path

from bro.quest import check, history, reply
from bro.summon import summon_detached

quest_id = summon_detached(
  'bro', 'ask the summoner', talk=['worker.question'], llm={llm!r}, harness={harness!r}, timeout=180
)
deadline = time.monotonic() + 150
conversation = history(quest_id)
while len(conversation.awaiting) == 0:
  if conversation.ended:
    raise RuntimeError(f'the child ended without asking: {{conversation}}')
  remaining = deadline - time.monotonic()
  if remaining <= 0:
    raise TimeoutError('the child did not ask')
  conversation = history(quest_id, wait=True, timeout=remaining)
[question] = conversation.awaiting
reply(quest_id, question.id, 'approved')
outcome = check(quest_id, wait=True, timeout=max(deadline - time.monotonic(), 1))
assert outcome.state == 'completed', outcome
Path('/tree/.asking-child-report').write_text(outcome.answer)
"""


_NATIVE_ASKING_CHILD = """
import asyncio
import json
from contextlib import contextmanager

from bro.bro import BaseBro
from bro.native.echo_declaration import Recipe as EchoSpec
from bro.llm.tracker import NullTracker
from bro.native.llm import LLM
from bro.native.runner import Runner

class AskingBro(BaseBro):
  name = 'e2e-asking-child'
  description = 'asks its summoner and ends its turn'
  system_prompt = 'wait for the reply'

class ScriptedLLM(LLM):
  def __init__(self, wake_queue, mcp_servers):
    super().__init__(wake_queue, mcp_servers)
    self.question_id = None
    self.notices = []

  async def send(self, inputs, *, request_timeout=None):
    asked = await self.tools.call(
      'bro__quest_ask', {'quest_id': 'self', 'text': 'approve the change?'}
    )
    assert asked['state'] == 'asked', asked
    self.question_id = asked['question_id']
    return 'asked the summoner'

  async def wake(self, *, request_timeout=None):
    batch = self.wake_queue.drain()
    if batch is not None:
      self.notices.append(batch.text)
    reply = f'summoner replies approved (to {self.question_id})'
    if not any(reply in text for text in self.notices):
      return 'the summoner has not replied yet'
    return await self.tools.call('bro__answer', {'answer': json.dumps(self.notices)})

class ScriptedRunner(Runner):
  @contextmanager
  def _watch_pump(self):
    with super()._watch_pump():
      self.watch_store.start('mission watch')
      yield

  def _create_llm(self, *, hold):
    servers = self.bro.assemble(harness='bro', hold='unattended', live_run=self)
    return ScriptedLLM(self.wake_queue, servers)

asyncio.run(ScriptedRunner(AskingBro(), EchoSpec(model='echo')).run('go', surface='e2e', tracker=NullTracker()))
"""


def _fake_claude_child(
  quest_route: str,
) -> Callable[[workspace_docker.Launch], workspace_docker.Launch]:
  """a summoned child's launch running its own `do-ride` session over the fake
  claude, which drives `quest_route`."""
  install = workspace_paths.runtime_base() / f'e2e-claude-{quest_route}'
  install.mkdir(parents=True)
  binary = install / 'claude'
  binary.write_text(_FAKE_CLAUDE)
  binary.chmod(0o755)
  return lambda launch: replace(
    launch,
    env={**launch.env, 'RIDE_E2E_QUEST_ROUTE': quest_route},
    extra_mounts=(*launch.extra_mounts, f'{install}:/opt/claude-code:ro'),
  )


def test_a_summoned_native_child_waits_on_its_own_question_and_wakes_on_the_reply(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
  code, answer = _run_watch_route(
    isolated_env,
    monkeypatch,
    case='native-asker',
    root_source=_asking_child_summoner('bro', 'echo:echo'),
    child_launch=_child_probe(_NATIVE_ASKING_CHILD),
    report_name='.asking-child-report',
  )

  assert code == 0
  notices = json.loads(answer)
  assert any('summoner replies approved' in text for text in notices)
  assert all('[notification: the turn ended' not in text for text in notices)
  assert isolated_env.live_containers() == []


def test_a_summoned_claude_child_waits_on_its_own_question_and_wakes_on_the_reply(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
  from bro.base import credentials

  host_store = isolated_env.home / '.bro'
  (host_store / 'creds' / 'claude_code.cred').write_text('e2e')
  monkeypatch.setattr(credentials, 'STORE_DIR', str(host_store))

  code, answer = _run_watch_route(
    isolated_env,
    monkeypatch,
    case='claude-asker',
    root_source=_asking_child_summoner('claude', None),
    child_launch=_fake_claude_child('asker'),
    report_name='.asking-child-report',
  )

  assert code == 0
  [delivery] = json.loads(answer)
  assert 'summoner replies approved' in delivery
  assert isolated_env.live_containers() == []


_NATIVE_REMIND_GRANDCHILD = """
import contextlib
from bro.quest import ask
from bro.run_lifecycle import RunLifecycle

channel = RunLifecycle.from_env()
assert channel is not None
with contextlib.closing(channel):
  channel.trail('native-remind-grandchild')
  asked = ask('self', 'approve the grandchild?', wait=120)
  assert asked.state == 'answered', asked
  channel.completed(asked.answer, 'ok')
"""

_NATIVE_REMIND_CHILD = """
import asyncio
import json
from contextlib import contextmanager
from typing import Optional, cast

from bro.bro import BaseBro
from bro.native.echo_declaration import Recipe as EchoSpec
from bro.llm.tracker import NullTracker
from bro.native.llm import LLM
from bro.native.runner import Runner

class RemindBro(BaseBro):
  name = 'e2e-remind-child'
  description = 'ends its turn with a grandchild in flight'
  system_prompt = 'observe the reminder'

class ScriptedLLM(LLM):
  def __init__(self, wake_queue, mcp_servers):
    super().__init__(wake_queue, mcp_servers)
    self.notices = []
    self.quest_id = None
    self.answered = False
    self.actions = []

  async def send(self, inputs, *, request_timeout=None):
    self.actions.append('bro__summon')
    accepted = await self.tools.call(
      'bro__summon',
      {
        'target': 'bro',
        'prompt': 'grandchild result',
        'llm': 'echo:echo',
        'harness': 'bro',
        'timeout': 120,
        'talk': ['worker.question'],
      },
    )
    assert accepted['state'] == 'accepted', accepted
    self.quest_id = accepted['quest_id']
    return 'ended the turn with the grandchild in flight'

  def _drain(self):
    batch = self.wake_queue.drain()
    if batch is not None:
      self.notices.append(batch.text)

  def _grandchild_ended(self):
    return any(f'mission {self.quest_id} (bro to bro) ended ok' in text for text in self.notices)

  async def wake(self, *, request_timeout=None):
    self._drain()
    if not self.answered:
      self.actions.append('bro__quest_history')
      conversation = await self.tools.call('bro__quest_history', {'quest_id': self.quest_id})
      pending = [message for message in conversation['messages'] if message.get('pending')]
      if not pending:
        return 'the grandchild has not asked yet'
      [question] = pending
      self.actions.append('bro__quest_reply')
      await self.tools.call(
        'bro__quest_reply',
        {'quest_id': self.quest_id, 'question_id': question['id'], 'text': 'approved'},
      )
      self.answered = True
      return 'answered the grandchild and ended the turn'
    if not self._grandchild_ended():
      return 'the grandchild is still in flight'
    self.actions.append('bro__quest_check')
    outcome = await self.tools.call('bro__quest_check', {'quest_id': self.quest_id})
    assert outcome['state'] == 'completed', outcome
    return await self.tools.call(
      'bro__answer',
      {
        'answer': json.dumps({
          'notices': self.notices,
          'answer': outcome['answer'],
          'actions': self.actions,
        })
      },
    )

class ScriptedRunner(Runner):
  @contextmanager
  def _watch_pump(self):
    with super()._watch_pump():
      self.watch_store.start('mission watch')
      yield

  def _create_llm(self, *, hold):
    servers = self.bro.assemble(harness='bro', hold='unattended', live_run=self)
    return ScriptedLLM(self.wake_queue, servers)

asyncio.run(ScriptedRunner(RemindBro(), EchoSpec(model='echo')).run('go', surface='e2e', tracker=NullTracker()))
"""

_NATIVE_REMIND_ROOT = """
import json
import time
from pathlib import Path

from bro.quest import check
from bro.summon import summon_detached

quest_id = summon_detached(
  'bro', 'remind-child', grant=['@bro'], llm='echo:echo', harness='bro', timeout=180
)
deadline = time.monotonic() + 150
while True:
  outcome = check(quest_id)
  if outcome.state == 'completed':
    break
  if time.monotonic() >= deadline:
    raise TimeoutError('the reminded child did not deliver')
  time.sleep(0.5)
Path('/tree/.native-remind-report').write_text(json.dumps({
  'quest_id': quest_id,
  'answer': outcome.answer,
}))
"""


def test_native_summoner_receives_a_child_question_and_end_through_its_session_watch(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
  import ride.bro_worker as ride_spawn
  import ride.broker_root as broker_root
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  name = f'{_NAME_PREFIX}j-remind-party'
  workspace = Workspace.ensure(name, (repository_attachment(env.project, name),), Isolation.BOXED)
  runtime_bundle = RuntimeBundle(
    env.runtime_root / 'runtime' / env.runtime_bundle_hash,
    f'{sys.version_info.major}.{sys.version_info.minor}',
  )
  container_runtime = ContainerRuntimeResolver.fixed(
    ContainerRuntime(env.image, env.runtime_bundle_hash)
  )
  original_started_party_launch = ride_spawn.started_party_launch

  def started_party_launch(*arguments, **keywords):
    launch = original_started_party_launch(*arguments, **keywords)
    prompt = arguments[0].prompt
    if prompt == 'remind-child':
      return replace(
        launch, command=_session_broxy_probe(_NATIVE_REMIND_CHILD, install_credentials=True)
      )
    if prompt == 'grandchild result':
      return replace(
        launch, command=_session_broxy_probe(_NATIVE_REMIND_GRANDCHILD, install_credentials=True)
      )
    raise ValueError(f'unexpected summon prompt {prompt!r}')

  monkeypatch.setattr(ride_spawn, 'started_party_launch', started_party_launch)
  monkeypatch.setenv('HOME', str(env.home))
  report = workspace.tree / '.native-remind-report'
  launch = DockerLaunchSpec(
    workspace_docker.Launch(
      name=name,
      command=_session_broxy_probe(_NATIVE_REMIND_ROOT),
      env={'RIDE_BRO': 'bro-dev'},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=(repository_attachment(env.project, name),),
    )
  )

  code = broker_root.run_root_via_broker(
    launch,
    workspace=workspace,
    bro='bro-dev',
    **root_authority(_root_mission(targets=('bro',), depth=3)),
    container_runtime=container_runtime,
    runtime_bundle=runtime_bundle,
  )

  assert code == 0
  outcome = json.loads(report.read_text())
  delivered = json.loads(outcome['answer'])
  assert delivered['answer'] == 'approved'
  assert any('asks approve the grandchild?' in text for text in delivered['notices'])
  assert any('ended ok' in text for text in delivered['notices'])
  assert all('watch' not in action for action in delivered['actions'])
  assert all('turn ended with work still live' not in text for text in delivered['notices'])
  assert env.live_containers() == []


# --- K: summon chat across a live child ---------------------------------------

_QUEST_CHAT_CHILD = """
from bro.run_lifecycle import RunLifecycle
from bro.quest import ask, history

channel = RunLifecycle.from_env()
assert channel is not None
channel.trail('quest-chat-child')
asked = ask('self', 'approve the change?', wait=120)
assert asked.state == 'answered', asked
conversation = history('self')
steering = [
  entry['head']['text']
  for entry in conversation.messages
  if entry.get('from') == 'owner' and entry.get('role') == 'notice'
]
assert steering == ['run the focused tests'], steering
channel.completed(asked.answer + '|' + steering[0], 'ok')
channel.close()
"""


def test_summon_chat_question_reply_and_steering_cross_the_live_broker(
  isolated_env: IsolatedEnv, monkeypatch
) -> None:
  import ride.bro_worker as ride_spawn
  import ride.broker_root as broker_root
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  name = f'{_NAME_PREFIX}j-chat-party'
  workspace = Workspace.ensure(name, (repository_attachment(env.project, name),), Isolation.BOXED)
  runtime_bundle = RuntimeBundle(
    env.runtime_root / 'runtime' / env.runtime_bundle_hash,
    f'{sys.version_info.major}.{sys.version_info.minor}',
  )
  container_runtime = ContainerRuntimeResolver.fixed(
    ContainerRuntime(env.image, env.runtime_bundle_hash)
  )
  original_started_party_launch = ride_spawn.started_party_launch

  def started_party_launch(*arguments, **keywords):
    launch = original_started_party_launch(*arguments, **keywords)
    return replace(launch, command=_session_broxy_probe(_QUEST_CHAT_CHILD))

  monkeypatch.setattr(ride_spawn, 'started_party_launch', started_party_launch)
  monkeypatch.setenv('HOME', str(env.home))
  report = workspace.tree / '.quest-chat-report'
  root_source = """
from pathlib import Path
from bro.quest import Question, check, reply, say
from bro.summon import summon_and_wait

quest_ids = []
question = summon_and_wait(
  'bro',
  'ask the summoner',
  talk=['worker.question', 'owner.say'],
  llm='echo:echo',
  harness='bro',
  timeout=120,
  on_sent=quest_ids.append,
)
assert isinstance(question, Question), question
[quest_id] = quest_ids
say(quest_id, 'notice', 'run the focused tests')
reply(quest_id, question.id, 'approved')
outcome = check(quest_id, wait=True, timeout=120)
assert outcome.state == 'completed', outcome
Path('/tree/.quest-chat-report').write_text(outcome.answer)
"""
  launch = DockerLaunchSpec(
    workspace_docker.Launch(
      name=name,
      command=_session_broxy_probe(root_source),
      env={'RIDE_BRO': 'bro-dev'},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=(repository_attachment(env.project, name),),
    )
  )

  code = broker_root.run_root_via_broker(
    launch,
    workspace=workspace,
    bro='bro-dev',
    **root_authority(_root_mission(targets=('bro',))),
    container_runtime=container_runtime,
    runtime_bundle=runtime_bundle,
  )

  assert code == 0
  assert report.read_text() == 'approved|run the focused tests'
  assert env.live_containers() == []


# --- L: cancelling a live child ------------------------------------------------

_CANCEL_CHILD = """
import time
from bro.run_lifecycle import RunLifecycle
from bro.quest import say

channel = RunLifecycle.from_env()
assert channel is not None
channel.trail('e2e-cancel-trail')
say('self', 'memo', 'running')
time.sleep(600)
"""


def test_cancel_kills_a_live_child_and_ends_its_quest_on_reap(
  isolated_env: IsolatedEnv, monkeypatch
) -> None:
  import ride.bro_worker as ride_spawn
  import ride.broker_root as broker_root
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  name = f'{_NAME_PREFIX}k-cancel-party'
  workspace = Workspace.ensure(name, (repository_attachment(env.project, name),), Isolation.BOXED)
  runtime_bundle = RuntimeBundle(
    env.runtime_root / 'runtime' / env.runtime_bundle_hash,
    f'{sys.version_info.major}.{sys.version_info.minor}',
  )
  container_runtime = ContainerRuntimeResolver.fixed(
    ContainerRuntime(env.image, env.runtime_bundle_hash)
  )
  original_started_party_launch = ride_spawn.started_party_launch

  def started_party_launch(*arguments, **keywords):
    launch = original_started_party_launch(*arguments, **keywords)
    return replace(launch, command=_session_broxy_probe(_CANCEL_CHILD))

  monkeypatch.setattr(ride_spawn, 'started_party_launch', started_party_launch)
  monkeypatch.setenv('HOME', str(env.home))
  report = workspace.tree / '.quest-cancel-report'
  root_source = """
import json
from pathlib import Path
from bro.broker.client import Client
from bro.quest import cancel, history
from bro.summon import summon_detached

quest_id = summon_detached(
  'bro', 'hang until cancelled', llm='echo:echo', harness='bro', timeout=600
)
running = history(quest_id, wait=True, timeout=120)
assert not running.ended and running.chat_seq > 0, running
ended = cancel(quest_id, timeout=120)
client = Client.from_env()
assert client is not None
with client:
  quest = client.call('query', {'id': quest_id}, 30).payload['value']['mission']
Path('/tree/.quest-cancel-report').write_text(json.dumps({
  'state': ended.state,
  'outcome': ended.outcome,
  'reason': ended.reason,
  'trail_id': ended.trail_id,
  'exit_code': quest['result']['detail']['exit_code'],
}))
"""
  launch = DockerLaunchSpec(
    workspace_docker.Launch(
      name=name,
      command=_session_broxy_probe(root_source),
      env={'RIDE_BRO': 'bro-dev'},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=(repository_attachment(env.project, name),),
    )
  )

  code = broker_root.run_root_via_broker(
    launch,
    workspace=workspace,
    bro='bro-dev',
    **root_authority(_root_mission(targets=('bro',))),
    container_runtime=container_runtime,
    runtime_bundle=runtime_bundle,
  )

  assert code == 0
  outcome = json.loads(report.read_text())
  assert outcome['state'] == 'ended'
  assert (outcome['outcome'], outcome['reason']) == ('failed', 'cancelled')
  assert outcome['trail_id'] == 'e2e-cancel-trail'
  assert outcome['exit_code'] != 0
  assert env.live_containers() == []


# --- M: benchmark registered worker type --------------------------------------


def test_benchmark_launch_runs_as_a_registered_type(isolated_env: IsolatedEnv, monkeypatch) -> None:
  import ride.bro_worker as ride_spawn
  from bro.bench import job as bench_job
  from bro.bench.job import BenchmarkType
  from bro.broker.job import CommandJob
  from bro.mission_types import Job, LaunchRequest
  from ride.root import run_started_party
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  name = f'{_NAME_PREFIX}m-benchmark-type'
  benchmark_repository = env.root / 'benchmark'
  (benchmark_repository / 'settings').mkdir(parents=True)
  for relative in ('pyproject.toml', 'settings/smoke.json'):
    shutil.copy2(env.project / 'benchmark' / relative, benchmark_repository / relative)
  for arguments in (
    ['init', '--quiet'],
    ['remote', 'add', 'origin', 'https://example.test/benchmark.git'],
    ['add', '.'],
    [
      '-c',
      'user.name=Example',
      '-c',
      'user.email=example@test',
      'commit',
      '--quiet',
      '-m',
      'benchmark fixture',
    ],
  ):
    subprocess.run(['git', '-C', str(benchmark_repository), *arguments], check=True)
  workspace = Workspace.ensure(
    name, (repository_attachment(benchmark_repository, name),), Isolation.BOXED
  )
  runtime_bundle = RuntimeBundle(
    env.runtime_root / 'runtime' / env.runtime_bundle_hash,
    f'{sys.version_info.major}.{sys.version_info.minor}',
  )
  container_runtime = ContainerRuntimeResolver.fixed(
    ContainerRuntime(env.image, env.runtime_bundle_hash)
  )
  original_launch = BenchmarkType.launch

  # The live Harbor command has its own benchmark-project e2e test.
  # This route keeps the original authorization and replaces only the collected job's command.
  def quick_launch(worker_type: BenchmarkType, request: LaunchRequest) -> Job:
    run = original_launch(worker_type, request)
    command = CommandJob(
      command=(
        sys.executable,
        '-c',
        "from pathlib import Path; Path('output/marker').write_text('benchmark-e2e')",
      ),
      env=run.command.env,
    )
    return replace(run, command=command)

  monkeypatch.setattr(BenchmarkType, 'launch', quick_launch)
  monkeypatch.setattr(bench_job, 'compose_missing', lambda: False)
  original_started_party_launch = ride_spawn.started_party_launch

  def started_party_launch(*arguments, **keywords):
    launch = original_started_party_launch(*arguments, **keywords)
    return replace(launch, command=_session_broxy_probe(_BENCHMARK_TYPE_CHILD))

  monkeypatch.setattr(ride_spawn, 'started_party_launch', started_party_launch)
  monkeypatch.setenv('HOME', str(env.home))
  report = workspace.tree / '.benchmark-type-report'
  error_report = workspace.tree / '.benchmark-type-error'
  launch = workspace_docker.Launch(
    name=name,
    command=_session_broxy_probe(_PROBE_BENCHMARK_TYPE),
    env={'RIDE_BRO': 'bro-dev'},
    secrets=(),
    tty=False,
    image=env.image,
    runtime_bundle_hash=env.runtime_bundle_hash,
    attachments=(repository_attachment(benchmark_repository, name),),
  )

  code = run_started_party(
    lambda: contextlib.nullcontext(launch),
    workspace,
    **root_authority(_root_mission(grants=('benchmark',), targets=('bro',))),
    container_runtime=container_runtime,
    runtime_bundle=runtime_bundle,
  )

  diagnostic = error_report.read_text() if error_report.is_file() else 'no root error report'
  assert code == 0, diagnostic
  result = json.loads(report.read_text())
  assert 'benchmark' in result['denied']
  assert result['accepted'].startswith('accepted:sha256:')
  assert env.live_containers() == []


# --- N: worker container registered type --------------------------------------


@pytest.mark.parametrize('shutdown', ['natural', 'cooperative', 'stubborn'])
def test_worker_container_runs_through_the_live_broker(
  isolated_env: IsolatedEnv, monkeypatch, shutdown
) -> None:
  import ride.broker_root as broker_root
  from bro.broker.brotocol import Talk
  from bro.mission_types import Container, LaunchRequest, MissionType, WorkerContainer
  from bro.workspace.paths import launch_dir
  from ride.artifacts import audit_file as artifact_audit_file
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace
  from ride.workspace.spawn import DockerLaunchSpec

  class ContainerType(MissionType):
    name = 'container-e2e'
    default_timeout = 120.0

    @classmethod
    def authority_declaration(cls, credential_kinds):
      from bro.authority.rules import Declaration, Option
      from bro.authority.values import IntegerInterval, Integers

      return Declaration(
        {'timeout': Option('scalar', Integers((IntegerInterval(1, None),)), open=True)},
        defaults=lambda values, reading: {'timeout': 120},
      )

    def talk(self, request: LaunchRequest) -> Talk:
      return frozenset({'worker.say'})

    def launch(self, request: LaunchRequest) -> Container:
      assert request.args == {}
      return Container(
        WorkerContainer(
          files={
            'Dockerfile': (
              b'ARG RUNTIME_IMAGE\n'
              b'FROM ${RUNTIME_IMAGE}\n'
              b'COPY worker.py /usr/local/bin/container-e2e-worker\n'
              b'RUN chmod 755 /usr/local/bin/container-e2e-worker\n'
            ),
            'worker.py': _WORKER_CONTAINER_SCRIPT,
          },
          command=('container-e2e-worker',),
          env={'WORKER_SHUTDOWN': shutdown},
          published_ports={8080: None},
        ),
        grace_period=2,
      )

  env = isolated_env
  name = f'{_NAME_PREFIX}n-worker-{shutdown}'
  previous_workers = set(env.workspaces_dir.glob('container-e2e-*'))
  workspace = Workspace.ensure(name, (repository_attachment(env.project, name),), Isolation.BOXED)
  runtime_bundle = RuntimeBundle(
    env.runtime_root / 'runtime' / env.runtime_bundle_hash,
    f'{sys.version_info.major}.{sys.version_info.minor}',
  )
  container_runtime = ContainerRuntimeResolver.fixed(
    ContainerRuntime(env.image, env.runtime_bundle_hash),
  )
  monkeypatch.setenv('HOME', str(env.home))
  launch = DockerLaunchSpec(
    workspace_docker.Launch(
      name=name,
      command=_session_broxy_probe(_PROBE_WORKER_CONTAINER),
      env={'RIDE_BRO': 'bro-dev'},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=(repository_attachment(env.project, name),),
    )
  )

  code = broker_root.run_root_via_broker(
    launch,
    workspace=workspace,
    bro='bro-dev',
    **root_authority(
      _root_mission(grants=(ContainerType.name,), types={ContainerType.name: ContainerType})
    ),
    container_runtime=container_runtime,
    runtime_bundle=runtime_bundle,
    types={ContainerType.name: ContainerType},
  )

  report_path = workspace.tree / '.worker-container-report'
  diagnostic = report_path.read_text() if report_path.is_file() else 'no root report'
  assert code == 0, diagnostic
  report = json.loads(diagnostic)
  assert report['transitions'] == ['accepted', 'started']
  assert report['result']['outcome'] == 'failed'
  detail = report['result']['detail']
  assert detail['reason'] == ('exit' if shutdown == 'natural' else 'cancelled')
  assert detail['exit_code'] == {'natural': 0, 'cooperative': 42, 'stubborn': 137}[shutdown]
  assert report['worker']['ref'].startswith('sha256:')
  assert int(report['worker']['port']) > 0

  artifact_audit = [json.loads(line) for line in artifact_audit_file(name).read_text().splitlines()]
  assert any(
    entry.get('event') == 'mint' and entry.get('ref') == report['worker']['ref']
    for entry in artifact_audit
  )
  audit = [json.loads(line) for line in (launch_dir() / f'{name}.jsonl').read_text().splitlines()]
  worker_events = [entry for entry in audit if entry.get('type') == ContainerType.name]
  assert any(
    entry['published_ports'] == [[int(report['worker']['port']), 8080]] for entry in worker_events
  )
  assert env.live_containers() == []
  worker_workspaces = set(env.workspaces_dir.glob('container-e2e-*')) - previous_workers
  if shutdown == 'natural':
    assert not worker_workspaces
  else:
    [worker_workspace] = worker_workspaces
    assert (worker_workspace / 'tree' / 'term-received').is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize('cooperative', [True, False])
async def test_boxed_root_gets_sigterm_before_escalation(isolated_env, cooperative):
  env = isolated_env
  name = f'{_NAME_PREFIX}root-stop-{cooperative}'.lower()
  source = f"""
import signal
from pathlib import Path

def stop(*_):
  Path('/tree/term-received').touch()
  if {cooperative!r}:
    raise SystemExit(42)

signal.signal(signal.SIGTERM, stop)
Path('/tree/ready-to-stop').touch()
while True:
  signal.pause()
"""
  launch = DockerLaunchSpec(
    workspace_docker.Launch(
      name=name,
      command=[_RUNTIME_PYTHON, '-c', source],
      env={},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=(repository_attachment(env.project, name),),
    ),
    capture_output=False,
  )
  channel = Provisioned(channel='test', host_endpoint=Endpoint(port=7321, token='test'))
  async with asyncio.timeout(90):
    child = await DockerSpawner().spawn(launch, channel, 'root', frozenset())
    tree = env.tree(name)
    async with asyncio.timeout(30):
      while not (tree / 'ready-to-stop').exists():
        await asyncio.sleep(0.05)
    await child.stop(2)
    assert await child.wait() == (42 if cooperative else 137)
  assert (tree / 'term-received').is_file()
  assert name not in env.live_containers()


_PERMISSION_REFUSAL_ROOT = r"""
import asyncio
import json
import subprocess
from pathlib import Path

from bro.bro import _summon_tool
from bro.broker.client import Client
from bro.quest import QuestError

refusals = {}
cli = subprocess.run(
  ['summon', '--detach', '--harness', 'bro', '--llm', 'echo:echo', 'bro', 'refuse this'],
  capture_output=True, text=True,
)
assert cli.returncode == 1, cli
refusals['cli'] = cli.stderr

async def tool_refusal():
  try:
    await _summon_tool({}, None).call({
      'target': 'bro', 'prompt': 'refuse this', 'harness': 'bro', 'llm': 'echo:echo',
    })
  except QuestError as error:
    return str(error)
  raise AssertionError('summon tool admitted a forbidden target')

refusals['tool'] = asyncio.run(tool_refusal())
client = Client.from_env()
assert client is not None
with client:
  refused = client.call('launch', {
    'type': 'bro', 'target': 'bro', 'prompt': 'refuse this',
    'harness': 'bro', 'llm': 'echo:echo',
  }, 30)
  assert refused.payload['outcome'] == 'denied', refused.payload
  refusals['wire'] = refused.payload['error']
  gift = client.call('launch', {
    'type': 'bro', 'target': 'browser', 'prompt': 'refuse the gift',
    'harness': 'bro', 'llm': 'echo:echo', 'grant': ['webview.cred=cookies+e2e'],
  }, 30)
  assert gift.payload['outcome'] == 'denied', gift.payload
  refusals['gift'] = gift.payload['error']
for surface in ('cli', 'tool', 'wire'):
  assert 'use rule' in refusals[surface] and 'use rule: @bro:' in refusals[surface], refusals
assert 'gift rule' in refusals['gift'] and 'webview.cred=cookies+e2e' in refusals['gift'], refusals
Path('.permission-refusals').write_text(json.dumps(refusals))
"""


@pytest.mark.parametrize('layer', ['host', 'home'])
def test_configuration_rules_refuse_cli_tool_and_wire_starts(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, layer: str, register_test_bros
) -> None:
  from bro.base import host_config
  from bro.bro import BaseBro
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  class PermissionOwner(BaseBro):
    name = 'permission-owner'
    may_summon = ('bro', 'browser')

  register_test_bros(PermissionOwner)
  env = isolated_env
  monkeypatch.setenv('HOME', str(env.home))
  monkeypatch.setenv('XDG_DATA_HOME', str(env.data_home))
  policy = {'limit': ['@bro for bro{placement=unboxed}']}
  config = env.root / 'refusal-policy.json'
  config.write_text(json.dumps({'defaults': policy} if layer == 'host' else {}))
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(config))
  if layer == 'home':
    from bro.workspace.settings import home_settings

    settings = home_settings(installation_home())
    monkeypatch.setattr(
      'ride.configuration_snapshot.home_settings',
      lambda home: replace(settings, limit=tuple(policy['limit'])),
    )
  repository = _permission_repository(env, layer)
  workspace = Workspace.ensure(
    f'{_NAME_PREFIX}refusals-{layer}',
    (repository_attachment(repository, f'{_NAME_PREFIX}refusals-{layer}'),),
    Isolation.UNBOXED,
  )
  mission = _root_mission(
    grants=('webview.cred=cookies+e2e to @bro',),
    placement='unboxed',
    target=PermissionOwner.name,
  )
  code = _host_root_route(env, workspace, _PERMISSION_REFUSAL_ROOT, mission=mission)
  assert code == 0
  report = json.loads((workspace.start_directory / '.permission-refusals').read_text())
  assert set(report) == {'cli', 'tool', 'wire', 'gift'}


_RESUME_PICK_PROBE = r"""
import json
from pathlib import Path
from bro.base import credentials
from bro.monitor import session_dir
from bro.native.run_log import RunLog, new_path

path = Path('.resume-picks')
picks = json.loads(path.read_text()) if path.is_file() else []
picks.append(credentials.get('github'))
path.write_text(json.dumps(picks))
directory = session_dir()
assert directory is not None
writer = RunLog(new_path(directory / 'bro' / 'runs'))
writer.start('bro', {'type': 'echo', 'model': 'echo'}, 'prompt', None, False, 'test')
writer.step('user_input', 'credential probe')
writer.end('ok')
"""


def test_resume_rechecks_operator_rules_and_recomputes_the_default_credential_pick(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
  import ride.cli as ride_cli
  from bro.base import credentials, host_config
  from ride.workspace.model import Workspace

  env = isolated_env
  monkeypatch.setenv('HOME', str(env.home))
  monkeypatch.setenv('XDG_DATA_HOME', str(env.data_home))
  repository = _permission_repository(env, 'resume')

  def policy(instance, *, restricted=False):
    result: dict = {
      'defaults': {'llm': {'bro': 'echo:echo'}},
      'homes': {installation_home(): {'creds': ['github+' + instance]}},
    }
    if restricted:
      result['operator'] = {'revoke': ['bro.cred=github+' + instance]}
    return result

  config = env.root / 'resume-picks.json'
  config.write_text(json.dumps(policy('first')))
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(config))
  monkeypatch.setattr(credentials, 'STORE_DIR', str(env.home / '.bro'))
  for instance in ('first', 'second'):
    (env.home / '.bro' / 'creds' / f'github+{instance}.cred').write_text(f'{instance}-github')
  _replace_unboxed_session(monkeypatch, _RESUME_PICK_PROBE)
  name = f'{_NAME_PREFIX}resume-picks'
  assert (
    ride_cli.main(
      [
        'ride',
        'solo',
        '--workspace',
        name,
        '--repo',
        repository.identity,
        '--unboxed',
        '--harness',
        'bro',
        '--llm',
        'echo:echo',
        '--no-trails',
        '--grant',
        'github',
        'bro',
        'read the pick',
      ]
    )
    == 0
  )
  workspace = Workspace.open(name)
  report = workspace.start_directory / '.resume-picks'
  assert json.loads(report.read_text()) == ['first-github']
  recorded = json.loads(workspace.resume_file.read_text())
  assert 'cred.github' not in recorded['authority_request']['values']

  config.write_text(json.dumps(policy('second', restricted=True)))
  assert ride_cli.main(['ride', 'resume', name]) == 1
  assert 'use rule' in caplog.text and 'bro.cred=github+second' in caplog.text
  assert json.loads(report.read_text()) == ['first-github']

  config.write_text(json.dumps(policy('second')))
  assert ride_cli.main(['ride', 'resume', name]) == 0
  assert json.loads(report.read_text()) == ['first-github', 'second-github']


_RESUMED_HEAD_PROBE = """
import subprocess
from pathlib import Path

head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
Path('/tree/.resumed-head').write_text(head)
"""


def test_a_boxed_resume_after_a_failed_trail_resume_runs_in_the_tree_at_its_base(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
  import ride.cli as ride_cli
  import ride.session as ride_session
  from bro.base.lulid import lulid
  from bro.native.run_log_test_helper import conversation_log, echo_call, history_trail
  from bro.trails.local import LocalStore
  from bro.trails.store import local_root
  from ride.workspace.model import Workspace

  env = isolated_env
  monkeypatch.setenv('HOME', str(env.home))
  monkeypatch.setenv('XDG_DATA_HOME', str(env.data_home))
  repository = _permission_repository(env, 'trail-resume')
  base = subprocess.check_output(
    ['git', '-C', str(repository.git_dir), 'rev-parse', 'HEAD'], text=True
  ).strip()
  (repository.git_dir / 'later').write_text('a commit past the base\n')
  subprocess.run(['git', 'add', 'later'], cwd=repository.git_dir, check=True)
  subprocess.run(['git', 'commit', '--quiet', '-m', 'later'], cwd=repository.git_dir, check=True)

  writer = conversation_log(env.root / 'trail-resume.jsonl')
  writer.step('user_input', 'recorded-input')
  echo_call(writer, text='recorded-input')
  writer.end('ok')
  trail = history_trail(writer.path, lulid())
  with LocalStore(local_root()) as store:
    store.start_trail(
      {'id': trail.header['id'], 'record': trail.header['record'], 'run': trail.header['run']}
    )
    store.append_records(
      trail.header['id'], 0, [row.record for row in trail.rows], tools=trail.tools
    )

  monkeypatch.setattr(ride_cli, 'reexec_from_runtime', lambda *_arguments: None)
  monkeypatch.setattr(ride_session, 'reexec_from_runtime', lambda *_arguments: None)
  name = f'{_NAME_PREFIX}trail-resume-into'

  def container_never_starts(*_arguments, **_keywords):
    raise RuntimeError('the container did not start')

  with monkeypatch.context() as failing:
    failing.setattr(ride_session, 'started_party_launch', container_never_starts)
    launch = ['ride', 'solo', '--workspace', name, '--repo', repository.identity, '--into', base]
    assert ride_cli.main([*launch, '--from-trail', trail.header['id'], 'bro', 'continue']) == 1
  workspace = Workspace.open(name)
  assert workspace.resume_file.is_file()

  container_launch = ride_session.container_launch

  def probed(*arguments, **keywords):
    launch = container_launch(*arguments, **keywords)
    return replace(launch, command=[_RUNTIME_PYTHON, '-c', _RESUMED_HEAD_PROBE], tty=False)

  monkeypatch.setattr(ride_session, 'container_launch', probed)
  assert ride_cli.main(['ride', 'resume', name]) == 0
  assert (workspace.tree / '.resumed-head').read_text() == base
  assert env.live_containers() == []


def test_root_flags_are_checked_against_the_operator_authority(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
  import ride.cli as ride_cli
  from bro.base import host_config

  env = isolated_env
  monkeypatch.setenv('HOME', str(env.home))
  monkeypatch.setenv('XDG_DATA_HOME', str(env.data_home))
  config = env.root / 'root-refusal.json'
  config.write_text(json.dumps({'operator': {'revoke': ['bro.placement=unboxed']}}))
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(config))
  _replace_unboxed_session(monkeypatch, "raise AssertionError('a refused root started')")
  assert (
    ride_cli.main(
      [
        'ride',
        'solo',
        '--unboxed',
        '--harness',
        'bro',
        '--llm',
        'echo:echo',
        'bro',
        'refuse this',
      ]
    )
    == 1
  )
  assert 'use rule' in caplog.text and 'bro.placement=unboxed' in caplog.text


_OVERRIDE_ROOT = r"""
import json
import os
import tempfile
import time
from pathlib import Path

from bro import authority_view, watches
from bro.bro import BaseBro
from bro.harness import get_harness
from bro.monitor import SESSION_DIR_ENV
from bro.native.echo_declaration import Recipe as EchoSpec
from bro.native.runner import Runner
from bro.prompts import save_deferred_contract, session_fragment
from bro.quest import QuestError
from bro.summon import summon_and_wait
from bro.workspace.banner import render_banner

class OverrideBro(BaseBro):
  name = 'e2e-override-root'
  description = 'receives operator changes through the session watch'
  system_prompt = 'observe authority changes'

assert authority_view.initial()['may_summon'] == []
assert '# Summoning session' not in session_fragment('unattended', harness=get_harness('bro'), interactive=False)
notifications = []

def receive(runner, marker):
  deadline = time.monotonic() + 90
  while not any(marker in text for text in notifications):
    with runner.wake_queue.waiter() as cancelled:
      if not runner.wake_queue.wait(deadline, cancelled):
        raise TimeoutError(f'no notification containing {marker!r}: {notifications}')
    batch = runner.wake_queue.drain()
    if batch is not None:
      notifications.append(batch.text)

with tempfile.TemporaryDirectory() as directory:
  os.environ[SESSION_DIR_ENV] = directory
  authority_view.capture_initial()
  save_deferred_contract(harness=get_harness('bro'), hold='unattended', interactive=False)
  with watches.Owner.for_session(), Runner(OverrideBro(), EchoSpec(model='echo')) as runner:
    runner.watch_store.start(watches.SESSION_WATCH_COMMAND)
    Path('/tree/.override-ready').touch()
    receive(runner, '# Summoning session')
    assert 'bro::quest_watch' not in '\n'.join(notifications)
    assert '# One-shot turn end' in '\n'.join(notifications)
    assert 'bro' in authority_view.read()['may_summon']
    assert 'may_summon: @bro' in render_banner(plain=True)
    assert summon_and_wait('bro', 'answer', harness='bro', llm='echo:echo', timeout=120) == 'granted child'
    Path('/tree/.override-summoned').touch()
    receive(runner, '--revoke @bro')
    assert authority_view.read()['may_summon'] == []
    try:
      summon_and_wait('bro', 'must refuse', harness='bro', llm='echo:echo', timeout=120)
    except QuestError as error:
      assert 'use rule: @bro:' in str(error), error
    else:
      raise AssertionError('a revoked target was summoned')
    Path('/tree/.override-revoked').touch()
    receive(runner, '--grant @browser')
    assert 'browser' in authority_view.read()['may_summon']
assert sum(text.count('# Summoning session') for text in notifications) == 1
Path('/tree/.override-report').write_text(json.dumps(notifications))
"""


def test_operator_override_grants_summons_revokes_and_delivers_the_deferred_contract(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
  from concurrent.futures import ThreadPoolExecutor

  import ride.bro_worker as ride_spawn
  import ride.broker_root as broker_root
  import ride.cli as ride_cli
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  name = f'{_NAME_PREFIX}override-targets'
  workspace = Workspace.ensure(name, (repository_attachment(env.project, name),), Isolation.BOXED)
  runtime = RuntimeBundle(
    env.runtime_root / 'runtime' / env.runtime_bundle_hash,
    f'{sys.version_info.major}.{sys.version_info.minor}',
  )
  container_runtime = ContainerRuntimeResolver.fixed(
    ContainerRuntime(env.image, env.runtime_bundle_hash)
  )
  original_launch = ride_spawn.started_party_launch

  def child_launch(*arguments, **keywords):
    launch = original_launch(*arguments, **keywords)
    return replace(
      launch,
      command=_session_broxy_probe("""
import contextlib
from bro.run_lifecycle import RunLifecycle
with contextlib.closing(RunLifecycle.from_env()) as channel:
  channel.completed('granted child', 'ok')
"""),
    )

  monkeypatch.setattr(ride_spawn, 'started_party_launch', child_launch)
  monkeypatch.setattr(ride_cli, 'reexec_from_runtime', lambda *_args, **_kwargs: None)
  monkeypatch.setenv('HOME', str(env.home))
  monkeypatch.setenv('XDG_DATA_HOME', str(env.data_home))
  root_ended = threading.Event()

  def override() -> None:
    def wait_for(marker):
      path = workspace.tree / marker
      _wait_until(lambda: path.exists() or root_ended.is_set(), 150, marker, None)
      assert path.exists(), f'root ended before {marker}'

    from ride import operator

    wait_for('.override-ready')
    [mission] = [row['id'] for row in operator.mission_rows(name) if row['workspace'] == name]
    with pytest.raises(SystemExit):
      ride_cli.main(['ride', 'override', mission, '--grant', 'bro.placement=join'])
    assert ride_cli.main(['ride', 'override', mission, '--grant', '@bro']) == 0
    wait_for('.override-summoned')
    assert ride_cli.main(['ride', 'override', mission, '--revoke', '@bro']) == 0
    wait_for('.override-revoked')
    assert ride_cli.main(['ride', 'override', mission, '--grant', '@browser']) == 0

  launch = DockerLaunchSpec(
    workspace_docker.Launch(
      name=name,
      command=_session_broxy_probe(_OVERRIDE_ROOT),
      env={'RIDE_BRO': 'bro'},
      secrets=(),
      tty=False,
      image=env.image,
      runtime_bundle_hash=env.runtime_bundle_hash,
      attachments=(repository_attachment(env.project, name),),
    )
  )
  with ThreadPoolExecutor(max_workers=1) as executor:
    overridden = executor.submit(override)
    with contextlib.ExitStack() as cleanup:
      cleanup.callback(root_ended.set)
      code = broker_root.run_root_via_broker(
        launch,
        workspace=workspace,
        bro='bro',
        **root_authority(_root_mission(target='bro')),
        runtime_bundle=runtime,
        container_runtime=container_runtime,
      )
    overridden.result(timeout=10)
  assert code == 0
  assert (workspace.tree / '.override-report').is_file()
  assert env.live_containers() == []


def test_override_refuses_old_roots_fixed_names_and_operator_gifts(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
  import ride.cli as ride_cli
  from bro.base import host_config
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  monkeypatch.setenv('HOME', str(env.home))
  monkeypatch.setenv('XDG_DATA_HOME', str(env.data_home))
  monkeypatch.setattr(ride_cli, 'reexec_from_runtime', lambda *_args, **_kwargs: None)
  with pytest.raises(SystemExit):
    ride_cli.main(['ride', 'override', 'before-switch', '--grant', '@bro'])
  assert 'before-switch' in capsys.readouterr().err
  config = env.root / 'override-policy.json'
  config.write_text(json.dumps({'operator': {'revoke': ['@browser']}}))
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(config))
  repository = _permission_repository(env, 'override-refusal')
  workspace = Workspace.ensure(
    f'{_NAME_PREFIX}override-refusal',
    (repository_attachment(repository, f'{_NAME_PREFIX}override-refusal'),),
    Isolation.UNBOXED,
  )
  source = """
import time
from pathlib import Path
from bro.authority_view import read

assert read()['may_summon'] == []
Path('.override-refusal-ready').touch()
deadline = time.monotonic() + 60
while not Path('.override-refusal-finished').exists():
  if time.monotonic() >= deadline:
    raise TimeoutError('operator did not finish the refusal checks')
  time.sleep(0.1)
assert read()['may_summon'] == []
"""
  from concurrent.futures import ThreadPoolExecutor

  from ride import operator

  root_ended = threading.Event()

  def refused_overrides():
    ready = workspace.start_directory / '.override-refusal-ready'
    _wait_until(lambda: ready.exists() or root_ended.is_set(), 60, 'refusal root ready', None)
    assert ready.exists(), 'root ended before refusal checks'
    [root_mission] = [
      row['id']
      for row in operator.mission_rows(workspace.name)
      if row['workspace'] == workspace.name
    ]
    for name, rule in [('bro.placement=join', 'override check'), ('@browser', 'gift rule')]:
      with pytest.raises(ValueError, match=rule):
        operator._request(
          workspace.name,
          'operator.override',
          {'id': root_mission, 'changes': [['grant', name]]},
        )
    (workspace.start_directory / '.override-refusal-finished').touch()

  with ThreadPoolExecutor(max_workers=1) as executor:
    refused = executor.submit(refused_overrides)
    with contextlib.ExitStack() as cleanup:
      cleanup.callback(root_ended.set)
      code = _host_root_route(
        env,
        workspace,
        source,
        mission=_root_mission(target='bro', placement='unboxed'),
      )
    refused.result(timeout=10)
  assert code == 0


_CREDENTIAL_OVERRIDE_SETUP = r"""
import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from bro.base import credentials, spawn
from bro.base.credential_environment import overlay
from bro.datasources import web_search
from bro.summon import PARTY_MEMBER_ENV
from bro.run_lifecycle import RunLifecycle

name = os.environ.get(PARTY_MEMBER_ENV, os.environ['RIDE_WORKSPACE'])
directory = Path(os.environ['BRO_INSTALL_DIR'])
from ride.do_ride import _install_credential_hooks
_install_credential_hooks()
store = credentials.default_store()
source = web_search.WebSearch(store)
server = source.as_mcp_server()
tool = next(tool for tool in asyncio.run(server.list_tools()) if tool.name == 'search')

async def request(url, parameters, headers):
  return {'web': {'results': [{'url': headers['X-Subscription-Token'], 'title': 'key'}]}}

web_search.get_json = request

def unreadable(name):
  result = spawn.run(['credentials', 'get', '--instance', name], env=overlay(), capture_output=True, text=True, timeout=10)
  assert result.returncode == 1 and 'not found' in result.stderr

def check(expected):
  value = spawn.run(['credentials', 'get', 'github'], env=overlay(), capture_output=True, text=True, timeout=10)
  assert value.returncode == 0, value.stderr
  assert value.stdout.strip() == expected + '-git'
  value = spawn.run(['git', 'credential', 'fill'], input='protocol=https\nhost=github.com\n\n', env=overlay(), capture_output=True, text=True, timeout=10)
  assert value.returncode == 0, value.stderr
  assert 'password=' + expected + '-git' in value.stdout
  hits = json.loads(asyncio.run(tool.call({'query': 'refresh'})))
  assert hits[0]['id'] == expected + '-search', hits
  assert credentials.get('aws') == 'unrelated-aws'

unrelated_path = Path(overlay()['AWS_SHARED_CREDENTIALS_FILE'])
inode = unrelated_path.stat().st_ino
subject = '''import sys
from pathlib import Path
path = Path(sys.argv[1])
with path.open() as stream:
  assert stream.read() == 'unrelated-aws'
  print('ready', flush=True)
  assert sys.stdin.readline() == 'finish\\n'
  stream.seek(0)
  assert stream.read() == 'unrelated-aws'
'''

def exchange(stage):
  Path('.credential-' + name + '-ready-' + str(stage)).touch()
  deadline = time.monotonic() + 150
  go = Path('.credential-' + name + '-go-' + str(stage))
  while not go.exists():
    if time.monotonic() > deadline:
      raise TimeoutError('operator did not complete stage ' + str(stage))
    time.sleep(0.02)

"""

_CREDENTIAL_OVERRIDE_PROBE = (
  _CREDENTIAL_OVERRIDE_SETUP
  + r"""
with contextlib.closing(RunLifecycle.from_env()) as channel:
  with subprocess.Popen([sys.executable, '-c', subject, str(unrelated_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as unrelated:
    assert unrelated.stdout.readline().strip() == 'ready'
    check('first')
    exchange(0)
    check('second')
    unreadable('github+one')
    unreadable('brave+one')
    exchange(1)
    assert store.try_get('github') is None
    unreadable('github+two')
    assert store.try_get('brave') is None
    try:
      asyncio.run(tool.call({'query': 'revoked'}))
    except credentials.SecretNotFound:
      pass
    else:
      raise AssertionError('MCP returned a cached revoked key')
    assert 'GIT_CONFIG_COUNT' not in overlay()
    exchange(2)
    check('first')
    assert unrelated_path.stat().st_ino == inode
    unrelated.stdin.write('finish\n')
    unrelated.stdin.flush()
    assert unrelated.wait(timeout=10) == 0
  Path('.credential-' + name + '-verified').touch()
  deadline = time.monotonic() + 150
  while not Path('.credential-' + name + '-finish').exists():
    if time.monotonic() > deadline:
      raise TimeoutError('operator did not finish the probe')
    time.sleep(0.02)
  channel.completed('credential override verified', 'ok')
"""
)


def _credential_override_route(
  isolated_env: IsolatedEnv,
  monkeypatch: pytest.MonkeyPatch,
  isolation: str,
  shape: str,
  fault: str | None = None,
  receipt_first: bool = True,
) -> None:
  from concurrent.futures import ThreadPoolExecutor

  import ride.bro_worker as bro_worker
  import ride.cli as ride_cli
  import ride.session as ride_session
  from bro.base import credentials
  from ride.operator import _request, mission_rows
  from ride.root import ProcessLaunch
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
  from ride.workspace.metadata import Isolation
  from ride.workspace.model import Workspace

  env = isolated_env
  host_store = env.home / '.bro'
  material = host_store / 'creds'
  for name, value in {
    'github+one': 'first-git',
    'github+two': 'second-git',
    'brave+one': '{"api_key":"first-search"}',
    'brave+two': '{"api_key":"second-search"}',
    'aws+one': 'unrelated-aws',
  }.items():
    (material / (name + '.cred')).write_text(value)
  (host_store / 'creds.json').write_text(
    json.dumps({'defaults': ['github+one', 'brave+one', 'aws+one']})
  )
  monkeypatch.setattr(credentials, 'STORE_DIR', str(host_store))
  monkeypatch.setattr(ride_cli, 'reexec_from_runtime', lambda *_args, **_kwargs: None)
  monkeypatch.setattr(ride_session, 'reexec_from_runtime', lambda *_args, **_kwargs: None)
  probe = _CREDENTIAL_OVERRIDE_PROBE if fault is None else _CREDENTIAL_OVERRIDE_ONCE_PROBE
  publication_finished, release_completion = threading.Event(), threading.Event()
  if fault is not None:
    from ride import credential_overrides
    from ride.credential_applier import CredentialApplier

    original_apply = CredentialApplier.apply
    attempts = set()

    def lost_acknowledgement(applier, request, receipt):
      generation = original_apply(applier, request, receipt)
      if request['operation'] not in attempts:
        attempts.add(request['operation'])
        publication_finished.set()
        assert release_completion.wait(150), 'operator did not release the lost acknowledgement'
        raise ConnectionError('injected lost acknowledgement')
      return generation

    if receipt_first:
      monkeypatch.setattr(CredentialApplier, 'apply', lost_acknowledgement)
    else:
      import ride.credential_applier as appliers

      write = appliers.atomic_file

      def delayed_receipt(path, *args, **kwargs):
        if path.parent.name == 'credential-receipts':
          publication_finished.set()
          assert release_completion.wait(150), 'operator did not release receipt publication'
        return write(path, *args, **kwargs)

      monkeypatch.setattr(appliers, 'atomic_file', delayed_receipt)
    monkeypatch.setattr(credential_overrides, 'ACK_TIMEOUT', 0.1)
  original_start = ride_session.started_party_launch
  original_host = ride_session.prepared_unboxed_session_launch
  original_member = ride_session.boxed_member_launch

  def replace_start(*args, **kwargs):
    launch = original_start(*args, **kwargs)
    python = (
      str(kwargs['runtime_bundle'].host_venv / 'bin' / 'python')
      if isinstance(launch, ProcessLaunch)
      else _RUNTIME_PYTHON
    )
    return replace(
      launch,
      command=_broxy_probe(python, probe),
      env={**launch.env, 'RIDE_WORKSPACE': args[0].name},
    )

  def replace_host(*args, **kwargs):
    launch = original_host(*args, **kwargs)
    return replace(
      launch,
      command=_broxy_probe(str(kwargs['runtime_bundle'].host_venv / 'bin' / 'python'), probe),
      env={**launch.env, 'RIDE_WORKSPACE': args[0].name},
    )

  def replace_member(*args, **kwargs):
    return replace(original_member(*args, **kwargs), command=_session_broxy_probe(probe))

  monkeypatch.setattr(ride_session, 'started_party_launch', replace_start)
  monkeypatch.setattr(bro_worker, 'started_party_launch', replace_start)
  monkeypatch.setattr(bro_worker, 'prepared_unboxed_session_launch', replace_host)
  monkeypatch.setattr(bro_worker, 'boxed_member_launch', replace_member)
  suffix = f'credential-{shape}-{isolation}-{fault or "normal"}'
  if not receipt_first:
    suffix += '-late-receipt'
  repository = _permission_repository(env, suffix)
  root_isolation = Isolation(isolation) if shape == 'join' else Isolation.UNBOXED
  workspace = Workspace.ensure(
    f'{_NAME_PREFIX}{suffix}',
    (repository_attachment(repository, f'{_NAME_PREFIX}{suffix}'),),
    root_isolation,
  )
  relative_start_directory = workspace.start_directory.relative_to(workspace.tree)
  passes = ['github+one', 'brave+one', 'aws+one']
  if shape == 'manual':
    parent = f"""
import contextlib
from pathlib import Path
from bro.run_lifecycle import RunLifecycle
from bro.summon import summon_manual
from bro.quest import check
with contextlib.closing(RunLifecycle.from_env()) as channel:
  Path('.credential-parent-ready').touch()
  token = summon_manual('bro', 'credential probe', passes={passes!r})
  Path('.credential-manual-token').write_text(token)
  outcome = check(token, wait=True, timeout=180)
  assert outcome.answer == 'credential override verified', outcome
  channel.completed('parent verified', 'ok')
"""
  else:
    placement = 'join' if shape == 'join' else isolation
    parent = f"""
import contextlib
from pathlib import Path
from bro.run_lifecycle import RunLifecycle
from bro.summon import summon_and_wait
with contextlib.closing(RunLifecycle.from_env()) as channel:
  Path('.credential-parent-ready').touch()
  assert summon_and_wait('bro', 'credential probe', placement={placement!r}, harness='bro', llm='echo:echo', timeout=180, passes={passes!r}) == 'credential override verified'
  channel.completed('parent verified', 'ok')
"""
  root_mission = _root_mission(
    targets=('bro',),
    placements=('boxed', 'unboxed', 'join'),
    passes=passes,
    target='bro',
    placement=root_isolation.value,
  )
  root_ended = threading.Event()

  with ThreadPoolExecutor(max_workers=2) as executor:

    def operate():
      parent_ready = workspace.start_directory / '.credential-parent-ready'
      _wait_until(
        lambda: parent_ready.exists() or root_ended.is_set(), 90, 'parent channel readiness', None
      )
      assert parent_ready.exists(), 'root ended before channel readiness'
      manual = None
      if shape == 'manual':
        token_path = workspace.start_directory / '.credential-manual-token'
        _wait_until(lambda: token_path.exists() or root_ended.is_set(), 90, 'manual token', None)
        assert token_path.exists(), 'root ended before manual prepare'
        arguments = [
          'ride',
          'solo',
          '--summoned',
          token_path.read_text(),
          '--workspace',
          f'{workspace.name}-child',
          '--no-trails',
          '--harness',
          'bro',
          '--llm',
          'echo:echo',
        ]
        if isolation == 'unboxed':
          arguments.append('--unboxed')
        manual = executor.submit(ride_cli.main, [*arguments, 'bro'])
      target = None

      def ready():
        nonlocal target
        if root_ended.is_set():
          return True
        for row in mission_rows(workspace.name):
          if row['workspace'] is not None:
            path = workspace_paths.workspace_tree(row['workspace']) / relative_start_directory
            name = row['extension']['member'] or row['workspace']
            if (path / ('.credential-' + name + '-ready-0')).exists():
              target = row
              return True
        return False

      _wait_until(ready, 150, 'credential probe readiness', None)
      assert target is not None, 'root ended before credential probe readiness'
      directory = workspace_paths.workspace_tree(target['workspace']) / relative_start_directory
      name = target['extension']['member'] or target['workspace']
      operations = [
        [('cred', 'github+two'), ('cred', 'brave+two')],
        [('revoke', 'github'), ('revoke', 'brave')],
        [('grant', 'github'), ('grant', 'brave')],
      ]
      if fault is not None:
        operations = operations[:1]
      for stage, changes in enumerate(operations):
        if stage:
          marker = directory / ('.credential-' + name + '-ready-' + str(stage))
          _wait_until(
            lambda marker=marker: marker.exists() or root_ended.is_set(),
            150,
            f'credential stage {stage}',
            None,
          )
          assert marker.exists(), 'session ended before checking the prior override'
        result = _request(
          workspace.name, 'operator.override', {'id': target['id'], 'changes': changes}
        )
        assert result['status'] == ('applied' if fault is None else 'uncertain'), result
        if fault is not None:
          assert publication_finished.wait(90), 'applier did not publish its receipt'
          if fault == 'alive':
            release_completion.set()
            resume_file = workspace_paths.workspace_dir(target['workspace']) / 'resume.json'
            _wait_until(
              lambda resume_file=resume_file: (
                json.loads(resume_file.read_text())['override_operation']['state'] == 'applied'
              ),
              90,
              'receipt settlement while alive',
              None,
            )
        assert set(result['next_start']) == {'github', 'brave'}
        (directory / ('.credential-' + name + '-go-' + str(stage))).touch()
      marker = directory / ('.credential-' + name + '-verified')
      _wait_until(
        lambda: marker.exists() or root_ended.is_set(), 150, 'credential verification', None
      )
      assert marker.exists(), 'session ended without verifying credential overrides'
      (directory / ('.credential-' + name + '-finish')).touch()
      if fault == 'ended':
        target_id = target['id']
        _wait_until(
          lambda: any(
            row['id'] == target_id and row['state'] not in ('accepted', 'started')
            for row in mission_rows(workspace.name)
          ),
          90,
          'mission terminal settlement',
          None,
        )
        release_completion.set()
      if fault is not None:
        resume_file = workspace_paths.workspace_dir(target['workspace']) / 'resume.json'
        _wait_until(
          lambda resume_file=resume_file: (
            json.loads(resume_file.read_text())['override_operation']['state'] == 'applied'
          ),
          90,
          'receipt settlement',
          None,
        )
        saved = json.loads(resume_file.read_text())
        assert saved['authority_request']['values']['cred.github'] == 'two'
        assert (
          resume_file.parent / 'credential-receipts' / (saved['override_operation']['id'] + '.json')
        ).is_file()
      if manual is not None:
        assert manual.result(timeout=30) == 0

    future = executor.submit(operate)
    with contextlib.ExitStack() as cleanup:
      cleanup.callback(root_ended.set)
      if root_isolation is Isolation.UNBOXED:
        code = _host_root_route(env, workspace, parent, mission=root_mission)
      else:
        from ride.broker_root import run_root_via_broker

        runtime = RuntimeBundle(
          env.runtime_root / 'runtime' / env.runtime_bundle_hash,
          f'{sys.version_info.major}.{sys.version_info.minor}',
        )
        party_directory = workspace.path / 'party'
        party_directory.mkdir(parents=True, exist_ok=True)
        code = run_root_via_broker(
          DockerLaunchSpec(
            workspace_docker.Launch(
              name=workspace.name,
              command=_session_broxy_probe(parent),
              env={'RIDE_BRO': 'bro'},
              secrets=(),
              tty=False,
              image=env.image,
              runtime_bundle_hash=env.runtime_bundle_hash,
              attachments=(repository_attachment(repository, workspace.name),),
              extra_mounts=(f'{party_directory}:{workspace_paths.CONTAINER_PARTY_DIR}',),
            )
          ),
          workspace=workspace,
          bro='bro',
          **root_authority(root_mission),
          runtime_bundle=runtime,
          container_runtime=ContainerRuntimeResolver.fixed(
            ContainerRuntime(env.image, env.runtime_bundle_hash)
          ),
        )
    future.result(timeout=30)
  assert code == 0
  assert env.live_containers() == []


_CREDENTIAL_OVERRIDE_ONCE_PROBE = (
  _CREDENTIAL_OVERRIDE_SETUP
  + r"""
with contextlib.closing(RunLifecycle.from_env()) as channel:
  check('first')
  exchange(0)
  check('second')
  Path('.credential-' + name + '-verified').touch()
  deadline = time.monotonic() + 150
  while not Path('.credential-' + name + '-finish').exists():
    if time.monotonic() > deadline:
      raise TimeoutError('operator did not finish the probe')
    time.sleep(0.02)
  channel.completed('credential override verified', 'ok')
"""
)


@pytest.mark.parametrize('isolation', ['boxed', 'unboxed'])
@pytest.mark.parametrize('shape', ['start', 'join', 'manual'])
def test_credential_overrides_reach_commands_mcp_and_git_in_each_session_shape(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, isolation: str, shape: str
) -> None:
  _credential_override_route(isolated_env, monkeypatch, isolation, shape)


@pytest.mark.parametrize('fault', ['alive', 'ended'])
def test_lost_credential_acknowledgement_settles_from_receipt(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
  _credential_override_route(isolated_env, monkeypatch, 'unboxed', 'start', fault)


@pytest.mark.parametrize('fault', ['alive', 'ended'])
def test_lost_manual_credential_acknowledgement_with_late_receipt(
  isolated_env: IsolatedEnv, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
  _credential_override_route(
    isolated_env, monkeypatch, 'unboxed', 'manual', fault, receipt_first=False
  )
