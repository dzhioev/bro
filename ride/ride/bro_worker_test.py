from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import cast
from unittest.mock import MagicMock

import pytest

import ride.bro_worker as bro_worker
from bro.authority.patterns import Descriptor
from bro.authority.records import dump_request
from bro.authority.rules import Mission, Prepared
from bro.bro import BaseBro
from bro.broker.brotocol import request
from bro.mission_types import Expect, LaunchDenied, PeerDescription
from bro.workspace.paths import CONTAINER_ARTIFACTS_ROOT
from ride.authority_launch import LaunchPreparation
from ride.authority_test_helper import mission, reading
from ride.bro_worker import BroFacts, BroType, Placement, Session, SummonLaunchSpec
from ride.launch_control import LaunchControl
from ride.launcher import read_parent
from ride.peer_facts import WorkerFacts
from ride.repo_attachment import repo, repository_attachment
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace


@pytest.fixture(autouse=True)
def installed_dev(register_test_bros):
  class Dev(BaseBro):
    name = 'dev'

  class Reader(BaseBro):
    name = 'reader'
    attachable = False

  register_test_bros(Dev, Reader)


@pytest.fixture(autouse=True)
def owner_workspace():
  Workspace.ensure('ws', (), Isolation.BOXED)


class Peers:
  def __init__(self, allowance):
    self.allowance = allowance

  def for_mission(self, mission):
    return WorkerFacts('bro', 'ws', allowance=self.allowance)

  def attribution_for_mission(self, journal, mission):
    return {'workspace': 'ws', 'type': 'bro', 'bro': 'bro-dev', 'trail_id': 'trail'}


class Host:
  def __init__(self, source=None):
    self.reading = source or reading(config={'defaults': {'summon-depth': 2}})
    self.ride = 'ws'
    self.peers = Peers(self.reading.root_allowance('bro-dev'))
    self.journal = MagicMock()
    self.session_env = {'ONE': '1'}
    self.artifacts = MagicMock()


def _prepare(worker, request):
  workspace = Workspace.open(request.owner.workspace)
  parent = read_parent(request.owner, workspace.path, None, 'trail')
  record = request.record
  options = Descriptor('bro', {}) if not isinstance(record, Mission) else record.descriptor
  return worker.prepare_session(request, prepared=options, parent=parent)


def _owner(tmp_path: Path, *, type='bro', grant=('@dev',), revoke=(), source=None, workspace='ws'):
  return PeerDescription(
    mission='root',
    workspace=workspace,
    tree=tmp_path,
    tree_view=tmp_path,
    type=type,
    mission_record=mission(grant=grant, revoke=revoke, source=source),
    expected=False,
    artifact_view=PurePosixPath(CONTAINER_ARTIFACTS_ROOT),
    published_ports=(),
    depth=0,
    extension=BroFacts('bro-dev') if type == 'bro' else None,
  )


def _request(tmp_path, *, host=None, owner=None, **args):
  host = host or Host()
  control = LaunchControl(
    ride='ws',
    types={'bro': BroType(host)},
    peers=host.peers,
    journal=host.journal,
    audit_file=tmp_path / 'audit.jsonl',
    runtime_reference='/runtime',
    session_env={},
    workers=MagicMock(),
    share_artifacts=MagicMock(),
    installation=host.reading.installation,
    launcher=LaunchPreparation(host.reading),
  )
  message = request('launch', {'type': 'bro', 'target': 'dev', 'prompt': 'work', **args})
  owner = owner or _owner(tmp_path, source=host.reading)
  worker, share, manual = control._launch_fields(message)
  try:
    prepared = control._launcher.summon(
      type(worker),
      {key: value for key, value in message.args.items() if key != 'type'},
      manual=manual,
    )
    admitted = control._check_summon(message, owner, worker, share, prepared)
  except ValueError as error:
    raise LaunchDenied(str(error)) from error
  if isinstance(admitted.record, Mission):
    return replace(admitted, record=replace(admitted.record, reading=host.reading))
  return admitted


def test_owned_uninstalled_summon_default_refuses_the_reading(monkeypatch):
  with pytest.raises(ValueError, match='summon-harness.*not-installed'):
    reading(config={'defaults': {'summon-harness': 'not-installed'}})


