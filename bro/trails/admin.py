#!/usr/bin/env python
"""`trails` — the operator surface over a recorded trail registry."""

import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Optional

import bro.base.args as base_args
from bro.base import credentials, log
from bro.trails import transfer, transition_file
from bro.trails.directory import StoreDirectoryError
from bro.trails.legacy import conversion, snapshot, store as legacy_store
from bro.trails.legacy.network import NetworkStore as LegacyNetworkStore
from bro.trails.model import (
  InvalidRequest,
  NoProjector,
  PermissionDenied,
  ToolNotFound,
  TrailCollision,
  TrailHasForks,
  TrailNotFound,
  TransientUnavailable,
)
from bro.trails.network import HTTPStatusError, NetworkStore
from bro.trails.store import Checked, TrailsStore, build_store, default_store, resolve_config
from bro.trails.transition_file import TransitionState

__cli_name__ = 'trails'


def _command_export(
  client: TrailsStore, *, all_trails: bool, trail_ids: list[str], output: Path, jobs: int
) -> int:
  if all_trails == bool(trail_ids):
    raise base_args.CLIError('specify trail ids or --all')
  for exported in transfer.export_trails(client, trail_ids or None, output, jobs=jobs):
    print(f'{exported["trail_id"]}: {exported["extent"]} steps')
  return 0


def _command_snapshot(*, output: Path, jobs: int, all_trails: bool) -> int:
  assert all_trails
  try:
    with legacy_store.default_store() as client:
      if not isinstance(client, LegacyNetworkStore):
        raise base_args.CLIError('snapshot requires a trails service credential')
      count = snapshot.snapshot(client, output, jobs=jobs)
  except (legacy_store.InvalidRequest, legacy_store.PermissionDenied, OSError) as error:
    raise base_args.CLIError(f'the snapshot failed: {error}') from error
  print(f'{count} trails in the snapshot')
  return 0


def _command_convert(directory: Path, output: Path, *, jobs: int) -> int:
  try:
    report = conversion.convert(directory, output, jobs=jobs)
  except (InvalidRequest, OSError) as error:
    raise base_args.CLIError(f'the conversion failed: {error}') from error
  if not report.ok:
    log.error('conversion checks failed; see %s', output / 'report.json')
    return 1
  print(f'{report.converted_count} trails converted')
  return 0


def _command_import(client: NetworkStore, directory: Path, *, jobs: int, replace: bool) -> int:
  for imported in transfer.import_layout(directory, client, jobs=jobs, replace=replace):
    print(f'{imported["trail_id"]}: {imported["extent"]} steps')
  return 0


def _command_check(client: NetworkStore, *, against: Path | None, trail_ids: list[str]) -> int:
  ids = list(dict.fromkeys(trail_ids))
  results = (
    [result for trail_id in ids for result in client.check(trail_id)] if ids else client.check()
  )
  actual = {checked['trail_id']: checked for checked in results}
  if len(actual) != len(results) or (ids and actual.keys() != set(ids)):
    raise RuntimeError('invalid trail ids in check answer')

  ok = _report_corruption(results, source='store')
  if against is not None:
    expected = {
      checked['trail_id']: checked for checked in transfer.check_layout(against, ids or None)
    }
    ok = _report_corruption(expected.values(), source='directory') and ok
    for trail_id in sorted(expected.keys() - actual.keys()):
      log.error('%s: missing from store', trail_id)
      ok = False
    for trail_id in sorted(actual.keys() - expected.keys()):
      log.error('%s: missing from directory', trail_id)
      ok = False
    for trail_id in sorted(actual.keys() & expected.keys()):
      stored, exported = actual[trail_id], expected[trail_id]
      if stored['extent'] != exported['extent']:
        log.error(
          '%s: extent differs (store %s, directory %s)',
          trail_id,
          stored['extent'],
          exported['extent'],
        )
        ok = False
      elif stored['digest'] != exported['digest']:
        log.error('%s: trail digest differs', trail_id)
        ok = False
  print(f'{len(actual)} trails checked')
  return 0 if ok else 1


