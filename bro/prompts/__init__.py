from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
  from collections.abc import Iterable

  from bro.harness import Harness


class PromptLoader:
  """contained prompt-file loading rooted at one package directory."""

  def __init__(self, directory: Path):
    self.directory = directory.resolve()

  def _resolve(self, file_name: str) -> Path:
    path = (self.directory / file_name).resolve()
    if not path.is_relative_to(self.directory):
      raise ValueError(f'prompt name escapes the prompts directory: {file_name!r}')
    return path

  def get_prompt_path(self, file_name: str) -> Path:
    """return the contained path without reading it."""
    return self._resolve(file_name)

  def get_prompt(self, file_name: str, **kwargs) -> str:
    text = self._resolve(file_name).read_text()
    is_template = file_name.endswith('.template')
    if is_template and len(kwargs) == 0:
      raise ValueError(f'template {file_name} requires format arguments')
    if not is_template and len(kwargs) > 0:
      raise ValueError(
        f'{file_name} is not a template but got format arguments: {", ".join(kwargs)}'
      )
    if is_template:
      return text.format(**kwargs)
    return text


_loader = PromptLoader(Path(__file__).parent)
get_prompt_path = _loader.get_prompt_path
get_prompt = _loader.get_prompt

_DEFERRED_CONTRACT_FILENAME = 'summoner-contract.md'


def session_fragment(
  hold: str,
  *,
  harness: 'Harness',
  interactive: bool,
  creds: Optional['Iterable[str]'] = None,
  talk: Optional['Iterable[str]'] = None,
) -> str:
  """the per-session prompt text a launch surface appends after the composed
  prompt: the summoner's watch when this run may summon, and its inbox where
  armed, the summoned-delivery contract when it owes a summoner an answer, their
  shared turn-end contract, then the hold fragment last, where instruction
  recency is strongest.
  """
  from bro import summon

  contracts = []
  can_summon = len(summon.effective_may_summon()) > 0
  is_summoned = summon.summoned()
  if summon.party_member() is not None:
    contracts.append('member.md')
  if can_summon:
    contracts.extend(_summoner_contracts())
  if is_summoned:
    contracts.append('summoned.md')
  if can_summon or is_summoned:
    contracts.append('turn_end.md')
  parts = [
    _render_contract(
      name, harness=harness, interactive=interactive, creds=creds, talk=talk, hold=hold
    )
    for name in contracts
  ]
  parts.append(hold_fragment(hold, harness=harness, creds=creds))
  return '\n\n'.join(part for part in parts if len(part) > 0)


def hold_fragment(
  hold: str,
  *,
  harness: 'Harness',
  creds: Optional['Iterable[str]'] = None,
) -> str:
  """render the hold fragment for `hold` — the one rendering path, so the
  `{{…}}` directives in the hold text never leak unrendered. `hold.md` selects
  the per-level file on the `#hold` fact.
  """
  from bro import mcp

  return mcp.render_text(get_prompt('hold.md'), hold=hold, harness=harness, creds=creds).strip()


def _summoner_contracts() -> list[str]:
  from bro import inbox

  return ['summoner.md', 'inbox.md'] if inbox.armed_in_session() else ['summoner.md']


def _render_contract(
  name: str, *, harness: 'Harness', interactive: bool, creds=None, talk=None, hold: str
) -> str:
  from bro import inbox, mcp, summon
  from bro.base.condition import SetVariable

  mounted = frozenset({'quest_watch'}) if summon.effective_may_summon() else frozenset()
  return mcp.render_text(
    get_prompt(name),
    harness=harness,
    creds=creds,
    talk=talk,
    hold=hold,
    extra={
      'interactive': interactive,
      'tools': SetVariable(mounted, universe=frozenset({'quest_watch'})),
      'inbox': inbox.armed_in_session(),
    },
  ).strip()


def save_deferred_contract(*, harness: 'Harness', hold: str, interactive: bool) -> None:
  from bro import summon
  from bro.monitor import session_dir

  directory = session_dir()
  if directory is None:
    raise RuntimeError('a deferred contract needs a session directory')
  path = directory / _DEFERRED_CONTRACT_FILENAME
  path.unlink(missing_ok=True)
  if summon.effective_may_summon():
    return
  names = _summoner_contracts()
  if not summon.summoned():
    names.append('turn_end.md')
  path.write_text(
    '\n\n'.join(
      _render_contract(
        name, harness=harness, interactive=interactive, hold=hold, talk=summon.talk()
      )
      for name in names
    )
  )


def take_deferred_contract() -> str | None:
  from bro.monitor import session_dir

  directory = session_dir()
  if directory is None:
    return None
  path = directory / _DEFERRED_CONTRACT_FILENAME
  if not path.exists():
    return None
  text = path.read_text()
  path.unlink()
  return text
