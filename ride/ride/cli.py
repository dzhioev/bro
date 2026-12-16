#!/usr/bin/env python
import shlex
from pathlib import Path
from typing import Optional

from bro.base import log
from bro.base.args import REMAINDER, Parser
from bro.workspace.banner import banner
from bro.workspace.paths import fresh_workspace_name, project_root
from ride import operator, pending_launch
from ride.bro_worker import PendingBro, pending_bro
from ride.clean import clean_workspaces
from ride.errors import reports_runtime_errors
from ride.flags import (
  Sources,
  add_configuration_flags,
  add_harness_flags,
  add_scope_flags,
  add_session_flags,
  default_hold,
  isolation_from_args,
)
from ride.harness import get_harness
from ride.listing import list_workspaces
from ride.repository import Repository, is_git_url, resolve_repository
from ride.runtime_bundle import reexec_from_runtime
from ride.session import SessionSpec, recorded_runtime_reference, resume_session, start_session
from ride.session_env import env_assignments
from ride.workspace.containers import exec_in_workspace
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace

__cli_name__ = 'ride'


def _add_mode_flags(parser: Parser) -> None:
  parser.add_argument(
    '--repo',
    default=None,
    metavar='PATH|URL',
    help='attach an existing checkout path or git URL (default: detached)',
  )
  parser.add_argument(
    '--tree',
    default=None,
    metavar='PATH',
    help='run a detached unboxed session in an existing directory without owning it',
  )
  parser.add_argument(
    '--runtime-bundle',
    default=None,
    metavar='PATH',
    help='run from a materialized runtime at PATH (PATH/venv and PATH/bin)',
  )
  parser.add_argument(
    '-w',
    '--workspace',
    default=None,
    metavar='NAME',
    help='pin or reuse NAME (pinned workspaces are always kept); with --from-trail, NAME must be '
    'new',
  )
  parser.add_argument(
    '--from-trail',
    dest='from_trail',
    default=None,
    metavar='TRAIL_ID',
    help='continue the conversation TRAIL_ID records, in a workspace of its own, on the harness '
    'that recorded it; its harness and recipe are the defaults for --harness and --llm',
  )
  parser.add_argument(
    '--at',
    type=int,
    default=None,
    metavar='STEP',
    help='continue the --from-trail conversation through STEP of that trail rather than through '
    'its last row',
  )
  add_harness_flags(parser)
  add_session_flags(parser, include_bro=False)


def _configure_mode_parser(parser: Parser, *, solo: bool) -> None:
  _add_mode_flags(parser)
  if solo:
    parser.add_argument(
      '--keep',
      action='store_true',
      help='keep an automatically named workspace after a clean exit',
    )
  else:
    parser.add_argument(
      '--drop',
      action='store_true',
      help='remove an automatically named workspace after a clean exit',
    )
  parser.add_argument(
    '--summoned',
    default=None,
    metavar='TOKEN',
    help='attach this session as the manual summon child TOKEN names: the pending '
    'record fixes the bro, the initial prompt, and the base, and the answer goes '
    'back to the waiting summoner; use along by default or solo for a one-shot run',
  )
  parser.add_argument('bro', help='bro personality to run the harness as')
  parser.add_argument('prompt', nargs='?', default=None, help='initial prompt')


_ARTIFACT_ROOT_HELP = 'root workspace name; needed only when several roots are live'