def test_talk_widens_the_bro_default(tmp_path):
  worker = BroType(Host())
  assert worker.talk(_request(tmp_path, talk=['owner.say'])) == frozenset(
    {'worker.say', 'owner.say'}
  )


def test_spawn_launch_carries_the_authorized_child(tmp_path):
  host = Host()
  admitted = _request(
    tmp_path,
    host=host,
    hold='guided',
    **{'pass': ['github+work']},
    owner=_owner(tmp_path, grant=('@dev', 'bro.cred=github+work'), source=host.reading),
    share=['sha256:' + 'a' * 64 + '/report.md'],
  )
  run = _prepare(BroType(host), admitted)
  assert isinstance(run, Session)
  assert run.extension == BroFacts(bro='dev', placement=Placement('start', Isolation.BOXED))
  launch = cast(SummonLaunchSpec, run.launch)
  assert launch.record is admitted.record
  assert launch.record.descriptor.values['cred.github'] == 'work'
  assert launch.target == 'dev'
  assert launch.parent == 'ws'
  assert launch.parent_tree == tmp_path
  assert launch.hold == 'guided'
  assert launch.share == ('sha256:' + 'a' * 64 + '/report.md',)
  assert launch.summoner == {'trail_id': 'trail'}
  assert launch.env == {'ONE': '1'}


def _attached_owner(tmp_path, host, *, grant):
  attachments = (repository_attachment(tmp_path / 'project', 'attached'),)
  Workspace.ensure('attached', attachments, Isolation.BOXED)
  return _owner(tmp_path, grant=grant, source=host.reading, workspace='attached')


def test_manual_launch_returns_the_type_owned_pending_extension(tmp_path):
  host = Host()
  owner = _attached_owner(tmp_path, host, grant=('@dev', 'bro.cred=github+work'))
  admitted = _request(
    tmp_path, host=host, manual=True, into='feature', **{'pass': ['github+work']}, owner=owner
  )
  run = _prepare(BroType(host), admitted)
  assert isinstance(run, Expect)
  assert isinstance(admitted.record, Prepared)
  assert run.pending == {
    'target': 'dev',
    'prompt': 'work',
    'request': dump_request(admitted.record.request, Descriptor('bro', {})),
    'root': 'ws',
    'summoner': {'trail_id': 'trail'},
    'attachments': [attachment.dump() for attachment in Workspace.open('attached').attachments],
    'into': 'feature',
  }
  assert cast(BroFacts, run.extension).placement == Placement('start', None)


def test_a_child_inherits_its_summoners_attachment_rather_than_the_roots(tmp_path):
  host = Host()
  run = _prepare(BroType(host), _request(tmp_path, host=host))
  assert isinstance(run, Session)
  assert cast(SummonLaunchSpec, run.launch).attachment is None
  with pytest.raises(ValueError, match='into requires an attachment'):
    _prepare(BroType(host), _request(tmp_path, host=host, into='feature'))


def test_a_started_child_of_an_unattachable_bro_starts_detached(tmp_path, monkeypatch):
  host = Host()
  owner = _attached_owner(tmp_path, host, grant=('@reader', '@dev'))
  inherit = MagicMock(wraps=repo.inherit)
  monkeypatch.setattr(repo, 'inherit', inherit)
  run = _prepare(BroType(host), _request(tmp_path, host=host, target='reader', owner=owner))
  assert isinstance(run, Session)
  assert cast(SummonLaunchSpec, run.launch).attachment is None
  inherit.assert_not_called()
  run = _prepare(BroType(host), _request(tmp_path, host=host, owner=owner))
  assert isinstance(run, Session)
  assert cast(SummonLaunchSpec, run.launch).attachment is not None


def test_into_is_refused_for_a_started_child_of_an_unattachable_bro(tmp_path):
  host = Host()
  owner = _attached_owner(tmp_path, host, grant=('@reader',))
  admitted = _request(tmp_path, host=host, target='reader', into='feature', owner=owner)
  with pytest.raises(ValueError, match='bro.into: reader is not attachable'):
    _prepare(BroType(host), admitted)


def test_a_manual_prepare_leaves_the_attachable_decision_to_its_commit(tmp_path):
  host = Host()
  owner = _attached_owner(tmp_path, host, grant=('@reader',))
  admitted = _request(
    tmp_path, host=host, target='reader', manual=True, into='feature', owner=owner
  )
  run = _prepare(BroType(host), admitted)
  assert isinstance(run, Expect)
  assert run.pending['attachments'] != []
  assert run.pending['into'] == 'feature'


