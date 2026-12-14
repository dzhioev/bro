"""Launcher-side records and credential files for live session changes."""

import base64
import contextlib
import json
import os
import tempfile
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from bro.base.credential_apply import atomic_file
from ride.authority_launch import hydrate
from ride.launch_reports import WorkerStarted
from ride.workspace.store import ScopedSecrets


class _Applier(Protocol):
  def apply(self, request: dict[str, Any], receipt: Path) -> int: ...


class CredentialChange(Protocol):
  def application(self) -> Callable[[], int] | None: ...

  def generation(self) -> int | None: ...

  def record(self, operation: dict[str, Any], *, commit: bool) -> None: ...

  def discard_member_record(self) -> None: ...

  def stage(self, directory: Path) -> str: ...

  def remove_staged(self) -> None: ...


class OverrideFiles(Protocol):
  def authority(self, mission: str, operation: dict[str, Any]) -> None: ...

  def credentials(
    self, mission: str, operation: dict[str, Any], changed: set[str], selection: dict[str, str]
  ) -> CredentialChange: ...


def atomic_record(path: Path, data: Mapping[str, Any]) -> None:
  descriptor, name = tempfile.mkstemp(dir=path.parent, prefix='.override-')
  temporary = Path(name)
  with contextlib.ExitStack() as stack:
    stack.callback(temporary.unlink, missing_ok=True)
    with os.fdopen(descriptor, 'w') as stream:
      json.dump(data, stream, indent=2)
      stream.flush()
      os.fsync(stream.fileno())
    os.replace(temporary, path)


def receipt_path(directory: Path, operation: str) -> Path:
  return directory / 'credential-receipts' / (operation + '.json')


def receipt(directory: Path, operation: str) -> dict[str, Any] | None:
  try:
    value = json.loads(receipt_path(directory, operation).read_text())
  except FileNotFoundError:
    return None
  if (
    value.get('operation') != operation
    or type(value.get('generation')) is not int
    or value['generation'] < 1
  ):
    raise ValueError(f'invalid credential receipt for {operation}')
  return value


def settle_resume(directory: Path) -> None:
  path = directory / 'resume.json'
  if not path.exists():
    return
  data = json.loads(path.read_text())
  operation = data.get('override_operation', {})
  if operation.get('kind') != 'credentials' or operation.get('state') != 'pending':
    return
  acknowledged = receipt(directory, operation['id'])
  if acknowledged is not None:
    data.update(operation['values'])
  data['override_operation'] = {**operation, 'state': 'applied' if acknowledged else 'dropped'}
  atomic_record(path, data)


class LocalOverrideFiles:
  def __init__(self):
    self._locations: dict[str, WorkerStarted] = {}
    self._appliers: dict[str, _Applier] = {}

  def started(self, mission: str, location: WorkerStarted) -> None:
    self._locations[mission] = location

  def register_applier(self, mission: str, applier: _Applier) -> None:
    self._appliers[mission] = applier

  def authority(self, mission: str, operation: dict[str, Any]) -> None:
    location = self._locations[mission]
    if location.member is not None:
      atomic_record(location.records / 'override.json', operation)
      return
    resume = location.records / 'resume.json'
    if resume.exists():
      data = json.loads(resume.read_text())
      data.update(
        operator_gift=operation['operator_gift'],
        operator_cap=operation['operator_cap'],
        override_operation=operation,
      )
      atomic_record(resume, data)

  def credentials(
    self, mission: str, operation: dict[str, Any], changed: set[str], selection: dict[str, str]
  ) -> CredentialChange:
    files, _ = hydrate(ScopedSecrets(set(selection) & changed, set(), selection))
    request = {
      'operation': operation['id'],
      'changed': sorted(changed),
      'files': {name: base64.b64encode(value).decode() for name, value in files.items()},
    }
    location = self._locations[mission]
    change = _LocalCredentialChange(location, request, lambda: self._appliers.get(mission))
    change.record(operation, commit=False)
    return change


class _LocalCredentialChange:
  def __init__(
    self,
    location: WorkerStarted,
    request: dict[str, Any],
    applier: Callable[[], _Applier | None],
  ):
    self._location = location
    self._request = request
    self._applier = applier
    self._staged: Path | None = None

  def application(self) -> Callable[[], int] | None:
    applier = self._applier()
    if applier is None:
      return None
    return partial(
      applier.apply, self._request, receipt_path(self._location.records, self._request['operation'])
    )

  def generation(self) -> int | None:
    acknowledged = receipt(self._location.records, self._request['operation'])
    return None if acknowledged is None else acknowledged['generation']

  def record(self, operation: dict[str, Any], *, commit: bool) -> None:
    directory = self._location.records
    joined = self._location.member is not None
    resume = directory / 'resume.json'
    path = resume if not joined and resume.exists() else directory / 'override.json'
    if path.exists() and not joined:
      data = json.loads(path.read_text())
      if commit:
        data.update(operation['values'])
      data['override_operation'] = operation
    else:
      data = {'override_operation': operation}
    atomic_record(path, data)

  def discard_member_record(self) -> None:
    (self._location.records / 'override.json').unlink(missing_ok=True)

  def stage(self, directory: Path) -> str:
    path = directory / (self._request['operation'] + '.json')
    if not path.exists():
      atomic_file(path, json.dumps(self._request).encode())
    self._staged = path
    return str(path)

  def remove_staged(self) -> None:
    if self._staged is not None:
      self._staged.unlink(missing_ok=True)
