"""The local and export layouts' committed headers, rows, and tool lists."""

import json
import os
import stat
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import IO, BinaryIO

from bro.trails.model import (
  SCHEMA,
  InvalidRequest,
  StoredHeader,
  StoredRow,
  ToolNotFound,
  TrailNotFound,
  canonical_json_bytes,
  is_trail_id,
  tools_sha256,
  validate_stored_header,
  validate_stored_row,
)
from bro.trails.store import require_trail_id


def replace_json(path: Path, value: object) -> None:
  replace_bytes(path, canonical_json_bytes(value))


def replace_bytes(path: Path, data: bytes) -> None:
  with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
    temporary = Path(stream.name)
    with _remove_temporary(temporary):
      stream.write(data)
      sync(stream.file)
      stream.close()
      temporary.replace(path)


@contextmanager
def _remove_temporary(path: Path) -> Iterator[None]:
  try:
    yield
  finally:
    path.unlink(missing_ok=True)


def sync(stream: IO[bytes]) -> None:
  stream.flush()
  os.fsync(stream.fileno())


def write_rows(stream: BinaryIO, rows: Iterable[StoredRow]) -> int:
  for row in rows:
    stream.write(canonical_json_bytes(row) + b'\n')
  sync(stream)
  return stream.tell()


@dataclass(frozen=True)
class Boundary:
  header: StoredHeader
  length: int

  def write(self, directory: Path) -> None:
    replace_json(directory / 'header.json', {**self.header, 'bytes': self.length})


@contextmanager
def open_directory(path: Path) -> Iterator[int]:
  descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
  try:
    yield descriptor
  finally:
    os.close(descriptor)


def is_current(path: Path, descriptor: int) -> bool:
  try:
    return os.path.samestat(path.stat(), os.fstat(descriptor))
  except FileNotFoundError:
    return False


def open_file(directory: int, name: str) -> BinaryIO:
  return open(name, 'rb', opener=lambda path, flags: os.open(path, flags, dir_fd=directory))


def read_boundary(directory: int) -> Boundary:
  with open_file(directory, 'header.json') as stream:
    document = json.load(stream)
  length = document.pop('bytes')
  if type(length) is not int or length < 0:
    raise ValueError(f'invalid committed byte length: {length!r}')
  return Boundary(validate_stored_header(document), length)


def read_rows(stream: BinaryIO, length: int, *, verify_digest: bool = True) -> Iterator[StoredRow]:
  remaining = length
  while remaining:
    line = stream.readline(remaining)
    if not line.endswith(b'\n'):
      raise ValueError('committed rows end before the byte boundary')
    yield validate_stored_row(json.loads(line), verify_digest=verify_digest)
    remaining -= len(line)


class StoreDirectory:
  def __init__(self, root: Path, *, create: bool = False):
    self.root = root
    self.trails = root / 'trails'
    self.tools = root / 'tools'
    self.staging = root / 'staging'
    layout = root / 'layout.json'
    if create:
      root.mkdir(parents=True, exist_ok=True)
      if not layout.exists():
        replace_json(layout, {'schema': SCHEMA})
    document = json.loads(layout.read_bytes())
    if not isinstance(document, dict) or document.keys() != {'schema'}:
      raise InvalidRequest('layout must declare its schema')
    schema = document['schema']
    if type(schema) is not int or schema != SCHEMA:
      raise InvalidRequest(f'unsupported store directory schema {schema!r}; supported: {SCHEMA}')
    if create:
      for directory in (self.trails, self.tools, self.staging):
        directory.mkdir(exist_ok=True)

  def trail_path(self, trail_id: str) -> Path:
    require_trail_id(trail_id)
    return self.trails / trail_id

  def trail_ids(self) -> Iterator[str]:
    for path in self.trails.iterdir():
      try:
        mode = path.lstat().st_mode
      except FileNotFoundError:
        continue
      if not is_trail_id(path.name) or not stat.S_ISDIR(mode):
        raise ValueError(f'invalid trail directory: {path}')
      yield path.name

  @contextmanager
  def open_trail(self, trail_id: str) -> Iterator[int]:
    path = self.trail_path(trail_id)
    with ExitStack() as stack:
      try:
        descriptor = stack.enter_context(open_directory(path))
      except FileNotFoundError as error:
        raise TrailNotFound(trail_id) from error
      try:
        yield descriptor
      except FileNotFoundError as error:
        if not is_current(path, descriptor):
          raise TrailNotFound(trail_id) from error
        raise

  @contextmanager
  def stage_trail(self) -> Iterator[Path]:
    with TemporaryDirectory(dir=self.staging) as staging:
      path = Path(staging)
      (path / '.lock').touch()
      yield path

  def get_tool(self, digest: str) -> list:
    try:
      tool_list = json.loads((self.tools / f'{digest}.json').read_bytes())
    except FileNotFoundError as error:
      raise ToolNotFound(digest) from error
    if tools_sha256(tool_list) != digest:
      raise ValueError(f'stored tool list does not match digest {digest}')
    return tool_list

  def put_tools(self, tools: dict[str, list]) -> None:
    for digest, tool_list in tools.items():
      path = self.tools / f'{digest}.json'
      if not path.exists():
        replace_json(path, tool_list)
