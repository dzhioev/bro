"""Committed search entries in a trail directory."""

import json
import os
import re
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, cast
from uuid import uuid4

from bro.trails import directory
from bro.trails.derivations import ProjectionError
from bro.trails.directory import StoreDirectoryError
from bro.trails.model import (
  BuildStamp,
  InvalidRequest,
  StoredHeader,
  StoredRow,
  json_bytes,
  validate_search_stamp,
)
from bro.trails.projectors import MESSAGE_TYPES, Projector
from bro.trails.search_text import SearchEntry, derive_entries, search_by

_COMMIT = 'search.json'


def _entries_name(build: str) -> str:
  return f'search-{build}.jsonl'


@dataclass(frozen=True)
class SearchCommit:
  stamp: BuildStamp
  length: int

  @property
  def filename(self) -> str:
    return _entries_name(self.stamp['build'])

  def validate(self, header: StoredHeader) -> None:
    validate_search_stamp(self.stamp, extent=header['extent'], format=header['record']['format'])

  def write(self, path: Path) -> None:
    directory.replace_json(
      path / _COMMIT, {'stamp': self.stamp, 'file': self.filename, 'bytes': self.length}
    )


def read_commit(descriptor: int) -> SearchCommit | None:
  try:
    with directory.open_file(descriptor, _COMMIT) as stream:
      document = json.load(stream)
  except FileNotFoundError:
    return None
  if not isinstance(document, dict) or document.keys() != {'stamp', 'file', 'bytes'}:
    raise StoreDirectoryError('invalid search commit')
  stamp, length = document['stamp'], document['bytes']
  if not isinstance(stamp, dict) or not isinstance(build := stamp.get('build'), str):
    raise StoreDirectoryError('invalid search build identifier')
  if re.fullmatch(r'[a-zA-Z0-9_-]+', build) is None:
    raise StoreDirectoryError('invalid search build identifier')
  if type(length) is not int or length < 0:
    raise StoreDirectoryError('invalid search byte length')
  commit = SearchCommit(cast(BuildStamp, stamp), length)
  if document['file'] != commit.filename:
    raise StoreDirectoryError('search file does not match its build')
  return commit


def start_build(path: Path, projector: Projector) -> SearchCommit:
  commit = SearchCommit({'by': search_by(projector), 'through': 0, 'build': uuid4().hex}, 0)
  with (path / commit.filename).open('xb') as stream:
    directory.sync(stream)
  commit.write(path)
  for entries in path.glob(_entries_name('*')):
    if entries.name != commit.filename:
      entries.unlink()
  return commit


def advance(
  path: Path, commit: SearchCommit, projector: Projector, rows: Iterable[StoredRow], through: int
) -> None:
  with (
    directory.open_directory(path) as descriptor,
    directory.open_file(descriptor, commit.filename, writable=True) as stream,
  ):
    if stream.seek(0, os.SEEK_END) < commit.length:
      raise StoreDirectoryError('search file is shorter than its committed length')
    stream.truncate(commit.length)
    stream.seek(commit.length)
    for row in rows:
      step = row['step']
      try:
        entries = derive_entries(row['trail_id'], step, projector.messages(step, row['record']))
        encoded = [
          json_bytes(_validate_entry(entry, row['trail_id'], through)) + b'\n' for entry in entries
        ]
      except Exception as error:
        raise ProjectionError(step, error) from error
      stream.writelines(encoded)
    directory.sync(stream)
    length = stream.tell()
  stamp: BuildStamp = {**commit.stamp, 'through': through}
  if (failure := stamp.get('failed')) is not None and failure['step'] < through:
    del stamp['failed']
  SearchCommit(stamp, length).write(path)


@dataclass(frozen=True)
class SearchSnapshot:
  header: StoredHeader
  commit: SearchCommit | None
  stream: BinaryIO | None

  @property
  def stamp(self) -> BuildStamp | None:
    return None if self.commit is None else self.commit.stamp

  def resolved_entries(self, offset: int) -> Iterator[tuple[SearchEntry, int]]:
    calls: dict[str, str | None] = {}
    prefix_loaded = offset == 0
    for entry in self.entries(offset=offset):
      assert self.stream is not None
      end = self.stream.tell()
      if (call := entry.get('call_id')) is not None:
        if entry['type'] == 'tool_call':
          calls[call] = entry.get('tool_name')
        elif entry['type'] == 'tool_result' and 'tool_name' not in entry:
          if call not in calls and not prefix_loaded:
            prior_calls = {
              prior['call_id']: prior.get('tool_name')
              for prior in self.entries(stop=offset)
              if prior['type'] == 'tool_call' and 'call_id' in prior
            }
            calls = prior_calls | calls
            prefix_loaded = True
            self.stream.seek(end)
          if (name := calls.get(call)) is not None:
            entry['tool_name'] = name
      yield entry, end

  def entries(self, *, offset: int = 0, stop: int | None = None) -> Iterator[SearchEntry]:
    if self.commit is None:
      return
    assert self.stream is not None
    length = self.commit.length if stop is None else stop
    if offset > length:
      raise InvalidRequest('search cursor is beyond the committed entries')
    if offset:
      self.stream.seek(offset - 1)
      if self.stream.read(1) != b'\n':
        raise InvalidRequest('search cursor does not name an entry boundary')
    else:
      self.stream.seek(0)
    previous = (-1, -1)
    for value in directory.read_json_lines(self.stream, length - offset, self.commit.filename):
      entry = _validate_entry(value, self.header['id'], self.commit.stamp['through'])
      key = (entry['step'], entry['position'])
      if key <= previous:
        raise StoreDirectoryError('search entries are out of order')
      previous = key
      yield entry


def _validate_entry(value: object, trail_id: str, through: int) -> SearchEntry:
  required, optional = SearchEntry.__required_keys__, SearchEntry.__optional_keys__
  if not isinstance(value, dict) or not required <= value.keys() <= required | optional:
    raise StoreDirectoryError('invalid search entry fields')
  step, position, kind = value['step'], value['position'], value['type']
  if (
    value['trail_id'] != trail_id
    or type(step) is not int
    or not 0 <= step < through
    or type(position) is not int
    or position < 0
    or not isinstance(kind, str)
    or kind not in MESSAGE_TYPES
    or not isinstance(value['text'], str)
    or any(not isinstance(value[key], str) for key in optional & value.keys())
  ):
    raise StoreDirectoryError('invalid search entry')
  return cast(SearchEntry, value)


@contextmanager
def snapshot(descriptor: int) -> Iterator[SearchSnapshot]:
  commit = read_commit(descriptor)
  while commit is not None:
    with ExitStack() as stack:
      try:
        stream = stack.enter_context(directory.open_file(descriptor, commit.filename))
      except FileNotFoundError:
        current = read_commit(descriptor)
        if current is None or current.filename == commit.filename:
          raise
        commit = current
        continue
      header = directory.read_boundary(descriptor).header
      commit.validate(header)
      yield SearchSnapshot(header, commit, stream)
      return
  yield SearchSnapshot(directory.read_boundary(descriptor).header, None, None)