def build_parser() -> Parser:
  parser = Parser(description='run a harness infused with a bro in a managed workspace')
  subparsers = parser.add_subparsers(dest='cmd', required=True)

  solo = subparsers.add_parser('solo', help='run a one-shot prompt and print the reply')
  _configure_mode_parser(solo, solo=True)

  along = subparsers.add_parser('along', help='start an interactive session')
  _configure_mode_parser(along, solo=False)

  resume = subparsers.add_parser(
    'resume', help='resume the last harness session in a workspace under its recorded recipe'
  )
  add_scope_flags(resume)
  from bro.launch.llm_flags import add_llm_flags

  add_llm_flags(resume)
  resume.add_argument('name', help='workspace to resume, as `ride list` shows it')

  subparsers.add_parser('list', help='list workspaces ([o]/[-]=boxed, .o./.-.=unboxed; live/idle)')

  missions = subparsers.add_parser('missions', help="list a running root's missions by name")
  missions.add_argument('root', help='root workspace name')

  override = subparsers.add_parser(
    'override', help="change a running session's bro targets or credentials"
  )
  override.add_argument('mission', help='mission id from `ride missions`')
  for verb in ('grant', 'revoke', 'cred'):
    override.add_argument(
      '--' + verb,
      dest='changes',
      action='append',
      default=[],
      metavar='NAME',
      type=lambda value, verb=verb: (verb, value),
      help=f'{verb} a bro target or credential (latest flag per name wins)',
    )

  artifact = subparsers.add_parser(
    'artifact', help='hand files to a running session, or read what a session exported'
  )
  artifact_verbs = artifact.add_subparsers(dest='verb', required=True)
  artifact_share = artifact_verbs.add_parser(
    'share', help='share a host path, or a ref the operator can read, with a live mission'
  )
  artifact_share.add_argument('mission', help='mission id from `ride missions`')
  artifact_share.add_argument('subject', help='host file or directory, or an artifact ref')
  artifact_share.add_argument('--name', help="the ref's file name (default: the path's last component)")  # fmt: skip
  artifact_fetch = artifact_verbs.add_parser(
    'fetch', help='copy an artifact a session exported into a host directory'
  )
  artifact_fetch.add_argument('ref', help='artifact ref')
  artifact_fetch.add_argument(
    '--to', default='.', metavar='DIRECTORY', help='directory to copy into (default: current)'
  )
  artifact_fetch.add_argument('--root', help=_ARTIFACT_ROOT_HELP)
  artifact_list = artifact_verbs.add_parser(
    'list', help='print the artifact refs sessions exported or the operator shared'
  )
  artifact_list.add_argument('--root', help=_ARTIFACT_ROOT_HELP)

  clean = subparsers.add_parser(
    'clean', help='remove stale workspaces, unreferenced mirrors, and unlocked runtime bundles'
  )
  clean.add_argument(
    '--force',
    action='store_true',
    help='remove workspaces even when dirty or their repository is unavailable',
  )
  clean.add_argument('--dry-run', action='store_true', help='show removals without applying them')
  clean.add_argument('names', nargs='*', help='workspaces to clean (default: all)')

  check_clean = subparsers.add_parser(
    'check-clean', help='check whether a workspace is safe to remove (exit 0=yes, 1=no)'
  )
  check_clean.add_argument('name', help='workspace to check')

  check_harness = subparsers.add_parser(
    'check-harness', help='start an installed harness runtime and exit'
  )
  from ride.harness import HARNESS_NAMES

  check_harness.add_argument('name', choices=HARNESS_NAMES, help='installed harness to check')

  check_host = subparsers.add_parser(
    'check-host',
    help='check the host prerequisites a launch needs, each with its fix (exit 0=all hold)',
  )
  check_host.add_argument(
    '--install', action='store_true', help='first run the fixes that need no root'
  )

  exec_command = subparsers.add_parser(
    'exec', help='exec a command in a running boxed workspace (default: interactive bash)'
  )
  exec_command.add_argument('name', help='boxed workspace name')
  exec_command.add_argument('command', nargs=REMAINDER, help='command and arguments')

  scope = subparsers.add_parser(
    'scope', help='print a prospective session credential scope with instance-selection layers'
  )
  scope.add_argument(
    '--bro', default=None, help="bro to scope (default: the installation's default-bro)"
  )
  add_harness_flags(scope)
  add_llm_flags(scope)
  add_configuration_flags(scope)

  banner_parser = subparsers.add_parser('banner', help='print the session banner')
  banner_parser.add_argument('--plain', action='store_true', help='emit plain key:value lines')
  return parser