def _report_corruption(results: Iterable[Checked], *, source: str) -> bool:
  ok = True
  for checked in results:
    if not checked['ok']:
      log.error('%s: invalid rows in %s', checked['trail_id'], source)
      ok = False
  return ok


def _command_index(client: TrailsStore) -> int:
  print(json.dumps(client.index_report(), ensure_ascii=False))
  return 0


def _command_reindex(client: NetworkStore, *, trail_ids: list[str]) -> int:
  ids = dict.fromkeys(trail_ids) if trail_ids else (item['trail_id'] for item in client.check())
  ok = True
  for trail_id in ids:
    try:
      rebuilt = client.reindex(trail_id)
    except (NoProjector, TrailNotFound, TransientUnavailable) as error:
      log.error('could not rebuild %s: %s', trail_id, error)
      ok = False
      continue
    print(json.dumps(rebuilt, ensure_ascii=False))
    if any(
      stamp is None or not stamp['current'] for stamp in (rebuilt['index'], rebuilt['search'])
    ):
      ok = False
  return 0 if ok else 1


def _command_delete(client: TrailsStore, args: dict[str, Any]) -> int:
  """Exit 0 when every named trail went, 1 when any of them stayed.

  A trail is refused while a fork points at it, and an admin token reads no
  header, so a batch spanning a lineage cannot be ordered client-side; the passes
  are what make its order not matter.
  """
  pending = list(dict.fromkeys(args['trail_ids']))
  refused: dict[str, Exception] = {}
  while True:
    refused = {}
    for trail_id in pending:
      try:
        removed = client.delete_trail(trail_id)
      except (TrailNotFound, TrailHasForks) as exception:
        refused[trail_id] = exception
        continue
      print(f'{trail_id}: {removed["extent"]} steps removed')
    if len(refused) == len(pending):
      break
    pending = list(refused)
  for exception in refused.values():
    log.error('%s', exception)
  return 1 if len(refused) > 0 else 0


def _command_cutover(client: NetworkStore, *, file: Path | None, undo: bool) -> TransitionState:
  if undo:
    return client.undo_cutover()
  assert file is not None
  return client.cutover(transition_file.decode(file.read_bytes()))


def _dispatch_service(command: Callable[[NetworkStore], int]) -> int:
  config = resolve_config(credentials.default_store())
  if config.get('backend', 'service') != 'service':
    raise base_args.CLIError('a trails service credential is required')

  def run(client: TrailsStore) -> int:
    assert isinstance(client, NetworkStore)
    return command(client)

  return _dispatch(run, open_store=lambda: build_store(config))


def _dispatch(
  command: Callable[[TrailsStore], int], *, open_store: Callable[[], TrailsStore]
) -> int:
  try:
    with open_store() as client:
      return command(client)
  except PermissionDenied as error:
    raise base_args.CLIError(f'the trails credential is refused: {error}') from error
  except (
    HTTPStatusError,
    InvalidRequest,
    TransientUnavailable,
    StoreDirectoryError,
    OSError,
    NoProjector,
    ToolNotFound,
    TrailCollision,
    TrailNotFound,
  ) as error:
    raise base_args.CLIError(f'the trails operation failed: {error}') from error


def _dispatch_transition(command: Callable[[NetworkStore], TransitionState]) -> int:
  def run(client: NetworkStore) -> int:
    print(json.dumps(command(client), sort_keys=True))
    return 0

  return _dispatch_service(run)


