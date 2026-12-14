import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, cast

import pytest

from bro.authority.authority import Authority, Cap, Entry, Pair, Permission
from bro.authority.rules import Declaration, Option
from bro.authority.values import IntegerInterval, Integers, Strings, Subsets
from bro.broker.brotocol import TALK_RIGHTS, Message, Talk, request
from bro.broker.job import CommandJob
from bro.broker.spawn import Spawner
from bro.broker.transport import Provisioned
from bro.broker.transports.tcp import Endpoint
from bro.mission_types import (
  ArtifactDenied,
  Container,
  Expect,
  Extension,
  Job,
  LaunchDenied,
  LaunchRequest,
  MissionType,
  OptionValues,
  PeerDescription,
  UnattributablePeer,
  WorkerContainer,
  installed_types,
)
from bro.workspace.paths import CONTAINER_ARTIFACTS_ROOT
from ride import pending_launch
from ride.authority_launch import LaunchPreparation
from ride.authority_test_helper import continue_immediately, mission, reading
from ride.launch_control import LaunchControl
from ride.operator import MissionIndexUnavailable
from ride.peer_facts import ParentContext, WorkerFacts
from ride.workspace.metadata import Isolation, WorkspaceNotFound
from ride.workspace.model import Workspace

ROOT = 'ROOT'


class Artifacts:
  def __init__(self):
    self.denied = False
    self.resolved = []

  def resolve(self, ref, peer):
    self.resolved.append((ref, peer))
    if self.denied:
      raise ArtifactDenied('not shared')
    return Path('/artifact')


class Host:
  def __init__(self):
    self.artifacts = Artifacts()


class SampleType(MissionType):
  name = 'test'

  @classmethod
  def authority_declaration(cls, credential_kinds):
    return Declaration(
      {
        'timeout': Option('scalar', Integers((IntegerInterval(1, None),)), open=True),
        'talk': Option('subset', Subsets(TALK_RIGHTS).universe(), open=True),
      },
      defaults=lambda values, reading: {'timeout': 12},
    )

  @classmethod
  def option_values(cls, fields, reading):
    values = {}
    if 'timeout' in fields:
      values['timeout'] = fields['timeout']
    if 'talk' in fields:
      values['talk'] = frozenset(fields['talk'])
    unknown = fields.keys() - {
      'talk',
      'timeout',
      'manual',
      'share',
      'value',
      'deny_talk',
      'deny_launch',
    }
    if unknown:
      raise ValueError(f'declaration check: unknown fields {sorted(unknown)}')
    return OptionValues(
      values,
      {
        name: value
        for name, value in fields.items()
        if name in {'value', 'deny_talk', 'deny_launch'}
      },
    )

  default_timeout = 12.0
  widens_talk = True
  manual = True

  def __init__(self, host, run):
    super().__init__(host)
    self.run = run
    self.calls = []
    self.requests = []

  def talk(self, request: LaunchRequest) -> Talk:
    self.calls.append('talk')
    if request.args.get('deny_talk'):
      raise LaunchDenied('talk refused')
    return cast(Talk, frozenset({'worker.say'}) | request.requested_talk)

  def launch(self, request: LaunchRequest):
    self.calls.append('launch')
    self.requests.append(request)
    if request.args.get('deny_launch'):
      raise LaunchDenied('run refused')
    return self.run


@dataclass(frozen=True)
class SampleFacts(Extension):
  detail: Any

  def view(self) -> Mapping[str, Any]:
    return {'detail': self.detail}


class FixedTalkType(SampleType):
  widens_talk = False


