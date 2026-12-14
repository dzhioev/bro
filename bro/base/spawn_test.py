"""the guarantee under test: a child spawned via these wrappers is detached from any
controlling terminal, so an interactive prompt (read of /dev/tty) fails fast instead
of blocking the agent, and stdin defaults to /dev/null."""

import asyncio
import contextlib
import errno
import selectors
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from bro.base import spawn
from bro.base.liveness_test_helper import Liveness
from bro.base.offload import off_loop


@pytest.fixture
def grandchild(tmp_path) -> Iterator[Liveness]:
  with contextlib.closing(Liveness(tmp_path / 'liveness')) as handle:
    yield handle


def _pipeline(grandchild: Liveness) -> str:
  """a shell pipeline whose left side takes the liveness handle with it, then blocks."""
  return f'({grandchild.holding("sleep 60")}) | cat'


def test_child_is_detached_into_own_session() -> None:
  # start_new_session makes the child a session leader (getsid == its own pid),
  # which means it inherits no controlling terminal from the parent.
  process = spawn.run(
    ['python3', '-c', 'import os; print(os.getpid(), os.getsid(0))'],
    capture_output=True,
    text=True,
    timeout=10,
  )
  pid, sid = process.stdout.split()
  assert pid == sid


def test_no_controlling_tty_so_dev_tty_open_fails() -> None:
  # with no controlling terminal, opening /dev/tty raises ENXIO immediately rather
  # than blocking — the exact failure mode that turns a credential prompt into an
  # error instead of a hang.
  process = spawn.run(
    ['python3', '-c', 'open("/dev/tty")'],
    capture_output=True,
    text=True,
    timeout=10,
  )
  assert process.returncode != 0
  # ENXIO surfaces with a platform-specific strerror ("No such device or address" on
  # Linux, "Device not configured" on macOS), so match the errno rather than the text.
  assert f'Errno {errno.ENXIO}' in process.stderr


def test_run_redirects_stdin_to_devnull_by_default() -> None:
  process = spawn.run(['cat'], capture_output=True, text=True, timeout=10)
  assert process.returncode == 0
  assert process.stdout == ''


def test_run_caller_can_override_stdin_with_input() -> None:
  process = spawn.run(['cat'], input='hello', capture_output=True, text=True, timeout=10)
  assert process.stdout == 'hello'


def test_run_returns_completed_process() -> None:
  process = spawn.run(['true'])
  assert isinstance(process, subprocess.CompletedProcess)
  assert process.returncode == 0


def test_run_timeout_kills_grandchildren(grandchild) -> None:
  # the bug this guards against: a timed-out shell pipeline must take its whole
  # process group with it. If only the shell were killed, the blocked left side of
  # the pipe would survive as an orphan.
  with pytest.raises(subprocess.TimeoutExpired):
    spawn.run(['bash', '-c', _pipeline(grandchild)], timeout=1, capture_output=True, text=True)
  grandchild.assert_reaped()


def test_run_timeout_with_grace_terminates_then_kills_the_survivors(grandchild) -> None:
  # a group member that shrugs off the SIGTERM the grace sends is still gone once
  # the grace passes: the SIGKILL that follows takes the whole group.
  with pytest.raises(subprocess.TimeoutExpired):
    spawn.run(
      ['bash', '-c', f'(trap "" TERM; {grandchild.holding("sleep 60")}) | cat'],
      timeout=1,
      grace=0.5,
      capture_output=True,
      text=True,
    )
  grandchild.assert_reaped()


def test_run_interrupted_during_the_grace_still_kills_the_group(grandchild, monkeypatch) -> None:
  # the grace wait is where an operator's interrupt lands on a supervised job;
  # the group must not outlive the wrapper it interrupted
  grace = 7.5
  communicate = subprocess.Popen.communicate

  def interrupted(self, input=None, timeout=None):
    if timeout == grace:
      raise KeyboardInterrupt
    return communicate(self, input, timeout)

  monkeypatch.setattr(subprocess.Popen, 'communicate', interrupted)
  with pytest.raises(KeyboardInterrupt):
    spawn.run(
      ['bash', '-c', f'(trap "" TERM; {grandchild.holding("sleep 60")}) | cat'],
      timeout=1,
      grace=grace,
      capture_output=True,
      text=True,
    )
  grandchild.assert_reaped()


def test_run_check_raises_on_nonzero() -> None:
  with pytest.raises(subprocess.CalledProcessError):
    spawn.run(['false'], check=True)


