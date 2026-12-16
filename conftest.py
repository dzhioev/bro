"""project-wide pytest config.

The run-start credential gate is pinned open for test isolation (the
autouse fixture below): test personas may declare provider recipes, but no
suite resolves real provider keys — `rebuild_environment` pins the credential
search path away from every store. Gate tests opt out with
`@pytest.mark.credential_gate` and control `credentials.available` themselves.

`~/.bro.json` is pointed at an absent path (the autouse fixture below): it holds
the developer's own launch policy and credential picks, so the real file would
bind a launch-scoping test to whatever the developer's launches read. The same
fixture restores the store and host configuration a test's launch selects
(`credentials.select_store`, `host_config.select`), which are process-wide.

Two variables `rebuild_environment` sweeps are also dropped or pinned *between*
tests, against leakage a once-per-run rebuild cannot reach (the autouse fixtures
below): `usage.publish` mints a usage-file pointer into `os.environ` mid-run, so
a later test would read an earlier one's file; and a test parsing `--log` /
`--verbose` through a real CLI sets the log level, which the next
level-sensitive test — including every subprocess it spawns — must not see.

`*_llm_test.py` files are live-LLM behavior probes, and `*_conformance_test.py`
files run real sessions on every installed harness: both spend real tokens, so
they stay outside the default roster and `collect_ignore_glob` below keeps a
directory walk from reaching them — pytest collects one only as a file named on
its command line.
"""

import logging
import os

import pytest

import bro.llm.usage as usage
from bro.base import log
from bro.base.suite_environment import rebuild_environment

rebuild_environment()

collect_ignore_glob = ['*_llm_test.py', '*_conformance_test.py']
pytest_plugins = ['bro.dev.sharding']


@pytest.fixture(autouse=True)
def _pin_credential_gate_open(request, monkeypatch):
  if request.node.get_closest_marker('credential_gate') is None:
    monkeypatch.setattr('bro.bro.BaseBro.missing_secrets', lambda self, harness, recipe: ())


@pytest.fixture(autouse=True)
def _isolate_host_config(monkeypatch, tmp_path):
  from bro.base import credentials

  monkeypatch.setattr('bro.base.host_config.HOST_CONFIG_FILE', str(tmp_path / 'absent.json'))
  monkeypatch.setattr('bro.base.host_config.SELECTION', None)
  monkeypatch.setattr(credentials, 'STORE_DIR', credentials.STORE_DIR)
  monkeypatch.setattr(credentials, 'SELECTED_STORE', None)


@pytest.fixture(autouse=True)
def _isolate_runtime_state(monkeypatch, tmp_path):
  monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path.parent / f'{tmp_path.name}-ride-state'))


@pytest.fixture(autouse=True)
def _drop_usage_source():
  os.environ.pop(usage.USAGE_FILE_VARIABLE, None)


@pytest.fixture(autouse=True)
def _reset_log_level():
  yield
  log.set_level(logging.INFO)
  os.environ.pop(log.LEVEL_ENV, None)


@pytest.fixture(autouse=True)
def _isolate_bro_registry(monkeypatch):
  import bro.registry

  monkeypatch.setattr(bro.registry, '_REGISTRY', dict(bro.registry._REGISTRY))


@pytest.fixture
def register_test_bros():
  import bro.registry

  registered_names: list[str] = []

  def register(*bro_classes):
    for bro_class in bro_classes:
      bro.registry.register(bro_class)
      registered_names.append(bro_class.name)

  yield register

  for name in registered_names:
    del bro.registry._REGISTRY[name]


@pytest.fixture(autouse=True)
def installation_environment(monkeypatch, tmp_path):
  from bro.workspace import installation

  environment = tmp_path.parent / f'{tmp_path.name}-installation'
  environment.mkdir()
  (environment / installation.MARKER).write_text('test-home\n')
  monkeypatch.setattr(installation, 'ENVIRONMENT', environment)
  return environment


@pytest.fixture
def home_settings_file(monkeypatch, tmp_path):
  import importlib.metadata
  import sys

  package_name = 'test_home_settings'
  package = tmp_path / package_name
  package.mkdir()
  (package / '__init__.py').touch()
  settings = package / 'bro-settings.toml'
  settings.touch()
  monkeypatch.syspath_prepend(str(tmp_path))
  monkeypatch.delitem(sys.modules, package_name, raising=False)
  discover = importlib.metadata.entry_points
  entry = importlib.metadata.EntryPoint('test-home', package_name, 'bro.settings')

  def entry_points(**kwargs):
    if kwargs.get('group') == 'bro.settings':
      return (entry,)
    return discover(**kwargs)

  monkeypatch.setattr(importlib.metadata, 'entry_points', entry_points)
  return settings
