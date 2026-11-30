"""The `proxy` session watch handler: it stops the chat and end events of
tracked children, applies them to the queue, and wakes the session only when the
open batch changes."""

from pathlib import Path
from typing import Any

from bro.proxy.state import ProxyError, QueueFile, caught
from bro.watch_handlers import OfferedEvent, Verdict, WatchLine


def outcome_of(event: dict[str, Any]) -> tuple[str, str]:
  """an end event's outcome, and the child's answer or failure reason read from
  its retained record; a record that cannot be read leaves the outcome standing
  and says so in place of the text."""
  from bro import quest

  outcome = event.get('outcome')
  if not isinstance(outcome, str):
    raise ProxyError(f'end event {event.get("seq")} carried no outcome')
  quest_id = event['mission']
  try:
    with quest.open_client() as client:
      record = quest.query_quest(client, quest_id)
  except (quest.QuestError, OSError) as error:
    return outcome, f'the child ended {outcome}, but its record could not be read: {error}'
  try:
    answer = quest.answer_of(record)
  except quest.QuestError as error:
    return outcome, str(error)
  if answer is None:
    raise ProxyError(f'quest {quest_id} reads as running after its end event')
  return outcome, answer


class Handler:
  def __init__(self, directory: Path):
    self._file = QueueFile(directory)

  def handle(self, offered: OfferedEvent) -> Verdict:
    event = offered.event
    if not caught(event) or self._file.read().child_of_quest(event['mission']) is None:
      return Verdict()
    with self._file.changing() as queue:
      wake = queue.apply(event, outcome_of=outcome_of)
      batch = queue.open_batch()
    if wake is None:
      return Verdict(stop=True)
    assert batch is not None
    change = {'open': 'is open', 'reply': 'has a reply', 'updated': 'was updated'}[wake]
    text = f'proxy: ({batch.child}) {change}'
    return Verdict((WatchLine(text, wakes=True),), stop=True)


def handler(directory: Path) -> Handler:
  return Handler(directory)
