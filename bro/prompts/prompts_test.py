from pathlib import Path

import pytest

from bro.authority_view_test_helper import publish
from bro.broker.environment import BROKER_TALK
from bro.harness import get_harness
from bro.prompts import PromptLoader, get_prompt, get_prompt_path, hold_fragment, session_fragment
from bro.summon import PARTY_MEMBER_ENV, SUMMONED_ENV


def _arm_inbox(monkeypatch, directory: Path) -> None:
  from bro import inbox, watch_handlers, watches
  from bro.monitor import SESSION_DIR_ENV

  monkeypatch.setenv(SESSION_DIR_ENV, str(directory))
  watch_handlers.add(watches.Store.at(watches.watch_dir()), inbox.HANDLER_NAME)


class TestContainment:
  def test_traversal_raises(self):
    with pytest.raises(ValueError, match='escapes the prompts directory'):
      get_prompt('../AGENTS.md')

  def test_absolute_path_raises(self):
    with pytest.raises(ValueError, match='escapes the prompts directory'):
      get_prompt('/etc/passwd')

  def test_path_lookup_is_guarded_too(self):
    with pytest.raises(ValueError, match='escapes the prompts directory'):
      get_prompt_path('../AGENTS.md')

  def test_contained_dotdot_is_allowed(self):
    # containment is the invariant, not name syntax: a `..` that stays inside resolves
    assert get_prompt_path('shared/../tool_names.md') == get_prompt_path('tool_names.md')


class TestLoading:
  def test_plain_prompt_reads(self):
    assert len(get_prompt('tool_names.md')) > 0

  def test_template_requires_kwargs(self):
    with pytest.raises(ValueError, match='requires format arguments'):
      get_prompt('source_summary.prompt.template')

  def test_non_template_rejects_kwargs(self):
    with pytest.raises(ValueError, match='not a template'):
      get_prompt('tool_names.md', unexpected='x')

  def test_loader_binds_to_another_package_directory(self, tmp_path: Path):
    (tmp_path / 'one.prompt').write_text('one')
    loader = PromptLoader(tmp_path)
    assert loader.get_prompt('one.prompt') == 'one'
    with pytest.raises(ValueError, match='escapes the prompts directory'):
      loader.get_prompt('../outside.prompt')


class TestHoldFragment:
  def test_each_level_selects_its_own_file(self):
    for hold, heading in (
      ('unattended', '# Unattended session'),
      ('detached', '# Detached session'),
      ('attended', '# Attended session'),
      ('guided', '# Guided session'),
    ):
      fragment = hold_fragment(hold, harness=get_harness('claude'))
      assert fragment.startswith(heading)
      assert '{{' not in fragment

  def test_non_guided_levels_share_the_authorization_block(self):
    for hold in ('unattended', 'detached', 'attended'):
      fragment = hold_fragment(hold, harness=get_harness('claude'))
      assert 'full authorization' in fragment

  def test_guided_carries_no_authorization_block(self):
    fragment = hold_fragment('guided', harness=get_harness('claude'))
    assert 'full authorization' not in fragment

  def test_interactive_levels_share_the_interaction_policy(self):
    for hold in ('detached', 'attended', 'guided'):
      fragment = hold_fragment(hold, harness=get_harness('claude'))
      assert '# Interaction policy' in fragment

  def test_unattended_carries_no_interaction_policy(self):
    fragment = hold_fragment('unattended', harness=get_harness('claude'))
    assert '# Interaction policy' not in fragment

  def test_the_interaction_policy_treats_open_questions_per_level(self):
    report = 'final report carries every question'
    live_exchange = ('A question is asked once', 'Work one problem at a time')

    detached = hold_fragment('detached', harness=get_harness('claude'))
    assert report in detached
    for marker in live_exchange:
      assert marker not in detached

    for hold in ('attended', 'guided'):
      fragment = hold_fragment(hold, harness=get_harness('claude'))
      assert report not in fragment
      for marker in live_exchange:
        assert marker in fragment

  @pytest.mark.parametrize('hold', ['detached', 'attended'])
  def test_skipped_permission_notice_comes_from_the_harness(self, hold):
    native = hold_fragment(hold, harness=get_harness('bro'))
    claude = hold_fragment(hold, harness=get_harness('claude'))

    marker = 'claiming the user is not watching in real time'
    assert marker not in native
    assert marker in claude

  def test_unknown_hold_raises(self):
    with pytest.raises(ValueError, match='unknown hold'):
      hold_fragment('automatic', harness=get_harness('claude'))