def _resolve_repository_argument(value: str) -> Repository:
  if is_git_url(value) or Path(value).expanduser().exists():
    return resolve_repository(value)
  root = project_root(Path(value))
  return Repository(str(root), root)


def _parse_mode(parser: Parser, argv: list[str]) -> dict:
  if '--' in argv:
    refused = shlex.join(argv[argv.index('--') :])
    parser.error(
      "a session runs with what its bro declares and ride's own flags set, so it takes no "
      f'harness arguments after `--`; drop `{refused}`'
    )
  return parser.parse(argv)


def _parse(parser: Parser, argv: list[str]) -> dict:
  if len(argv) < 2 or argv[1] not in ('solo', 'along'):
    return parser.parse(argv)
  return _parse_mode(parser, argv)


def _check_trail_flags(parser: Parser, args: dict) -> None:
  if args['at'] is not None and args['from_trail'] is None:
    parser.error('--at requires --from-trail')
  if args['from_trail'] is not None and args['summoned'] is not None:
    parser.error('--summoned continues no trail; drop --from-trail')


def _bootstrap_mode_runtime(parser: Parser, args: dict, launch_argv: list[str]) -> None:
  token = args.get('summoned')
  runtime = args.get('runtime_bundle')
  if token is not None:
    if runtime is not None:
      parser.error('--summoned takes its runtime from the summon token; drop --runtime-bundle')
    try:
      runtime = pending_launch.runtime_reference(token)
    except (pending_launch.UnknownToken, ValueError) as error:
      parser.error(str(error))
  elif runtime is not None:
    runtime = str(Path(runtime).expanduser().resolve())
  if runtime is None:
    return
  try:
    reexec_from_runtime(runtime, launch_argv)
  except RuntimeError as error:
    parser.error(str(error))
  args['runtime_bundle'] = runtime


def _start_mode(parser: Parser, args: dict, *, solo: bool) -> int:
  workspace = args.pop('workspace')
  summoned_token = args.pop('summoned', None)
  repo_argument = args.pop('repo')
  tree_argument = args.pop('tree')
  runtime_argument = args.pop('runtime_bundle')
  from_trail = args.pop('from_trail')
  at = args.pop('at')
  summoned = None if summoned_token is None else _peek_summoned(parser, summoned_token)
  if summoned is not None:
    if repo_argument is not None:
      parser.error('--summoned inherits its repository attachment; drop --repo')
    repo_argument = None
  repository: Optional[Repository] = None
  if repo_argument is None:
    repo = None
  else:
    try:
      repository = _resolve_repository_argument(repo_argument)
    except (RuntimeError, ValueError) as error:
      parser.error(str(error))
    repo = repository.identity
  if solo:
    keep = args.pop('keep')
    if workspace is not None and keep:
      parser.error('--keep cannot be combined with --workspace; pinned workspaces are always kept')
    drop = not keep and workspace is None
  else:
    drop = args.pop('drop')
    keep = False
    if workspace is not None and drop:
      parser.error('--drop cannot be combined with --workspace; pinned workspaces are always kept')
  if args['into'] is not None and repo is None and summoned_token is None:
    parser.error('--into requires --repo')
  isolation = isolation_from_args(args)
  tree = None if tree_argument is None else str(Path(tree_argument).expanduser().resolve())
  if tree is not None:
    if repo is not None:
      parser.error('--tree cannot be combined with --repo')
    if isolation is not Isolation.UNBOXED:
      parser.error('--tree requires --unboxed')
  runtime_bundle = runtime_argument
  if args['hold'] is None:
    args['hold'] = default_hold(solo=solo, isolation=isolation)
  selected_harness = args.pop('harness')
  try:
    args['env'] = env_assignments(args['env'])
  except ValueError as error:
    parser.error(str(error))
  args['cred'] = args['cred'] or []
  args['grant'] = args['grant'] or []
  args['revoke'] = args['revoke'] or []
  args['limit'] = args['limit'] or []
  bro = args.pop('bro')
  prompt = args.pop('prompt')
  session_log = args.pop('session_log')
  user_scope_overrides: tuple[list[str], list[str], list[str]] | None = None
  if session_log is not None and log.LEVEL_ENV in args['env']:
    parser.error(f'--session-log and --env {log.LEVEL_ENV} both set the session log level')
  if summoned is not None:
    _validate_summoned(parser, summoned, bro=bro, prompt=prompt, args=args)
    prompt = summoned.prompt
    args['env'] = dict(summoned.env)
  elif solo and prompt is None:
    parser.error('ride solo requires a prompt unless --summoned supplies it')
  try:
    Sources(args['cred_store'], args['host_config'], args['no_host_config']).select()
  except ValueError as error:
    parser.error(str(error))
  if session_log is not None:
    # after the party's additions: a manual child's own launch owns its level
    args['env'][log.LEVEL_ENV] = session_log.upper()
  resolved_recipe = {}
  name = workspace if workspace is not None else fresh_workspace_name(f'ride-{bro}')
  spec = SessionSpec(
    name=name,
    repo=repo,
    harness=selected_harness,
    workspace_pinned=workspace is not None,
    isolation=isolation,
    drop=drop,
    bro=bro,
    prompt=prompt,
    subject=prompt,
    resolved_recipe=resolved_recipe,
    solo=solo,
    resume=False,
    harness_set=selected_harness is not None,
    tree=tree,
    runtime_bundle=runtime_bundle,
    from_trail=from_trail,
    at=at,
    **args,
  )
  if user_scope_overrides is not None:
    user_cred, user_grant, user_revoke = user_scope_overrides
    spec = spec.with_scope_overrides(cred=user_cred, grant=user_grant, revoke=user_revoke)
  return start_session(spec, summoned=summoned)