class PassType(SampleType):
  @classmethod
  def authority_declaration(cls, credential_kinds):
    base = super().authority_declaration(credential_kinds)
    return replace(
      base, options={**base.options, 'cred.github': Option('scalar', Strings(cofinite=True))}
    )

  @classmethod
  def option_values(cls, fields, reading):
    from bro.base.credentials import parse_picks

    mapped = super().option_values(
      {key: value for key, value in fields.items() if key != 'pass'}, reading
    )
    values = {**mapped.values}
    if 'pass' in fields:
      values.update(
        {
          'cred.' + kind: instance
          for kind, instance in parse_picks(fields['pass'], where='test', field='pass').items()
        }
      )
    return OptionValues(values, mapped.content)


class Peers:
  def __init__(self, owner):
    self.owner = owner
    self.unattributable = False
    self.facts = {}

  def attributed_mission(self, context, peer):
    if self.unattributable:
      raise UnattributablePeer('no owner')
    return self.owner.mission

  def launch_parent(self, mission):
    owner = replace(self.owner, mission_record=None)
    attribution = self.attribution_for_mission(None, mission)
    try:
      workspace = Workspace.open(owner.workspace)
    except WorkspaceNotFound:
      return ParentContext(owner, attribution, (), Isolation.UNBOXED, None)
    return ParentContext(owner, attribution, workspace.attachments, workspace.isolation, None)

  def add(self, mission, facts):
    self.facts[mission] = facts

  def attribution_for_mission(self, journal, mission):
    return {'workspace': self.owner.workspace, 'type': self.owner.type}

  def for_mission(self, mission):
    if mission not in self.facts:
      raise UnattributablePeer('missing facts')
    facts = self.facts[mission]
    if mission == self.owner.mission:
      facts.record = self.owner.mission_record
    return facts


class Context:
  def __init__(self):
    self.journal = object()
    self.denied = []
    self.spawned = []
    self.jobs = []
    self.expected = []
    self.draining_missions: set[str] = set()

  def draining(self, mission_id: str) -> bool:
    return mission_id in self.draining_missions

  def accepting(self, mission):
    return not self.draining(mission)

  continue_after = staticmethod(continue_immediately)

  def deny(self, peer, error, *, type=None):
    self.denied.append((peer, error, type))

  def spawn(self, launch, spawner, peer, **kwargs):
    self.spawned.append((launch, spawner, peer, kwargs))

  def job(self, command, peer, **kwargs):
    self.jobs.append((command, peer, kwargs))

  def expect(self, peer, *, type, talk, ready):
    self.expected.append((peer, type, talk))
    ready(Provisioned('channel', Endpoint(7321, 'token')))


@pytest.fixture
def owner(tmp_path):
  return PeerDescription(
    mission='root',
    workspace='ws',
    tree=tmp_path,
    tree_view=tmp_path,
    type='bro',
    mission_record=mission(top=True),
    expected=False,
    artifact_view=PurePosixPath(CONTAINER_ARTIFACTS_ROOT),
    published_ports=(),
    depth=0,
  )


def _control(
  tmp_path, owner, run, *, type_class=SampleType, worker_container_spawner=None, source=None
):
  source = source or reading(
    declarations={'test': type_class.authority_declaration(frozenset({'github'}))}
  )
  host = Host()
  worker_type = type_class(host, run)
  peers = Peers(owner)
  peers.facts[owner.mission] = WorkerFacts(
    owner.type,
    owner.workspace,
    allowance=source.root_allowance(cast(str, owner.mission_record.descriptor.values['target'])),
  )
  runtime = SimpleNamespace(reference='/runtime')
  control = LaunchControl(
    ride='ride',
    types={'test': worker_type},
    peers=peers,
    journal=cast(Any, object()),
    audit_file=tmp_path / 'audit.jsonl',
    runtime_bundle=runtime,
    session_env={'ONE': '1'},
    installation=source.installation,
    launcher=LaunchPreparation(source, peers.launch_parent),
    session_spawner=cast(Spawner, object()),
    worker_container_spawner=cast(
      Spawner,
      object() if worker_container_spawner is None else worker_container_spawner,
    ),
  )
  return control, worker_type, peers, host


