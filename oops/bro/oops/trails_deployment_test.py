import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from bro.base import credentials
from bro.base.spawn import console_script
from bro.llm import wires
from bro.oops.wheel_staging import entry_providers, wheel_packages, workspace_projects
from bro.trails import projectors
from bro.trails.legacy import backends
from bro.trails.legacy.local import LocalStore
from bro.trails.server.auth import TokenTable
from bro.trails.server.entries import read_entries, resolve_entries
from bro.trails.server.server import create_app
from oops.trails.server.verify_routes import verify_legacy

_PROJECT = Path(__file__).resolve().parents[2]
_SERVER = _PROJECT / 'trails' / 'server'
_CDK_APP = _PROJECT / 'cdk' / 'deployment'
_EXECUTABLES = (
  _CDK_APP / 'app.py',
  _PROJECT / 'image_build.sh',
  _SERVER / 'bootstrap.sh',
  _SERVER / 'deploy.sh',
  _SERVER / 'plan.sh',
  _SERVER / 'run_local.sh',
  _SERVER / 'verify.sh',
  _SERVER / 'verify_image.sh',
)


def test_trails_deployment_files_are_present_and_executable():
  for path in _EXECUTABLES:
    assert path.is_file()
    assert path.stat().st_mode & os.X_OK


def test_trails_image_uses_the_shared_base_framework_wheel_and_store():
  dockerfile = (_SERVER / 'Dockerfile').read_text()

  assert 'FROM bro-server-base\n' in dockerfile
  assert 'COPY build/bro-wheel/*.whl' in dockerfile
  assert '"bro[trails-server,aws]" "$@"' in dockerfile
  assert 'COPY oops/trails/server/entries.json /app/entries.json' in dockerfile
  assert '"--entries", "/app/entries.json"' in dockerfile
  assert 'ENV BRO_STORE=/app/.configs\n' in dockerfile
  assert 'COPY oops/trails/server/creds.json ${BRO_STORE}/creds.json' in dockerfile


def test_deployed_store_resolves_store_and_tokens_from_ssm():
  config = json.loads((_SERVER / 'creds.json').read_text())

  assert config == {
    'sources': {
      'trails': {'type': 'ssm', 'parameter': '/trails/postgres-store-config'},
      'trails_tokens': {'type': 'ssm', 'parameter': '/trails/tokens'},
    }
  }
  store = credentials.Store(credentials.default_registry(), _SERVER, {})
  assert store.instance_names() == frozenset({'trails', 'trails_tokens'})


def test_local_server_synthesizes_a_plain_store():
  script = (_SERVER / 'run_local.sh').read_text()

  assert '"$runtime_directory/creds/trails.cred"' in script
  assert '"$runtime_directory/creds/trails_tokens.cred"' in script
  assert 'export BRO_STORE="$runtime_directory"' in script


def test_image_verification_replaces_the_deployed_store_with_plain_material():
  script = (_SERVER / 'verify_image.sh').read_text()

  assert 'smoke_copy "$smoke_directory/creds.json" /app/.configs/creds.json' in script
  assert 'smoke_copy "$smoke_directory/creds" /app/.configs/creds' in script


def test_scripts_use_shared_deployment_and_monitoring_assets():
  assert 'source "$(bro-oops-dir)/deploy_lib.sh"' in (_SERVER / 'deploy.sh').read_text()
  assert 'source "$(bro-oops-dir)/deploy_lib.sh"' in (_PROJECT / 'image_build.sh').read_text()
  assert '"$(bro-oops-dir)/monitor_ecs.sh"' in (_SERVER / 'verify.sh').read_text()


def test_deployment_config_resolves_the_infra_credential(tmp_path):
  store = tmp_path / 'store'
  (store / 'creds').mkdir(parents=True)
  (store / 'creds.json').write_text('{}\n')
  (store / 'creds' / 'infra.cred').write_text(
    json.dumps({'delegated_subdomain': 'services.example.com'}) + '\n'
  )
  result = subprocess.run(
    [
      'bash',
      '-c',
      'source "$1"; load_trails_deployment_config; printf "%s\\n" "$TRAILS_URL"',
      'bash',
      str(_SERVER / 'deployment_config.sh'),
    ],
    capture_output=True,
    text=True,
    env={
      **os.environ,
      'BRO_STORE': str(store),
      'PATH': os.pathsep.join((str(Path(sys.executable).parent), os.environ['PATH'])),
    },
  )

  assert result.returncode == 0, result.stderr
  assert result.stdout == 'https://trails.services.example.com\n'


