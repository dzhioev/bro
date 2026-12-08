import pytest

import bro.claude.system_prompt as ride_system_prompt
from bro.bro import BaseBro
from bro.broker.environment import BROKER_TALK
from bro.summon import SUMMONED_ENV


class TestSessionAppendPrompt:
  @pytest.mark.parametrize('hold', ['guided', 'attended', 'detached', 'unattended'])
  def test_precedence_rule_opens_the_append_prompt(self, hold):
    prompt = ride_system_prompt.session_append_prompt(hold, 'bro', interactive=False, reach=None)
    preamble, _, _ = prompt.partition('\n\n')
    assert preamble == ride_system_prompt._APPEND_PROMPT_PREAMBLE

  def test_includes_base_prompts(self):
    out = ride_system_prompt.session_append_prompt('guided', 'bro', interactive=True, reach=None)
    assert 'Interaction policy' in out
    assert 'full authorization' not in out

  def test_non_guided_holds_add_the_authorization_block(self):
    for hold in ('unattended', 'detached', 'attended'):
      assert 'full authorization' in ride_system_prompt.session_append_prompt(
        hold, 'bro', interactive=False, reach=None
      )

  def test_guided_fragment(self):
    out = ride_system_prompt.session_append_prompt('guided', 'bro', interactive=True, reach=None)
    assert '# Guided session' in out
    assert '# Attended session' not in out

  def test_each_hold_gets_its_own_fragment(self):
    for hold, heading in (
      ('unattended', '# Unattended session'),
      ('detached', '# Detached session'),
      ('attended', '# Attended session'),
    ):
      out = ride_system_prompt.session_append_prompt(hold, 'bro', interactive=False, reach=None)
      assert heading in out
      assert '# Guided session' not in out

  def test_persona_text_renders_under_the_sessions_hold(self, monkeypatch):
    class HeldBro(BaseBro):
      name = 'held'
      description = 'd'

      def __init__(self):
        super().__init__(system_prompt='{{iff #hold = unattended}}ALONE{{else}}WATCHED{{end}}')

    monkeypatch.setattr('bro.registry.create_bro', lambda name: HeldBro())
    alone = ride_system_prompt.session_append_prompt(
      'unattended', 'held', interactive=False, reach=None
    )
    watched = ride_system_prompt.session_append_prompt(
      'attended', 'held', interactive=True, reach=None
    )
    assert 'ALONE' in alone and 'WATCHED' not in alone
    assert 'WATCHED' in watched and 'ALONE' not in watched

  def test_persona_prompts_injected(self):
    out = ride_system_prompt.session_append_prompt('guided', 'dev', interactive=True, reach=None)
    assert 'You are a software developer' in out
    assert 'dev-style-source::read' in out

  def test_other_personas_carry_their_own_prompts_only(self):
    assert 'You are a software developer' not in ride_system_prompt.session_append_prompt(
      'guided', 'bro', interactive=True, reach=None
    )

  def test_persona_spells_include_cast_contract(self, monkeypatch):
    monkeypatch.setattr('bro.spells.credentials.available', lambda name: True)
    out = ride_system_prompt.session_append_prompt('guided', 'dev', interactive=True, reach=None)
    assert '## Spells' in out
    assert '[[…]]' in out
    assert '`bro::cast`' in out
    assert '`/<name>`' not in out

  def test_summoned_contract_receives_the_quest_talk(self, monkeypatch):
    monkeypatch.setenv(SUMMONED_ENV, '1')
    monkeypatch.setenv(BROKER_TALK, 'owner.say,worker.say')
    out = ride_system_prompt.session_append_prompt(
      'unattended', 'bro', interactive=False, reach=None
    )
    assert 'session keeps a session watch' in out
    assert "the summoner's notices arrive as notifications" in out


class TestSurfaceRendering:
  def test_tool_names_rendered_for_the_claude_harness(self):
    out = ride_system_prompt.session_append_prompt('guided', 'dev', interactive=True, reach=None)
    assert 'mcp__namespace__tool' in out
    assert 'call that wire name directly' not in out

  def test_no_directives_survive_rendering(self):
    out = ride_system_prompt.session_append_prompt('guided', 'dev', interactive=True, reach=None)
    assert '{{iff' not in out
