#!/usr/bin/env python
"""Resolve credentials from one convention-based store.

The code registry declares credential kinds, descriptions, and optional install
hooks.
A store supplies material independently:
`creds/<name>.cred` is the material for one stored name, while `creds.json`
keeps the store's default picks and optionally annotates stored names with typed
sources.
A stored name is `kind+instance`, spelled `kind` when the instance is empty.
Kind-addressed reads apply caller picks over the store's defaults, then fall to
the empty instance.
`BRO_STORE` selects a directed process store.
Without it, the `~/.bro` store, or the one a launch selects in its place
(`select_store`), layers the host config's user and running command picks over
the store's defaults.
A directed store never consults the host config.

Storage-addressed reads use the name exactly as written.
A JSON value may contain `{"$cred": "<name>"}` reference nodes, optionally with
`"field": "<key>"`.
A kind-spelled reference applies the same selection and an instance-spelled
reference reads that stored instance directly.
References are expanded before values reach consumers unless their credential kind is literal.
"""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import importlib.metadata
import json
import os
import re
import shlex
import shutil
import tempfile
import threading
from abc import ABC, abstractmethod
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Optional, Protocol

from bro.base import configs, log, template
from bro.base.args import Parser, canonical_cli_name, current_cli_name
from bro.base.condition import StringVariable

__cli_name__ = 'credentials'

STORE_DIR = configs.STORE_DIR
STORE_FILE = 'creds.json'
MATERIAL_DIR = 'creds'
MATERIAL_SUFFIX = '.cred'
MINTED_SUFFIX = '.minted'

RETIRED_REGISTRY_FILE = 'registry.json'
RETIRED_CREDENTIALS_FILE = 'credentials.json'

_CREDENTIAL_SOURCE_GROUP = 'bro.credential_sources'
_CREDENTIAL_REGISTRY_GROUP = 'bro.credentials'
_BUILTIN_REGISTRY_PATH = Path(__file__).with_name('registry.json')


def _entry_points(group: str) -> tuple[importlib.metadata.EntryPoint, ...]:
  return tuple(importlib.metadata.entry_points(group=group))


def _entry_point(group: str, name: str) -> Optional[importlib.metadata.EntryPoint]:
  matches = [entry_point for entry_point in _entry_points(group) if entry_point.name == name]
  if len(matches) > 1:
    values = ', '.join(entry_point.value for entry_point in matches)
    raise ValueError(f'duplicate {group} entry point {name!r}: {values}')
  return matches[0] if len(matches) == 1 else None


INSTANCE_CHARACTERS = frozenset('abcdefghijklmnopqrstuvwxyz0123456789_-')
_NAME_GRAMMAR = re.compile(
  r'([a-z0-9_]+)(?:\+([' + re.escape(''.join(sorted(INSTANCE_CHARACTERS))) + r']*))?'
)


def parse_name(name: str) -> tuple[str, Optional[str]]:
  """Split a name into its kind and instance.

  The instance is None when the name addresses a kind rather than storage, and
  the empty string when it names the kind's empty instance (`github+`).
  """
  match = _NAME_GRAMMAR.fullmatch(name)
  if match is None:
    raise ValueError(f'malformed secret name {name!r}; expected kind or kind+instance')
  return match.group(1), match.group(2)


def is_kind_name(text: str) -> bool:
  """Whether `text` is spelled as a credential kind, registered or not."""
  match = _NAME_GRAMMAR.fullmatch(text)
  return match is not None and match.group(2) is None


def storage_name(kind: str, instance: str) -> str:
  """The canonical stored spelling of one instance of `kind`."""
  return kind if instance == '' else f'{kind}+{instance}'


def _stored_spelling(name: str) -> str:
  kind, instance = parse_name(name)
  return storage_name(kind, instance or '')


def _require_canonical_name(name: str, where: str) -> None:
  canonical = _stored_spelling(name)
  if canonical != name:
    raise ValueError(f'{where} {name!r}, which spells the stored name {canonical!r}')


def require_kind_declaration(name: str, declaration: str) -> None:
  kind, instance = parse_name(name)
  if instance is not None:
    raise ValueError(
      f'{declaration} declares credential {name!r}, which names an instance; '
      f'declare the bare kind {kind!r} instead — select its instance through the '
      "store's defaults, a project or bro creds list, or a --cred flag"
    )


def _require_kind(name: str) -> None:
  kind, instance = parse_name(name)
  if instance is not None:
    raise ValueError(
      f'secret {name!r} names a storage instance; this read is kind-addressed — '
      f'read the kind {kind!r}, or address storage via the get_instance family '
      f'(--instance in the CLI)'
    )


_REFERENCE_KEY = '$cred'
_REFERENCE_FIELD = 'field'


class SecretNotFound(Exception):
  def __init__(self, name: str):
    super().__init__(f'secret {name!r} not found')
    self.name = name


class StoredMaterialChanged(Exception):
  def __init__(self, name: str):
    super().__init__(f'secret {name!r} changed since it was read')
    self.name = name


class StoredNameLocked(Exception):
  def __init__(self, name: str):
    super().__init__(f'secret {name!r} is locked by another writer')
    self.name = name


@dataclass(frozen=True)
class _Unresolved:
  name: str


_Resolution = tuple[str, bool] | _Unresolved


class Source(Protocol):
  """One source annotation bound to a convention-named material path by Store."""

  CACHEABLE: ClassVar[bool]

  def fetch(self, material_path: Path) -> Optional[str]: ...

  def materialize_scoped(self, material_path: Path, value: str) -> tuple[Optional[dict], bytes]: ...


def _fetch_source(source: Source, material_path: Path, name: str) -> Optional[str]:
  try:
    return source.fetch(material_path)
  except (ValueError, FileNotFoundError):
    raise
  except Exception as error:
    raise ValueError(f'secret {name!r} failed to load: {error}') from error