def _container(extension=None):
  return Container(
    WorkerContainer(
      files={'Dockerfile': b'ARG RUNTIME_IMAGE\nFROM ${RUNTIME_IMAGE}\n'},
      command=('worker',),
      env={},
      published_ports={},
    ),
    grace_period=1,
    extension=extension,
  )


def _message(**args) -> Message:
  return request('launch', {'type': 'test', **args})


def _handle(control, message):
  context = Context()
  control.handle(cast(Any, context), ROOT, message)
  return context


def test_a_draining_owner_cannot_start_a_worker(tmp_path, owner):
  control, _, _, _ = _control(tmp_path, owner, _container())
  context = Context()
  context.draining_missions.add(owner.mission)
  control.handle(cast(Any, context), ROOT, _message(value=1))
  assert context.spawned == []
  [(_, error, worker_type)] = context.denied
  assert worker_type == 'test' and 'shutting down' in error


def test_container_resolves_talk_before_launch_and_records_facts(tmp_path, owner):
  run = _container()
  control, worker_type, peers, _ = _control(tmp_path, owner, run)
  message = _message(value=1, talk=['owner.say'])
  context = _handle(control, message)

  assert worker_type.calls == ['talk', 'launch']
  assert context.spawned[0][3] == {
    'type': 'test',
    'talk': frozenset({'worker.say', 'owner.say'}),
    'timeout': 12.0,
    'grace_period': run.grace_period,
  }
  facts = peers.facts[message.request_id]
  assert facts.type == 'test'
  assert facts.record is not None
  assert not facts.expected


def test_mission_index_failure_refuses_a_prepared_launch(allowance_control, monkeypatch):
  control, _ = allowance_control
  context = Context()

  def cannot_register(*args, **kwargs):
    raise MissionIndexUnavailable('index write denied')

  monkeypatch.setattr(context, 'expect', cannot_register)
  message = request(
    'launch', {'type': 'bro', 'target': 'bro-dev', 'prompt': 'work', 'manual': True}
  )
  control.handle(cast(Any, context), ROOT, message)

  [(peer, error, worker_type)] = context.denied
  assert peer == ROOT
  assert worker_type == 'bro'
  assert 'index write denied' in error


def test_type_key_is_required_before_type_owned_checks(tmp_path, owner):
  owner = replace(owner, mission_record=replace(owner.mission_record, authority=Authority()))
  control, worker_type, _, _ = _control(tmp_path, owner, _container())
  context = _handle(control, _message(deny_talk=True))
  assert 'use rule: test:' in context.denied[0][1]
  assert worker_type.calls == []


def test_request_timeout_overrides_the_type_default(tmp_path, owner):
  control, _, _, _ = _control(tmp_path, owner, _container())
  context = _handle(control, _message(timeout=3))
  assert context.spawned[0][3]['timeout'] == 3.0


def test_pass_is_authorized_before_the_type_and_reaches_the_request(tmp_path, owner):
  owner = replace(owner, mission_record=mission(top=True))
  control, worker_type, _, _ = _control(
    tmp_path,
    owner,
    _container(),
    type_class=PassType,
  )

  context = _handle(control, _message(**{'pass': ['github+work']}))

  assert context.spawned
  assert worker_type.calls == ['talk', 'launch']
  assert worker_type.requests[0].passes == ('github+work',)
  assert 'pass' not in worker_type.requests[0].args


def test_pass_beyond_the_owners_rights_is_denied_before_the_type(tmp_path, owner):
  owner = replace(
    owner,
    mission_record=replace(
      owner.mission_record,
      authority=Authority.top().meet(
        Cap((Entry(Permission('test', 'cred.github', Strings(cofinite=True)), Pair()),))
      ),
    ),
  )
  control, worker_type, _, _ = _control(
    tmp_path,
    owner,
    _container(),
    type_class=PassType,
  )

  context = _handle(control, _message(**{'pass': ['github+work']}))

  assert 'use rule' in context.denied[0][1]
  assert 'test.cred=github+work' in context.denied[0][1]
  assert worker_type.calls == []


