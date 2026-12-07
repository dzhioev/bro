import json
from pathlib import Path

import pytest

from bro.base import credentials
from bro.bench.trial import TRIAL_STORE_DIRECTORY
from bro.benchmark import cli, import_trails, retention
from bro.benchmark.retention_test import FakeS3, _configure, _write_job
from bro.benchmark.trial_store_test_helper import record_trial
from bro.trails.local import LocalStore
from bro.trails.store import configured_store, local_root
from bro.trails.transfer import exported_header


@pytest.fixture
def registry_destination(monkeypatch, tmp_path):
  monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'destination'))
  directory = tmp_path / 'credentials'
  instance = 'trails+registry'
  material = directory / credentials.MATERIAL_DIR / f'{instance}.cred'
  material.parent.mkdir(parents=True)
  material.write_text(json.dumps({'backend': 'local'}))
  (directory / credentials.STORE_FILE).write_text(json.dumps({'defaults': [instance]}))
  with credentials.as_default_store(
    credentials.Store(credentials.default_registry(), directory, {})
  ):
    yield


def _retained_run(monkeypatch, tmp_path, **job):
  source = tmp_path / 'raw-job'
  _write_job(source, **job)
  return _retain(monkeypatch, source)


def _retain(monkeypatch, source):
  storage = FakeS3()
  _configure(monkeypatch, storage)
  return storage, retention.retain_job(source)


def test_import_trails_moves_the_retained_store_into_the_configured_store(
  monkeypatch, tmp_path, capsys, registry_destination
):
  source = tmp_path / 'raw-job'
  _write_job(source)
  store_directory = Path('trial-one') / TRIAL_STORE_DIRECTORY
  with LocalStore(source / store_directory) as trial_store:
    [header] = trial_store.iter_trails()
    root = header['id']
    child = record_trial(
      trial_store,
      [],
      recipe={'type': 'openai'},
      summoned_by={'trail_id': root},
      forked_from={'trail_id': root, 'step': 0, 'kind': 'resume'},
    )
  _, retained = _retain(monkeypatch, source)
  downloads: list[list[Path]] = []
  download_files = retention.download_files

  def observed(client, config, prefix, files, destination):
    downloads.append([file.path for file in files])
    download_files(client, config, prefix, files, destination)

  monkeypatch.setattr(import_trails.retention, 'download_files', observed)
  for prefix in (retained.prefix + '/', retained.prefix):
    assert cli.main(['benchmark', 'import-trails', prefix]) == 0
    assert capsys.readouterr().out == f'trial-one: {root} {child}\n'

  with configured_store() as registry, LocalStore(source / store_directory) as trial_store:
    for trail_id in (root, child):
      header = trial_store.get_trail(trail_id)
      assert exported_header(registry.get_trail(trail_id)) == exported_header(header)
      assert registry.collect_rows(trail_id, extent=header['extent']) == trial_store.collect_rows(
        trail_id, extent=header['extent']
      )
  assert len(downloads) == 2
  assert all(path.is_relative_to(store_directory) for batch in downloads for path in batch)


def test_import_trails_skips_a_trial_that_recorded_no_trail(monkeypatch, tmp_path):
  _, retained = _retained_run(monkeypatch, tmp_path, error_trial=True)

  imported = import_trails.import_run(retained.prefix, LocalStore(tmp_path / 'registry'))

  assert [trial.trial for trial in imported] == ['trial-one']


def test_import_trails_refuses_a_store_without_the_trail_the_manifest_names(monkeypatch, tmp_path):
  storage, retained = _retained_run(monkeypatch, tmp_path)
  key = (retained.bucket, f'{retained.prefix}/{retention.MANIFEST_FILENAME}')
  manifest = json.loads(storage.objects[key][0])
  manifest['trials'][0]['root_trail_id'] = 'elsewhere'
  storage.objects[key] = (json.dumps(manifest).encode(), '')

  with pytest.raises(ValueError, match='reports trail elsewhere, which its store does not hold'):
    import_trails.import_run(retained.prefix, LocalStore(tmp_path / 'registry'))


def test_import_trails_reports_that_the_earlier_layout_is_not_importable(
  monkeypatch, tmp_path, capsys, registry_destination
):
  storage, retained = _retained_run(monkeypatch, tmp_path)
  key = (retained.bucket, f'{retained.prefix}/{retention.MANIFEST_FILENAME}')
  manifest = json.loads(storage.objects[key][0])
  manifest['format'] = 4
  for file in manifest['files']:
    file['path'] = file['path'].replace('/agent/ride/trails/store/', '/agent/ride/trails/')
  storage.objects[key] = (json.dumps(manifest).encode(), '')

  assert cli.main(['benchmark', 'import-trails', retained.prefix]) == 1

  output = capsys.readouterr()
  assert output.out == ''
  assert 'format 4 uses the earlier trial store layout' in output.err
  with configured_store() as registry:
    assert list(registry.iter_trails()) == []


def test_import_trails_refuses_to_fall_back_to_the_local_store(monkeypatch, tmp_path, capsys):
  monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'destination'))
  store = credentials.Store(credentials.default_registry(), tmp_path / 'credentials', {})
  with credentials.as_default_store(store):
    assert cli.main(['benchmark', 'import-trails', 'runs/2026-08-24/example']) == 1

  output = capsys.readouterr()
  assert output.out == ''
  assert "secret 'trails' not found" in output.err
  assert not local_root().exists()
