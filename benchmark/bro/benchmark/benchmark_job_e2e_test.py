"""live check of the same graded trial started the way a managed ride starts it.

What this adds to the direct harbor run is the whole `benchmark` worker-type seam — its
checks, the command it builds, the run directory the job fills, and the result
the CLI turns back into an exit status.

The broker is the real one over its real transport, driving the real CLI as its
root peer. Only the artifact store a ride collects into and reads back is
stood in for: a job's answer is the run directory either way, and
`ride/ride/artifacts.py` owns the collection that turns one into a ref.

It builds a real bundle, drives the host docker daemon and spends real tokens,
so it stays out of the gate's roster and is collected only when named:

  uv run --directory benchmark pytest bro/benchmark/benchmark_job_e2e_test.py
"""

import asyncio
import contextlib
import os
import shutil
import sys
from collections.abc import Generator, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import cast, override

from bro.artifact import FETCH
from bro.bench.job import BENCHMARK, BenchmarkType
from bro.benchmark.bundle import build, default_root, workspace_root
from bro.benchmark.e2e_test_helper import LIVE_TRIAL, assert_graded_run, one_task_config
from bro.benchmark.job import BUNDLE_MANIFEST
from bro.broker.brotocol import Message, Talk, encode_talk
from bro.broker.dispatcher import Broker, Dispatcher
from bro.broker.environment import BROKER_TALK
from bro.broker.execution import spawned_execution
from bro.broker.job import OUTPUT_DIRECTORY, job_execution, record_status, remove_run
from bro.broker.runtime import Peer
from bro.broker.spawn import ChildHandle, LaunchSpec, RingBuffer, Spawner, StoppableChild
from bro.broker.transport import Provisioned
from bro.broker.transports.tcp import LOCAL_HOST, TcpServerTransport
from bro.mission_types import ArtifactResolver, PeerDescription
from bro.quest import LAUNCH
from ride.authority_launch import LaunchPreparation, request as authority_request
from ride.bro_worker import BroType
from ride.configuration_snapshot import ConfigurationSnapshot
from ride.launch_control import LaunchControl
from ride.launcher import WorkerLauncher, read_parent
from ride.peer_facts import PeerFacts, WorkerFacts
from ride.session_worker import session_started
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace

pytestmark = LIVE_TRIAL

BENCHMARK_JOB = Path(sys.executable).with_name('benchmark-job')
# the run's own bound: long enough for the one task, short enough that a wedged
# job ends the test rather than the day
JOB_TIMEOUT_SEC = 3600
_RING_BYTES = 65536


@dataclass(frozen=True)
class _SessionCommand(LaunchSpec):
  argv: tuple[str, ...]


class _SessionHandle(StoppableChild):
  def __init__(self, process: asyncio.subprocess.Process):
    self._process = process
    self._output = RingBuffer(_RING_BYTES)
    self._drain = asyncio.create_task(self._drain_output())

  async def _drain_output(self) -> None:
    assert self._process.stdout is not None  # carries stderr too (merged at spawn)
    while True:
      chunk = await self._process.stdout.read(4096)
      if len(chunk) == 0:
        return
      self._output.write(chunk)

  @override
  async def wait(self) -> int:
    return await self._wait_for_exit()

  @override
  async def _wait_for_exit(self) -> int:
    code = await self._process.wait()
    await asyncio.shield(self._drain)
    return code

  @override
  async def _ask_to_end(self) -> None:
    if self._process.returncode is None:
      self._process.terminate()

  @override
  async def _force_end(self) -> None:
    if self._process.returncode is None:
      self._process.kill()

  @override
  def output_tail(self) -> str:
    return self._output.tail().decode('utf-8', errors='replace')


class _SessionSpawner(Spawner):
  """launches the session command on the channel the broker provisioned for it,
  the way a session's own launcher hands one to the harness it runs."""

  def __init__(self) -> None:
    self.handle: _SessionHandle | None = None

  @override
  async def spawn(
    self, launch: LaunchSpec, channel: Provisioned, mission: str, talk: Talk
  ) -> ChildHandle:
    assert isinstance(launch, _SessionCommand)
    process = await asyncio.create_subprocess_exec(
      *launch.argv,
      env={
        **os.environ,
        'BROKER_CHANNEL': channel.host_endpoint.address(LOCAL_HOST),
        'BROKER_MISSION': mission,
        BROKER_TALK: encode_talk(talk),
      },
      stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.STDOUT,
    )
    self.handle = _SessionHandle(process)
    return self.handle

  def output(self) -> str:
    return '' if self.handle is None else self.handle.output_tail()