@pytest.mark.parametrize(
  ('passes', 'message'),
  [
    (['github'], 'names no instance'),
    (['github+one', 'github+two'], 'twice'),
    ('github+one', 'must be a list'),
  ],
)
def test_malformed_passes_are_denied(tmp_path, owner, passes, message):
  owner = replace(
    owner,
    mission_record=mission(top=True),
  )
  control, worker_type, _, _ = _control(
    tmp_path,
    owner,
    _container(),
    type_class=PassType,
  )

  context = _handle(control, _message(**{'pass': passes}))

  assert message in context.denied[0][1]
  assert worker_type.calls == []


def test_a_type_without_a_pass_field_has_no_pass_rights(tmp_path, owner):
  owner = replace(owner, mission_record=mission(top=True))
  control, worker_type, _, _ = _control(tmp_path, owner, _container())

  context = _handle(control, _message(**{'pass': ['github+work']}))

  assert 'declaration check' in context.denied[0][1]
  assert worker_type.calls == []


@pytest.mark.parametrize('worker_name', ['benchmark', 'webview'])
def test_shipped_types_without_pass_fields_deny_passes(tmp_path, owner, worker_name):
  worker_class = installed_types()[worker_name]
  host = Host()
  worker_type = worker_class(cast(Any, host))
  owner = replace(owner, mission_record=mission(top=True))
  snapshot = reading()
  peers = Peers(owner)
  control = LaunchControl(
    ride='ride',
    types={worker_name: worker_type},
    peers=peers,
    journal=cast(Any, object()),
    audit_file=tmp_path / 'audit.jsonl',
    runtime_bundle=SimpleNamespace(reference='/runtime'),
    session_env={},
    worker_container_spawner=cast(Spawner, object()),
    session_spawner=cast(Spawner, object()),
    installation=snapshot.installation,
    launcher=LaunchPreparation(snapshot, peers.launch_parent),
  )

  context = _handle(
    control,
    request('launch', {'type': worker_name, 'pass': ['github+work']}),
  )

  assert (
    'webview accepts cookies only' in context.denied[0][1]
    or 'unknown benchmark fields' in context.denied[0][1]
  )


@pytest.mark.parametrize('timeout', [0, -1, True, '3'])
def test_invalid_timeout_is_denied(tmp_path, owner, timeout):
  control, _, _, _ = _control(tmp_path, owner, _container())
  context = _handle(control, _message(timeout=timeout))
  assert 'domain check' in context.denied[0][1] and 'timeout' in context.denied[0][1]


def test_owner_is_attributed_before_type_lookup(tmp_path, owner):
  control, _, peers, _ = _control(tmp_path, owner, _container())
  peers.unattributable = True
  context = _handle(control, request('launch', {'type': 'missing'}))
  assert 'request check: missing: no owner' in context.denied[0][1]


def test_unknown_type_lists_installed_types(tmp_path, owner):
  control, _, _, _ = _control(tmp_path, owner, _container())
  context = _handle(control, request('launch', {'type': 'missing'}))
  assert "unknown worker type 'missing'; installed types: test" in context.denied[0][1]


@pytest.mark.parametrize(
  'args',
  [
    {'talk': 'worker.say'},
    {'talk': ['worker.say', 'worker.say']},
    {'talk': ['worker.shout']},
    {'share': ['not-a-ref']},
    {'manual': False},
  ],
)
def test_malformed_common_arguments_are_denied(tmp_path, owner, args):
  control, _, _, _ = _control(tmp_path, owner, _container())
  assert _handle(control, _message(**args)).denied


def test_fixed_talk_type_refuses_a_named_talk_field(tmp_path, owner):
  control, _, _, _ = _control(tmp_path, owner, _container(), type_class=FixedTalkType)
  context = _handle(control, _message(talk=[]))
  assert 'does not accept talk widening' in context.denied[0][1]


