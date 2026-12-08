"""The local and export layouts' committed headers, rows, and tool lists."""

import json
import os
import stat
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import IO, Any, BinaryIO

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


def _component(name: str) -> str:
  if name in ('', '.', '..') or '/' in name:
    raise ValueError(f'invalid path component {name!r}')
  return name


@contextmanager
def open_directory(path: Path | str, *, parent: int | None = None) -> Iterator[int]:
  name = os.fspath(path) if parent is None else _component(os.fspath(path))
  descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
  try:
    yield descriptor
  finally:
    os.close(descriptor)


def is_current(path: Path, descriptor: int) -> bool:
  try:
    return os.path.samestat(path.lstat(), os.fstat(descriptor))
  except FileNotFoundError:
    return False


@contextmanager
def open_file(directory: int, name: str, *, writable: bool = False) -> Iterator[BinaryIO]:
  def opener(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)

  with open(_component(name), 'r+b' if writable else 'rb', opener=opener) as stream:
    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
      raise InvalidRequest(f'not a regular store file: {name}')
    yield stream


class StoreDirectoryError(ValueError):
  pass


def _decode_json(data: bytes, name: str) -> Any:
  try:
    return json.loads(data)
  except (ValueError, RecursionError) as error:
    raise StoreDirectoryError(f'invalid {name}: {error}') from error


def read_boundary(directory: int) -> Boundary:
  with open_file(directory, 'header.json') as stream:
    document = _decode_json(stream.read(), 'header.json')
  if not isinstance(document, dict):
    raise InvalidRequest('stored header must be an object')
  length = document.pop('bytes', None)
  if type(length) is not int or length < 0:
    raise StoreDirectoryError(f'invalid committed byte length: {length!r}')
  return Boundary(validate_stored_header(document), length)


def read_lines(stream: BinaryIO, length: int, name: str) -> Iterator[bytes]:
  remaining = length
  while remaining:
    line = stream.readline(remaining)
    if not line.endswith(b'\n'):
      raise StoreDirectoryError(f'committed {name} end before the byte boundary')
    remaining -= len(line)
    yield line


def read_json_lines(stream: BinaryIO, length: int, name: str) -> Iterator[object]:
  for line in read_lines(stream, length, name):
    yield _decode_json(line, name)


def read_rows(stream: BinaryIO, length: int, *, verify_digest: bool = True) -> Iterator[StoredRow]:
  for value in read_json_lines(stream, length, 'rows'):
    yield validate_stored_row(value, verify_digest=verify_digest)


def _validate_layout(document: object) -> None:
  if not isinstance(document, dict) or document.keys() != {'schema'}:
    raise InvalidRequest('layout must declare its schema')
  schema = document['schema']
  if type(schema) is not int or schema != SCHEMA:
    raise InvalidRequest(f'unsupported store directory schema {schema!r}; supported: {SCHEMA}')


def _validate_tool(tool_list: list, digest: str) -> list:
  if tools_sha256(tool_list) != digest:
    raise StoreDirectoryError(f'stored tool list does not match digest {digest}')
  return tool_list


@dataclass(frozen=True)
class StoreReader:
  trails: int
  tools: int

  def trail_ids(self) -> Iterator[str]:
    with os.scandir(self.trails) as entries:
      for entry in entries:
        if not is_trail_id(entry.name) or not entry.is_dir(follow_symlinks=False):
          raise InvalidRequest(f'invalid trail directory: {entry.name}')
        yield entry.name

  @contextmanager
  def open_trail(self, trail_id: str) -> Iterator[int]:
    require_trail_id(trail_id)
    with ExitStack() as stack:
      try:
        descriptor = stack.enter_context(open_directory(trail_id, parent=self.trails))
      except FileNotFoundError as error:
        raise TrailNotFound(trail_id) from error
      yield descriptor

  def get_tool(self, digest: str) -> list:
    try:
      with open_file(self.tools, f'{digest}.json') as stream:
        tool_list = _decode_json(stream.read(), f'tool list {digest}')
    except FileNotFoundError as error:
      raise ToolNotFound(digest) from error
    return _validate_tool(tool_list, digest)


@contextmanager
def read_store(root: Path | int) -> Iterator[StoreReader]:
  with ExitStack() as stack:
    descriptor = root if isinstance(root, int) else stack.enter_context(open_directory(root))
    with open_file(descriptor, 'layout.json') as stream:
      _validate_layout(_decode_json(stream.read(), 'layout.json'))
    trails = stack.enter_context(open_directory('trails', parent=descriptor))
    tools = stack.enter_context(open_directory('tools', parent=descriptor))
    yield StoreReader(trails, tools)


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
    _validate_layout(_decode_json(layout.read_bytes(), 'layout.json'))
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
        raise StoreDirectoryError(f'invalid trail directory: {path}')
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
      tool_list = _decode_json((self.tools / f'{digest}.json').read_bytes(), f'tool list {digest}')
    except FileNotFoundError as error:
      raise ToolNotFound(digest) from error
    return _validate_tool(tool_list, digest)

  def put_tools(self, tools: dict[str, list]) -> None:
    for digest, tool_list in tools.items():
      path = self.tools / f'{digest}.json'
      if not path.exists():
        replace_json(path, tool_list)
