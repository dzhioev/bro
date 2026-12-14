"""The core contract and registry for broker-launched mission types."""

from __future__ import annotations

import hashlib
import importlib.metadata
import math
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, cast

from bro.workspace.paths import CONTAINER_ARTIFACTS_ROOT

if TYPE_CHECKING:
  from bro.authority.rules import Declaration, Mission, Prepared
  from bro.authority.values import Value
  from bro.broker.brotocol import Talk
  from bro.broker.job import CommandJob
  from bro.broker.journal import Event, Record

MISSION_TYPE_GROUP = 'bro.mission_types'
_TYPE_NAME = re.compile(r'[a-z][a-z0-9-]*')


class LaunchDenied(Exception):
  """A mission type refused a launch request."""


class UnattributablePeer(Exception):
  """The host has no complete description for a requesting peer."""


class ArtifactDenied(Exception):
  """An artifact operation the host refuses."""


class Extension(ABC):
  """A mission type's own facts about one launch, opaque to the host."""

  @abstractmethod
  def view(self) -> Mapping[str, Any]:
    """Return the JSON fields these facts add to the launch's option values."""


@dataclass(frozen=True)
class PeerDescription:
  mission: str
  workspace: str
  tree: Path
  tree_view: Path
  type: str
  expected: bool
  artifact_view: PurePosixPath | None
  published_ports: tuple[tuple[int, int], ...]
  depth: int
  extension: Extension | None = None
  mission_record: Mission | None = None


@dataclass(frozen=True)
class LaunchRequest:
  id: str
  type: str
  args: dict[str, Any]
  owner: PeerDescription
  requested_talk: Talk
  timeout: float | None
  passes: tuple[str, ...]
  share: tuple[str, ...]
  manual: bool
  record: Mission | Prepared | None = None


_RESERVED_CONTAINER_ENV = ('BROKER_', 'RIDE_', 'BRO_')
_ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


