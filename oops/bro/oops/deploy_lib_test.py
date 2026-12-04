import json
import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

from bro.base.spawn import console_script
from bro.oops.assets import asset_directory
from bro.oops.targets import PLAN_UNSAFE_EXIT_CODE
from bro.oops.wheel_staging import wheel_packages
from bro.shell import shell_dir

_INFRA_DIRECTORY = Path(__file__).parent / 'infra'
_DEPLOY_LIBRARY = _INFRA_DIRECTORY / 'deploy_lib.sh'
_COMMIT = '0123456789abcdef0123456789abcdef01234567'
_LOCKED_COMMIT = 'fedcba9876543210fedcba9876543210fedcba98'


def _run_bash(body: str) -> subprocess.CompletedProcess[str]:
  scripts = Path(console_script('bro-oops-dir')).parent
  return subprocess.run(
    ['bash', '-c', f'set -e\nsource {shlex.quote(str(_DEPLOY_LIBRARY))}\n{body}'],
    check=False,
    capture_output=True,
    text=True,
    env={**os.environ, 'PATH': os.pathsep.join((str(scripts), os.environ['PATH']))},
  )


def test_codebuild_runs_buildspec_commands_with_bash():
  buildspec = yaml.safe_load((_INFRA_DIRECTORY / 'buildspec.yml').read_text())
  assert buildspec['env']['shell'] == 'bash'


def test_buildspec_builds_a_consumer_checkout(tmp_path):
  buildspec = yaml.safe_load((_INFRA_DIRECTORY / 'buildspec.yml').read_text())
  invocations = tmp_path / 'invocations'
  pin = '0.0.1'
  mocks = f"""
    curl() {{ echo "curl $*" >> {shlex.quote(str(invocations))}; }}
    uv() {{
      echo "uv $*" >> {shlex.quote(str(invocations))}
      if [ "$1" = --version ]; then
        echo "uv {pin}"
      fi
    }}
    """
  commands = '\n'.join(buildspec['phases']['build']['commands'])
  result = subprocess.run(
    ['bash', '-e', '-c', f'{mocks}\n{commands}'],
    check=False,
    capture_output=True,
    text=True,
    cwd=tmp_path,
    env={**os.environ, 'TARGET': 'target-a', 'IMAGE_BUILD_SCRIPT': 'build.sh', 'UV_VERSION': pin},
  )
  assert result.returncode == 0, result.stderr
  lines = invocations.read_text().splitlines()
  assert f'curl -LsSf https://astral.sh/uv/{pin}/install.sh' in lines
  assert lines[-1] == 'uv run build.sh target-a'


def test_ecr_uri_uses_caller_supplied_repository_and_region():
  result = _run_bash(
    """
    aws() {
      [ "$*" = "sts get-caller-identity --query Account --output text" ] || return 88
      echo 123456789012
    }
    ecr_uri repository-a region-1
    """
  )
  assert result.returncode == 0
  assert result.stdout == '123456789012.dkr.ecr.region-1.amazonaws.com/repository-a\n'


def test_trigger_image_build_reuses_the_commit_tag():
  result = _run_bash(
    f"""
    git() {{
      [ "$*" = "rev-parse HEAD" ] || return 88
      echo {_COMMIT}
    }}
    aws() {{
      [[ " $* " == *" ecr list-images "* ]] || return 89
      [[ " $* " == *" --region region-1 "* ]] || return 90
      [[ " $* " == *" --repository-name repository-a "* ]] || return 91
      echo sha256:cached
    }}
    trigger_image_build target-a repository-a project-a region-1
    """
  )
  assert result.returncode == 0
  assert result.stdout == ''
  assert result.stderr.endswith(
    f'using existing image for target target-a, commit {_COMMIT}: sha256:cached\n'
  )


