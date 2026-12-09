import os
from pathlib import Path

from bro.native.echo_declaration import Recipe as EchoRecipe
from bro.native.harness import BRO
from bro.native.run_log import RunLog, read
from bro.registry import create_bro
from bro.trails.history import HistoryRow, HistoryTrail
from bro.trails.model import SCHEMA, Edge, Header, Run


def session_environment(directory: Path) -> dict[str, str]:
  return {
    **os.environ,
    'BRO_STORE': str(directory / 'absent-credentials'),
    'RIDE_SESSION_DIR': str(directory / 'session'),
    'RIDE_WORKSPACE': 'test-session',
    'RIDE_HOST': 'test-host',
    'RIDE_HOST_TREE': str(directory / 'tree'),
    'RIDE_ISOLATION': 'unboxed',
    'RIDE_COMMAND': 'ride along test-session',
  }


def open_log(path: Path, *, interactive: bool = False) -> RunLog:
  writer = RunLog(path)
  writer.start('dev', {'type': 'echo', 'model': 'echo'}, 'system', None, interactive, 'test')
  return writer


def conversation_log(
  path: Path, *, parent=None, recipe=None, prompt=None, session_at=None, hold='guided'
):
  if prompt is None:
    prompt, session_at = create_bro('bro').system_prompt_parts_for(
      hold=hold, harness=BRO, interactive=True
    )
  writer = RunLog(path)
  writer.start(
    'bro',
    (EchoRecipe(model='echo') if recipe is None else recipe).dump(),
    prompt,
    parent,
    True,
    'test',
    hold=hold,
    session_at=session_at,
  )
  return writer


def echo_call(writer, *, text='reply', calls=(), stopped=False):
  response = {'model': 'echo', 'text': text}
  wire = 'echo'
  if calls:
    wire = 'responses'
    response = {
      'id': 'response',
      'output': [
        {'type': 'function_call', 'name': 'lookup', 'call_id': item, 'arguments': '{}'}
        for item in calls
      ],
    }
  return writer.step(
    'llm_call',
    {'request': {'tools': []}, 'response': response},
    wire=wire,
    **({'stopped': 'failed'} if stopped else {}),
  )


def history_trail(path: Path, trail_id: str, *, edge: Edge | None = None) -> HistoryTrail:
  snapshot = read(path)
  opened = snapshot.opened
  rows = tuple(
    HistoryRow(entry.step_number, entry.line)
    for entry in snapshot.entries
    if entry.step_number is not None
  )
  tools = {
    entry.value['sha256']: entry.value['tools']
    for entry in snapshot.entries
    if entry.value['kind'] == 'tools'
  }
  run = Run(
    harness='bro',
    version=opened['version'],
    bro=opened['bro'],
    recipe=opened['recipe'],
    interactive=opened['interactive'],
    surface=opened['surface'],
    hold=opened['hold'],
  )
  header = Header(
    id=trail_id,
    schema=SCHEMA,
    record={'format': 'bro', 'version': opened['format'], 'id': path.stem},
    run=run,
    started_at=opened['at'],
    last_alive_at=opened['at'],
    end=None,
    extent=len(rows),
    index=None,
    search=None,
    tools=list(tools),
  )
  if edge is not None:
    header['forked_from'] = edge
  return HistoryTrail(header, rows, tools)