class LocalSource:
  """Read the convention-named material file."""

  TYPE = 'local'
  CACHEABLE: ClassVar[bool] = True

  def fetch(self, material_path: Path) -> Optional[str]:
    if not material_path.is_file():
      return None
    try:
      text = material_path.read_text()
    except UnicodeDecodeError as error:
      raise ValueError(f'credential file {material_path} is not valid UTF-8 text') from error
    if '\x00' in text:
      raise ValueError(f'credential file {material_path} contains null bytes')
    return text

  def materialize_scoped(self, material_path: Path, value: str) -> tuple[Optional[dict], bytes]:
    return None, value.encode()

  @classmethod
  def from_dict(cls, data: dict) -> LocalSource:
    if len(data) > 0:
      raise ValueError(f'local credential source declares unknown fields: {sorted(data)}')
    return cls()


class SSMSource:
  """Read one decrypted AWS SSM parameter."""

  TYPE = 'ssm'
  CACHEABLE: ClassVar[bool] = True

  def __init__(self, parameter: str, region: Optional[str] = None):
    if not isinstance(parameter, str) or parameter == '':
      raise ValueError('ssm credential source parameter must be a non-empty string')
    if region is not None and (not isinstance(region, str) or region == ''):
      raise ValueError('ssm credential source region must be a non-empty string')
    self.parameter = parameter
    self.region = region

  def fetch(self, material_path: Path) -> Optional[str]:
    import boto3

    client = boto3.client('ssm', region_name=self.region)
    try:
      response = client.get_parameter(Name=self.parameter, WithDecryption=True)
    except client.exceptions.ParameterNotFound:
      return None
    return response['Parameter']['Value']

  def materialize_scoped(self, material_path: Path, value: str) -> tuple[Optional[dict], bytes]:
    return None, value.encode()

  @classmethod
  def from_dict(cls, data: dict) -> SSMSource:
    unknown = sorted(set(data) - {'parameter', 'region'})
    if len(unknown) > 0:
      raise ValueError(f'ssm credential source declares unknown fields: {unknown}')
    if 'parameter' not in data:
      raise ValueError("ssm credential source is missing 'parameter'")
    return cls(data['parameter'], data.get('region'))


@dataclass(frozen=True)
class Minted:
  value: str
  expires_at: datetime


class MintingSource(ABC):
  """Derive short-lived values from the convention-named JSON material file."""

  TYPE: ClassVar[str]
  CACHEABLE: ClassVar[bool] = False
  EXPIRY_MARGIN = timedelta(minutes=5)

  def __init__(self, **parameters: object):
    self._source_parameters = dict(parameters)
    self._minted: Optional[Minted] = None

  @abstractmethod
  def mint(self, config: dict) -> Minted: ...

  def fetch(self, material_path: Path) -> Optional[str]:
    config = self.config(material_path)
    if config is None:
      return None
    if self._minted is None or datetime.now(UTC) >= self._minted.expires_at - self.EXPIRY_MARGIN:
      self._minted = self.mint(config)
    return self._minted.value

  def config(self, material_path: Path) -> Optional[dict]:
    text = self._config_text(material_path)
    if text is None:
      return None
    return self._parse_config(material_path, text)

  def materialize_scoped(self, material_path: Path, value: str) -> tuple[Optional[dict], bytes]:
    text = self._config_text(material_path)
    if text is None:
      raise ValueError(f'{self.TYPE} config {material_path} disappeared during hydration')
    return {'type': self.TYPE, **self._source_parameters}, text.encode()

  def _config_text(self, material_path: Path) -> Optional[str]:
    if not material_path.is_file():
      return None
    try:
      return material_path.read_text()
    except UnicodeDecodeError as error:
      raise ValueError(f'{self.TYPE} config {material_path} is not valid UTF-8 text') from error

  def _parse_config(self, material_path: Path, text: str) -> dict:
    try:
      config = json.loads(text)
    except json.JSONDecodeError as error:
      raise ValueError(f'{self.TYPE} config {material_path} is not valid json') from error
    if not isinstance(config, dict):
      raise ValueError(f'{self.TYPE} config {material_path} is not a json object')
    return config

  @classmethod
  def from_dict(cls, data: dict) -> MintingSource:
    return cls(**data)


def _source_from_dict(data: dict) -> Source:
  if not isinstance(data, dict):
    raise ValueError(f'credential source annotation must be an object, got {type(data).__name__}')
  type_name = data.get('type')
  if not isinstance(type_name, str) or type_name == '':
    raise ValueError("credential source annotation must carry a non-empty string 'type'")
  parameters = {key: value for key, value in data.items() if key != 'type'}
  if type_name == LocalSource.TYPE:
    return LocalSource.from_dict(parameters)
  if type_name == SSMSource.TYPE:
    return SSMSource.from_dict(parameters)
  entry_point = _entry_point(_CREDENTIAL_SOURCE_GROUP, type_name)
  if entry_point is None:
    known = sorted(
      {LocalSource.TYPE, SSMSource.TYPE}
      | {item.name for item in _entry_points(_CREDENTIAL_SOURCE_GROUP)}
    )
    raise ValueError(f'unknown credential source type {type_name!r}; known: {known}')
  source_class = entry_point.load()
  if not isinstance(source_class, type) or not issubclass(source_class, MintingSource):
    raise TypeError(
      f'{_CREDENTIAL_SOURCE_GROUP} entry point {type_name!r} must load a MintingSource class'
    )
  return source_class.from_dict(parameters)