@dataclass(frozen=True)
class WorkerContainer:
  files: Mapping[str, bytes]
  command: tuple[str, ...]
  env: Mapping[str, str]
  published_ports: Mapping[int, int | None]
  artifact_view: PurePosixPath = PurePosixPath(CONTAINER_ARTIFACTS_ROOT)

  def __post_init__(self) -> None:
    artifact_view = self.artifact_view
    if not isinstance(artifact_view, (str, PurePosixPath)):
      raise ValueError('worker container artifact view must be an absolute POSIX path')
    raw_artifact_view = str(artifact_view)
    normalized_artifact_view = PurePosixPath(raw_artifact_view)
    segments = raw_artifact_view.split('/')[1:]
    if (
      not normalized_artifact_view.is_absolute()
      or raw_artifact_view.startswith('//')
      or '\0' in raw_artifact_view
      or (raw_artifact_view != '/' and any(segment in ('', '.', '..') for segment in segments))
      or str(normalized_artifact_view) != raw_artifact_view
    ):
      raise ValueError('worker container artifact view must be an absolute normalized POSIX path')

    files = dict(self.files)
    if not all(
      isinstance(path, str) and isinstance(content, bytes) for path, content in files.items()
    ):
      raise ValueError('worker container files must map POSIX paths to bytes')
    for path in files:
      segments = path.split('/')
      normalized = str(PurePosixPath(path))
      if (
        len(path) == 0
        or '\0' in path
        or path.startswith('/')
        or any(segment in ('', '.', '..') for segment in segments)
        or normalized != path
      ):
        raise ValueError(
          f'worker container file path {path!r} is not a normalized NUL-free relative POSIX path'
        )
    dockerfile = files.get('Dockerfile')
    if dockerfile is None:
      raise ValueError("worker container files need a 'Dockerfile'")
    try:
      dockerfile_text = dockerfile.decode()
    except UnicodeDecodeError as error:
      raise ValueError('worker container Dockerfile must be UTF-8') from error
    instructions = [
      line.strip()
      for line in dockerfile_text.splitlines()
      if line.strip() and not line.lstrip().startswith('#')
    ]
    try:
      from_index = next(
        index
        for index, instruction in enumerate(instructions)
        if instruction.upper().startswith('FROM ')
      )
    except StopIteration as error:
      raise ValueError('worker container Dockerfile must open FROM ${RUNTIME_IMAGE}') from error
    if not any(
      instruction.upper() == 'ARG RUNTIME_IMAGE' for instruction in instructions[:from_index]
    ) or instructions[from_index].split() != ['FROM', '${RUNTIME_IMAGE}']:
      raise ValueError(
        'worker container Dockerfile must open with ARG RUNTIME_IMAGE and FROM ${RUNTIME_IMAGE}'
      )

    if (
      not isinstance(self.command, tuple)
      or len(self.command) == 0
      or not all(isinstance(argument, str) and '\0' not in argument for argument in self.command)
      or not self.command[0]
    ):
      raise ValueError(
        'worker container command must name an executable in a non-empty string tuple'
      )
    env = dict(self.env)
    if not all(
      isinstance(name, str)
      and _ENV_NAME.fullmatch(name) is not None
      and isinstance(value, str)
      and '\0' not in value
      for name, value in env.items()
    ):
      raise ValueError(
        'worker container env must map environment variable names to NUL-free strings'
      )
    reserved = sorted(
      name for name in env if name in ('HOME', 'PATH') or name.startswith(_RESERVED_CONTAINER_ENV)
    )
    if reserved:
      raise ValueError(f'worker container env names host-owned variable(s): {", ".join(reserved)}')
    if not isinstance(self.published_ports, Mapping):
      raise ValueError('worker container published ports must map container ports to host ports')
    ports = dict(self.published_ports)
    if not all(
      isinstance(container_port, int)
      and not isinstance(container_port, bool)
      and 1 <= container_port <= 65535
      for container_port in ports
    ):
      raise ValueError('worker container published ports must use container ports in 1..65535')
    if not all(
      host_port is None
      or (
        isinstance(host_port, int)
        and not isinstance(host_port, bool)
        and 1024 <= host_port <= 65535
      )
      for host_port in ports.values()
    ):
      raise ValueError(
        'worker container published ports must use host ports in 1024..65535 or None'
      )
    requested_ports = [host_port for host_port in ports.values() if host_port is not None]
    if len(requested_ports) != len(set(requested_ports)):
      raise ValueError('worker container published ports must request distinct host ports')
    object.__setattr__(self, 'files', MappingProxyType(files))
    object.__setattr__(self, 'env', MappingProxyType(env))
    object.__setattr__(self, 'published_ports', MappingProxyType(ports))
    object.__setattr__(self, 'artifact_view', normalized_artifact_view)

  def image_hash(self, runtime_image: str) -> str:
    if not isinstance(runtime_image, str) or not runtime_image:
      raise ValueError('worker container runtime image must be a non-empty string')
    digest = hashlib.sha256()
    runtime_bytes = runtime_image.encode()
    digest.update(len(runtime_bytes).to_bytes(8, 'big'))
    digest.update(runtime_bytes)
    for path, content in sorted(self.files.items()):
      for value in (path.encode(), content):
        digest.update(len(value).to_bytes(8, 'big'))
        digest.update(value)
    return digest.hexdigest()[:12]


def _validate_grace_period(seconds: float) -> None:
  if (
    isinstance(seconds, bool)
    or not isinstance(seconds, (int, float))
    or not math.isfinite(seconds)
    or seconds < 0
  ):
    raise ValueError('worker grace period must be finite and non-negative')


@dataclass(frozen=True)
class Job:
  command: CommandJob
  grace_period: float
  extension: Extension | None = None

  def __post_init__(self) -> None:
    _validate_grace_period(self.grace_period)


@dataclass(frozen=True)
class Container:
  spec: WorkerContainer
  grace_period: float
  extension: Extension | None = None

  def __post_init__(self) -> None:
    _validate_grace_period(self.grace_period)


@dataclass(frozen=True)
class Expect:
  pending: dict[str, Any]
  extension: Extension | None = None


Run = Job | Container
JournalSubscriber = Callable[['Event', 'Record'], None]


class PeerDirectory(Protocol):
  def describe(self, mission_id: str) -> PeerDescription: ...


class ArtifactResolver(Protocol):
  def resolve(self, ref: str, peer: PeerDescription) -> Path: ...