def _run_trigger_image_build(on_start_build: str) -> subprocess.CompletedProcess[str]:
  return _run_bash(
    f"""
    git() {{
      case "$1 $2" in
        "rev-parse HEAD") echo {_COMMIT} ;;
        "fetch origin") ;;
        "for-each-ref --format=%(objectname)") echo {_COMMIT} ;;
        "merge-base --is-ancestor") ;;
        *) return 88 ;;
      esac
    }}
    aws() {{
      if [[ " $* " == *" ecr list-images "* ]]; then
        echo None
      elif [[ " $* " == *" codebuild start-build "* ]]; then
        {on_start_build}
        echo project-a:build-id
      elif [[ " $* " == *" codebuild batch-get-builds "* ]]; then
        echo "SUCCEEDED None"
      else
        return 89
      fi
    }}
    sleep() {{ :; }}
    trigger_image_build target-a repository-a project-a region-1
    """
  )


def test_trigger_image_build_starts_the_caller_supplied_project():
  result = _run_trigger_image_build('[[ " $* " == *" --project-name project-a "* ]] || return 90')
  assert result.returncode == 0
  assert f'started build project-a:build-id (target target-a, commit {_COMMIT})\n' in result.stderr
  assert result.stderr.endswith('build project-a:build-id: SUCCEEDED\n')


def test_trigger_image_build_passes_the_packaged_uv_pin(tmp_path):
  arguments = tmp_path / 'arguments'
  result = _run_trigger_image_build(f'printf \'%s\\n\' "$@" > {shlex.quote(str(arguments))}')
  assert result.returncode == 0, result.stderr
  version = (shell_dir() / 'uv-version').read_text().strip()
  assert f'name=UV_VERSION,value={version},type=PLAINTEXT' in arguments.read_text().splitlines()


def test_ensure_server_base_passes_the_packaged_uv_pin(tmp_path):
  dockerfile = tmp_path / 'Dockerfile'
  dockerfile.write_text('FROM bro-server-base\n')
  arguments = tmp_path / 'arguments'
  result = _run_bash(
    f"""
    docker() {{ printf '%s\n' "$@" > {shlex.quote(str(arguments))}; }}
    ensure_server_base {shlex.quote(str(dockerfile))}
    """
  )
  assert result.returncode == 0, result.stderr
  version = (shell_dir() / 'uv-version').read_text().strip()
  assert arguments.read_text().splitlines() == [
    'buildx',
    'build',
    '--provenance=false',
    '--load',
    '-t',
    'bro-server-base',
    '--build-arg',
    f'UV_VERSION={version}',
    str(asset_directory() / 'server_base'),
  ]


def _staging_workspace(root: Path) -> Path:
  (root / 'bro').mkdir()
  (root / 'pyproject.toml').write_text(
    '[project]\nname = "bro"\n[tool.uv.workspace]\nmembers = ["plugins/*"]\n'
  )
  entries = []
  for name, group in [('projector-a', 'bro.trail_projectors'), ('wire-a', 'bro.llm.wires')]:
    directory = root / 'plugins' / name
    directory.mkdir(parents=True)
    (directory / 'pyproject.toml').write_text(
      f'[project]\nname = "bro-{name}"\n'
      f'[project.entry-points."{group}"]\n{name} = "example:ENTRY"\n'
    )
    entries.append({'group': group, 'name': name})
  provider = root / 'plugins' / 'provider-a'
  provider.mkdir()
  (provider / 'pyproject.toml').write_text(
    '[project]\nname = "bro-provider-a"\n'
    'dependencies = ["bro", "bro-wire-a>=0.1", "pydantic"]\n'
    '[project.entry-points."bro.credentials"]\nkind-a = "example:KIND"\n'
  )
  declaration = root / 'entries.json'
  declaration.write_text(json.dumps(entries))
  return declaration


def _wheel_builder(arguments: Path) -> str:
  return f"""
    uv() {{
      echo "$*" >> {shlex.quote(str(arguments))}
      local previous="" package="" output=""
      for argument in "$@"; do
        case "$previous" in
          --package) package="$argument" ;;
          --out-dir) output="$argument" ;;
        esac
        previous="$argument"
      done
      [[ " $* " != *" --clear "* ]] || return 89
      touch "$output/${{package//-/_}}-0.1.0-py3-none-any.whl"
    }}
    """