class CredentialKind:
  """Code-owned metadata for one credential kind."""

  def __init__(
    self,
    name: str,
    description: str,
    *,
    install: Optional[dict] = None,
    literal: bool = False,
  ):
    _require_kind(name)
    if (
      not isinstance(description, str) or description.strip() != description or '\n' in description
    ):
      raise ValueError(f'credential kind {name!r}: description must be one trimmed line')
    if description == '':
      raise ValueError(f'credential kind {name!r}: description must not be empty')
    if install is not None and not isinstance(install, dict):
      raise ValueError(
        f'credential kind {name!r}: install must be an object, got {type(install).__name__}'
      )
    if not isinstance(literal, bool):
      raise ValueError(
        f'credential kind {name!r}: literal must be a boolean, got {type(literal).__name__}'
      )
    self.name = name
    self.description = description
    self.literal = literal
    self.install_template = install
    self.install = self.install_for(name)

  def install_for(self, name: str) -> Optional[dict]:
    if self.install_template is None:
      return None
    install = _render_install(self.install_template, name)
    _validate_install(name, install)
    return install

  @classmethod
  def from_dict(cls, name: str, data: dict) -> CredentialKind:
    if not isinstance(data, dict):
      raise ValueError(f'credential registry entry {name!r} must be an object')
    unknown = sorted(set(data) - {'description', 'install', 'literal'})
    if len(unknown) > 0:
      raise ValueError(
        f'credential registry entry {name!r} carries retired or unknown fields {unknown}; '
        f'entries may contain only description, install, and literal; source configuration belongs in '
        f'{STORE_FILE}, and material belongs in {MATERIAL_DIR}/<name>{MATERIAL_SUFFIX}'
      )
    if 'description' not in data:
      raise ValueError(f'credential registry entry {name!r} is missing required description')
    return cls(
      name,
      data['description'],
      install=data.get('install'),
      literal=data.get('literal', False),
    )


def _render_install(install: dict, name: str) -> dict:
  variables = {'name': StringVariable(name)}

  def render(value: object) -> object:
    if isinstance(value, str):
      return template.render(value, variables)
    if isinstance(value, dict):
      return {key: render(item) for key, item in value.items()}
    raise ValueError(f'install hook for {name!r} carries an unexpected {type(value).__name__}')

  return {section: render(value) for section, value in install.items()}


def _parse_json_object(name: str, raw: str) -> dict:
  try:
    value = json.loads(raw)
  except json.JSONDecodeError as error:
    raise ValueError(f'secret {name!r} is not valid json') from error
  if not isinstance(value, dict):
    raise ValueError(f'secret {name!r} is not a json object')
  return value


def _contains_reference(node: Any) -> bool:
  if isinstance(node, dict):
    return _REFERENCE_KEY in node or any(_contains_reference(value) for value in node.values())
  if isinstance(node, list):
    return any(_contains_reference(item) for item in node)
  return False


def _referenced_names(text: str) -> set[str]:
  def walk(node: Any) -> set[str]:
    if isinstance(node, dict):
      if _REFERENCE_KEY in node:
        target = node[_REFERENCE_KEY]
        return {target} if isinstance(target, str) else set()
      return {name for value in node.values() for name in walk(value)}
    if isinstance(node, list):
      return {name for item in node for name in walk(item)}
    return set()

  try:
    tree = json.loads(text)
  except json.JSONDecodeError:
    return set()
  return walk(tree)


