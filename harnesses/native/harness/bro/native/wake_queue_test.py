import threading
import time
from typing import Any, cast

import pytest

from bro.base.text_window import BYTE_LIMIT
from bro.native.jobs import Job, Registry
from bro.native.wake_queue import WakeQueue


def _wait_finished(job: Job) -> None:
  deadline = time.monotonic() + 10
  with job._condition:
    while not job._finished_locked():
      remaining = deadline - time.monotonic()
      assert remaining > 0, 'job did not finish'
      job._condition.wait(remaining)


def test_wait_wakes_without_consuming_news():
  wake_queue = WakeQueue()
  job = Job('job-1', 'printf news', 'bg', wake_queue=wake_queue)
  cancelled = threading.Event()

  assert wake_queue.wait(time.monotonic() + 10, cancelled)
  assert wake_queue.has_news()
  batch = wake_queue.drain()

  assert batch is not None
  assert batch.job_ids == ('job-1',)
  assert 'printf news' in batch.text
  assert batch.text.endswith('news')
  job.kill()


def test_foreground_exit_wakes_the_shared_condition_without_reporting_output():
  wake_queue = WakeQueue()
  job = Job('job-1', 'sleep 0.1; echo done', 'fg', wake_queue=wake_queue)

  assert wake_queue.wait(time.monotonic() + 10, threading.Event())
  assert job.foreground_result() == 'exited (code 0)\ndone'
  assert wake_queue.drain() is None


def test_wait_ends_through_its_own_cancel_event():
  wake_queue = WakeQueue()
  cancelled = threading.Event()
  result: list[bool] = []
  waiter = threading.Thread(target=lambda: result.append(wake_queue.wait(None, cancelled)))
  waiter.start()

  wake_queue.cancel(cancelled)
  waiter.join(timeout=10)

  assert not waiter.is_alive()
  assert result == [False]


def test_background_exit_tail_jumps_the_cursor_and_is_consumed_once():
  wake_queue = WakeQueue()
  job = Job('job-1', 'seq 1 20; exit 3', 'bg', wake_queue=wake_queue)
  _wait_finished(job)

  batch = wake_queue.drain(limit=5)

  assert batch is not None
  assert '[job-1 bg `seq 1 20; exit 3` exited (code 3)]' in batch.text
  assert '[...skipped before: 15 lines' in batch.text
  assert batch.text.endswith('\n16\n17\n18\n19\n20')
  assert wake_queue.drain() is None


def test_live_foreground_job_becomes_background_and_reports_its_exit():
  wake_queue = WakeQueue()
  job = Job('job-1', 'sleep 0.1; echo done', 'fg', wake_queue=wake_queue)

  job.become_background()
  assert wake_queue.wait(time.monotonic() + 10, threading.Event())
  batch = wake_queue.drain()

  assert batch is not None
  assert '[job-1 bg `sleep 0.1; echo done` exited (code 0)]' in batch.text
  assert batch.text.endswith('\ndone')


def test_kill_consumes_a_background_exit_before_the_wake_queue_can_deliver_it():
  wake_queue = WakeQueue()
  job = Job('job-1', 'sleep 30', 'bg', wake_queue=wake_queue)

  assert job.kill() == 'job-1 exited (code -15)'
  assert wake_queue.drain() is None


def test_foreground_result_wins_the_exit_race_against_the_drain():
  wake_queue = WakeQueue()
  job = Job('job-1', 'echo done', 'fg', wake_queue=wake_queue)
  _wait_finished(job)

  assert job.foreground_result() == 'exited (code 0)\ndone'
  assert wake_queue.drain() is None
  job.become_background()
  assert wake_queue.drain() is None


def test_drain_can_win_the_foreground_exit_race_once():
  wake_queue = WakeQueue()
  job = Job('job-1', 'echo done', 'fg', wake_queue=wake_queue)
  _wait_finished(job)

  batch = wake_queue.drain()

  assert batch is not None
  assert '[job-1 fg `echo done` exited (code 0)]' in batch.text
  with pytest.raises(RuntimeError, match='already consumed'):
    job.foreground_result()


def test_spool_rolls_to_disk_past_its_memory_threshold():
  job = Job('job-1', f'head -c {BYTE_LIMIT} /dev/zero', spool_memory_bytes=100)
  _wait_finished(job)

  assert cast(Any, job._spool)._rolled is True


def test_registry_close_group_kills_live_descendants():
  registry = Registry()
  job = registry.start('sleep 30 & wait')

  registry.close()

  assert job.process.wait(timeout=10) == -9


def test_a_posted_notice_wakes_waiters_and_drains_without_job_ids():
  wake_queue = WakeQueue()

  wake_queue.post('[notification: framework]\nact on it')

  assert wake_queue.wait(time.monotonic() + 10, threading.Event())
  assert wake_queue.has_news()
  batch = wake_queue.drain()
  assert batch is not None
  assert batch.text == '[notification: framework]\nact on it'
  assert batch.job_ids == ()
  assert wake_queue.drain() is None


def test_a_drain_puts_job_news_before_the_posted_notice():
  wake_queue = WakeQueue()
  job = Job('job-1', 'echo news', 'bg', wake_queue=wake_queue)
  _wait_finished(job)
  wake_queue.post('[notification: framework]')

  batch = wake_queue.drain()

  assert batch is not None
  assert batch.job_ids == ('job-1',)
  assert batch.text.startswith('[notification: this run')
  assert batch.text.endswith('\nnews\n[notification: framework]')