def test_stage_bro_wheel_builds_all_declared_providers_from_the_working_tree(tmp_path):
  declaration = _staging_workspace(tmp_path)
  output = tmp_path / 'build' / 'bro-wheel'
  output.mkdir(parents=True)
  (output / 'stale-0.0.0-py3-none-any.whl').touch()
  arguments = tmp_path / 'arguments'
  result = _run_bash(
    f"""
    git() {{
      [ "$*" = "rev-parse --show-toplevel" ] || return 88
      echo {shlex.quote(str(tmp_path))}
    }}
    {_wheel_builder(arguments)}
    stage_bro_wheel {shlex.quote(str(declaration))}
    """
  )
  assert result.returncode == 0, result.stderr
  assert len(arguments.read_text().splitlines()) == 3
  assert {path.name for path in output.glob('*.whl')} == {
    'bro-0.1.0-py3-none-any.whl',
    'bro_projector_a-0.1.0-py3-none-any.whl',
    'bro_wire_a-0.1.0-py3-none-any.whl',
  }
  assert result.stderr.endswith('from the framework working tree\n')


def test_stage_bro_wheel_discovers_providers_at_the_revision_in_a_consumer_lock(tmp_path):
  pinned = tmp_path / 'pinned'
  pinned.mkdir()
  declaration = _staging_workspace(pinned)
  consumer = tmp_path / 'consumer'
  consumer.mkdir()
  (consumer / 'pyproject.toml').write_text('[project]\nname = "consumer"\n')
  (consumer / 'uv.lock').write_text(
    f"""\
version = 1

[[package]]
name = "bro"
source = {{ git = "https://example.invalid/bro?branch=main#{_LOCKED_COMMIT}" }}
"""
  )
  arguments = tmp_path / 'arguments'
  result = _run_bash(
    f"""
    git() {{
      if [ "$*" = "rev-parse --show-toplevel" ]; then
        echo {shlex.quote(str(consumer))}
      elif [ "$1" = "clone" ]; then
        cp -a {shlex.quote(str(pinned))}/. "${{@: -1}}"
      elif [ "$1" = "-C" ] && [ "$3" = "checkout" ]; then
        echo "$*" >> {shlex.quote(str(arguments))}
      else
        return 88
      fi
    }}
    {_wheel_builder(arguments)}
    stage_bro_wheel {shlex.quote(str(declaration))}
    """
  )
  assert result.returncode == 0, result.stderr
  assert f'checkout --quiet --detach {_LOCKED_COMMIT}' in arguments.read_text()
  assert len(list((consumer / 'build' / 'bro-wheel').glob('*.whl'))) == 3
  assert result.stderr.endswith(f'from https://example.invalid/bro@{_LOCKED_COMMIT}\n')


def _prepared_wheels(root: Path, image: Path) -> set[str]:
  dockerfile = image / 'Dockerfile'
  dockerfile.write_text('FROM scratch\n')
  result = _run_bash(
    f"""
    git() {{
      [ "$*" = "rev-parse --show-toplevel" ] || return 88
      echo {shlex.quote(str(root))}
    }}
    {_wheel_builder(root / 'arguments')}
    prepare_image_build {shlex.quote(str(dockerfile))}
    """
  )
  assert result.returncode == 0, result.stderr
  return {path.name for path in (root / 'build' / 'bro-wheel').glob('*.whl')}


def test_prepare_image_build_stages_the_declaration_beside_the_dockerfile(tmp_path):
  _staging_workspace(tmp_path)
  assert _prepared_wheels(tmp_path, tmp_path) == {
    'bro-0.1.0-py3-none-any.whl',
    'bro_projector_a-0.1.0-py3-none-any.whl',
    'bro_wire_a-0.1.0-py3-none-any.whl',
  }