class Store:
  """Resolve one code registry against one exclusive directory and selection.

  Caller picks layer over the directory's defaults.
  A kind outside `readable`, or a stored name outside `readable_names`, resolves
  as absent when either bound is given.
  """

  def __init__(
    self,
    registry: Mapping[str, CredentialKind],
    store_dir: str | Path,
    selection: Mapping[str, str],
    *,
    readable: Optional[Iterable[str]] = None,
    readable_names: Optional[Iterable[str]] = None,
  ):
    self.registry = dict(registry)
    self.store_dir = Path(store_dir)
    self._generation = 0
    self._material: dict[str, str] | None = None
    self._config_bytes: bytes | None = None
    self._caller_selection = _validate_selection(selection, self.registry)
    self.defaults, self._sources = self._load_config()
    self.selection = {**self.defaults, **self._caller_selection}
    self._readable = None if readable is None else frozenset(readable)
    if self._readable is not None:
      unknown = sorted(self._readable - self.registry.keys())
      if len(unknown) > 0:
        raise ValueError(f'readable kinds outside the registry: {unknown}')
    self._readable_names = (
      None
      if readable_names is None
      else frozenset(_stored_spelling(name) for name in readable_names)
    )
    if self._readable_names is not None:
      unknown = sorted(
        name for name in self._readable_names if parse_name(name)[0] not in self.registry
      )
      if len(unknown) > 0:
        raise ValueError(f'readable names outside the registry: {unknown}')
    self._reject_noncanonical_material()
    self._cache: dict[str, str] = {}
    self._winners: dict[str, Source] = {}
    self._lock = threading.RLock()

  def _load_config(self) -> tuple[dict[str, str], dict[str, Source]]:
    path = self.store_dir / STORE_FILE
    if not path.is_file():
      return {}, {}
    try:
      self._config_bytes = path.read_bytes()
      data = json.loads(self._config_bytes)
    except json.JSONDecodeError as error:
      raise ValueError(f'credential store file {path} is not valid json') from error
    if not isinstance(data, dict):
      raise ValueError(f'credential store file {path} must be a json object')
    unknown = sorted(
      set(data) - {'defaults', 'sources', 'generation', 'material', 'operation', 'kinds'}
    )
    if len(unknown) > 0:
      raise ValueError(
        f'{path} has credential entries outside "sources": {", ".join(unknown)}; '
        'move typed source annotations under "sources"'
      )
    material = data.get('material')
    if 'material' in data:
      generation = data.get('generation')
      if type(generation) is not int or generation < 0 or not isinstance(material, dict):
        raise ValueError(f'{path}: indexed stores require material and a generation')
      for name, filename in material.items():
        _require_canonical_name(name, f'{path}: material names')
        if not isinstance(filename, str) or PurePosixPath(filename).parts != (
          MATERIAL_DIR,
          PurePosixPath(filename).name,
        ):
          raise ValueError(f'{path}: invalid material path {filename!r}')
      self._material = dict(material)
      self._generation = generation
    elif {'generation', 'operation', 'kinds'} & data.keys():
      raise ValueError(f'{path}: generation requires a material index')
    defaults = registered_picks(
      parse_picks(data.get('defaults', []), where=str(path), field='defaults'),
      self.registry,
      where=f'{path}: defaults',
    )
    if self._material is not None:
      missing = {
        storage_name(kind, instance) for kind, instance in defaults.items()
      } - self._material.keys()
      if missing:
        raise ValueError(f'{path}: defaults name unindexed material: {sorted(missing)}')
    source_data = data.get('sources', {})
    if not isinstance(source_data, dict):
      raise ValueError(f'{path}: sources must be a json object')
    sources: dict[str, Source] = {}
    for name, annotation in source_data.items():
      _require_canonical_name(name, f'{path}: sources annotates')
      kind, _ = parse_name(name)
      if not isinstance(annotation, dict):
        raise ValueError(f'credential source annotation {name!r} must be an object')
      type_name = annotation.get('type')
      if not isinstance(type_name, str) or type_name == '':
        raise ValueError(
          f'credential source annotation {name!r} must carry a non-empty string type'
        )
      if kind not in self.registry:
        if (
          type_name in {LocalSource.TYPE, SSMSource.TYPE}
          or _entry_point(_CREDENTIAL_SOURCE_GROUP, type_name) is not None
        ):
          _source_from_dict(annotation)
        continue
      sources[name] = _source_from_dict(annotation)
    return defaults, sources

  def _reject_noncanonical_material(self) -> None:
    if self._material is not None:
      return
    material_dir = self.store_dir / MATERIAL_DIR
    if not material_dir.is_dir():
      return
    for path in sorted(material_dir.glob(f'*{MATERIAL_SUFFIX}')):
      _require_canonical_name(path.name.removesuffix(MATERIAL_SUFFIX), f'{material_dir} holds')

  @property
  def generation(self) -> int:
    with self._lock:
      self._refresh()
      return self._generation

  def _refresh(self) -> None:
    if self._material is None:
      return
    content = (self.store_dir / STORE_FILE).read_bytes()
    if content == self._config_bytes:
      return
    previous = self._generation
    self.defaults, self._sources = self._load_config()
    if self._generation <= previous:
      raise ValueError('credential index changed without advancing its generation')
    self.selection = {**self.defaults, **self._caller_selection}
    self._cache.clear()
    self._winners.clear()

  def _material_path(self, storage_name: str) -> Path:
    if self._material is not None:
      if storage_name not in self._material:
        raise SecretNotFound(storage_name)
      return self.store_dir / self._material[storage_name]
    return self.store_dir / MATERIAL_DIR / f'{storage_name}{MATERIAL_SUFFIX}'

  def selected_name(self, name: str) -> str:
    with self._lock:
      self._refresh()
      return self._selected_name(name)

  def _selected_name(self, name: str) -> str:
    kind, instance = parse_name(name)
    return storage_name(kind, self.selection.get(kind, '') if instance is None else instance)

  def _source(self, storage_name: str) -> Source:
    return self._sources.get(storage_name, LocalSource())

  def resolve(self, name: str) -> Optional[tuple[str, bool]]:
    resolved = self._resolution(name, requested=name, selected=True)
    return None if isinstance(resolved, _Unresolved) else resolved

  def resolve_instance(self, name: str) -> Optional[tuple[str, bool]]:
    parse_name(name)
    resolved = self._resolution(name, requested=name)
    return None if isinstance(resolved, _Unresolved) else resolved

  def require_resolution(self, name: str) -> tuple[str, bool]:
    resolved = self._resolution(name, requested=name, selected=True)
    if isinstance(resolved, _Unresolved):
      raise SecretNotFound(resolved.name)
    return resolved

  def _resolution(self, name: str, *, requested: str, selected: bool = False) -> _Resolution:
    with self._lock:
      while True:
        self._refresh()
        generation = self._generation
        stored = self._selected_name(name) if selected else _stored_spelling(name)
        if self._readable_names is not None and stored not in self._readable_names:
          return _Unresolved(requested)
        try:
          result = self._resolve(stored, chain=())
        except FileNotFoundError:
          if self._material is None:
            return _Unresolved(stored)
          self._refresh()
          if self._generation != generation:
            continue
          raise ValueError(
            f'credential store corruption: indexed material for {stored!r} is absent'
          ) from None
        self._refresh()
        if self._generation == generation:
          return result

  def _resolve(self, storage_name: str, chain: tuple[str, ...]) -> _Resolution:
    kind, _ = parse_name(storage_name)
    if (
      kind not in self.registry
      or (self._readable is not None and kind not in self._readable)
      or (self._material is not None and storage_name not in self._material)
    ):
      return _Unresolved(storage_name)
    cached = self._cache.get(storage_name)
    if cached is not None:
      return cached, True
    kind, _ = parse_name(storage_name)
    if kind not in self.registry or (self._readable is not None and kind not in self._readable):
      return _Unresolved(storage_name)
    source = self._source(storage_name)
    raw = _fetch_source(source, self._material_path(storage_name), storage_name)
    if raw is None:
      if self._material is not None:
        raise FileNotFoundError(self._material_path(storage_name))
      return _Unresolved(storage_name)
    literal = self.registry[kind].literal
    text = raw if literal else raw.strip()
    expanded = (text, True) if literal else self._expand_references(text, (*chain, storage_name))
    if isinstance(expanded, _Unresolved):
      return expanded
    value, references_cacheable = expanded
    self._winners[storage_name] = source
    cacheable = source.CACHEABLE and references_cacheable
    if cacheable:
      self._cache[storage_name] = value
    return value, cacheable

  def _expand_references(self, text: str, chain: tuple[str, ...]) -> _Resolution:
    try:
      tree = json.loads(text)
    except json.JSONDecodeError:
      return text, True
    if not _contains_reference(tree):
      return text, True
    referenced_cacheable: list[bool] = []
    unresolved: list[_Unresolved] = []
    substituted = self._substitute_references(tree, chain, referenced_cacheable, unresolved)
    if len(unresolved) > 0:
      return unresolved[0]
    return json.dumps(substituted), all(referenced_cacheable)

  def _substitute_references(
    self,
    node: Any,
    chain: tuple[str, ...],
    referenced_cacheable: list[bool],
    unresolved: list[_Unresolved],
  ) -> Any:
    if isinstance(node, dict):
      if _REFERENCE_KEY in node:
        return self._referenced_value(node, chain, referenced_cacheable, unresolved)
      return {
        key: self._substitute_references(value, chain, referenced_cacheable, unresolved)
        for key, value in node.items()
      }
    if isinstance(node, list):
      return [
        self._substitute_references(item, chain, referenced_cacheable, unresolved) for item in node
      ]
    return node

  def _referenced_value(
    self,
    node: dict,
    chain: tuple[str, ...],
    referenced_cacheable: list[bool],
    unresolved: list[_Unresolved],
  ) -> Any:
    referrer = chain[-1]
    unknown = sorted(set(node) - {_REFERENCE_KEY, _REFERENCE_FIELD})
    if len(unknown) > 0:
      raise ValueError(
        f'secret {referrer!r}: reference node has unknown keys: {", ".join(map(repr, unknown))}'
      )
    target = node[_REFERENCE_KEY]
    if not isinstance(target, str):
      raise ValueError(f'secret {referrer!r}: reference name must be a string, got {target!r}')
    field = node.get(_REFERENCE_FIELD)
    if field is not None and not isinstance(field, str):
      raise ValueError(f'secret {referrer!r}: reference field must be a string, got {field!r}')
    target_storage = self._selected_name(target)
    if target_storage in chain:
      raise ValueError(f'credential reference cycle: {" -> ".join((*chain, target_storage))}')
    resolved = self._resolve(target_storage, chain)
    if isinstance(resolved, _Unresolved):
      unresolved.append(resolved)
      return None
    value, cacheable = resolved
    referenced_cacheable.append(cacheable)
    try:
      parsed = json.loads(value)
    except json.JSONDecodeError:
      parsed = None
    if isinstance(parsed, dict):
      if field is None:
        return parsed
      if field not in parsed:
        raise ValueError(
          f'secret {referrer!r}: referenced secret {target!r} has no field {field!r}'
        )
      return parsed[field]
    if field is not None:
      raise ValueError(
        f'secret {referrer!r}: referenced secret {target!r} is not a json object; '
        f'cannot take field {field!r}'
      )
    return value

  def try_get(self, name: str) -> Optional[str]:
    _require_kind(name)
    resolved = self.resolve(name)
    return None if resolved is None else resolved[0]

  def try_get_instance(self, name: str) -> Optional[str]:
    resolved = self.resolve_instance(name)
    return None if resolved is None else resolved[0]

  def get(self, name: str) -> str:
    _require_kind(name)
    resolved = self._resolution(name, requested=name, selected=True)
    if isinstance(resolved, _Unresolved):
      raise SecretNotFound(resolved.name)
    return resolved[0]

  def get_instance(self, name: str) -> str:
    parse_name(name)
    resolved = self._resolution(name, requested=name)
    if isinstance(resolved, _Unresolved):
      raise SecretNotFound(resolved.name)
    return resolved[0]

  def get_json(self, name: str) -> dict:
    return _parse_json_object(name, self.get(name))

  def get_instance_json(self, name: str) -> dict:
    return _parse_json_object(name, self.get_instance(name))

  def available(self, name: str) -> bool:
    return self.try_get(name) is not None

  def available_instance(self, name: str) -> bool:
    return self.try_get_instance(name) is not None

  def known_names(self) -> frozenset[str]:
    return frozenset(self.registry)

  def instance_names(self) -> frozenset[str]:
    with self._lock:
      self._refresh()
      if self._material is not None:
        return frozenset(name for name in self._material if parse_name(name)[0] in self.registry)
    names = set(self._sources)
    material_dir = self.store_dir / MATERIAL_DIR
    if material_dir.is_dir():
      for path in material_dir.glob(f'*{MATERIAL_SUFFIX}'):
        names.add(path.name.removesuffix(MATERIAL_SUFFIX))
    accepted: set[str] = set()
    for name in names:
      kind, _ = parse_name(name)
      if kind in self.registry:
        accepted.add(name)
    return frozenset(accepted)

  def held_picks(self) -> tuple[str, ...]:
    """The pick each kind holding readable material reads, spelled `kind+instance`, sorted."""
    with self._lock:
      present = self.instance_names()
      picks = []
      for kind in self.registry:
        instance = self.selection.get(kind, '')
        stored = storage_name(kind, instance)
        if (
          stored in present
          and (self._readable is None or kind in self._readable)
          and (self._readable_names is None or stored in self._readable_names)
        ):
          picks.append(_selection_spelling(kind, instance))
      return tuple(sorted(picks))

  def winning_source(self, name: str) -> Source:
    return self._winners[self.selected_name(name)]

  def material_path(self, name: str) -> Path:
    return self._material_path(self.selected_name(name))

  def source_type(self, name: str) -> str:
    storage = self._writable_storage_name(name)
    type_name = getattr(self._source(storage), 'TYPE', None)
    if not isinstance(type_name, str) or type_name == '':
      raise TypeError(f'secret {storage!r} has a source without a type name')
    return type_name

  def read_stored_material(self, name: str) -> bytes | None:
    storage = self._writable_storage_name(name)
    path = self._material_path(storage)
    try:
      return path.read_bytes()
    except FileNotFoundError:
      return None

  @contextlib.contextmanager
  def stored_name_lock(self, name: str, *, blocking: bool = True) -> Iterator[None]:
    storage = self._writable_storage_name(name)
    lock_directory = self.store_dir / MATERIAL_DIR / '.locks'
    lock_directory.mkdir(parents=True, exist_ok=True)
    path = lock_directory / f'{storage}.lock'
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    os.chmod(path, 0o600)
    with os.fdopen(descriptor, 'r+') as lock:
      operation = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
      try:
        fcntl.flock(lock, operation)
      except BlockingIOError as error:
        raise StoredNameLocked(storage) from error
      yield

  def write_stored_material(
    self,
    name: str,
    material: bytes,
    *,
    expected: bytes | None,
  ) -> None:
    storage = self._writable_storage_name(name)
    if not isinstance(material, bytes):
      raise TypeError('stored credential material must be bytes')
    if self.source_type(storage) != LocalSource.TYPE:
      raise ValueError(f'secret {storage!r} has a non-local source and cannot be written')
    path = self._material_path(storage)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
    temporary = Path(temporary_name)
    try:
      os.fchmod(descriptor, 0o600)
      with os.fdopen(descriptor, 'wb') as stream:
        stream.write(material)
        stream.flush()
        os.fsync(stream.fileno())
      current = self.read_stored_material(storage)
      if current != expected:
        raise StoredMaterialChanged(storage)
      os.replace(temporary, path)
    except BaseException:
      temporary.unlink(missing_ok=True)
      raise

  def _writable_storage_name(self, name: str) -> str:
    _require_canonical_name(name, 'credential writer received')
    kind, _ = parse_name(name)
    if kind not in self.registry:
      raise ValueError(f'credential writer received unregistered kind {kind!r}')
    return name


