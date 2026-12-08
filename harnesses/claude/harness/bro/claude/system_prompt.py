from collections.abc import Iterable
from pathlib import Path

import bro.prompts as prompts
from bro.claude import native_tools
from bro.mcp import Reach

_PROMPTS_DIR = Path(prompts.__file__).parent
_BASE_PROMPT_DIRECTORIES = ['shared']
_BASE_PROMPT_FILES = ['tool_names.md']
_APPEND_PROMPT_PREAMBLE = (
  'Where the instructions below conflict with Claude Code’s default instructions above, '
  'the instructions below govern; '
  'this does not override refusals of harmful work or any procedure or platform gate, '
  'including required approvals, credentials, and permissions.'
)


def _load_base_prompts() -> str:
  parts = []
  for directory_name in _BASE_PROMPT_DIRECTORIES:
    for path in sorted((_PROMPTS_DIR / directory_name).glob('*')):
      if path.is_file():
        parts.append(path.read_text().strip())
  for name in _BASE_PROMPT_FILES:
    path = _PROMPTS_DIR / name
    if path.is_file():
      parts.append(path.read_text().strip())
  return '\n\n'.join(parts)


def _tool_list(names: Iterable[str]) -> str:
  return ', '.join(f'`{name}`' for name in names)


def _native_tool_fragment(reach: Reach) -> str:
  allowed = native_tools.allowlist(reach)
  withheld = native_tools.known_withheld(allowed)
  gated = native_tools.gated(reach)
  lines = [
    '## Claude Code native tools in this session',
    '',
    'When Claude Code’s default instructions or tool descriptions recommend a native tool '
    'this session withholds or restricts, follow these session-specific instructions instead.',
    f'Available native tools: {_tool_list(allowed)}.',
  ]
  if withheld:
    lines.append(f'All other native tools are withheld, including {_tool_list(withheld)}.')
  else:
    lines.append('All other native tools are withheld.')
  if native_tools.GATED_READ in gated:
    lines.append(
      f'`{native_tools.GATED_READ}` opens only Claude Code’s saved command output and tool '
      'results, not workspace files.'
    )
    if native_tools.BASH in allowed:
      lines.append(
        f'Use `{native_tools.BASH}` to read, search, or edit workspace files '
        'with the commands your session permits.'
      )
  if reach.brash is not None and native_tools.MONITOR not in allowed:
    lines.append(
      f'To wait for a condition or follow command output, use `bro::watch` instead of '
      f'`{native_tools.MONITOR}`. End your turn to wait for the watch to wake the session.'
    )
  return '\n'.join(lines)


def session_append_prompt(
  hold: str, bro_name: str, *, interactive: bool, reach: Reach | None
) -> str:
  """the --append-system-prompt text, with native tool guidance where a reach
  governs the native tools.

  base prompts plus the session bro's own persona prompts and spell
  instructions (`bro_name`, the `--bro` bro) — so a ride-session carries the
  bro's policies even though it runs the Claude Code harness. the assembled text renders
  once with this surface's facts: the claude harness, the session's `hold`, and
  the session environment's credentials (this composes in the session's own
  process — in-container for container sessions — so the store is the scoped
  one, and the summoned mark is this session's own). the session fragments
  follow, rendered through `bro.prompts.session_fragment`.
  """
  # Keep the bro class graph out of this leaf module's import closure.
  import bro.mcp as mcp
  from bro import prompts, summon
  from bro.base import credentials
  from bro.claude.harness import CLAUDE
  from bro.registry import create_bro

  bro = create_bro(bro_name)
  parts = [_APPEND_PROMPT_PREAMBLE, _load_base_prompts(), bro.persona]
  spell_instructions = bro.spell_instructions()
  if len(spell_instructions) > 0:
    parts.append(spell_instructions)
  if reach is not None:
    parts.append(_native_tool_fragment(reach))
  rendered = mcp.render_text(
    '\n\n'.join(parts),
    harness=CLAUDE,
    creds=credentials.known_names(),
    may_summon=summon.effective_may_summon(),
    hold=hold,
    extra=bro.vocabulary(),
  )
  fragment = prompts.session_fragment(
    hold,
    harness=CLAUDE,
    interactive=interactive,
    creds=credentials.known_names(),
    talk=summon.talk(),
  )
  return f'{rendered}\n\n{fragment}'