def test_share_is_resolved_for_spawn(tmp_path, owner):
  ref = 'sha256:' + 'a' * 64 + '/report.md'
  control, _, _, host = _control(tmp_path, owner, _container())
  context = _handle(control, _message(share=[ref]))
  assert context.spawned
  assert host.artifacts.resolved == [(ref, replace(owner, mission_record=None))]


def test_unreachable_share_is_denied(tmp_path, owner):
  ref = 'sha256:' + 'a' * 64 + '/report.md'
  control, _, _, host = _control(tmp_path, owner, _container())
  host.artifacts.denied = True
  context = _handle(control, _message(share=[ref]))
  assert 'owner cannot reach' in context.denied[0][1]


def test_container_run_hands_the_spec_and_share_to_the_host_spawner(tmp_path, owner):
  ref = 'sha256:' + 'a' * 64 + '/report.md'
  spec = WorkerContainer(
    files={'Dockerfile': b'ARG RUNTIME_IMAGE\nFROM ${RUNTIME_IMAGE}\n'},
    command=('worker',),
    env={},
    published_ports={8080: None},
  )
  spawner = object()
  control, _, peers, _ = _control(
    tmp_path,
    owner,
    Container(spec, grace_period=1, extension=SampleFacts('container')),
    worker_container_spawner=spawner,
  )
  message = _message(share=[ref])
  context = _handle(control, message)

  [(launch, selected_spawner, peer, options)] = context.spawned
  assert launch.type == 'test'
  assert launch.spec is spec
  assert launch.owner_workspace == owner.workspace
  assert launch.passes == ()
  assert launch.share == (ref,)
  assert selected_spawner is spawner
  assert peer == ROOT
  assert options['type'] == 'test'
  facts = peers.facts[message.request_id]
  assert facts.extension == SampleFacts('container')
  assert facts.record is not None
  assert facts.artifact_view is None


def test_pass_is_denied_for_a_job_run(tmp_path, owner):
  owner = replace(owner, mission_record=mission(top=True))
  control, _, _, _ = _control(
    tmp_path,
    owner,
    Job(CommandJob(('true',), {}), grace_period=1),
    type_class=PassType,
  )

  context = _handle(control, _message(**{'pass': ['github+work']}))

  assert "cannot honor 'pass'" in context.denied[0][1]


def test_container_run_carries_passes_to_the_host_spawner(tmp_path, owner):
  owner = replace(owner, mission_record=mission(top=True))
  run = Container(
    WorkerContainer(
      files={'Dockerfile': b'ARG RUNTIME_IMAGE\nFROM ${RUNTIME_IMAGE}\n'},
      command=('worker',),
      env={},
      published_ports={},
    ),
    grace_period=1,
  )
  control, _, _, _ = _control(tmp_path, owner, run, type_class=PassType)

  context = _handle(control, _message(**{'pass': ['github+work']}))

  assert context.spawned[0][0].passes == ('github+work',)


def test_share_is_denied_for_a_job(tmp_path, owner):
  ref = 'sha256:' + 'a' * 64 + '/report.md'
  control, _, _, _ = _control(tmp_path, owner, Job(CommandJob(('true',), {}), grace_period=1))
  context = _handle(control, _message(share=[ref]))
  assert 'share' in context.denied[0][1]


def test_manual_launch_does_not_accept_shares(allowance_control):
  control, _ = allowance_control
  ref = 'sha256:' + 'a' * 64 + '/report.md'
  _, context = _summon(control, 'bro-dev', manual=True, share=[ref])
  assert 'share' in context.denied[0][1]