def test_prepare_image_build_stages_core_alone_for_an_image_without_a_declaration(tmp_path):
  _staging_workspace(tmp_path)
  image = tmp_path / 'service'
  image.mkdir()
  assert _prepared_wheels(tmp_path, image) == {'bro-0.1.0-py3-none-any.whl'}


def test_wheel_staging_stages_core_alone_for_an_empty_declaration(tmp_path):
  declaration = _staging_workspace(tmp_path)
  declaration.write_text('[]')
  assert wheel_packages(tmp_path, declaration) == ('bro',)


@pytest.mark.parametrize(
  'item', [{'distribution': 'bro-provider-a'}, {'group': 'bro.credentials', 'name': 'kind-a'}]
)
def test_wheel_staging_stages_a_declared_item_with_its_workspace_dependencies(tmp_path, item):
  declaration = _staging_workspace(tmp_path)
  declaration.write_text(json.dumps([item]))
  assert wheel_packages(tmp_path, declaration) == ('bro', 'bro-provider-a', 'bro-wire-a')


def test_wheel_staging_refuses_a_distribution_outside_the_workspace(tmp_path):
  declaration = _staging_workspace(tmp_path)
  declaration.write_text(json.dumps([{'distribution': 'bro-missing'}]))
  with pytest.raises(ValueError, match='bro-missing is not a workspace distribution'):
    wheel_packages(tmp_path, declaration)


def test_wheel_staging_refuses_an_entry_with_no_workspace_provider(tmp_path):
  declaration = _staging_workspace(tmp_path)
  (tmp_path / 'plugins' / 'wire-a' / 'pyproject.toml').write_text('[project]\nname = "unrelated"\n')
  with pytest.raises(ValueError, match='bro.llm.wires:wire-a'):
    wheel_packages(tmp_path, declaration)


def test_wheel_staging_refuses_duplicate_workspace_entries(tmp_path):
  declaration = _staging_workspace(tmp_path)
  (tmp_path / 'pyproject.toml').write_text(
    (tmp_path / 'pyproject.toml').read_text()
    + '[project.entry-points."bro.llm.wires"]\nwire-a = "duplicate:ENTRY"\n'
  )
  with pytest.raises(ValueError, match='duplicate workspace entry bro.llm.wires:wire-a'):
    wheel_packages(tmp_path, declaration)


def test_cdk_diff_passes_a_change_with_no_destructive_impact():
  result = _run_bash(
    """
    npx() {
      printf 'Stack StackA\\nResources\\n[~] AWS::ECS::Service Service ServiceD69\\n'
      printf '[+] AWS::S3::Bucket Bucket B1\\n'
      printf '[+] Fn::ForEach::Buckets (expands to 2 resources at deploy time)\\n'
    }
    cdk_diff . StackA
    """
  )
  assert result.returncode == 0, result.stderr
  assert '[~] AWS::ECS::Service Service ServiceD69\n' in result.stdout
  assert result.stderr == ''


# the CDK CLI ends a changed resource's line with one of these four words for every impact
# that costs the live resource, and prints nothing machine-readable beside them. A resource
# the deploy only updates ends on its logical id, whatever that id happens to be named.
_IMPACT_LINES = (
  '[~] AWS::ECS::Service Service ServiceD69 replace',
  '[-] AWS::SSM::Parameter Token TokenA1 destroy',
  '[-] AWS::S3::Bucket Assets BucketB2 orphan',
  '[~] AWS::EC2::Volume Data VolumeC3 may be replaced',
  '[~] AWS::ECS::Cluster Cluster ClusterE5 replace (OR move to OtherStack.Res via refactoring)',
  '[-] AWS::ECS::TaskDefinition TaskDef TaskDefG7 destroy',
)
_UPDATE_LINES = (
  '[~] AWS::ECS::Service replace ServiceA1',
  '[~] AWS::Lambda::Function orphan OrphanF6',
)