class TestSessionFragment:
  def test_an_unsummoned_run_gets_the_hold_fragment_alone(self, monkeypatch):
    monkeypatch.delenv(SUMMONED_ENV, raising=False)
    publish(monkeypatch)
    monkeypatch.delenv(PARTY_MEMBER_ENV, raising=False)
    assert session_fragment(
      'attended', harness=get_harness('claude'), interactive=False
    ) == hold_fragment('attended', harness=get_harness('claude'))

  def test_a_party_member_is_told_the_tree_is_shared(self, monkeypatch):
    monkeypatch.setenv(PARTY_MEMBER_ENV, 'broker-CH')
    fragment = session_fragment('unattended', harness=get_harness('bro'), interactive=False)
    assert fragment.startswith('# Party member')
    assert 'shares the summoner’s working tree' in fragment

  @pytest.mark.parametrize('harness', ['bro', 'claude'])
  def test_a_summoning_run_uses_the_runtime_owned_watch(self, monkeypatch, harness):
    monkeypatch.delenv(SUMMONED_ENV, raising=False)
    publish(monkeypatch, targets=('reviewer',))
    fragment = session_fragment('attended', harness=get_harness(harness), interactive=False)
    assert fragment.startswith('# Summoning session')
    assert 'session keeps a session watch' in fragment
    assert 'end the turn' in fragment
    assert 'watch-next' not in fragment
    assert '{{' not in fragment
    assert fragment.endswith(hold_fragment('attended', harness=get_harness(harness)))

  @pytest.mark.parametrize('hold', ['attended', 'unattended'])
  def test_an_armed_inbox_follows_the_summoners_contract_and_takes_its_childrens_lines(
    self, monkeypatch, tmp_path, hold
  ):
    monkeypatch.delenv(SUMMONED_ENV, raising=False)
    publish(monkeypatch, targets=('reviewer',))
    _arm_inbox(monkeypatch, tmp_path)
    fragment = session_fragment(hold, harness=get_harness('claude'), interactive=True)
    assert fragment.index('# Summoning session') < fragment.index('# Inbox')
    assert fragment.index('# Inbox') < fragment.index('# Interactive turn end')
    assert 'opens with `inbox (N)` belongs to the inbox' in fragment
    assert 'on_behalf=true' in fragment
    assert '{{' not in fragment

  def test_a_summoner_without_an_armed_inbox_answers_its_children_itself(
    self, monkeypatch, tmp_path
  ):
    from bro.monitor import SESSION_DIR_ENV

    monkeypatch.delenv(SUMMONED_ENV, raising=False)
    monkeypatch.setenv(SESSION_DIR_ENV, str(tmp_path))
    publish(monkeypatch, targets=('reviewer',))
    fragment = session_fragment('attended', harness=get_harness('claude'), interactive=True)
    assert '# Inbox' not in fragment
    assert 'inbox (N)' not in fragment

  @pytest.mark.parametrize('harness', ['bro', 'claude'])
  def test_a_summoned_run_has_one_turn_end_contract(self, monkeypatch, harness):
    monkeypatch.setenv(SUMMONED_ENV, '1')
    fragment = session_fragment(
      'unattended', harness=get_harness(harness), interactive=False, talk=('worker.say',)
    )
    assert fragment.count('# One-shot turn end') == 1
    assert 'watch-next' not in fragment

  def test_a_summoning_summoned_run_carries_both_contracts_in_order(self, monkeypatch):
    monkeypatch.setenv(SUMMONED_ENV, '1')
    monkeypatch.setenv(BROKER_TALK, 'worker.say')
    publish(monkeypatch, targets=('reviewer',))
    fragment = session_fragment(
      'attended', harness=get_harness('claude'), interactive=True, talk=('worker.say',)
    )
    assert fragment.index('# Summoning session') < fragment.index('# Summoned session')
    assert fragment.count('# Interactive turn end') == 1
    assert '# One-shot turn end' not in fragment
    assert 'ends the run' not in fragment

  def test_a_summoned_run_carries_the_delivery_contract_at_every_hold(self, monkeypatch):
    monkeypatch.setenv(SUMMONED_ENV, '1')
    for hold in ('unattended', 'detached', 'attended', 'guided'):
      fragment = session_fragment(
        hold, harness=get_harness('claude'), interactive=False, talk=('worker.say',)
      )
      assert fragment.startswith('# Summoned session')
      assert '{{' not in fragment

  def test_the_hold_fragment_stays_the_suffix(self, monkeypatch):
    # the resumed-hold swap in `harnesses/native/harness/bro/native/fork.py` replaces it there
    monkeypatch.setenv(SUMMONED_ENV, '1')
    fragment = session_fragment(
      'guided', harness=get_harness('claude'), interactive=True, talk=('worker.say',)
    )
    assert fragment.endswith(hold_fragment('guided', harness=get_harness('claude')))

  @pytest.mark.parametrize('harness', ['bro', 'claude'])
  def test_a_speaking_summoner_reaches_the_child_through_the_session_watch(
    self, monkeypatch, harness
  ):
    monkeypatch.setenv(SUMMONED_ENV, '1')
    fragment = session_fragment(
      'attended', harness=get_harness(harness), interactive=False, talk=('owner.say', 'worker.say')
    )
    assert 'session keeps a session watch' in fragment
    assert 'arrive as notifications' in fragment

  @pytest.mark.parametrize('harness', ['bro', 'claude'])
  def test_a_questioning_child_asks_once_and_waits_on_the_session_watch(self, monkeypatch, harness):
    monkeypatch.setenv(SUMMONED_ENV, '1')
    fragment = session_fragment(
      'unattended',
      harness=get_harness(harness),
      interactive=False,
      talk=('worker.say', 'worker.question'),
    )
    assert 'call `bro::quest_ask` on `self`' in fragment
    assert 'reply arrives through the session watch' in fragment
    assert 'wait`' not in fragment

  def test_a_silent_child_is_told_to_raise_instead_of_asking(self, monkeypatch):
    monkeypatch.setenv(SUMMONED_ENV, '1')
    fragment = session_fragment(
      'unattended', harness=get_harness('bro'), interactive=False, talk=()
    )
    assert 'quest does not permit' in fragment

  def test_a_summoned_contract_requires_the_talk_fact(self, monkeypatch):
    monkeypatch.setenv(SUMMONED_ENV, '1')
    with pytest.raises(ValueError, match='unknown variable #talk'):
      session_fragment('attended', harness=get_harness('claude'), interactive=False)