def main(argv: list[str]) -> Optional[int]:
  parser = base_args.Parser(description='administer a recorded trail registry')
  subparsers = parser.add_subparsers(dest='command')

  export_parser = subparsers.add_parser(
    'export', help='write trails and their ancestry into a local store layout'
  )
  export_parser.add_argument(
    '-o', '--output', type=Path, required=True, help='directory to write the store layout into'
  )
  export_parser.add_argument(
    '--all', dest='all_trails', action='store_true', help='export every trail'
  )
  export_parser.add_argument(
    '--jobs', type=int, default=1, help='number of concurrent trail copies'
  )
  export_parser.add_argument('trail_ids', nargs='*', help='trail ids to export')
  export_parser.set_handler(
    lambda **args: _dispatch(
      lambda client: _command_export(client, **args), open_store=default_store
    )
  )

  snapshot_parser = subparsers.add_parser('snapshot', help='copy the legacy service inventory')
  snapshot_parser.add_argument(
    '--all', dest='all_trails', action='store_true', required=True, help='copy every trail'
  )
  snapshot_parser.add_argument(
    '-o', '--output', type=Path, required=True, help='snapshot directory'
  )
  snapshot_parser.add_argument(
    '--jobs', type=int, default=1, help='number of concurrent trail copies'
  )
  snapshot_parser.set_handler(_command_snapshot)

  convert_parser = subparsers.add_parser(
    'convert', help='convert a legacy snapshot to a store directory'
  )
  convert_parser.add_argument('directory', type=Path, help='legacy snapshot directory')
  convert_parser.add_argument(
    '-o', '--output', type=Path, required=True, help='conversion output directory'
  )
  convert_parser.add_argument('--jobs', type=int, default=1, help='number of conversion workers')
  convert_parser.set_handler(_command_convert)

  import_parser = subparsers.add_parser('import', help='import a store directory over /v2')
  import_parser.add_argument('directory', type=Path, help='store directory to import')
  import_parser.add_argument(
    '--replace', action='store_true', help='replace trails under their existing ids'
  )
  import_parser.add_argument(
    '--jobs', type=int, default=1, help='number of concurrent trail imports'
  )
  import_parser.set_handler(
    lambda **args: _dispatch_service(lambda client: _command_import(client, **args))
  )

  check_parser = subparsers.add_parser('check', help='check stored rows and their digests')
  check_parser.add_argument('--against', type=Path, help='store directory to compare with')
  check_parser.add_argument('trail_ids', nargs='*', help='trail ids to check; default: all')
  check_parser.set_handler(
    lambda **args: _dispatch_service(lambda client: _command_check(client, **args))
  )

  index_parser = subparsers.add_parser('index', help='report index and search coverage')
  index_parser.set_handler(lambda: _dispatch(_command_index, open_store=default_store))

  reindex_parser = subparsers.add_parser('reindex', help='rebuild the index and search entries')
  reindex_parser.add_argument('trail_ids', nargs='*', help='trail ids to reindex; default: all')
  reindex_parser.set_handler(
    lambda **args: _dispatch_service(lambda client: _command_reindex(client, **args))
  )

  delete_parser = subparsers.add_parser('delete', help='remove trails without remaining forks')
  delete_parser.add_argument('trail_ids', nargs='+', help='trail ids to remove, in any order')
  delete_parser.set_handler(
    lambda **args: _dispatch(lambda client: _command_delete(client, args), open_store=default_store)
  )

  for name, help_text, command in (
    ('transition', 'show which store serves and whether it is frozen', NetworkStore.transition),
    ('freeze', 'stop recording and wait for writes in flight', NetworkStore.freeze),
    ('unfreeze', 'resume recording and make a cutover final', NetworkStore.unfreeze),
    ('reset', 'empty postgres before cutover', NetworkStore.reset),
    ('complete', 'fill deferred /v1 summon pointers and Claude releases', NetworkStore.complete),
  ):
    subparsers.add_parser(name, help=help_text).set_handler(
      lambda command=command: _dispatch_transition(command)
    )

  cutover_parser = subparsers.add_parser('cutover', help='switch the recording store')
  source = cutover_parser.add_mutually_exclusive_group(required=True)
  source.add_argument('file', type=Path, nargs='?', help='transition file to load')
  source.add_argument(
    '--undo', action='store_true', help='undo a cutover before its first unfreeze'
  )
  cutover_parser.set_handler(
    lambda file, undo: _dispatch_transition(
      lambda client: _command_cutover(client, file=file, undo=undo)
    )
  )

  return parser.dispatch(argv)