def _peek_summoned(parser: Parser, token: str) -> PendingBro:
  try:
    return pending_bro(pending_launch.peek(token))
  except (pending_launch.UnknownToken, ValueError) as error:
    parser.error(str(error))


def _validate_summoned(
  parser: Parser,
  pending: PendingBro,
  *,
  bro: str,
  prompt: Optional[str],
  args: dict,
) -> None:
  """validate a manual child launch against the request's fixed shape."""
  if prompt is not None:
    parser.error('--summoned takes its initial prompt from the summon request; drop the prompt')
  if args['into'] is not None:
    parser.error('--summoned takes its base from the summon request; drop --into')
  if args['env']:
    parser.error("a manual child's environment additions are the party's; drop --env")
  if args['cred_store'] is not None or args['host_config'] is not None or args['no_host_config']:
    parser.error(
      "a manual child runs on its root's credential store and host configuration; "
      'drop --cred-store, --host-config and --no-host-config'
    )
  from bro.authority.syntax import parse_layer
  from bro.base.credentials import default_registry

  try:
    layer = parse_layer(grant=args['grant'], revoke=args['revoke'], limit=args['limit'])
    kinds = default_registry()
    entries = (*layer.grant, *layer.revoke, *layer.limit)
    if any(
      entry.permission.option is not None or entry.permission.type not in kinds for entry in entries
    ):
      parser.error('commit check: authority entries belong to the prepared request')
  except ValueError as error:
    parser.error(str(error))
  if bro != pending.target:
    parser.error(f'the summon token names bro {pending.target!r}, not {bro!r}')


def alias_main(argv: list[str], *, solo: bool) -> int:
  parser = Parser(
    prog=Path(argv[0]).name,
    description='run a one-shot prompt and print the reply'
    if solo
    else 'start an interactive session',
  )
  _configure_mode_parser(parser, solo=solo)
  args = _parse_mode(parser, argv)
  _check_trail_flags(parser, args)
  launch_argv = ['ride', 'solo' if solo else 'along', *argv[1:]]
  _bootstrap_mode_runtime(parser, args, launch_argv)
  return _start_mode(parser, args, solo=solo)