def test_cdk_diff_reports_every_impact_the_cli_can_print():
  printed = '\\n'.join(('Stack StackA', 'Resources', *_IMPACT_LINES))
  result = _run_bash(
    f"""
    npx() {{
      printf '{printed}\\n'
    }}
    cdk_diff . StackA
    """
  )
  assert result.returncode == PLAN_UNSAFE_EXIT_CODE
  for line in _IMPACT_LINES:
    assert f'{line}\n' in result.stdout
    assert f'{line}\n' in result.stderr


# a `Fn::ForEach::` entry is rendered by a formatter that states no impact, so a loop the
# deploy removes or rewrites carries no verdict for the resources it expands to
_LOOP_LINES = (
  '[-] Fn::ForEach::Buckets (expands to dynamic count at deploy time)',
  '[~] Fn::ForEach::Tables (expands to 3 resources at deploy time)',
)


def test_cdk_diff_flags_a_changed_resource_loop_the_cli_leaves_unjudged():
  printed = '\\n'.join(('Stack StackA', 'Resources', *_LOOP_LINES))
  result = _run_bash(
    f"""
    npx() {{
      printf '{printed}\\n'
      printf '    Loop variable: Buckets\\n'
    }}
    cdk_diff . StackA
    """
  )
  assert result.returncode == PLAN_UNSAFE_EXIT_CODE
  for line in _LOOP_LINES:
    assert f'{line}\n' in result.stderr
  assert 'Loop variable' not in result.stderr


def test_cdk_diff_ignores_nested_property_annotations():
  result = _run_bash(
    """
    npx() {
      printf 'Stack StackA\\nResources\\n[~] AWS::ECS::Service Service ServiceD69 replace\\n'
      printf ' \\xe2\\x94\\x94\\xe2\\x94\\x80 [~] TaskDefinition (requires replacement)\\n'
    }
    cdk_diff . StackA
    """
  )
  assert result.returncode == PLAN_UNSAFE_EXIT_CODE
  assert 'TaskDefinition' not in result.stderr


_ROLLOUT_LINES = (
  '[~] AWS::ECS::TaskDefinition TaskDef TaskDefH8 replace',
  '[~] AWS::ECS::TaskDefinition Worker/TaskDef TaskDefJ9 may be replaced',
  '[~] AWS::ECS::Service Service ServiceD69',
)


def test_cdk_diff_passes_a_task_definition_replacement_as_a_rollout():
  printed = '\\n'.join(('Stack StackA', 'Resources', *_ROLLOUT_LINES))
  result = _run_bash(
    f"""
    npx() {{ printf '{printed}\\n'; }}
    cdk_diff . StackA
    """
  )
  assert result.returncode == 0, result.stderr
  assert result.stderr == ''


def test_cdk_diff_flags_a_logical_id_the_cli_renders_like_an_impact():
  result = _run_bash(
    """
    npx() { printf 'Stack StackA\\nResources\\n[~] AWS::S3::Bucket Bucket destroy\\n'; }
    cdk_diff . StackA
    """
  )
  assert result.returncode == PLAN_UNSAFE_EXIT_CODE


def test_cdk_diff_reads_the_impact_field_rather_than_the_whole_line():
  printed = '\\n'.join(('Stack StackA', 'Resources', *_UPDATE_LINES))
  result = _run_bash(
    f"""
    npx() {{ printf '{printed}\\n'; }}
    cdk_diff . StackA
    """
  )
  assert result.returncode == 0, result.stderr
  assert result.stderr == ''