def test_the_session_texts_cast_no_spell(monkeypatch):
  # every bro renders them, and only the concrete-Bro family carries spells
  talks = ((), ('owner.say', 'worker.say'), ('owner.question',), ('worker.say', 'worker.question'))
  for summoning, summoned in ((True, False), (False, True), (True, True)):
    if summoning:
      publish(monkeypatch, targets=('reviewer',))
    else:
      publish(monkeypatch)
    if summoned:
      monkeypatch.setenv(SUMMONED_ENV, '1')
    else:
      monkeypatch.delenv(SUMMONED_ENV, raising=False)
    for harness in ('claude', 'bro'):
      for talk in talks:
        fragment = session_fragment(
          'unattended', harness=get_harness(harness), interactive=False, talk=talk
        )
        assert '[[' not in fragment, (summoning, summoned, harness, talk)


@pytest.mark.parametrize('harness', ['bro', 'claude'])
@pytest.mark.parametrize('summoned', [False, True])
@pytest.mark.parametrize('interactive', [False, True])
def test_deferred_contract_renders_at_start_and_is_consumed_once(
  monkeypatch, tmp_path, harness, summoned, interactive
):
  from bro.monitor import SESSION_DIR_ENV
  from bro.prompts import save_deferred_contract, take_deferred_contract

  publish(monkeypatch)
  monkeypatch.setenv(SESSION_DIR_ENV, str(tmp_path))
  if summoned:
    monkeypatch.setenv(SUMMONED_ENV, '1')
  else:
    monkeypatch.delenv(SUMMONED_ENV, raising=False)
  save_deferred_contract(harness=get_harness(harness), hold='attended', interactive=interactive)
  publish(monkeypatch, targets=('bro',))
  contract = take_deferred_contract()
  assert contract is not None and '# Summoning session' in contract
  assert 'bro::quest_watch' not in contract
  assert ('# One-shot turn end' in contract) is (not summoned and not interactive)
  assert ('# Interactive turn end' in contract) is (not summoned and interactive)
  assert '{{' not in contract
  assert take_deferred_contract() is None


def test_a_deferred_contract_carries_the_armed_inbox(monkeypatch, tmp_path):
  from bro.prompts import save_deferred_contract, take_deferred_contract

  publish(monkeypatch)
  monkeypatch.delenv(SUMMONED_ENV, raising=False)
  _arm_inbox(monkeypatch, tmp_path)
  save_deferred_contract(harness=get_harness('claude'), hold='attended', interactive=True)
  contract = take_deferred_contract()
  assert contract is not None
  assert contract.index('# Summoning session') < contract.index('# Inbox')
  assert '{{' not in contract


def test_initial_summoner_names_the_mounted_watch_tool_and_saves_no_contract(monkeypatch, tmp_path):
  from bro.monitor import SESSION_DIR_ENV
  from bro.prompts import save_deferred_contract, take_deferred_contract

  monkeypatch.setenv(SESSION_DIR_ENV, str(tmp_path))
  publish(monkeypatch, targets=('bro',))
  save_deferred_contract(harness=get_harness('bro'), hold='unattended', interactive=False)
  assert take_deferred_contract() is None
  assert 'bro::quest_watch' in session_fragment(
    'unattended', harness=get_harness('bro'), interactive=False
  )
