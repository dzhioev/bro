"""Pipe CLI output through the user's pager."""

import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from io import UnsupportedOperation
from typing import IO


class PagerOutput:
  def __init__(self, stream: IO[str], process: subprocess.Popen[str] | None = None):
    self._stream = stream
    self._process = process
    self._broken = False

  @property
  def paged(self) -> bool:
    return self._process is not None

  @property
  def closed(self) -> bool:
    return self._broken or (self._process is not None and self._process.poll() is not None)

  def write(self, text: str) -> bool:
    if self.closed:
      return False
    try:
      self._stream.write(text)
      self._stream.flush()
    except BrokenPipeError:
      self._broken = True
    return not self._broken


@contextmanager
def output(*, enabled: bool = True) -> Iterator[PagerOutput]:
  command = None
  if enabled:
    command = os.environ.get('PAGER')
    if not command or not command.strip():
      command = 'less -FRX' if shutil.which('less') is not None else None
  if command is not None:
    try:
      process = subprocess.Popen(
        command, shell=True, stdin=subprocess.PIPE, text=True, encoding='utf-8'
      )
    except FileNotFoundError:
      pass
    else:
      with process:
        assert process.stdin is not None
        with _writing(process.stdin, process) as destination:
          yield destination
      return
  with _direct_output() as destination:
    yield destination


@contextmanager
def _direct_output() -> Iterator[PagerOutput]:
  stream = sys.stdout
  try:
    descriptor = stream.fileno()
  except UnsupportedOperation:
    yield PagerOutput(stream)
    return
  stream.flush()
  # Keep failed writes out of the buffer Python flushes at interpreter shutdown.
  with _writing(
    open(descriptor, 'w', encoding=stream.encoding, errors=stream.errors, closefd=False)
  ) as destination:
    yield destination


@contextmanager
def _writing(
  stream: IO[str], process: subprocess.Popen[str] | None = None
) -> Iterator[PagerOutput]:
  try:
    yield PagerOutput(stream, process)
  finally:
    with suppress(BrokenPipeError):
      stream.close()


def page(text: str) -> None:
  with output() as destination:
    destination.write(text)