def _run_trails_scripts(tmp_path: Path, *names: str) -> list[list[str]]:
  """drive the named server scripts against a stubbed config and deployment library,
  returning every recorded `cdk_deploy` and `cdk_diff` call as its split argument line."""
  configuration = {
    'region': 'region-1',
    'delegated_subdomain': 'services.example.com',
    'platform': {'cluster_name': 'cluster-a'},
    'repositories': {'trails': {'stack_name': 'RepositoryStack', 'repository_name': 'repo-a'}},
    'image_build': {'stack_name': 'ImageBuildStack', 'project_name': 'project-a'},
    'trails': {'stack_name': 'ServiceStack', 'repository': 'trails', 'service_name': 'service-a'},
  }
  record = tmp_path / 'record'
  (tmp_path / 'deploy_lib.sh').write_text(
    f'cdk_deploy() {{ printf "deploy %s\\n" "$*" >> {record}; }}\n'
    f'cdk_diff() {{ printf "diff %s\\n" "$*" >> {record}; }}\n'
    'trigger_image_build() { :; }\n'
  )
  stubs = tmp_path / 'bin'
  stubs.mkdir()
  (stubs / 'bro-oops-dir').write_text(f'#!/bin/sh\necho {tmp_path}\n')
  (stubs / 'python3').write_text(
    f"#!/bin/sh\ncat > /dev/null\ncat <<'JSON'\n{json.dumps(configuration)}\nJSON\n"
  )
  for stub in stubs.iterdir():
    stub.chmod(0o755)
  shell_assets = Path(console_script('bro-shell-dir')).parent
  environment = {
    **os.environ,
    'PATH': os.pathsep.join((str(stubs), str(shell_assets), os.environ['PATH'])),
  }
  for name in names:
    result = subprocess.run([str(_SERVER / name)], capture_output=True, text=True, env=environment)
    assert result.returncode == 0, result.stderr
  return [line.split() for line in record.read_text().splitlines()]


def test_the_plan_covers_every_stack_the_deploy_rolls(tmp_path):
  calls = _run_trails_scripts(tmp_path, 'deploy.sh', 'plan.sh')

  deploy_calls = [arguments for operation, _, *arguments in calls if operation == 'deploy']
  diff_calls = [arguments for operation, _, *arguments in calls if operation == 'diff']
  deployed_stacks = {stack for _, *stacks in deploy_calls for stack in stacks}
  diffed_stacks = {stack for stacks in diff_calls for stack in stacks}

  assert {target for target, *_ in deploy_calls} == {'trails-server'}
  assert deployed_stacks == {'RepositoryStack', 'ImageBuildStack', 'ServiceStack'}
  assert diffed_stacks == deployed_stacks
  assert {Path(directory).resolve() for _, directory, *_ in calls} == {_CDK_APP}


def test_repository_cdk_app_runs_in_the_environment_of_the_project_shipping_the_constructs():
  command = json.loads((_CDK_APP / 'cdk.json').read_text())['app'].split()
  project = next(parent for parent in _CDK_APP.parents if (parent / 'pyproject.toml').is_file())

  assert command[:2] == ['uv', 'run']
  assert (project / 'uv.lock').is_file()
  assert (project / 'bro' / 'oops' / 'cdk' / 'app.py').is_file()


def test_image_declares_every_projector_format_and_non_diagnostic_wire():
  served_groups = {
    projectors.ENTRY_POINT_GROUP,
    backends.ENTRY_POINT_GROUP,
    wires.ENTRY_POINT_GROUP,
  }
  registered = {
    (entry.group, entry.name)
    for entry in entry_providers(workspace_projects(_PROJECT.parent))
    if entry.group in served_groups and entry.name != 'echo'
  }
  declared = {(entry.group, entry.name) for entry in read_entries(_SERVER / 'entries.json')}
  assert declared == registered


@pytest.mark.parametrize('harness', ['native', 'claude'])
def test_image_stages_each_format_without_its_harness(harness):
  packages = wheel_packages(_PROJECT.parent, _SERVER / 'entries.json')

  assert f'bro-{harness}-trails' in packages
  assert f'bro-{harness}' not in packages


@pytest.mark.asyncio
async def test_image_fixtures_record_and_project_through_the_server(aiohttp_server, tmp_path):
  resolve_entries(read_entries(_SERVER / 'entries.json'))
  tokens = TokenTable.from_config(
    {'tokens': {'probe': {'token': 'fixture-token', 'permissions': ['read', 'write']}}}
  )
  with LocalStore(tmp_path) as store:
    server = await aiohttp_server(create_app(store, tokens))
    await asyncio.to_thread(
      verify_legacy,
      str(server.make_url('/')).rstrip('/'),
      'fixture-token',
      _SERVER / 'image_cases.json',
    )
