from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from bro.base import credentials, host_config, log
from bro.base.args import Parser
from ride.workspace.metadata import Isolation


def default_hold(*, solo: bool, isolation: Isolation) -> str:
  """The hold an omitted --hold resolves to."""
  return 'unattended' if solo else 'guided' if isolation is Isolation.UNBOXED else 'attended'


def isolation_from_args(args: dict) -> Isolation:
  boxed = args.pop('boxed')
  unboxed = args.pop('unboxed')
  if boxed and unboxed:
    raise ValueError('--boxed and --unboxed are mutually exclusive')
  return Isolation.UNBOXED if unboxed else Isolation.BOXED


def add_harness_flags(parser: Parser) -> None:
  """Register `--harness`."""
  parser.add_argument(
    '--harness',
    default=None,
    help='driving harness (otherwise home settings harness, then host configuration harness)',
  )


def _absolute(value: str) -> str:
  return str(Path(value).expanduser().resolve())


def add_configuration_flags(parser: Parser) -> None:
  """Register the credential store and host configuration a launch reads."""
  parser.add_argument(
    '--cred-store',
    dest='cred_store',
    type=_absolute,
    default=None,
    metavar='DIR',
    help='read credentials from the store at DIR instead of ~/.bro; refused while BRO_STORE is set',
  )
  group = parser.add_mutually_exclusive_group()
  group.add_argument(
    '--host-config',
    dest='host_config',
    type=_absolute,
    default=None,
    metavar='FILE',
    help='read the host configuration from FILE instead of ~/.bro.json',
  )
  group.add_argument(
    '--no-host-config',
    dest='no_host_config',
    action='store_true',
    help='read no host configuration: the home settings and the launch flags alone',
  )


@dataclass(frozen=True)
class Sources:
  """The credential store and host configuration a launch names; unset, `~/.bro` and `~/.bro.json`."""

  cred_store: str | None = None
  host_config: str | None = None
  no_host_config: bool = False

  def __post_init__(self) -> None:
    for flag, path in (('--cred-store', self.cred_store), ('--host-config', self.host_config)):
      if path is not None and (not isinstance(path, str) or not Path(path).is_absolute()):
        raise ValueError(f'{flag} must name an absolute path')
    if not isinstance(self.no_host_config, bool):
      raise ValueError('--no-host-config must be a boolean')
    if self.host_config is not None and self.no_host_config:
      raise ValueError('--host-config and --no-host-config are mutually exclusive')

  @classmethod
  def selected(cls) -> Sources:
    """The store and host configuration this process selected."""
    selection = host_config.SELECTION
    return cls(
      credentials.SELECTED_STORE,
      None if selection is None else selection.path,
      selection is not None and selection.path is None,
    )

  def select_store(self) -> None:
    """Make this process read the store the launch names."""
    if self.cred_store is not None:
      credentials.select_store(self.cred_store)

  def select(self) -> None:
    """Make this process read the store and host configuration the launch names."""
    self.select_store()
    if self.no_host_config:
      host_config.select(None)
    elif self.host_config is not None:
      host_config.select(self.host_config)


def add_scope_flags(parser: Parser) -> None:
  """Register launch-scope credential and launch-permission adjustments."""
  parser.add_argument(
    '--cred',
    action='append',
    default=None,
    metavar='KIND+INSTANCE',
    help='select the stored instance a held credential kind reads (repeatable)',
  )
  parser.add_argument(
    '--grant',
    action='append',
    default=None,
    metavar='NAME',
    help=('add a credential kind or authority entry to the session (repeatable)'),
  )
  parser.add_argument(
    '--revoke',
    action='append',
    default=None,
    metavar='NAME',
    help='remove a credential kind (KIND) or launch permission from the session scope (repeatable); credential instances cannot be revoked directly',
  )

  parser.add_argument(
    '--limit',
    action='append',
    default=None,
    metavar='ENTRY',
    help='cap a permission with qualified use/give clauses (repeatable)',
  )


def add_session_flags(parser: Parser, *, include_bro: bool = True) -> None:
  """Register the session flags shared by mode aliases and dive-in."""
  isolation = parser.add_mutually_exclusive_group()
  isolation.add_argument(
    '--boxed',
    action='store_true',
    help='run in a dedicated container (the default)',
  )
  isolation.add_argument(
    '--unboxed',
    action='store_true',
    help="run the workspace tree directly on the launcher's filesystem",
  )
  from bro.launch.llm_flags import add_llm_flags
  from bro.mcp import HOLDS

  parser.add_argument(
    '--hold',
    default=None,
    choices=HOLDS,
    help='how firmly the human holds the session: unattended = no human channel, detached = launched and left, '
    'attended = human watching while the work runs autonomously, guided = human drives each step. '
    'on claude, every level but guided skips permission prompts when boxed and runs auto mode when '
    'unboxed. '
    'defaults: unattended for ride solo; attended for boxed ride along and dive-in, guided when unboxed',
  )
  add_llm_flags(parser)
  add_scope_flags(parser)
  add_configuration_flags(parser)
  parser.add_argument(
    '--export',
    action='store_true',
    help='let the session publish artifact refs to the host (bro.export); read them with '
    '`ride artifact fetch`',
  )
  parser.add_argument(
    '--no-trails',
    dest='no_trails',
    action='store_true',
    help='disable trail recording for the session',
  )
  parser.add_argument(
    '--into',
    default=None,
    metavar='REF',
    help='base a new attached session on git REF (branch/tag/sha). a REF that only exists on '
    'origin is fetched automatically; ignored once the workspace exists. default: the local '
    "checkout's current HEAD or a git URL's freshly fetched origin/HEAD",
  )
  parser.add_argument(
    '--env',
    action='append',
    default=None,
    metavar='NAME=VALUE',
    help='add NAME to the session environment of the root and of every party member it '
    'summons, beneath everything else the launch composes there (repeatable)',
  )
  parser.add_argument(
    '--session-log',
    dest='session_log',
    default=None,
    choices=log.LEVEL_NAMES,
    help="log level of the session's own processes (do-ride and the framework processes its "
    'harness starts), carried to every party member as the BRO_LOG_LEVEL environment '
    'addition; default: info',
  )
  if include_bro:
    parser.add_argument(
      '--bro',
      default=None,
      help="the bro the session runs as (default: the installation's default bro)",
    )


def add_forwarded_flags(parser: Parser) -> None:
  add_session_flags(parser)
  add_harness_flags(parser)


def extract_forwarded_argv(args: dict) -> list[str]:
  """Pop forwarded-flag values from `args` and return canonical argv tokens."""
  parser = Parser(add_help=False)
  add_forwarded_flags(parser)
  forwarded = {
    action.dest: args.pop(action.dest)
    for action in parser._actions
    if len(action.option_strings) > 0 and action.dest in args
  }
  return parser.reconstruct(forwarded, prog=[])