def _selection_spelling(kind: str, instance: str) -> str:
  return f'{kind}+{instance}'


def parse_picks(entries: object, *, where: str, field: str) -> dict[str, str]:
  """Parse one explicit kind-to-instance pick list."""
  if not isinstance(entries, list):
    raise ValueError(f'{where}: {field} must be a list')
  picks: dict[str, str] = {}
  for entry in entries:
    if not isinstance(entry, str):
      raise ValueError(f'{where}: {field} selection {entry!r} must be a string')
    try:
      kind, instance = parse_name(entry)
    except ValueError as error:
      raise ValueError(f'{where}: {error}') from error
    if instance is None:
      raise ValueError(
        f'{where}: selection {entry!r} names no instance; write '
        f"'{entry}+<instance>', or '{entry}+' for the empty instance"
      )
    if kind in picks:
      raise ValueError(f'{where}: {field} selects kind {kind!r} twice')
    picks[kind] = instance
  return picks


def registered_picks(
  picks: Mapping[str, str], kinds: Collection[str], *, where: str
) -> dict[str, str]:
  result = {}
  for kind, instance in picks.items():
    if kind in kinds:
      result[kind] = instance
    else:
      log.verbose('%s: skipping pick for unregistered credential kind %r', where, kind)
  return result


def _validate_selection(
  selection: Mapping[str, str], registry: Mapping[str, CredentialKind]
) -> dict[str, str]:
  result: dict[str, str] = {}
  for kind, instance in selection.items():
    _require_kind(kind)
    if kind not in registry:
      raise ValueError(f'instance selected for unknown credential kind {kind!r}')
    if not isinstance(instance, str):
      raise ValueError(f'credential instance for {kind!r} must be a string')
    parse_name(f'{kind}+{instance}')
    result[kind] = instance
  return result


