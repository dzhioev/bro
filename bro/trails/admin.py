#!/usr/bin/env python
"""`trails` — the operator surface over a recorded trail registry."""

from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

import bro.base.args as base_args
from bro.base import log
from bro.trails.legacy import snapshot, transfer
from bro.trails.legacy.network import NetworkStore
from bro.trails.legacy.store import (
  InvalidRequest,
  PermissionDenied,
  TrailHasForks,
  TrailNotFound,
  TrailsStore,
  default_store,
)

__cli_name__ = 'trails'


def _command_export(client: TrailsStore, args: dict[str, Any]) -> int:
  for imported in transfer.export_trails(client, args['trail_ids'], Path(args['output'])):
    print(f'{imported["trail_id"]}: {imported["extent"]} steps')
  return 0


def _command_snapshot(client: TrailsStore, args: dict[str, Any]) -> int:
  if not isinstance(client, NetworkStore):
    raise base_args.CLIError('snapshot requires a trails service credential')
  count = snapshot.snapshot(client, Path(args['output']), jobs=args['jobs'])
  print(f'{count} trails in the snapshot')
  return 0


def _command_import(client: TrailsStore, args: dict[str, Any]) -> int:
  for imported in transfer.import_layout(Path(args['directory']), client):
    print(f'{imported["trail_id"]}: {imported["extent"]} steps')
  return 0


def _command_migrate(client: TrailsStore, args: dict[str, Any]) -> int:
  for trail_id in args['trail_ids']:
    result = client.migrate_trail(trail_id)
    print(f'{trail_id}: format {result["format"]}, {result["migrated_rows"]} rows migrated')
  return 0


def _command_delete(client: TrailsStore, args: dict[str, Any]) -> int:
  """Exit 0 when every named trail went, 1 when any of them stayed.

  A trail is refused while a fork points at it, and an admin token reads no
  header, so a batch spanning a lineage cannot be ordered client-side; the passes
  are what make its order not matter.
  """
  pending = list(args['trail_ids'])
  refused: dict[str, Exception] = {}
  while True:
    refused = {}
    for trail_id in pending:
      try:
        removed = client.delete_trail(trail_id)
      except (TrailNotFound, TrailHasForks) as exception:
        refused[trail_id] = exception
        continue
      print(f'{trail_id}: {removed["extent"]} steps removed, manifest {removed["manifest"]}')
    if len(refused) == len(pending):
      break
    pending = list(refused)
  for exception in refused.values():
    log.error('%s', exception)
  return 1 if len(refused) > 0 else 0


def main(argv: list[str]) -> Optional[int]:
  parser = base_args.Parser(description='administer a recorded trail registry')
  subparsers = parser.add_subparsers(dest='command')

  export_parser = subparsers.add_parser(
    'export', help='write trails and their ancestry into a local store layout'
  )
  export_parser.add_argument(
    '-o', '--output', required=True, help='directory to write the store layout into'
  )
  export_parser.add_argument('trail_ids', nargs='+', help='trail ids to export')
  export_parser.set_handler(lambda **args: _dispatch(_command_export, args))

  snapshot_parser = subparsers.add_parser('snapshot', help='copy the legacy service inventory')
  snapshot_parser.add_argument('--all', action='store_true', required=True, help='copy every trail')
  snapshot_parser.add_argument('-o', '--output', required=True, help='snapshot directory')
  snapshot_parser.add_argument(
    '--jobs', type=int, default=1, help='number of concurrent trail copies'
  )
  snapshot_parser.set_handler(lambda **args: _dispatch(_command_snapshot, args))

  import_parser = subparsers.add_parser(
    'import', help='import every trail a local store layout holds'
  )
  import_parser.add_argument('directory', help='store layout to import')
  import_parser.set_handler(lambda **args: _dispatch(_command_import, args))

  migrate_parser = subparsers.add_parser(
    'migrate', help='rewrite trails into the current schema format'
  )
  migrate_parser.add_argument('trail_ids', nargs='+', help='trail ids to migrate')
  migrate_parser.set_handler(lambda **args: _dispatch(_command_migrate, args))

  delete_parser = subparsers.add_parser(
    'delete', help='remove trails, writing a manifest of what goes'
  )
  delete_parser.add_argument('trail_ids', nargs='+', help='trail ids to remove, in any order')
  delete_parser.set_handler(lambda **args: _dispatch(_command_delete, args))

  return parser.dispatch(argv)


def _dispatch(command: Callable[[TrailsStore, dict[str, Any]], int], args: dict[str, Any]) -> int:
  with default_store() as client:
    try:
      return command(client, args)
    except PermissionDenied as exception:
      raise base_args.CLIError(f'the trails credential is refused: {exception}') from exception
    except InvalidRequest as exception:
      raise base_args.CLIError(f'the trails operation is refused: {exception}') from exception
