import re

import pytest

import bro.brog.mcp as brog_mcp
from bro.base.text_window import BYTE_LIMIT
from bro.bro import BaseBro
from bro.dev import references
from bro.mcp import Mount
from bros.eyebro import Eyebro, spells


@pytest.mark.asyncio
async def test_reviewer_serves_review_spells_but_no_author_procedures():
  servers = Eyebro().assemble(harness='claude', hold='attended')
  server = next(server for server in servers if server.namespace == 'spell')
  assert {tool.name for tool in await server.list_tools()} == {
    'ask',
    'proxy',
    'watch',
    'review-diff',
    'review',
  }


def test_claude_surface_selects_the_reference_tools():
  assert {server.namespace for server in Eyebro().assemble(harness='claude', hold='attended')} == {
    'dev-style-source',
    'man-source',
    'bro',
    'spell',
  }


@pytest.mark.asyncio
async def test_manual_carries_every_development_guide():
  servers = Eyebro().assemble(harness='claude', hold='attended')
  manual = next(server for server in servers if server.namespace == 'man-source')
  [read] = await manual.list_tools()
  topics = read.parameters['properties']['topic']['enum']
  assert {guide.name for guide in references.guides} <= set(topics)


@pytest.mark.parametrize('kind', ['github', 'brog'])
def test_feature_credentials_are_best_effort(kind):
  bro = Eyebro()
  assert kind in bro.optional_secrets(harness='claude')
  assert kind not in bro.needed_secrets(harness='claude')


@pytest.mark.asyncio
async def test_tracker_is_served_read_only_where_it_resolves(monkeypatch):
  monkeypatch.setattr(
    'bro.base.credentials.get_json',
    lambda name: {'backend': 'github', 'token': 't', 'repo': 'owner/repository'},
  )
  monkeypatch.setattr('bro.base.credentials.available', lambda name: False)
  servers = Eyebro().assemble(harness='claude', hold='attended')
  assert 'brog' not in {server.namespace for server in servers}

  monkeypatch.setattr('bro.base.credentials.available', lambda name: name == 'brog')
  bro = Eyebro()
  servers = bro.assemble(harness='claude', hold='attended')
  tracker = next(server for server in servers if server.namespace == 'brog')
  served = {tool.name for tool in await tracker.list_tools()}
  [declared] = brog_mcp.read_only.reach_entries
  assert isinstance(declared, Mount)
  assert served == set(declared.tool_names)

  body = bro.get_spell_body('review-diff', harness='claude', hold='attended')
  referenced = set(re.findall(r'brog::(\w+)', body))
  assert referenced
  assert referenced <= served


@pytest.mark.parametrize('tracker', [True, False])
def test_review_diff_reads_the_task_only_where_a_tracker_resolves(monkeypatch, tracker):
  monkeypatch.setattr('bro.base.credentials.available', lambda name: tracker and name == 'brog')
  body = Eyebro().get_spell_body('review-diff', harness='claude', hold='unattended')
  assert ('`brog::read_comments`' in body) == tracker
  assert ('no `brog` credential is in scope' in body) != tracker


_CHANNEL_MARKERS = {
  'github': '## 2. Arm replay, then reconcile',
  'talk': '### Pushed review branch',
  'local': '### Local delivery, without a remote',
}


@pytest.mark.parametrize('channel', _CHANNEL_MARKERS)
@pytest.mark.parametrize('harness', ['bro', 'claude'])
@pytest.mark.parametrize('github', [True, False])
def test_review_selects_only_its_channel_within_one_window(monkeypatch, channel, harness, github):
  monkeypatch.setattr('bro.base.credentials.available', lambda name: github and name == 'github')
  body = Eyebro().get_spell_body(
    'review', harness=harness, hold='unattended', choices={'channel': channel}
  )
  marker = (
    '## Missing GitHub identity'
    if channel == 'github' and not github
    else _CHANNEL_MARKERS[channel]
  )
  assert marker in body
  for other, other_marker in _CHANNEL_MARKERS.items():
    if other != channel:
      assert other_marker not in body
  assert len(body) <= BYTE_LIMIT


@pytest.mark.parametrize(
  ('missing', 'declaration'),
  [
    ('review-diff', (spells.review,)),
    ('watch', (spells.review, spells.review_diff)),
  ],
)
def test_review_cannot_be_offered_without_the_spells_it_runs(missing, declaration):
  class Incomplete(BaseBro):
    name = 'incomplete'
    description = 'test bro'
    spells = declaration

  with pytest.raises(ValueError, match=f"requires spell '{missing}'"):
    Incomplete()