def _contributed_registry_data() -> dict[str, dict]:
  data: dict[str, dict] = {}
  for entry_point in _entry_points(_CREDENTIAL_REGISTRY_GROUP):
    if entry_point.name in data:
      raise ValueError(f'duplicate {_CREDENTIAL_REGISTRY_GROUP} entry point {entry_point.name!r}')
    entry = entry_point.load()
    if not isinstance(entry, dict):
      raise TypeError(
        f'{_CREDENTIAL_REGISTRY_GROUP} entry point {entry_point.name!r} must load a dict'
      )
    data[entry_point.name] = dict(entry)
  return data


def default_registry() -> dict[str, CredentialKind]:
  data = json.loads(_BUILTIN_REGISTRY_PATH.read_text())
  if not isinstance(data, dict):
    raise ValueError(f'credential registry {_BUILTIN_REGISTRY_PATH} must be a json object')
  for name, entry in _contributed_registry_data().items():
    if name in data:
      raise ValueError(f'credential registry contribution duplicates kind {name!r}')
    data[name] = entry
  return {name: CredentialKind.from_dict(name, entry) for name, entry in data.items()}


def _reject_retired_store_files() -> None:
  for filename in (RETIRED_REGISTRY_FILE, RETIRED_CREDENTIALS_FILE):
    path = Path(STORE_DIR) / filename
    if path.exists():
      raise ValueError(
        f'retired credential file {path}; credential material belongs at '
        f'{Path(STORE_DIR) / MATERIAL_DIR}/<name>{MATERIAL_SUFFIX} and typed sources under '
        f'"sources" in {Path(STORE_DIR) / STORE_FILE}'
      )


_default_store: Optional[Store] = None
_default_store_lock = threading.Lock()
_store_override: contextvars.ContextVar[Optional[Store]] = contextvars.ContextVar(
  'store_override', default=None
)


# The store `select_store` put in place of `~/.bro`, or None.
SELECTED_STORE: Optional[str] = None


def select_store(directory: str) -> None:
  """Read the store at `directory` in place of `~/.bro`, under the host config's picks."""
  global STORE_DIR, SELECTED_STORE
  if 'BRO_STORE' in os.environ:
    raise ValueError(f'BRO_STORE already directs this process to the store at {STORE_DIR}')
  if not Path(directory).is_dir():
    raise ValueError(f'credential store {directory} does not exist')
  STORE_DIR = SELECTED_STORE = directory


def command_store(command: Optional[str], *, invoked_as: Optional[str] = None) -> Store:
  """The store `command` reads: the one `BRO_STORE` directs, whole, or else the
  host store under `user.creds` and the command's own `user.tools` picks."""
  _reject_retired_store_files()
  registry = default_registry()
  selection: dict[str, str] = {}
  if 'BRO_STORE' not in os.environ:
    from bro.base import host_config

    configured = host_config.tool_selection(command, invoked_as=invoked_as)
    selection = registered_picks(configured.instances, registry, where=str(host_config.file()))
  return Store(registry, STORE_DIR, selection)


def default_store() -> Store:
  override = _store_override.get()
  if override is not None:
    return override
  global _default_store
  if _default_store is None:
    with _default_store_lock:
      if _default_store is None:
        _default_store = command_store(canonical_cli_name(), invoked_as=current_cli_name())
  return _default_store


@contextlib.contextmanager
def as_default_store(store: Store) -> Iterator[None]:
  """resolve through `store` as the default for the block, in the calling
  thread or task alone — for a read made on another launch's behalf, under
  that launch's selection rather than this process's own."""
  token = _store_override.set(store)
  try:
    yield
  finally:
    _store_override.reset(token)


def get(name: str) -> str:
  return default_store().get(name)


def try_get(name: str) -> Optional[str]:
  return default_store().try_get(name)


def get_json(name: str) -> dict:
  return default_store().get_json(name)


def available(name: str) -> bool:
  return default_store().available(name)


def known_names() -> frozenset[str]:
  return default_store().known_names()