class _NoArtifacts:
  def resolve(self, ref: str, peer: PeerDescription) -> Path:
    raise AssertionError(f'benchmark launch unexpectedly resolved {ref} for {peer.mission}')

  def share(self, refs: Sequence[str], *, to: str, by: str) -> None:
    raise AssertionError(f'benchmark launch unexpectedly shared {refs} from {by} to {to}')


@dataclass(frozen=True)
class _Host:
  peers: PeerFacts
  artifacts: ArtifactResolver


class _RunDirectories:
  """the `JobOutput` the ride's artifact store stands in for here: it keeps
  each run where the test can read it, and answers with the directory itself as
  the ref the CLI prints.

  Collection takes its own copy the way the artifact store does, because the
  working directory is removed once it has been collected."""

  def __init__(self, root: Path):
    self._root = root
    self._opened = 0
    self.runs: list[Path] = []

  def open(self) -> Path:
    directory = self._root / f'{self._opened}.staging'
    self._opened += 1
    directory.mkdir(parents=True)
    return directory

  async def record_status(self, directory: Path, status: dict) -> None:
    record_status(directory, status)

  async def remove(self, directory: Path) -> None:
    remove_run(directory)

  async def collect(self, directory: Path, context: Dispatcher, requester: Peer) -> dict:
    collected = self._root / str(len(self.runs))
    shutil.copytree(directory, collected)
    self.runs.append(collected)
    return {'ref': str(collected)}

  def fetch(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    """`artifact.fetch` over the same stand-in: a run's ref is its directory here,
    so materializing one is answering with it."""
    context.reply(peer, {'outcome': 'ok', 'value': {'path': message.args['ref']}})


@contextlib.contextmanager
def _config_in_the_tree(tree: Path) -> Generator[str]:
  """the composed config where the worker type accepts one: a file inside the
  workspace tree, named relative to it — the same spelling an operator passes."""
  directory = tree / 'var' / 'benchmark' / 'e2e'
  directory.mkdir(parents=True, exist_ok=True)
  try:
    yield str(one_task_config(directory).relative_to(tree))
  finally:
    shutil.rmtree(directory, ignore_errors=True)


def test_a_session_starts_the_trial_over_its_broker_channel(tmp_path, monkeypatch):
  monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'ride-state'))
  tree = workspace_root()
  workspace = Workspace.ensure('benchmark-e2e', (), Isolation.UNBOXED, tree=tree)
  bundle = build(tree, default_root(tree))
  runs = _RunDirectories(tmp_path / 'runs')
  spawner = _SessionSpawner()
  broker = Broker(TcpServerTransport([LOCAL_HOST]), job_output=runs)
  reading = ConfigurationSnapshot.take()
  operator = reading.operator()
  requested, _ = authority_request(
    BroType,
    {'target': 'bro', 'harness': 'claude', 'grant': ['benchmark']},
    reading,
    operator,
    forward=False,
  )
  mission = reading.rules.start(requested, operator, reading)
  facts = PeerFacts(
    WorkerFacts(
      type='bro',
      workspace=None,
      record=mission,
      allowance=reading.root_allowance('bro'),
    ),
  )
  facts.bind_journal(broker.journal)
  artifacts = _NoArtifacts()
  host = _Host(facts, artifacts)
  control = LaunchControl(
    ride=workspace.name,
    types={BENCHMARK: BenchmarkType(host)},
    peers=facts,
    journal=broker.journal,
    audit_file=tmp_path / 'launch.jsonl',
    runtime_reference=str(bundle.root),
    session_env={},
    workers=cast(WorkerLauncher, SimpleNamespace(job=job_execution)),
    share_artifacts=artifacts.share,
    installation=reading.installation,
    launcher=LaunchPreparation(
      reading,
      lambda mission_id: read_parent(
        facts.describe(mission_id), facts.records_directory(mission_id), None, None
      ),
    ),
  )
  broker.on(FETCH, runs.fetch)
  broker.on(LAUNCH, control.handle)
  broker.subscribe(facts.observe_journal)
  broker.subscribe(control.audit_event)
  broker.subscribe(control.observe_journal)

  with _config_in_the_tree(tree) as config:
    command = _SessionCommand(
      (str(BENCHMARK_JOB), 'start', '-c', config, '--timeout', str(JOB_TIMEOUT_SEC))
    )
    exit_code = broker.run_worker(
      spawned_execution(command, spawner, grace_period=1),
      type='bro',
      on_started=lambda mission_id, _: facts.started(mission_id, session_started(workspace)),
    )

  assert exit_code == 0, spawner.output()
  [run] = runs.runs
  job = assert_graded_run(run / OUTPUT_DIRECTORY)
  assert (job / BUNDLE_MANIFEST).read_bytes() == bundle.manifest.read_bytes()
