"""the harness × LLM recipe matrix the conformance probes run on, and the launch
they share.

A conformance probe holds one behavior of the framework's contract on every
installed harness, under each recipe this checkout supports there. A probe
launches as an operator does, `ride solo` unboxed and unattended, so its pass
covers the launch, the harness, and the model together; the session records its
trail locally, and the probe reads its verdict off that trail."""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from unittest import mock

import pytest

from bro.base import configs
from bro.base.spawn import console_script
from bro.harness import installed_harness_names
from bro.trails.local import LocalStore
from bro.workspace.paths import ride_trails_dir

# the recipes each harness is supported under, as `--llm` takes them
RECIPES: dict[str, tuple[str, ...]] = {
  'bro': (
    'openai:gpt-5.6-terra,reasoning_effort=medium',
    'openai:gpt-6.1-sol,reasoning_effort=high',
    'openai:gpt-6.2-sol,reasoning_effort=high',
    'deepseek:deepseek-v4-pro,reasoning_effort=high',
  ),
  'claude': ('anthropic:claude-opus-5-5,effort=xhigh',),
}

_SESSION_TIMEOUT_SECONDS = 900


def harness_matrix() -> pytest.MarkDecorator:
  """parametrize a probe with one `(harness, recipe)` case per installed harness
  and supported recipe, `harness` through its session-scoped fixture (the
  package `conftest.py`); an installed harness with no supported recipe fails
  collection."""
  installed = installed_harness_names()
  unlisted = sorted(set(installed) - RECIPES.keys())
  if len(unlisted) > 0:
    raise LookupError(
      f'conformance lists no recipe for installed harness(es): {", ".join(unlisted)}'
    )
  cases = [
    pytest.param(harness, recipe, id=f'{harness}-{recipe}')
    for harness in installed
    for recipe in RECIPES[harness]
  ]
  return pytest.mark.parametrize(
    ('harness', 'recipe'), cases, indirect=['harness'], scope='session'
  )


@dataclass(frozen=True)
class Trail:
  header: dict
  messages: list[dict]


def run_unattended(
  *,
  harness: str,
  recipe: str,
  bro: str,
  prompt: str,
  tree: Path,
  data: Path,
  workspace: Optional[str] = None,
) -> list[dict]:
  """run `prompt` as an unattended unboxed session of `bro` on `harness` under
  `recipe`, in the existing directory `tree` with runtime data root `data`, and
  return the messages of the trail it recorded. `workspace` names the session's
  workspace, which keeps it past the session; an unnamed one is dropped after a
  clean exit."""
  trails = run_session_tree(
    harness=harness,
    recipe=recipe,
    bro=bro,
    prompt=prompt,
    tree=tree,
    data=data,
    workspace=workspace,
  )
  assert len(trails) == 1, [trail.header['id'] for trail in trails]
  return trails[0].messages


def run_session_tree(
  *,
  harness: str,
  recipe: str,
  bro: str,
  prompt: str,
  tree: Path,
  data: Path,
  workspace: Optional[str] = None,
  grants: tuple[str, ...] = (),
) -> list[Trail]:
  """`run_unattended` with `grants` added to the session's scope, returning every
  trail the session and the sessions it summoned recorded, in id order."""
  environment = {**os.environ, 'XDG_DATA_HOME': str(data), 'BRO_STORE': str(configs.STORE_DIR)}
  with mock.patch.dict(os.environ, {'XDG_DATA_HOME': str(data)}):
    trails = LocalStore(ride_trails_dir() / 'store')
  before = {header['id'] for header in trails.iter_trails()}
  launch = [
    console_script('ride'),
    'solo',
    *(['--workspace', workspace] if workspace is not None else []),
    '--unboxed',
    '--tree',
    str(tree),
    '--harness',
    harness,
    '--llm',
    recipe,
    '--hold',
    'unattended',
    '--revoke',
    'trails',
    *(argument for grant in grants for argument in ('--grant', grant)),
    bro,
    prompt,
  ]
  completed = subprocess.run(
    launch,
    env=environment,
    capture_output=True,
    text=True,
    timeout=_SESSION_TIMEOUT_SECONDS,
  )
  assert completed.returncode == 0, completed.stderr
  recorded = sorted(
    (header for header in trails.iter_trails() if header['id'] not in before),
    key=lambda header: header['id'],
  )
  assert len(recorded) > 0, completed.stderr
  return [
    Trail(
      dict(header),
      [dict(message) for message in trails.collect_messages(header['id'], extent=header['extent'])],
    )
    for header in recorded
  ]