def test_manual_launch_writes_and_discards_the_pending_record(allowance_control):
  control, peers = allowance_control
  token, context = _summon(control, 'bro-dev', manual=True)
  assert not context.denied
  pending = pending_launch.peek(token)
  assert pending.type == 'bro'
  assert pending.extension['target'] == 'bro-dev'
  assert pending.owner_tree == str(peers.owner.tree)
  assert pending.env == {'ONE': '1'}
  assert peers.facts[token].expected

  event = SimpleNamespace(mission=token, transition='ended')
  control.observe_journal(cast(Any, event), cast(Any, SimpleNamespace()))
  with pytest.raises(pending_launch.UnknownToken):
    pending_launch.peek(token)


def test_a_launch_whose_extension_view_is_not_json_is_denied(tmp_path, owner):
  control, _, peers, _ = _control(tmp_path, owner, _container(SampleFacts(object())))
  message = _message()
  [(_, error, _)] = _handle(control, message).denied
  assert 'a worker extension view is not JSON-serializable' in error
  assert peers.facts[message.request_id].extension is None


def test_audit_reads_the_current_extension_view_and_the_passes_accepted(tmp_path, owner):
  owner = replace(owner, mission_record=mission(top=True))
  message = _message(**{'pass': ['github+work']})
  control, _, peers, _ = _control(
    tmp_path,
    owner,
    _container(SampleFacts('launched')),
    type_class=PassType,
  )
  _handle(control, message)
  peers.facts[message.request_id].extension = SampleFacts('spawned')
  event = SimpleNamespace(
    mission=message.request_id,
    transition='accepted',
    view=lambda: {'mission': message.request_id, 'transition': 'accepted'},
  )
  record = SimpleNamespace(parent='root', type='test')
  control.audit_event(cast(Any, event), cast(Any, record))
  [entry] = [json.loads(line) for line in (tmp_path / 'audit.jsonl').read_text().splitlines()]
  assert entry['owner'] == {'workspace': 'ws', 'type': 'bro'}
  assert entry['type'] == 'test'
  assert entry['pass'] == ['github+work']
  assert entry['published_ports'] == []
  assert entry['transition'] == 'accepted'
  assert entry['extension'] == {'detail': 'spawned'}
  assert peers.facts[message.request_id].type == 'test'


@pytest.fixture
def allowance_control(tmp_path, owner):
  from ride.bro_worker import BroType

  source = reading(
    config={
      'defaults': {'summon-depth': 2, 'grant': ['@*', 'webview']},
      'homes': {'test-home': {'bros': {'eyebro': {'summon-depth': 0}}}},
    }
  )
  owner = replace(owner, mission_record=mission(target='lead', source=source, top=True))
  Workspace.ensure(owner.workspace, (), Isolation.BOXED)
  control, _, peers, host = _control(tmp_path, owner, _container(), source=source)
  host = SimpleNamespace(
    artifacts=host.artifacts,
    peers=peers,
    journal=object(),
    workspace=SimpleNamespace(name='ws', attachments=()),
    session_env={},
  )
  control._types['bro'] = BroType(cast(Any, host))
  control._types['webview'] = installed_types()['webview'](cast(Any, host))
  return control, peers


def _summon(control, target, **fields):
  message = request('launch', {'type': 'bro', 'target': target, 'prompt': 'work', **fields})
  context = _handle(control, message)
  return message.request_id, context


def _undertake(peers, identifier):
  facts = peers.for_mission(identifier)
  peers.owner = replace(
    peers.owner,
    mission=identifier,
    mission_record=facts.record,
    extension=facts.extension,
  )


@pytest.mark.parametrize('placement', ['boxed', 'unboxed', 'join'])
def test_allowance_chain_refuses_both_summons_and_webviews(allowance_control, placement):
  control, peers = allowance_control
  assert peers.for_mission('root').allowance.value == 2
  developer, context = _summon(control, 'bro-dev', placement=placement)
  assert context.denied == []
  assert peers.for_mission(developer).allowance.value == 1
  _undertake(peers, developer)
  reviewer, context = _summon(control, 'eyebro')
  assert context.denied == []
  assert peers.for_mission(reviewer).allowance.value == 0
  _undertake(peers, reviewer)

  for message in (
    request('launch', {'type': 'bro', 'target': 'bro-dev', 'prompt': 'work'}),
    request('launch', {'type': 'webview'}),
  ):
    context = _handle(control, message)
    [(_, error, _)] = context.denied
    assert 'allowance 0' in error
    assert 'defaults.summon-depth=2' in error
    assert 'homes.test-home.bros.eyebro.summon-depth=0' in error
    assert not context.spawned