@pytest.mark.parametrize(
  ('args', 'message'),
  [
    ({'target': ''}, 'bro.target'),
    ({'prompt': ''}, 'non-empty string'),
    ({'unknown': True}, 'unknown bro fields'),
    ({'placement': 'merge'}, 'bro.placement'),
    ({'grant': [None]}, 'list of entries'),
    ({'step': -1, 'call_id': 'call'}, 'non-negative int'),
    ({'step': True, 'call_id': 'call'}, 'non-negative int'),
    ({'step': 0, 'call_id': ''}, 'non-empty text'),
    ({'step': 0}, 'must be supplied together'),
    ({'call_id': 'call'}, 'must be supplied together'),
    ({'into': ''}, 'non-empty git ref'),
  ],
)
def test_malformed_bro_arguments_are_denied(tmp_path, args, message):
  with pytest.raises(LaunchDenied, match=message):
    _prepare(BroType(Host()), _request(tmp_path, **args))


def test_owner_of_another_type_may_summon_with_authority(tmp_path):
  run = _prepare(BroType(Host()), _request(tmp_path, owner=_owner(tmp_path, type='test')))
  assert isinstance(run, Session)


def test_allowance_is_enforced_at_the_host_boundary(tmp_path):
  host = Host(reading(config={'defaults': {'summon-depth': 0}}))
  with pytest.raises(LaunchDenied, match='summon allowance.*allowance 0'):
    _request(tmp_path, host=host)


def test_target_requires_use_authority(tmp_path):
  with pytest.raises(LaunchDenied, match='use rule: @dev'):
    _request(tmp_path, owner=_owner(tmp_path, grant=()))


def test_unmarked_placement_defaults_to_boxed_without_using_authority(tmp_path):
  with pytest.raises(LaunchDenied, match='use rule: bro.placement=boxed'):
    _request(
      tmp_path,
      owner=_owner(
        tmp_path, grant=('@dev', 'bro.placement=unboxed'), revoke=('bro.placement=boxed',)
      ),
    )


def test_join_needs_use_authority_and_inherits_isolation(tmp_path):
  with pytest.raises(LaunchDenied, match='use rule: bro.placement=join'):
    _request(tmp_path, placement='join')
  admitted = _request(
    tmp_path, placement='join', owner=_owner(tmp_path, grant=('@dev', 'bro.placement=join'))
  )
  run = _prepare(BroType(Host()), admitted)
  assert cast(BroFacts, run.extension).placement == Placement('join', None)
  assert cast(SummonLaunchSpec, cast(Session, run).launch).isolation is None


def test_explicit_unboxed_placement_needs_use_authority(tmp_path):
  with pytest.raises(LaunchDenied, match='use rule: bro.placement=unboxed'):
    _request(tmp_path, placement='unboxed')


def test_gifts_require_give_authority(tmp_path):
  with pytest.raises(LaunchDenied, match='gift rule'):
    _request(tmp_path, grant=['@reviewer'])


def test_redundant_covered_grant_is_accepted(tmp_path):
  run = _prepare(
    BroType(Host()),
    _request(tmp_path, grant=['@reviewer'], owner=_owner(tmp_path, grant=('@dev', '@reviewer'))),
  )
  assert isinstance(run, Session)


def test_admitted_record_controls_lowering_not_the_starters_authority(tmp_path):
  admitted = _request(tmp_path)
  admitted = replace(admitted, owner=_owner(tmp_path, grant=(), revoke=('bro',)))
  assert isinstance(_prepare(BroType(Host()), admitted), Session)


def test_pass_option_is_checked_before_credential_presence(tmp_path):
  with pytest.raises(LaunchDenied, match=r'use rule: bro.cred=github\+absent'):
    _request(tmp_path, **{'pass': ['github+absent']})


@pytest.mark.parametrize(
  ('field', 'kind', 'option'), [('grant', 'github', 'add'), ('revoke', 'openai', 'drop')]
)
def test_credential_kind_overrides_reach_the_child_descriptor(tmp_path, field, kind, option):
  admitted = _request(
    tmp_path, **{field: [kind]}, owner=_owner(tmp_path, grant=('@dev', 'bro.cred=github+'))
  )
  assert isinstance(admitted.record, Mission)
  assert kind in admitted.record.descriptor.values[option]


