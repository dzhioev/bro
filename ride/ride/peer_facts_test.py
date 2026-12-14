from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import cast

import pytest

from bro.authority.records import dump_values
from bro.broker.dispatcher import Dispatcher
from bro.broker.journal import Journal
from bro.mission_types import UnattributablePeer
from bro.workspace.paths import CONTAINER_TREE
from ride.authority_test_helper import mission
from ride.bro_worker import BroFacts, Placement
from ride.launch_reports import WorkerStarted
from ride.peer_facts import PeerFacts, WorkerFacts
from ride.workspace.metadata import Isolation


@pytest.fixture
def facts(tmp_path):
  table = PeerFacts(WorkerFacts('bro', None, record=mission(grant=('@dev',))))
  journal = Journal()
  table.bind_journal(journal)
  journal.subscribe(table.observe_journal)
  root = journal.open('root', 'root', None, None, {}, type='bro')
  journal.bind(root, 'root-channel')
  context = SimpleNamespace(workers={'root-channel': root.mission_id}, journal=journal)
  table.started('root', WorkerStarted('ws', Isolation.BOXED, tmp_path / 'tree', tmp_path))
  return table, cast(Dispatcher, context)


def _undertake(table, context, mission, type='bro', parent='root', **facts):
  table.add(mission, WorkerFacts(type, None, **facts))
  record = context.journal.open(mission, 'launch', parent, 'root-channel', {}, type=type)
  context.journal.bind(record, mission)
  context.workers[mission] = mission


@pytest.mark.parametrize('isolation', list(Isolation))
def test_started_report_supplies_the_peer_location_without_opening_a_workspace(
  facts, tmp_path, isolation
):
  table, context = facts
  _undertake(table, context, 'joined', extension=BroFacts('dev', Placement('join', None)))
  with pytest.raises(UnattributablePeer, match='to a workspace'):
    table.resolve(context, 'joined')

  report = WorkerStarted(
    'ws',
    isolation,
    tmp_path / 'tree',
    tmp_path / 'records',
    member='member',
    artifact_view=PurePosixPath('/view'),
    published_ports=((1234, 8888),),
  )
  table.started('joined', report)

  description = table.resolve(context, 'joined')
  assert description.workspace == report.workspace
  assert description.tree == report.tree
  assert description.tree_view == (CONTAINER_TREE if isolation is Isolation.BOXED else report.tree)
  assert table.records_directory('joined') == report.records
  assert description.artifact_view == report.artifact_view
  assert description.published_ports == report.published_ports
  assert description.extension == BroFacts(
    'dev', Placement('join', isolation), member=report.member
  )
  assert description.depth == 1


def test_unknown_peers_and_missions_without_facts_are_unattributable(facts):
  table, context = facts
  with pytest.raises(UnattributablePeer, match='undertaken mission'):
    table.resolve(context, 'unknown')
  context.workers['unknown'] = 'mission'
  with pytest.raises(UnattributablePeer, match='to facts'):
    table.resolve(context, 'unknown')


def test_artifact_ancestors_survive_the_parent_peer_disconnect(facts, tmp_path):
  table, context = facts
  _undertake(table, context, 'child')
  _undertake(table, context, 'grandchild', parent='child')
  table.started('child', WorkerStarted('child-ws', Isolation.BOXED, tmp_path, tmp_path))
  table.started('grandchild', WorkerStarted('grandchild-ws', Isolation.BOXED, tmp_path, tmp_path))
  del context.workers['child']

  assert table.resolve(context, 'grandchild').depth == 2
  assert table.ancestors(context, 'grandchild') == ('child-ws', 'ws')


def test_listing_carries_live_authority_options_and_the_reported_workspace(facts, tmp_path):
  table, context = facts
  _undertake(table, context, 'manual', expected=True)
  _undertake(table, context, 'job', type='benchmark')
  admitted = mission(grant=('@dev',), values={'hold': 'guided'})
  table.for_mission('root').record = admitted
  table.started('manual', WorkerStarted('manual-ws', Isolation.UNBOXED, tmp_path, tmp_path))
  context.journal.end(context.journal.records['manual'], {'outcome': 'ok'})

  rows = {row['id']: row for row in table.missions()}
  assert rows['root']['options'] == dump_values(admitted.descriptor.values)
  assert rows['manual']['parent'] == 'root'
  assert rows['manual']['workspace'] == 'manual-ws'
  assert rows['manual']['state'] == 'ended'
  assert rows['job']['workspace'] is None
  assert rows['job']['type'] == 'benchmark'