@reports_runtime_errors
def main(argv: list[str]) -> Optional[int]:
  parser = build_parser()
  args = _parse(parser, argv)
  command = args.pop('cmd')
  if command in ('solo', 'along'):
    _check_trail_flags(parser, args)
    _bootstrap_mode_runtime(parser, args, argv)
  elif command == 'override':
    try:
      from ride.overrides import changes

      changes(args['changes'])
      args['root'] = operator.find_root(args['mission'])
      control = operator.read_control(args['root'])
      reexec_from_runtime(control.runtime, argv)
    except (ValueError, RuntimeError) as error:
      parser.error(str(error))
  elif command == 'artifact':
    try:
      if args['verb'] == 'share':
        args['root'] = operator.find_root(args['mission'])
      elif args['root'] is None:
        roots = operator.live_roots()
        if len(roots) != 1:
          raise ValueError(f'pass --root: {len(roots)} live roots {roots}')
        args['root'] = roots[0]
      control = operator.read_control(args['root'])
      reexec_from_runtime(control.runtime, argv)
    except (ValueError, RuntimeError) as error:
      parser.error(str(error))
  elif command == 'missions':
    try:
      control = operator.read_control(args['root'])
      reexec_from_runtime(control.runtime, argv)
    except (ValueError, RuntimeError) as error:
      parser.error(str(error))
  elif command == 'resume':
    try:
      runtime = recorded_runtime_reference(args['name'])
      if runtime is not None:
        reexec_from_runtime(runtime, argv)
    except (ValueError, RuntimeError) as error:
      parser.error(str(error))
  if command in ('solo', 'along'):
    return _start_mode(parser, args, solo=command == 'solo')
  if command == 'override':
    try:
      return operator.override(args['root'], args['mission'], args['changes'])
    except (ValueError, RuntimeError) as error:
      parser.error(str(error))
  if command == 'artifact':
    try:
      if args['verb'] == 'share':
        return operator.share_artifact(args['root'], args['mission'], args['subject'], args['name'])
      if args['verb'] == 'list':
        return operator.list_artifacts(args['root'])
      return operator.fetch_artifact(args['root'], args['ref'], Path(args['to']))
    except (ValueError, RuntimeError) as error:
      parser.error(str(error))
  if command == 'missions':
    try:
      return operator.list_missions(args['root'])
    except (ValueError, RuntimeError) as error:
      parser.error(str(error))
  if command == 'list':
    return list_workspaces()
  if command == 'resume':
    return resume_session(
      args['name'],
      cred=args['cred'] or [],
      grant=args['grant'] or [],
      revoke=args['revoke'] or [],
      limit=args['limit'] or [],
      llm=args['llm'],
    )
  if command == 'clean':
    return clean_workspaces(force=args['force'], dry_run=args['dry_run'], names=args['names'])
  if command == 'check-harness':
    get_harness(args['name']).check_runtime()
    return None
  if command == 'check-host':
    from ride.host_check import UnsupportedHost, check_this_host

    try:
      return check_this_host(install=args['install'])
    except UnsupportedHost as error:
      log.error('%s', error)
      return 1
  if command == 'check-clean':
    try:
      workspace = Workspace.open(args['name'])
    except ValueError as error:
      log.error('%s', error)
      return 1
    clean, reasons = workspace.is_clean()
    for reason in reasons:
      print(reason)
    return 0 if clean else 1
  if command == 'exec':
    return exec_in_workspace(name=args['name'], command=args['command'])
  if command == 'scope':
    from ride.scope_report import report_scope

    try:
      Sources(args['cred_store'], args['host_config'], args['no_host_config']).select()
    except ValueError as error:
      parser.error(str(error))
    return report_scope(
      bro=args['bro'],
      harness=args['harness'],
      llm=args['llm'],
    )
  assert command == 'banner'
  return banner(plain=args['plain'])