def test_non_bro_mission_inherits_and_consumes_allowance(tmp_path, owner):
  class DelegatingType(SampleType):
    @classmethod
    def authority_declaration(cls, credential_kinds):
      return replace(
        super().authority_declaration(credential_kinds),
        base=lambda descriptor, reading: Authority.top(),
      )

  control, _, peers, _ = _control(tmp_path, owner, _container(), type_class=DelegatingType)
  first = _message()
  assert not _handle(control, first).denied
  child = peers.for_mission(first.request_id)
  assert child.allowance.value == 1
  peers.owner = replace(owner, mission=first.request_id, type='test', mission_record=child.record)
  second = _message()
  assert not _handle(control, second).denied
  grandchild = peers.for_mission(second.request_id)
  assert grandchild.allowance.value == 0
  peers.owner = replace(peers.owner, mission=second.request_id, mission_record=grandchild.record)
  [(_, error, _)] = _handle(control, _message()).denied
  assert 'allowance 0' in error


def test_manual_prepare_defers_exhausted_allowance_check_to_commit(allowance_control, monkeypatch):
  control, peers = allowance_control
  identifier, context = _summon(control, 'eyebro')
  assert not context.denied
  _undertake(peers, identifier)
  token, context = _summon(control, 'bro-dev', manual=True)
  assert not context.denied
  assert context.expected
  assert peers.for_mission(token).allowance is None

  monkeypatch.setattr(pending_launch, 'claimed_workspace', lambda token: None)
  replies = []
  context = SimpleNamespace(
    journal=SimpleNamespace(records={token: SimpleNamespace(parent=identifier, state='accepted')}),
    reply=lambda peer, result: replies.append(result),
    draining=lambda mission_id: False,
    accepting=lambda mission: True,
    continue_after=continue_immediately,
  )
  control.commit(
    context,
    'operator',
    request('operator.commit', {'token': token, 'fields': {'timeout': None}}),
  )
  [reply] = replies
  assert reply['outcome'] == 'denied'
  assert 'allowance 0' in reply['error']
  assert 'homes.test-home.bros.eyebro.summon-depth=0' in reply['error']
  assert peers.for_mission(token).allowance is None


@pytest.mark.parametrize('run', [object(), Expect({})])
def test_other_mission_types_can_only_declare_jobs_or_containers(tmp_path, owner, run):
  control, _, _, _ = _control(tmp_path, owner, run)
  context = _handle(control, _message())
  [(_, error, _)] = context.denied
  assert 'must declare a job or container' in error
  assert not context.spawned and not context.jobs and not context.expected


