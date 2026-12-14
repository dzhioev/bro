from pathlib import Path
from typing import Any, cast

import pytest

from bro.mission_types import LaunchDenied, PeerDescription, installed_types
from bro.monitor import party_member_dir, trail_pointer
from bro.workspace.paths import CONTAINER_TREE
from ride.authority_launch import LaunchPreparation
from ride.authority_test_helper import reading
from ride.bro_worker import BroFacts, Placement
from ride.launcher import read_parent
from ride.repo_attachment import repository_attachment
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace


@pytest.mark.asyncio
async def test_preparation_reads_the_parent_member_trail_and_translates_its_content(tmp_path):
  attachments = (repository_attachment(tmp_path / 'project', 'repo'),)
  workspace = Workspace.ensure('owner', attachments, Isolation.BOXED)
  member = 'member'
  records = party_member_dir(workspace.path, member)
  owner = PeerDescription(
    mission='parent',
    workspace=workspace.name,
    tree=workspace.tree,
    tree_view=CONTAINER_TREE,
    type='bro',
    expected=False,
    artifact_view=None,
    published_ports=(),
    depth=1,
    extension=BroFacts('bro', Placement('join', Isolation.BOXED), member),
  )
  prepare = LaunchPreparation(reading(), lambda _: read_parent(owner, records, member, 'initial'))
  benchmark = installed_types()['benchmark'](cast(Any, object()))
  fields = {
    'config': str(CONTAINER_TREE / 'repo' / 'config.json'),
    'project': str(CONTAINER_TREE / 'repo'),
  }
  first = await prepare.prepare(benchmark, fields, owner.mission, manual=False)
  assert first.parent is not None
  assert first.parent.attribution['trail_id'] == 'initial'
  records.mkdir(parents=True)
  trail_pointer.write(trail_pointer.session_pointer(records), 'current')
  prepared = await prepare.prepare(benchmark, fields, owner.mission, manual=False)
  assert prepared.parent is not None
  assert prepared.parent.attribution['trail_id'] == 'current'
  assert prepared.parent.member == member
  assert prepared.parent.attachments == workspace.attachments
  assert prepared.content == {
    name: str(workspace.tree / Path(path).relative_to(CONTAINER_TREE))
    for name, path in fields.items()
  }

  with pytest.raises(LaunchDenied, match='outside the tree'):
    await prepare.prepare(
      benchmark, {**fields, 'config': '/etc/config.json'}, owner.mission, manual=False
    )