def _scoped_selection(store: Store, required: set[str], optional: set[str]) -> list[str]:
  present = store.instance_names()
  selection: list[str] = []
  for name in sorted(required):
    kind, _ = parse_name(name)
    if kind not in store.registry:
      raise ValueError(f'unknown secret {name!r} declared in manifest; not in the registry')
    storage = store.selected_name(name)
    if storage not in present:
      raise SecretNotFound(storage)
    selection.append(name)
  for name in sorted(optional - required):
    kind, instance = parse_name(name)
    if kind not in store.registry:
      raise ValueError(f'unknown secret {name!r} declared in manifest; not in the registry')
    storage = store.selected_name(name)
    picked = instance is not None or kind in store.selection
    if storage not in present:
      if picked:
        raise SecretNotFound(storage)
      log.debug('optional secret %r has no empty instance; skipping', name)
      continue
    selection.append(name)
  return selection


def build_scoped_store(
  store: Store, names: Iterable[str], *, optional: Iterable[str] = ()
) -> tuple[dict[str, bytes], frozenset[str]]:
  """Hydrate stored names and report the loaded kinds whose hooks apply."""
  selection = _scoped_selection(store, set(names), set(optional))
  files: dict[str, bytes] = {}
  typed_sources: dict[str, dict] = {}
  scoped_names: set[str] = set()
  default_names: dict[str, str] = {}
  pending_references: list[tuple[str, str]] = []
  declared_hydrated: set[str] = set()

  def choose_default(name: str) -> None:
    kind, instance = parse_name(name)
    storage = store.selected_name(name)
    if instance is None or kind not in default_names:
      default_names[kind] = storage

  def materialize(name: str, value: str, cacheable: bool) -> None:
    storage = store.selected_name(name)
    if storage in scoped_names:
      return
    source = store.winning_source(name)
    material_path = store.material_path(name)
    if not cacheable:
      raw = _fetch_source(source, material_path, storage)
      if raw is None:
        raise ValueError(f'secret {storage!r} disappeared during hydration')
      kind, _ = parse_name(storage)
      literal = store.registry[kind].literal
      value = raw if literal else raw.strip()
      if not literal:
        for reference in sorted(_referenced_names(value)):
          pending_references.append((storage, reference))
    try:
      annotation, content = source.materialize_scoped(material_path, value)
    except ValueError:
      raise
    except Exception as error:
      raise ValueError(f'secret {storage!r} failed to load: {error}') from error
    files[f'{MATERIAL_DIR}/{storage}{MATERIAL_SUFFIX}'] = content
    if annotation is not None:
      typed_sources[storage] = annotation
    scoped_names.add(storage)

  for name in selection:
    resolved = store.require_resolution(name)
    choose_default(name)
    materialize(name, *resolved)
    declared_hydrated.add(parse_name(name)[0])

  while len(pending_references) > 0:
    referrer, reference = pending_references.pop(0)
    reference_storage = store.selected_name(reference)
    if reference_storage in scoped_names:
      continue
    if parse_name(reference)[1] is None:
      choose_default(reference)
    resolved = store.require_resolution(reference)
    log.info('hydrating %r into the scope: referenced by %r', reference_storage, referrer)
    materialize(reference, *resolved)

  defaults = [
    _selection_spelling(kind, parse_name(storage)[1] or '')
    for kind, storage in sorted(default_names.items())
  ]
  files[STORE_FILE] = json.dumps(
    {
      'defaults': defaults,
      'sources': typed_sources,
      'generation': 0,
      'material': {
        name: f'{MATERIAL_DIR}/{name}{MATERIAL_SUFFIX}' for name in sorted(scoped_names)
      },
      'kinds': sorted(declared_hydrated),
    }
  ).encode()
  return files, frozenset(declared_hydrated)


def scoped_view_store(store: Store, names: Iterable[str], *, optional: Iterable[str] = ()) -> Store:
  selection = _scoped_selection(store, set(names), set(optional))
  view_selection = dict(store.selection)
  readable_names: set[str] = set()
  for name in selection:
    kind, instance = parse_name(name)
    readable_names.add(store.selected_name(name))
    if instance is not None:
      view_selection[kind] = instance
  return Store(
    store.registry,
    store.store_dir,
    view_selection,
    readable_names=readable_names,
  )


def apply_grant_revoke(
  computed: Iterable[str],
  *,
  grant: Iterable[str] = (),
  revoke: Iterable[str] = (),
  subject: str = 'set',
) -> set[str]:
  result = set(computed)
  grant = list(grant)
  revoke = list(revoke)
  both = sorted(set(grant) & set(revoke))
  if len(both) > 0:
    raise ValueError(f'cannot grant and revoke the same name: {", ".join(both)}')
  for name in grant:
    if name in result:
      raise ValueError(f'cannot grant {name!r}: already in the {subject}')
    result.add(name)
  for name in revoke:
    if name not in result:
      raise ValueError(f'cannot revoke {name!r}: not in the {subject}')
    result.remove(name)
  return result


_INSTALL_SECTIONS = ('files', 'env', 'commands')
_INSTALL_VALUE_KEYS = ('path', 'secret')


def _validate_install(name: str, install: dict) -> None:
  unknown = sorted(set(install) - set(_INSTALL_SECTIONS))
  if len(unknown) > 0:
    raise ValueError(
      f'secret {name!r}: install declares unknown section(s) {", ".join(unknown)}; '
      f'known: {", ".join(_INSTALL_SECTIONS)}'
    )
  for section in _INSTALL_SECTIONS:
    if section in install and not isinstance(install[section], dict):
      raise ValueError(f'secret {name!r}: install {section} must be an object')
  for path, value in install.get('files', {}).items():
    _validate_install_path(name, path)
    _validate_install_value(name, value)
  for value in install.get('env', {}).values():
    _validate_install_value(name, value)
  for command, spec in install.get('commands', {}).items():
    if len(command) == 0 or '/' in command:
      raise ValueError(f'secret {name!r}: install shadows a malformed command {command!r}')
    if not isinstance(spec, dict) or set(spec) - {'env'} != set():
      raise ValueError(f'secret {name!r}: install command {command!r} declares only env')
    if 'env' in spec and not isinstance(spec['env'], dict):
      raise ValueError(f'secret {name!r}: install command {command!r} env must be an object')
    for value in spec.get('env', {}).values():
      _validate_install_value(name, value)