def test_parallel_cdk_deploys_use_independent_output_directories(tmp_path):
  working_directory = shlex.quote(str(tmp_path))
  result = _run_bash(
    f"""
    mkfifo {working_directory}/status {working_directory}/release
    exec 3<> {working_directory}/status
    exec 4<> {working_directory}/release
    npx() {{
      local argument output_directory='cdk.out' state='ready'
      while [ "$#" -gt 0 ]; do
        argument="$1"
        shift
        if [ "$argument" = '--output' ]; then
          output_directory="$1"
          shift
        fi
      done
      mkdir -p "$output_directory"
      mkdir "$output_directory/active" 2>/dev/null || state='collision'
      printf '%s\n' "$state" >&3
      read -r argument <&4
      if [ "$state" = 'collision' ]; then
        return 70
      fi
      rmdir "$output_directory/active"
    }}
    cdk_deploy {working_directory} target-a StackA &
    first=$!
    cdk_deploy {working_directory} target-b StackB &
    second=$!
    read -r first_state <&3
    read -r second_state <&3
    printf 'release\nrelease\n' >&4
    wait "$first"
    wait "$second"
    printf '%s\n%s\n' "$first_state" "$second_state"
    """
  )

  assert result.returncode == 0, result.stderr
  assert result.stdout.splitlines() == ['ready', 'ready']
  assert (tmp_path / 'cdk.out' / 'target-a').is_dir()
  assert (tmp_path / 'cdk.out' / 'target-b').is_dir()


def test_cdk_deploy_preserves_single_target_arguments():
  result = _run_bash(
    """
    npx() { printf 'npx %s\n' "$*"; }
    cdk_deploy . target-a StackA --hotswap
    """
  )

  assert result.returncode == 0, result.stderr
  assert (
    '-- cdk deploy StackA --hotswap --require-approval never --output cdk.out/target-a'
    in result.stdout
  )


def test_plan_and_deploy_run_one_pinned_cdk_cli():
  result = _run_bash(
    """
    npx() { printf 'npx %s\\n' "$*"; }
    cdk_deploy . target-a StackA
    cdk_diff . StackA
    """
  )
  assert result.returncode == 0, result.stderr
  invocations = [line for line in result.stdout.splitlines() if line.startswith('npx ')]
  packages = {line.split(' --package ')[1].split(' ')[0] for line in invocations}
  assert len(invocations) == 2
  assert len(packages) == 1
  assert re.fullmatch(r'aws-cdk@\d+\.\d+\.\d+', packages.pop()) is not None


def test_cdk_diff_refuses_an_option_that_would_narrow_the_diff():
  result = _run_bash(
    """
    npx() { printf 'npx %s\\n' "$*"; }
    cdk_diff . StackA --security-only
    """
  )
  assert result.returncode == 2
  assert 'stack names only' in result.stderr
  assert result.stdout == ''


def test_cdk_diff_fails_rather_than_diffing_from_the_caller_directory():
  result = _run_bash(
    """
    npx() { printf 'Stack StackA\\nResources\\n'; }
    cdk_diff /definitely/absent StackA
    """
  )
  assert result.returncode != 0
  assert result.stdout == ''


def test_cdk_diff_asks_cloudformation_for_the_verdict():
  result = _run_bash(
    """
    npx() { printf 'npx %s\\n' "$*"; }
    cdk_diff . StackA
    """
  )
  assert result.returncode == 0, result.stderr
  assert '--method=change-set' in result.stdout


def test_cdk_diff_reports_a_failing_cdk_over_an_impact_the_scan_saw():
  result = _run_bash(
    """
    npx() {
      printf '[-] AWS::EC2::VPC Vpc VpcA1 destroy\\n'
      return 7
    }
    cdk_diff . StackA
    """
  )
  assert result.returncode == 7


def test_cdk_diff_never_passes_a_failing_cdk_off_as_an_unsafe_plan():
  result = _run_bash(
    f"""
    npx() {{
      echo 'no credentials' >&2
      return {PLAN_UNSAFE_EXIT_CODE}
    }}
    cdk_diff . StackA
    """
  )
  assert result.returncode not in (0, PLAN_UNSAFE_EXIT_CODE)


def test_cdk_diff_reports_a_failing_cdk_over_a_clean_scan():
  result = _run_bash(
    """
    npx() {
      echo 'no credentials' >&2
      return 7
    }
    cdk_diff . StackA
    """
  )
  assert result.returncode == 7
  assert 'no credentials\n' in result.stdout