@pytest.mark.asyncio
@pytest.mark.parametrize('interruption', ['cancel', 'override', 'parent ended'])
async def test_summon_rechecks_the_tree_after_prepare(tmp_path, owner, monkeypatch, interruption):
  import asyncio

  from bro.authority.rules import Override
  from bro.broker.dispatcher import Dispatcher, cancel_handler

  control, worker, peers, _ = _control(tmp_path, owner, _container())
  dispatcher = Dispatcher()
  delivered = []
  dispatcher.bind(cast(Any, SimpleNamespace(send=lambda peer, message: delivered.append(message))))
  parent = dispatcher.journal.open(owner.mission, 'root', None, None, {}, type='bro')
  dispatcher.live[owner.mission] = parent
  dispatcher.workers[ROOT] = owner.mission
  monkeypatch.setattr(
    dispatcher,
    '_supervisor_for',
    lambda mission: SimpleNamespace(ending=False, settle=lambda: None),
  )
  dispatcher.on('launch', control.handle)
  dispatcher.on('cancel', cancel_handler)

  entered, release = asyncio.Event(), asyncio.Event()
  prepare = control._launcher.prepare

  async def paused(*args, **kwargs):
    prepared = await prepare(*args, **kwargs)
    entered.set()
    try:
      await release.wait()
    except asyncio.CancelledError:
      return prepared
    return prepared

  monkeypatch.setattr(control._launcher, 'prepare', paused)
  opening = _message()
  dispatcher.on_message(ROOT, opening)
  [checking] = dispatcher._request_tasks
  async with asyncio.timeout(10):
    await entered.wait()
    if interruption == 'cancel':
      cancel = request('cancel', {'id': opening.request_id})
      dispatcher.on_message(ROOT, cancel)
      assert next(
        result for result in delivered if result.request_id == cancel.request_id
      ).payload == {'outcome': 'ok'}
    elif interruption == 'override':
      original = peers.owner.mission_record
      assert original is not None
      cap = Cap((Entry(Permission('test'), Pair()),))
      updated = control._rules.check_override(
        original, Override(cap=cap), original.descriptor, Authority.top()
      )
      peers.owner = replace(peers.owner, mission_record=updated)
    else:
      from bro.broker.supervisor import DeathReport

      supervisor = SimpleNamespace(mission=parent.mission_id, peer=ROOT)
      monkeypatch.setattr(dispatcher, '_retire', lambda _: None)
      dispatcher._on_death(cast(Any, supervisor), DeathReport(reason='exit'))
    release.set()
    await checking

  assert worker.calls == []
  assert opening.request_id not in peers.facts
  retained = dispatcher.journal.records[opening.request_id]
  assert retained.parent == parent.mission_id
  if interruption == 'cancel':
    assert retained.reason == 'cancelled'
    assert retained.settled and retained.accepted_at is None
  elif interruption == 'override':
    assert retained.reason is not None and 'use rule: test:' in retained.reason
  else:
    assert retained.reason == 'orphaned' and retained.accepted_at is None


@pytest.mark.parametrize('failure', ['validity', 'unreadable'])
def test_failed_prepare_refuses_before_lowering(tmp_path, owner, monkeypatch, failure):
  control, worker, _, _ = _control(tmp_path, owner, _container())
  if failure == 'unreadable':

    async def unreadable(*args, **kwargs):
      raise OSError('cannot read snapshot')

    monkeypatch.setattr(control._launcher, 'prepare', unreadable)
  context = _handle(control, _message(timeout=0) if failure == 'validity' else _message())
  [(_, reason, _)] = context.denied
  assert ('domain check' if failure == 'validity' else 'cannot read snapshot') in reason
  assert worker.calls == []


def test_summon_audits_the_prepared_parent_without_recapturing_it(tmp_path, owner, monkeypatch):
  control, worker, peers, _ = _control(tmp_path, owner, _container())
  context = Context()
  prepared_tree = owner.tree
  trail = 'prepare-trail'
  monkeypatch.setattr(
    peers, 'attribution_for_mission', lambda journal, mission: {'trail_id': trail}
  )

  def after_prepare(peer, ready, resume, *, opening=None):
    def moved(prepared):
      nonlocal trail
      trail = 'later-trail'
      peers.owner = replace(peers.owner, tree=tmp_path / 'changed')
      resume(prepared)

    continue_immediately(peer, ready, moved, opening=opening)

  monkeypatch.setattr(context, 'continue_after', after_prepare)
  opening = _message()
  control.handle(cast(Any, context), ROOT, opening)
  assert context.denied == []
  assert worker.requests[0].owner.tree == prepared_tree
  assert control._owners[opening.request_id]['trail_id'] == 'prepare-trail'
