import contextlib
import shutil
from typing import Optional

from bro.base import log
from bro.workspace.paths import workspace_dir
from ride.attachments import get_attachment_type, installed_attachment_types
from ride.harness import get_harness, installed_harness_names
from ride.operator import clean_controls
from ride.runtime_bundle import clean_runtime_bundles
from ride.workspace.docker import running_mounts
from ride.workspace.metadata import Isolation, UnrecognizedWorkspaceRecord, WorkspaceNotFound
from ride.workspace.model import (
  UnrecognisedWorkspace,
  Workspace,
  WorkspaceActive,
  hold_abandoned_workspace_creations,
  hold_workspace_removal,
  remove_workspace_path,
  workspace_path_is_active,
)


def _clean_abandoned_workspace_creations(*, dry_run: bool) -> bool:
  failed = False
  with hold_abandoned_workspace_creations() as paths:
    for path in paths:
      if dry_run:
        log.info('would remove abandoned workspace creation %s', path.name)
        continue
      try:
        shutil.rmtree(path)
      except OSError as error:
        log.error('cannot remove abandoned workspace creation %s: %s', path.name, error)
        failed = True
      else:
        log.info('removed abandoned workspace creation %s', path.name)
  return not failed


def clean_workspaces(
  force: bool = False, dry_run: bool = False, names: Optional[list[str]] = None
) -> int:
  selected = set(names) if names is not None and len(names) > 0 else None
  unrecognized = []
  if selected is None:
    enumerated = Workspace.all()
    workspaces = [workspace for workspace in enumerated if isinstance(workspace, Workspace)]
    for workspace in enumerated:
      if isinstance(workspace, UnrecognisedWorkspace):
        log.warning('skip %s: %s', workspace.name, workspace.error)
    missing = []
  else:
    workspaces = []
    missing = []
    for name in sorted(selected):
      try:
        workspaces.append(Workspace.open(name))
      except UnrecognizedWorkspaceRecord:
        if not force:
          raise
        unrecognized.append(workspace_dir(name))
      except WorkspaceNotFound:
        missing.append(name)
  if len(missing) > 0:
    log.error('workspace(s) not found: %s', ', '.join(missing))
    return 1

  workspaces.sort(key=lambda workspace: (workspace.isolation, workspace.name))

  has_containers = len(unrecognized) > 0 or any(
    workspace.isolation is Isolation.BOXED for workspace in workspaces
  )
  try:
    mounts = running_mounts() if has_containers else set()
  except (OSError, RuntimeError) as error:
    log.error('cannot check for active sessions: %s', error)
    return 1

  creations_cleaned = _clean_abandoned_workspace_creations(dry_run=dry_run)
  removed = 0
  removed_names: set[str] = set()
  skipped = 0
  failed = 0
  for path in unrecognized:
    if dry_run:
      if workspace_path_is_active(path, mounts):
        log.info('skip %s: active session', path.name)
        skipped += 1
      else:
        log.info('would remove %s', path.name)
        removed_names.add(path.name)
        removed += 1
      continue
    try:
      with hold_workspace_removal(path, mounts):
        remove_workspace_path(path)
        log.info('removed %s', path.name)
        removed += 1
    except WorkspaceActive:
      log.info('skip %s: active session', path.name)
      skipped += 1
    except (RuntimeError, OSError) as error:
      log.error('skip %s: %s', path.name, error)
      failed += 1

  for workspace in workspaces:
    if dry_run and workspace.is_active(mounts):
      log.info('skip %s: active session', workspace.name)
      skipped += 1
      continue
    try:
      context = (
        contextlib.nullcontext() if dry_run else hold_workspace_removal(workspace.path, mounts)
      )
      with context:
        safe, reasons = workspace.is_clean()
        if not safe:
          if not force:
            log.info('skip %s: %s', workspace.name, '; '.join(reasons))
            skipped += 1
            continue
          log.info('force %s: %s', workspace.name, '; '.join(reasons))
        if dry_run:
          log.info('would remove %s', workspace.name)
          removed_names.add(workspace.name)
        else:
          workspace.remove(force=force)
          log.info('removed %s', workspace.name)
        removed += 1
    except WorkspaceActive:
      log.info('skip %s: active session', workspace.name)
      skipped += 1
    except (RuntimeError, OSError) as error:
      log.error('skip %s: %s', workspace.name, error)
      failed += 1

  remaining = (
    Workspace.all()
    if not dry_run
    else [workspace for workspace in Workspace.all() if workspace.name not in removed_names]
  )
  if any(isinstance(workspace, UnrecognisedWorkspace) for workspace in remaining):
    log.warning('keeping shared attachment data while unrecognised workspace records exist')
  else:
    attachments = [
      attachment
      for workspace in remaining
      if isinstance(workspace, Workspace)
      for attachment in workspace.attachments
    ]
    for name in installed_attachment_types():
      get_attachment_type(name).clean_shared(
        [attachment for attachment in attachments if attachment.type == name], dry_run=dry_run
      )
  control_removed, control_active = clean_controls(dry_run=dry_run)
  runtime_removed, runtime_skipped = clean_runtime_bundles(dry_run=dry_run)
  action = 'would clean' if dry_run else 'cleaned'
  log.info(
    '%s %d operator control file(s), skipped %d active', action, control_removed, control_active
  )
  log.info('%s %d runtime bundle(s), skipped %d active', action, runtime_removed, runtime_skipped)
  for name in installed_harness_names():
    get_harness(name).clean_cache(dry_run=dry_run)
  log.info('cleaned %d workspace(s), skipped %d, failed %d', removed, skipped, failed)
  return 1 if failed > 0 or not creations_cleaned else 0