def test_terminate_group_signals_the_whole_group(grandchild) -> None:
  # same shape as the timeout test: the pipeline's left side must receive the
  # SIGTERM too, not just the direct bash child.
  process = spawn.popen(['bash', '-c', _pipeline(grandchild)])
  grandchild.wait_started()
  spawn.terminate_group(process)
  assert process.wait(timeout=10) == -15
  grandchild.assert_reaped()


@pytest.mark.asyncio
async def test_run_async_captures_output_and_exit_code() -> None:
  process = await spawn.run_async(['bash', '-c', 'echo out; echo err 1>&2; exit 3'])
  assert process.returncode == 3
  assert process.stdout == 'out\n'
  assert process.stderr == 'err\n'


@pytest.mark.asyncio
async def test_run_async_timeout_kills_grandchildren(grandchild) -> None:
  with pytest.raises(subprocess.TimeoutExpired):
    await spawn.run_async(['bash', '-c', _pipeline(grandchild)], timeout=1)
  grandchild.assert_reaped()


@pytest.mark.asyncio
async def test_run_async_cancellation_kills_grandchildren(grandchild) -> None:
  # the interruption path: a cancelled tool call must not leave the shell it
  # started (or anything the shell started) running.
  task = asyncio.create_task(spawn.run_async(['bash', '-c', _pipeline(grandchild)], timeout=60))
  await off_loop(grandchild.wait_started)
  task.cancel()
  with pytest.raises(asyncio.CancelledError):
    await task
  grandchild.assert_reaped()


def test_popen_streams_and_detaches() -> None:
  process = spawn.popen(
    ['python3', '-c', 'import os; print(os.getsid(0) == os.getpid())'],
    stdout=subprocess.PIPE,
    text=True,
  )
  out, _ = process.communicate(timeout=10)
  assert out.strip() == 'True'


class TestFormatResult:
  def _result(self, stdout: str, stderr: str = '', returncode: int = 0):
    return subprocess.CompletedProcess(['cmd'], returncode, stdout, stderr)

  def test_exit_code_leads_the_output(self) -> None:
    formatted = spawn.format_result(self._result('one\ntwo\n'))
    assert formatted == 'exit_code: 0\none\ntwo'

  def test_silent_command_reports_only_its_exit_code(self) -> None:
    formatted = spawn.format_result(self._result('', returncode=3))
    assert formatted == 'exit_code: 3'

  def test_stderr_follows_a_divider(self) -> None:
    formatted = spawn.format_result(self._result('out\n', 'bad\n'))
    assert formatted == 'exit_code: 0\nout\n\n--- stderr ---\nbad'

  def test_output_arrives_whole(self) -> None:
    content = ''.join(f'line {index}\n' for index in range(5_000))
    assert spawn.format_result(self._result(content)) == f'exit_code: 0\n{content.rstrip()}'


class TestConsoleScript:
  def test_resolves_an_installed_script_beside_the_interpreter(self) -> None:
    resolved = Path(spawn.console_script('mcp-server'))
    assert resolved.is_absolute()
    assert resolved.parent == Path(sys.executable).parent

  def test_an_absent_script_is_not_a_silent_bare_name(self) -> None:
    with pytest.raises(FileNotFoundError):
      spawn.console_script('no-such-console-script')


def test_forward_sigterm_relays_a_signal_sent_only_to_the_parent():
  command = '''
import signal
import subprocess
import sys
from bro.base.spawn import forward_sigterm

worker = """
import signal
signal.signal(signal.SIGTERM, lambda *_: exit(42))
print('ready', flush=True)
while True:
  signal.pause()
"""
with subprocess.Popen([sys.executable, '-c', worker], stdout=subprocess.PIPE) as child:
  with forward_sigterm(child):
    assert child.stdout.readline() == b'ready\\n'
    print('ready', flush=True)
    sys.exit(child.wait())
'''
  with (
    spawn.popen([sys.executable, '-c', command], stdout=subprocess.PIPE) as parent,
    contextlib.ExitStack() as cleanup,
  ):
    assert parent.stdout is not None
    cleanup.callback(spawn.kill_group, parent)
    with contextlib.closing(selectors.DefaultSelector()) as selector:
      selector.register(parent.stdout, selectors.EVENT_READ)
      assert selector.select(5), 'the child did not install its handler'
      assert parent.stdout.readline() == b'ready\n'
    parent.terminate()
    assert parent.wait(timeout=5) == 42
    cleanup.pop_all()