class Host(Protocol):
  @property
  def peers(self) -> PeerDirectory: ...

  @property
  def artifacts(self) -> ArtifactResolver: ...


@dataclass(frozen=True)
class OptionValues:
  values: Mapping[str, Value]
  content: Mapping[str, Any] = field(default_factory=dict)

  def __post_init__(self) -> None:
    object.__setattr__(self, 'values', MappingProxyType(dict(self.values)))
    object.__setattr__(self, 'content', MappingProxyType(dict(self.content)))


class MissionType(ABC):
  name: str
  default_timeout: float | None = None
  widens_talk: bool = False
  manual: bool = False

  @classmethod
  def authority_declaration(cls, credential_kinds: frozenset[str]) -> Declaration:
    raise NotImplementedError(f'{cls.name} must declare its authority options')

  @classmethod
  def option_values(cls, fields: Mapping[str, Any], reading: object) -> OptionValues:
    if fields:
      raise ValueError(f'unknown {cls.name} fields: {sorted(fields)}')
    return OptionValues({})

  def prepare_content(
    self,
    content: Mapping[str, Any],
    owner: PeerDescription,
  ) -> Mapping[str, Any]:
    """Translate content from the owner's namespace to the host's."""
    return content

  def __init__(self, host: Host):
    self.host = host

  @abstractmethod
  def talk(self, request: LaunchRequest) -> Talk:
    """Return the effective talk rights for a validated common request."""

  def launch(self, request: LaunchRequest) -> Run:
    """Choose a run for an admitted request."""
    raise NotImplementedError(f'{self.name} must declare a run')

  def subscribers(self) -> Sequence[JournalSubscriber]:
    return ()


def type_name(value: str) -> str:
  if not isinstance(value, str) or _TYPE_NAME.fullmatch(value) is None:
    raise ValueError(f'invalid mission type {value!r}; expected [a-z][a-z0-9-]*')
  return value


def _entry_points() -> tuple[importlib.metadata.EntryPoint, ...]:
  return tuple(importlib.metadata.entry_points(group=MISSION_TYPE_GROUP))


def installed_type_names() -> tuple[str, ...]:
  return tuple(sorted({entry.name for entry in _entry_points()}))


def _load(entry: importlib.metadata.EntryPoint) -> type[MissionType]:
  type_name(entry.name)
  loaded = entry.load()
  if not isinstance(loaded, type) or not issubclass(loaded, MissionType):
    raise TypeError(f'mission type entry point {entry.name!r} must load a MissionType subclass')
  mission_type = cast(type[MissionType], loaded)
  if mission_type.name != entry.name:
    raise ValueError(
      f'mission type entry point {entry.name!r} loads class named {mission_type.name!r}'
    )
  return mission_type


def installed_type(name: str) -> type[MissionType]:
  type_name(name)
  matches = [entry for entry in _entry_points() if entry.name == name]
  if len(matches) == 0:
    available = ', '.join(installed_type_names()) or '(none)'
    raise KeyError(f'unknown mission type {name!r}; installed types: {available}')
  if len(matches) > 1:
    raise ValueError(f'duplicate mission type {name!r}')
  return _load(matches[0])


def installed_types() -> dict[str, type[MissionType]]:
  types: dict[str, type[MissionType]] = {}
  for entry in sorted(_entry_points(), key=lambda candidate: candidate.name):
    if entry.name in types:
      raise ValueError(f'duplicate mission type {entry.name!r}')
    types[entry.name] = _load(entry)
  return types


def resolve_wire_path(peer: PeerDescription, path: str) -> Path:
  """Map an absolute peer-visible path to its resolved location inside the tree."""
  source = Path(path)
  if not source.is_absolute():
    raise ValueError(f'{path!r} must be an absolute path')
  if peer.tree_view != peer.tree:
    if not source.is_relative_to(peer.tree_view):
      raise ValueError(f'{path!r} is outside the tree at {peer.tree_view}')
    source = peer.tree / source.relative_to(peer.tree_view)
  try:
    resolved = source.resolve()
  except (OSError, RuntimeError, ValueError) as error:
    raise ValueError(f'cannot resolve {path!r}: {error}') from error
  if not resolved.is_relative_to(peer.tree.resolve()):
    raise ValueError(f'{path!r} escapes the tree')
  return resolved