def _validate_install_path(name: str, path: str) -> None:
  if not isinstance(path, str):
    raise ValueError(f'secret {name!r}: install path must be a string')
  candidate = PurePosixPath(path)
  if candidate.is_absolute() or '..' in candidate.parts or len(candidate.parts) == 0:
    raise ValueError(
      f'secret {name!r}: install path {path!r} must be relative to the install directory'
    )


def _validate_install_value(name: str, value: object) -> None:
  if isinstance(value, str):
    return
  if not isinstance(value, dict) or len(value) != 1 or set(value) - set(_INSTALL_VALUE_KEYS):
    raise ValueError(
      f'secret {name!r}: install value must be text or one of '
      f'{", ".join("{" + key + ": ...}" for key in _INSTALL_VALUE_KEYS)}, got {value!r}'
    )
  ((key, target),) = value.items()
  if not isinstance(target, str):
    raise ValueError(f'secret {name!r}: install {key} must name a string, got {target!r}')
  if key == 'path':
    _validate_install_path(name, target)
  else:
    require_kind_declaration(target, f'secret {name!r}: install')


def install_hooks(
  registry: Mapping[str, CredentialKind],
  kinds: Iterable[str],
  store: Store,
  directory: Path,
  env: Mapping[str, str],
) -> dict[str, str]:
  from bro.base.credential_apply import install

  return install(registry, set(kinds), store, directory, env)


def _claim(owners: dict[str, str], subject: str, name: str) -> None:
  owner = owners.setdefault(subject, name)
  if owner != name:
    raise ValueError(f'install hooks for {owner!r} and {name!r} both declare {subject}')


def _install_value(value: object, directory: Path, store: Store) -> str:
  if isinstance(value, str):
    return value
  assert isinstance(value, dict)
  ((key, target),) = value.items()
  assert isinstance(target, str)
  if key == 'path':
    return str(directory / target)
  return store.get(target)


def _command_wrapper(
  name: str,
  command: str,
  variables: Mapping[str, object],
  directory: Path,
  env: Mapping[str, str],
  store: Store,
) -> str:
  search_path = os.pathsep.join(
    part
    for part in env.get('PATH', os.defpath).split(os.pathsep)
    if Path(part) != directory / 'bin'
  )
  target = shutil.which(command, path=search_path)
  if target is None:
    raise RuntimeError(
      f'the install hook for {name!r} shadows {command!r}, which is not on the '
      f"session's PATH — install it, or revoke {name!r} for this launch"
    )
  assignments = []
  for variable, value in variables.items():
    if isinstance(value, dict) and 'secret' in value:
      assignments.append(f'{variable}="$(credentials get {value["secret"]})"')
    else:
      assignments.append(f'{variable}={shlex.quote(_install_value(value, directory, store))}')
  run = ' '.join([*assignments, 'exec', shlex.quote(target), '"$@"'])
  return f'#!/usr/bin/env bash\n{run}\n'


def _get(name: str, field: Optional[str], as_json: bool, instance: bool) -> Optional[int]:
  store = default_store()
  try:
    if field is None and not as_json:
      print(store.get_instance(name) if instance else store.get(name))
      return None
    data = store.get_instance_json(name) if instance else store.get_json(name)
  except (SecretNotFound, ValueError) as error:
    log.error('%s', error)
    return 1
  value: dict | str = data
  if field is not None:
    if field not in data:
      log.error('secret %r has no field %r', name, field)
      return 1
    value = data[field]
  print(
    json.dumps(value, indent=2)
    if as_json
    else value
    if isinstance(value, str)
    else json.dumps(value)
  )
  return None


def _list_available(instance: bool) -> None:
  store = default_store()
  if instance:
    for name in sorted(store.instance_names()):
      print(name)
    return
  for name in sorted(store.known_names()):
    print(f'{name}: {store.registry[name].description}')


def _install_hooks(directory: str, kinds: list[str]) -> None:
  store = default_store()
  exported = install_hooks(store.registry, kinds, store, Path(directory), os.environ)
  for name in sorted(exported):
    print(f'export {name}={shlex.quote(exported[name])}')


def _apply(directory: str, request: str) -> None:
  from bro.base.credential_apply import apply_request

  generation = apply_request(
    Path(os.environ['BRO_STORE']), Path(directory), json.loads(Path(request).read_text())
  )
  print(json.dumps({'generation': generation}))


def main(argv: list[str]) -> Optional[int]:
  parser = Parser(description='resolve credentials from the default store')
  subparser = parser.add_subparsers(dest='action', required=True)
  get_parser = subparser.add_parser('get', help='resolve a secret and print it')
  get_parser.add_argument(
    'name',
    help='secret kind; with --instance, a storage name (kind or kind+instance)',
  )
  get_parser.add_argument('--field', help='for a json secret, print only this field')
  get_parser.add_argument(
    '--json', dest='as_json', action='store_true', help='parse as json and pretty-print (indent=2)'
  )
  get_parser.add_argument(
    '--instance', '-i', action='store_true', help='address storage by exact name instead of kind'
  )
  get_parser.set_handler(_get)
  list_parser = subparser.add_parser('list', help='list credential kinds and their descriptions')
  list_parser.add_argument(
    '--instance', '-i', action='store_true', help='list names present in the store instead of kinds'
  )
  list_parser.set_handler(_list_available)
  hooks_parser = subparser.add_parser(
    'install-hooks',
    help='apply named credential hooks and print the environment they export',
  )
  hooks_parser.add_argument('directory', help='directory the hooks may write into')
  hooks_parser.add_argument('kinds', nargs='*', help='hydrated credential kinds whose hooks apply')
  hooks_parser.set_handler(_install_hooks)
  apply_parser = subparser.add_parser('apply', help='publish a staged session credential change')
  apply_parser.add_argument('directory')
  apply_parser.add_argument('request')
  apply_parser.set_handler(_apply)
  return parser.dispatch(argv)