def test_a_gift_of_an_absent_instance_is_admitted_without_reading_its_material(tmp_path):
  admitted = _request(
    tmp_path,
    grant=['bro.cred=github+absent'],
    owner=_owner(tmp_path, grant=('@dev', 'bro.cred=github+absent')),
  )
  assert isinstance(_prepare(BroType(Host()), admitted), Session)


def test_harness_and_llm_choices_do_not_answer_to_the_summoners_credentials(tmp_path):
  admitted = _request(tmp_path, harness='claude', llm='anthropic:claude-opus-5')
  launch = cast(SummonLaunchSpec, cast(Session, _prepare(BroType(Host()), admitted)).launch)
  assert launch.harness == 'claude'
  assert launch.record.descriptor.values['provider'] == 'anthropic'


def test_an_incompatible_harness_and_llm_are_denied_before_acceptance(tmp_path):
  with pytest.raises(LaunchDenied, match="the claude harness cannot run provider 'openai'"):
    _request(tmp_path, harness='claude', llm='openai:gpt-6.1-sol')


def _host_recipes(recipe):
  source = reading(config={'homes': {'test-home': {'bros': {'dev': {'llm': {'bro': recipe}}}}}})
  return Host(source)


def test_a_spawned_summon_refuses_a_configured_provider_its_harness_cannot_run(tmp_path):
  host = _host_recipes('anthropic:claude-opus-5-5,effort=high,fast_mode=true')
  with pytest.raises(LaunchDenied, match='cannot run provider'):
    _request(tmp_path, host=host)


def test_a_spawned_summon_runs_its_configured_recipe(tmp_path):
  host = _host_recipes('openai:gpt-5.6-terra')
  assert isinstance(_prepare(BroType(host), _request(tmp_path, host=host)), Session)


def test_a_manual_summon_leaves_the_recipe_to_the_operators_launch(tmp_path):
  host = _host_recipes('anthropic:claude-opus-5-5,effort=high,fast_mode=true')
  assert isinstance(_prepare(BroType(host), _request(tmp_path, host=host, manual=True)), Expect)


def test_bro_facts_view_is_the_isolation_and_member_the_options_do_not_carry(tmp_path):
  run = _prepare(BroType(Host()), _request(tmp_path))
  assert run.extension is not None
  assert run.extension.view() == {'isolation': 'boxed', 'member': None}
  joined = BroFacts('dev', Placement('join', Isolation.UNBOXED), member='broker-CH')
  assert joined.view() == {'isolation': 'unboxed', 'member': 'broker-CH'}


def test_a_bro_launch_requires_an_admitted_record(tmp_path):
  admitted = replace(_request(tmp_path), record=None)
  with pytest.raises(ValueError, match='requires an admitted record'):
    _prepare(BroType(Host()), admitted)


def test_spawn_records_are_missions(tmp_path):
  assert isinstance(_request(tmp_path).record, Mission)


def test_manual_preparation_publishes_the_bro_default_talk(tmp_path):
  from bro.summon import DEFAULT_TALK

  host = Host()
  request = _request(tmp_path, host=host, manual=True)
  assert BroType(host).talk(request) == DEFAULT_TALK


@pytest.mark.parametrize('passthrough', [False, True])
def test_summon_admission_and_join_command_forward_passthrough(tmp_path, passthrough):
  text = 'openai:gpt-7' + ('+passthrough' if passthrough else '') + ',reasoning_effort=high'
  if not passthrough:
    with pytest.raises(LaunchDenied, match='gpt-7.*passthrough'):
      _request(tmp_path, llm=text)
    return
  host = Host()
  admitted = _request(tmp_path, host=host, llm=text)
  launch = cast(SummonLaunchSpec, cast(Session, _prepare(BroType(host), admitted)).launch)
  spec = bro_worker._child_session_spec(launch, 'child', None)
  assert spec.recipe.passthrough
  assert spec.recipe.model == 'gpt-7'
  command = bro_worker._joined_ride_command(launch)
  assert '--llm ' + text in command
  assert '--model' not in command and '--passthrough' not in command
