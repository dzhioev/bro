#!/usr/bin/env python
import contextlib
import functools
import hashlib
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

from bro.base import log
from bro.base.ansi import should_color
from bro.base.args import Parser
from bro.dev.affected_tests import (
  changed_paths,
  import_graph,
  module_name,
  module_names,
  reachable,
)
from bro.dev.packaging_policy import (
  TEST_MODULE_NAMES,
  TEST_MODULE_SUFFIXES,
  distribution_roots,
)
from bro.dev.sharding import Shard, parse_shard
from bro.dev.shell_policy import shell_files
from bro.local import gate_display, green_trees

__cli_name__ = 'run-tests'

DIR = Path(__file__).resolve().parents[3]

TEST_MODULE_PATTERN = (
  f'((.*/)?({"|".join(TEST_MODULE_NAMES)})|.*({"|".join(TEST_MODULE_SUFFIXES)}))\\.py$'
)


# this checkout's projects outside the workspace, which the root metadata names
# nowhere, so every tool that walks the members is told about them here
BENCHMARK = 'benchmark'
OOPS_CDK = 'oops/cdk'


@dataclass(frozen=True)
class Distribution:
  directory: str
  deptry_exclude: tuple[str, ...]
  deptry_known_first_party: tuple[str, ...]


@dataclass(frozen=True)
class Project:
  """a project outside the workspace, and the gate stage that syncs its own
  environment from its own lock and runs pyright and its roster inside it."""

  stage: str
  directory: str
  pytest_files: Sequence[str]


DISTRIBUTIONS = [
  Distribution('llms/openai', (TEST_MODULE_PATTERN,), ('bro',)),
  Distribution('llms/anthropic', (TEST_MODULE_PATTERN,), ('bro',)),
  Distribution('llms/deepseek', (TEST_MODULE_PATTERN,), ('bro',)),
  Distribution(
    directory='.',
    deptry_exclude=(
      TEST_MODULE_PATTERN,
      'bro/base/yesno\\.py$',
      'bro/setup/',
      '^bench/',
      '^dev/',
      '^local/',
      '^harnesses/',
      '^oops/',
      '^ride/',
      '^browser/',
      '^filetypes/',
      '^wires/',
      '^llms/',
      f'^{BENCHMARK}/',
      '.venv/',
      '.claude/',
    ),
    # the root ships both packages; `bros` is a namespace another member also
    # contributes to, so nothing infers it from the directory alone
    deptry_known_first_party=('bro', 'bros'),
  ),
  Distribution(
    directory='bench',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='dev',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='local',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro', 'bros'),
  ),
  Distribution(
    directory='harnesses/claude/harness',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='harnesses/claude/trails',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='harnesses/native/harness',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='harnesses/native/trails',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='oops',
    deptry_exclude=(TEST_MODULE_PATTERN, '^cdk/'),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory=OOPS_CDK,
    deptry_exclude=(TEST_MODULE_PATTERN, '.venv/'),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='ride',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='browser',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='filetypes',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='wires/responses',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='wires/messages',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory='wires/chat',
    deptry_exclude=(TEST_MODULE_PATTERN,),
    deptry_known_first_party=('bro',),
  ),
  Distribution(
    directory=BENCHMARK,
    deptry_exclude=(TEST_MODULE_PATTERN, '.venv/'),
    deptry_known_first_party=('bro',),
  ),
]

PYTEST_FILES = [
  'wires/chat/bro/wire_chat/decode_test.py',
  'wires/chat/bro/wire_chat/client_test.py',
  'llms/deepseek/bro/deepseek/declaration_test.py',
  'llms/deepseek/bro/deepseek/routes_test.py',
  'wires/messages/bro/wire_messages/decode_test.py',
  'wires/responses/bro/wire_responses/decode_test.py',
  'wires/responses/bro/wire_responses/structured_test.py',
  'filetypes/bro/pdf/provider_test.py',
  'bro/authority/values_test.py',
  'bro/authority/patterns_test.py',
  'bro/authority/authority_test.py',
  'bro/authority/rules_test.py',
  'bro/authority/syntax_test.py',
  'bro/base/args_test.py',
  'bro/base/condition_test.py',
  'bro/base/configs_test.py',
  'bro/base/credentials_test.py',
  'bro/base/credential_apply_test.py',
  'bro/base/git_url_test.py',
  'bro/base/host_config_test.py',
  'bro/base/log_test.py',
  'bro/base/lulid_test.py',
  'bro/base/name_map_test.py',
  'bro/base/offload_test.py',
  'bro/base/retry_test.py',
  'bro/base/source_commit_test.py',
  'bro/base/spawn_test.py',
  'bro/base/suite_environment_test.py',
  'bro/base/template_test.py',
  'bro/base/text_window_test.py',
  'bro/base/time_util_test.py',
  'bro/brog/system_test.py',
  'bro/brog/github_test.py',
  'bro/brog/mcp_test.py',
  'bro/llm/cli_tool_test.py',
  'llms/anthropic/bro/anthropic/declaration_test.py',
  'llms/openai/bro/openai/declaration_test.py',
  'bro/llm/mcp_test.py',
  'bro/llm/providers_test.py',
  'bro/llm/mu_test.py',
  'bro/llm/wire_test.py',
  'bro/llm/observer_test.py',
  'bro/llm/retry_test.py',
  'bro/llm/tracker_test.py',
  'bro/mcp_test.py',
  'bro/harness/registry_test.py',
  'bro/bro_test.py',
  'bro/mission_test.py',
  'bro/mission_watch_test.py',
  'bro/quest_test.py',
  'bro/turn_end_test.py',
  'bro/artifact_test.py',
  'bro/files/access_test.py',
  'bro/files/types_test.py',
  'bro/files/registry_test.py',
  'bro/files/pages_test.py',
  'bro/files/text_test.py',
  'bro/files/models_test.py',
  'bro/files/operations_test.py',
  'bro/files/snapshots_test.py',
  'bro/files/mcp_test.py',
  'bro/files/confinement_test.py',
  'bro/files/protocol_test.py',
  'bro/files/runner_test.py',
  'bro/files/slots_test.py',
  'local/bro/local/syscall_tables_test.py',
  'local/bro/local/file_bench_test.py',
  'bro/artifact_mcp_test.py',
  'bro/tool_files_test.py',
  'local/bro/local/tool_files_test.py',
  'bro/run_lifecycle_test.py',
  'harnesses/native/harness/bro/native/fork_test.py',
  'harnesses/native/harness/bro/native/restoring_test.py',
  'harnesses/native/harness/bro/native/llm_test.py',
  'harnesses/native/harness/bro/native/loop_test.py',
  'harnesses/native/harness/bro/native/wire_test.py',
  'harnesses/native/harness/bro/native/model_inputs_test.py',
  'harnesses/native/harness/bro/native/wire_routes_test.py',
  'harnesses/native/harness/bro/native/runner_test.py',
  'harnesses/native/harness/bro/native/run_log_test.py',
  'harnesses/native/harness/bro/native/trail_recorder_test.py',
  'harnesses/native/harness/bro/native/trail_recorder_daemon_test.py',
  'harnesses/native/harness/bro/native/recorder_test.py',
  'harnesses/native/harness/bro/native/dev_mcp_test.py',
  'bro/roster_test.py',
  'bro/spells_test.py',
  'bro/results_test.py',
  'bro/procedures_test.py',
  'bro/watches_test.py',
  'bro/watch_handlers_test.py',
  'bro/inbox/state_test.py',
  'bro/inbox/handler_test.py',
  'bro/inbox/tools_test.py',
  'bro/watch_delivery_test.py',
  'bro/job_supervisor_test.py',
  'bro/datasources/current_time_test.py',
  'bro/datasources/file_test.py',
  'bro/datasources/man_test.py',
  'bro/datasources/searchable_test.py',
  'bro/datasources/web_search_test.py',
  'bro/datasources/wikipedia_test.py',
  'bro/registry_test.py',
  'harnesses/native/harness/bro/native/run_test.py',
  'bro/packaging_test.py',
  'harnesses/native/harness/bro/native/distribution_test.py',
  'bro/trails/legacy/backends_test.py',
  'bro/trails/legacy/network_test.py',
  'bro/trails/legacy/contract_test.py',
  'bro/trails/legacy/conversion_test.py',
  'bro/trails/cost_test.py',
  'bro/trails/legacy/model_test.py',
  'bro/trails/model_test.py',
  'bro/trails/pattern_test.py',
  'bro/trails/search_text_test.py',
  'bro/trails/search_text_yaml_test.py',
  'bro/trails/contract_test.py',
  'bro/trails/history_test.py',
  'bro/trails/store_test.py',
  'bro/trails/local_test.py',
  'bro/trails/projectors_test.py',
  'bro/trails/legacy/wire_projection_test.py',
  'harnesses/native/trails/bro/native_trails/format_test.py',
  'harnesses/native/trails/bro/native_trails/projector_test.py',
  'harnesses/claude/trails/bro/claude_trails/projector_test.py',
  'bro/trails/legacy/store_test.py',
  'bro/trails/legacy/local_test.py',
  'bro/trails/display/config_test.py',
  'bro/trails/display/core_test.py',
  'bro/trails/display/live_test.py',
  'bro/trails/display/recorded_test.py',
  'bro/trails/display/records_test.py',
  'bro/trails/display/terminal_test.py',
  'bro/trails/display/textual_test.py',
  'bro/trails/display/_reflow_test.py',
  'bro/trails/record/recording_map_test.py',
  'bro/trails/record/restoring_test.py',
  'bro/trails/record/settling_test.py',
  'bro/trails/record/spine_test.py',
  'bro/trails/record/session_test.py',
  'bro/trails/legacy/lineage_test.py',
  'harnesses/claude/trails/bro/claude_trails/lineage_test.py',
  'bro/trails/rewind_test.py',
  'bro/trails/admin_test.py',
  'bro/trails/legacy/transfer_test.py',
  'bro/trails/server/server_test.py',
  'bro/trails/server/v2_test.py',
  'bro/trails/server/dynamo_test.py',
  'bro/show_test.py',
  'bro/brash_test.py',
  'bro/brash_policy_test.py',
  'bro/shell_test.py',
  'oops/bro/oops/assets_test.py',
  'oops/bro/oops/config_test.py',
  'oops/bro/oops/trails_deployment_test.py',
  'oops/bro/oops/deploy_lib_test.py',
  'oops/bro/oops/distribution_test.py',
  'oops/bro/oops/monitor_ecs_test.py',
  'oops/bro/oops/mcp_test.py',
  'bro/launch/hold_test.py',
  'bro/launch/llm_flags_test.py',
  'harnesses/native/harness/bro/native/launch/call_test.py',
  'harnesses/native/harness/bro/native/launch/resume_test.py',
  'harnesses/native/harness/bro/native/launch/run_test.py',
  'dev/bros/dev/dev_test.py',
  'harnesses/native/harness/bro/native/jobs_test.py',
  'harnesses/native/harness/bro/native/wake_queue_test.py',
  'dev/bros/eyebro/eyebro_test.py',
  'dev/bros/lead/lead_test.py',
  'dev/bros/terminal/terminal_test.py',
  'bro/launch/broxy_test.py',
  'harnesses/native/harness/bro/native/harness_test.py',
  'ride/ride/harness_test.py',
  'ride/ride/host_check_test.py',
  'ride/ride/provisioning_test.py',
  'ride/ride/identity_test.py',
  'ride/ride/root_test.py',
  'ride/ride/clean_test.py',
  'ride/ride/repository_test.py',
  'ride/ride/attachments_test.py',
  'ride/ride/runtime_bundle_test.py',
  'ride/ride/scope_test.py',
  'ride/ride/authority_scope_test.py',
  'ride/ride/authority_launch_test.py',
  'ride/ride/trails_test.py',
  'ride/ride/trail_resume_test.py',
  'bro/mission_types_test.py',
  'ride/ride/bro_worker_test.py',
  'ride/ride/bro_worker_lowering_test.py',
  'ride/ride/launch_control_test.py',
  'ride/ride/launcher_test.py',
  'ride/ride/worker_container_test.py',
  'ride/ride/peer_facts_test.py',
  'ride/ride/operator_test.py',
  'ride/ride/overrides_test.py',
  'ride/ride/credential_overrides_test.py',
  'ride/ride/manual_credentials_test.py',
  'ride/ride/artifacts_test.py',
  'ride/ride/pending_launch_test.py',
  'harnesses/claude/harness/bro/claude/claude_argv_test.py',
  'harnesses/claude/harness/bro/claude/claude_plugin_test.py',
  'harnesses/claude/harness/bro/claude/command_gate_test.py',
  'harnesses/claude/harness/bro/claude/read_gate_test.py',
  'harnesses/claude/harness/bro/claude/refused_configuration_test.py',
  'harnesses/claude/harness/bro/claude/watch_waiter_test.py',
  'harnesses/claude/harness/bro/claude/interrupt_test.py',
  'harnesses/claude/harness/bro/claude/session_end_test.py',
  'harnesses/claude/harness/bro/claude/session_start_test.py',
  'harnesses/claude/harness/bro/claude/restoring_test.py',
  'harnesses/claude/harness/bro/claude/claude_config_test.py',
  'ride/ride/alias_test.py',
  'ride/ride/cli_test.py',
  'ride/ride/do_ride_test.py',
  'ride/ride/flags_test.py',
  'ride/ride/scope_report_test.py',
  'harnesses/claude/harness/bro/claude/assembly_test.py',
  'harnesses/claude/harness/bro/claude/harness_test.py',
  'harnesses/claude/harness/bro/claude/mcp_test.py',
  'harnesses/claude/harness/bro/claude/credentials_test.py',
  'harnesses/claude/harness/bro/claude/runner_test.py',
  'harnesses/claude/harness/bro/claude/session_test.py',
  'harnesses/claude/harness/bro/claude/shell_prefix_test.py',
  'harnesses/claude/harness/bro/claude/claude_auth_test.py',
  'harnesses/claude/harness/bro/claude/setup_token_test.py',
  'harnesses/claude/harness/bro/claude/claude_release_test.py',
  'harnesses/claude/harness/bro/claude/recorder_test.py',
  'ride/ride/session_test.py',
  'ride/ride/session_env_test.py',
  'ride/ride/listing_test.py',
  'harnesses/claude/harness/bro/claude/system_prompt_test.py',
  'ride/ride/packaging_test.py',
  'bro/workspace/banner_test.py',
  'bro/workspace/launch_facts_test.py',
  'ride/ride/workspace/build_context_test.py',
  'ride/ride/workspace/containers_test.py',
  'ride/ride/workspace/docker_test.py',
  'ride/ride/workspace/image_locks_test.py',
  'bro/workspace/git_test.py',
  'bro/workspace/human_test.py',
  'ride/ride/workspace/model_test.py',
  'bro/workspace/paths_test.py',
  'bro/workspace/repository_test.py',
  'bro/workspace/settings_test.py',
  'bro/workspace/installation_test.py',
  'bro/workspace/session_test.py',
  'ride/ride/workspace/spawn_test.py',
  'ride/ride/workspace/store_test.py',
  'bro/broker/brotocol_test.py',
  'bro/broker/spawn_test.py',
  'bro/broker/job_test.py',
  'bro/broker/runtime_test.py',
  'bro/broker/supervisor_test.py',
  'bro/broker/journal_test.py',
  'bro/broker/dispatcher_test.py',
  'bro/broker/client_test.py',
  'bro/broker/cli_test.py',
  'bro/broker/broxy_test.py',
  'bro/broker/transports/tcp_test.py',
  'bro/summon_test.py',
  'harnesses/claude/harness/bro/claude/trail_recorder_test.py',
  'harnesses/claude/harness/bro/claude/transcripts_test.py',
  'harnesses/claude/harness/bro/claude/usage_publisher_test.py',
  'bro/monitor/monitor_test.py',
  'bro/monitor/health_test.py',
  'bro/monitor/trail_pointer_test.py',
  'harnesses/claude/harness/bro/claude/statusline_test.py',
  'ride/ride/dive_in_test.py',
  'bro/extra/github/api_test.py',
  'bro/extra/github/app_test.py',
  'bro/extra/github/pulls_test.py',
  'dev/bro/extra/github/poll_pr_test.py',
  'dev/bro/extra/github/pr_state_test.py',
  'dev/bro/extra/github/trust_test.py',
  'dev/bro/dev/markdown_policy_test.py',
  'dev/bro/workflow/co_author_test.py',
  'dev/bro/workflow/commit_footer_test.py',
  'dev/bro/workflow/default_branch_test.py',
  'dev/bro/workflow/fold_branch_test.py',
  'dev/bro/workflow/land_pr_test.py',
  'dev/bro/workflow/base_ref_test.py',
  'dev/bro/workflow/check_head_test.py',
  'dev/bro/workflow/land_push_test.py',
  'bro/runtime/mcp_server_test.py',
  'bro/prompts/prompts_test.py',
  'ride/ride/workspace/clones_test.py',
  'bro/setup/docker_smoke_test_test.py',
  'bro/setup/install_awscli_test.py',
  'bro/setup/prelude_test.py',
  'bro/llm/usage_test.py',
  'bro/llm/records_test.py',
  'bro/llm/wires_test.py',
  'bench/bro/bench/credentials_test.py',
  'bench/bro/bench/job_test.py',
  'bench/bro/bench/presets_test.py',
  'bench/bro/bench/run_test.py',
  'browser/bro/webview/worker_test.py',
  'browser/bro/webview/serve_test.py',
  'browser/bro/webview/capture_test.py',
  'browser/bro/webview/setup_test.py',
  'browser/bro/webview/cli_test.py',
  'browser/bro/webview/mcp_test.py',
  'browser/bros/browser/browser_test.py',
  'browser/bros/browser/references_test.py',
  'browser/bros/browser/mcp_test.py',
  'local/bro/local/run_tests_test.py',
  'local/bro/local/green_trees_test.py',
  'local/bro/local/gate_display_test.py',
  'local/bro/local/shell_policy_test.py',
  'local/bro/local/markdown_policy_test.py',
  'local/bro/local/setup_test.py',
  'local/bro/local/packaging_policy_test.py',
  'local/bro/local/environment_policy_test.py',
  'local/bro/local/import_policy_test.py',
  'local/bro/local/spell_policy_test.py',
  'local/bro/local/sleep_policy_test.py',
  'local/bro/local/credential_policy_test.py',
  'local/bro/local/provider_policy_test.py',
  'dev/bro/dev/affected_tests_test.py',
  'dev/bro/dev/packaging_policy_test.py',
  'dev/bro/dev/distribution_test.py',
  'dev/bro/dev/sync_scripts_test.py',
  'local/bros/bro_dev/bro_dev_test.py',
  'dev/bro/dev/git_golc_test.py',
  'dev/bro/dev/usage_report_test.py',
  'dev/bro/dev/install_test.py',
  'dev/bro/dev/shell_policy_test.py',
  'dev/bro/dev/sleep_policy_test.py',
  'dev/bro/dev/sharding_test.py',
]
# outside both rosters above: they drive the host docker daemon, which the
# suite's in-container leg has none of
DOCKER_PYTEST_FILES = [
  'ride/ride/workspace/launch_smoke_test.py',
  'ride/ride/runtime_bundle_smoke_test.py',
]
BROKER_E2E_PYTEST_FILE = 'ride/ride/e2e_test.py'
WEBVIEW_E2E_PYTEST_FILES = ['browser/bro/webview/e2e_test.py']
# each run from its project's own environment, the only one that can import it
PROJECTS = [
  Project(
    stage='benchmark',
    directory=BENCHMARK,
    pytest_files=[
      'bro/benchmark/bundle_test.py',
      'bro/benchmark/cli_test.py',
      'bro/benchmark/harbor_agent_test.py',
      'bro/benchmark/harbor_environment_test.py',
      'bro/benchmark/import_trails_test.py',
      'bro/benchmark/job_test.py',
      'bro/benchmark/presets_test.py',
      'bro/benchmark/publication_test.py',
      'bro/benchmark/query_test.py',
      'bro/benchmark/retention_test.py',
      'bro/benchmark/trajectory_test.py',
    ],
  ),
  Project(stage='cdk', directory=OOPS_CDK, pytest_files=['bro/oops/cdk/stacks_test.py']),
]
# run by hand from the benchmark project, never by a stage: two of them spend real
# tokens
BENCHMARK_E2E_PYTEST_FILES = [
  'bro/benchmark/benchmark_job_e2e_test.py',
  'bro/benchmark/bundle_e2e_test.py',
  'bro/benchmark/harbor_e2e_test.py',
]
# live-LLM behavior probes: each runs a real bro against the configured provider
# and spends real tokens, so the stage naming them runs only when asked for
LLM_PYTEST_FILES = [
  'harnesses/native/harness/bro/native/model_inputs_llm_test.py',
  'bro/spells_llm_test.py',
  'browser/bros/browser/reader_llm_test.py',
  'dev/bros/dev/commit_llm_test.py',
  'harnesses/native/harness/bro/native/openai_llm_test.py',
  'llms/deepseek/bro/deepseek/deepseek_llm_test.py',
  'harnesses/claude/harness/bro/claude/input_channels_llm_test.py',
  'harnesses/claude/harness/bro/claude/interrupt_llm_test.py',
  'harnesses/claude/harness/bro/claude/session_end_llm_test.py',
  'harnesses/claude/harness/bro/claude/mcp_timeout_llm_test.py',
  'harnesses/claude/harness/bro/claude/summon_timeout_llm_test.py',
  'harnesses/claude/harness/bro/claude/project_dir_llm_test.py',
  'harnesses/claude/harness/bro/claude/shell_prefix_llm_test.py',
  'harnesses/claude/harness/bro/claude/watch_waiter_llm_test.py',
  'harnesses/claude/harness/bro/claude/watch_turn_llm_test.py',
  'harnesses/claude/harness/bro/claude/claude_plugin_llm_test.py',
  'harnesses/claude/harness/bro/claude/native_tools_llm_test.py',
  'harnesses/claude/harness/bro/claude/command_gate_llm_test.py',
  'harnesses/claude/harness/bro/claude/refused_configuration_llm_test.py',
  'harnesses/claude/harness/bro/claude/read_gate_llm_test.py',
  'harnesses/claude/harness/bro/claude/remote_flags_llm_test.py',
  'harnesses/claude/harness/bro/claude/silent_turn_reminder_llm_test.py',
  'harnesses/claude/harness/bro/claude/permission_mode_llm_test.py',
  'harnesses/claude/harness/bro/claude/resume_llm_test.py',
  'harnesses/claude/harness/bro/claude/restore_llm_test.py',
]
# conformance probes: each launches real sessions on every installed harness under
# every supported recipe (`conformance_test_helper.RECIPES`), so its stage, like
# the llm one, runs only when asked for
CONFORMANCE_PYTEST_FILES = [
  'local/bro/local/session_activity_conformance_test.py',
  'local/bro/local/watch_wait_conformance_test.py',
  'local/bro/local/files_conformance_test.py',
  'local/bro/local/summoned_answer_conformance_test.py',
]


SANDBOX_PYTEST_FILES = [
  'local/bro/local/files_sandbox_test.py',
  'local/bro/local/file_bench_sandbox_test.py',
  'bro/files/confinement_sandbox_test.py',
  'bro/files/runner_sandbox_test.py',
  'bro/files/operations_sandbox_test.py',
  'filetypes/bro/pdf/provider_sandbox_test.py',
  'filetypes/bro/pdf/hostile_corpus_sandbox_test.py',
]


POSTGRES_PYTEST_FILES = [
  'bro/trails/server/pattern_agreement_test.py',
  'bro/trails/server/postgres_test.py',
  'bro/trails/server/standalone_test.py',
  'bro/trails/server/transition_test.py',
  'oops/bro/oops/trails_deployment_postgres_test.py',
]


def _rosters() -> list[tuple[str, Sequence[str]]]:
  """every roster, with the directory its paths are relative to."""
  return [
    ('.', PYTEST_FILES),
    ('.', DOCKER_PYTEST_FILES),
    ('.', [BROKER_E2E_PYTEST_FILE]),
    ('.', WEBVIEW_E2E_PYTEST_FILES),
    ('.', LLM_PYTEST_FILES),
    ('.', CONFORMANCE_PYTEST_FILES),
    ('.', SANDBOX_PYTEST_FILES),
    ('.', POSTGRES_PYTEST_FILES),
    *((project.directory, project.pytest_files) for project in PROJECTS),
    (BENCHMARK, BENCHMARK_E2E_PYTEST_FILES),
  ]


def roster_problems() -> list[str]:
  """how the rosters fall short of naming every test module of the checkout
  exactly once. pytest under xdist reports a missing path as no tests at all,
  so an entry naming no file costs its whole run."""
  counts: dict[str, int] = {}
  for root, roster in _rosters():
    for path in roster:
      checkout_path = (Path(root) / path).as_posix()
      counts[checkout_path] = counts.get(checkout_path, 0) + 1
  listing = subprocess.run(
    ('git', 'ls-files', '--cached', '--others', '--exclude-standard', '*_test.py'),
    cwd=DIR,
    capture_output=True,
    text=True,
    check=True,
  ).stdout
  modules = {path for path in listing.splitlines() if (DIR / path).is_file()}
  problems = [f'{path} is in a roster but is no file' for path in counts if path not in modules]
  problems += [f'{path} is in {count} rosters' for path, count in counts.items() if count > 1]
  problems += [f'{path} is in no roster' for path in modules if path not in counts]
  return sorted(problems)


DEFAULT_BASE = 'origin/master'

_display: Optional[gate_display.Display] = None


@contextlib.contextmanager
def _displayed(display: gate_display.Display) -> Iterator[None]:
  global _display
  _display = display
  try:
    yield
  finally:
    _display = None


def _shown() -> gate_display.Display:
  assert _display is not None, 'the gate runs under a display'
  return _display


def step(text: str) -> None:
  """announce the command a stage is about to run."""
  _shown().step(text)


def _color_environment(color: bool) -> dict[str, str]:
  """the environment a command reads the display's color decision from,
  in place of the terminal test its pipe fails."""
  environment = {
    name: value for name, value in os.environ.items() if name not in ('FORCE_COLOR', 'NO_COLOR')
  }
  environment['FORCE_COLOR' if color else 'NO_COLOR'] = '1'
  return environment


def run(*args: str, extra_env: Optional[dict[str, str]] = None, cwd: Optional[Path] = None) -> None:
  """run one command, handing each output line to the display and keeping them all for its failure."""
  display = _shown()
  env = {**_color_environment(display.color), **(extra_env or {})}
  lines: list[str] = []
  with subprocess.Popen(
    args,
    cwd=DIR if cwd is None else cwd,
    env=env,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
  ) as process:
    assert process.stdout is not None
    for line in process.stdout:
      lines.append(line)
      display.line(line)
  if process.returncode:
    raise subprocess.CalledProcessError(process.returncode, args, output=''.join(lines))


def node_env() -> dict[str, str]:
  return {'NODE_OPTIONS': '--max-old-space-size=4096'}


def pytest_command(python: str) -> tuple[str, ...]:
  return (python, '-m', 'pytest', '-q')


def lint_scope(distributions: Sequence[Distribution]) -> str:
  scope = (
    'every distribution'
    if len(distributions) == len(DISTRIBUTIONS)
    else f'{len(distributions)} of {len(DISTRIBUTIONS)} distributions'
  )
  return f'sync-scripts and deptry over {scope}, ruff check, ruff format, shellcheck'


def lint_stage(distributions: Sequence[Distribution] = DISTRIBUTIONS) -> None:
  for distribution in distributions:
    directory = DIR / distribution.directory
    step(f'sync-scripts and deptry in {directory}')
    run(sys.executable, '-m', 'bro.dev.sync_scripts', '--check', '--project', str(directory))
    deptry_args = [sys.executable, '-m', 'deptry', '.']
    if not _shown().color:
      # deptry reads neither NO_COLOR nor the pipe
      deptry_args.append('--no-ansi')
    for pattern in distribution.deptry_exclude:
      deptry_args += ['-ee', pattern]
    for module in distribution.deptry_known_first_party:
      deptry_args += ['-kf', module]
    run(*deptry_args, cwd=directory)
  step('ruff check')
  run(sys.executable, '-m', 'ruff', 'check', '.')
  step('ruff format --check')
  run(sys.executable, '-m', 'ruff', 'format', '--check', '.')
  step('shellcheck over the shell scripts')
  # shellcheck reads the pipe but not FORCE_COLOR
  colored = ('--color=always',) if _shown().color else ()
  run(str(Path(sys.executable).parent / 'shellcheck'), *colored, *shell_files(DIR))


def types_stage() -> None:
  step('pyright')
  run(sys.executable, '-m', 'pyright', extra_env=node_env())


def unit_scope(roster: Sequence[str]) -> str:
  scope = (
    'the whole roster'
    if len(roster) == len(PYTEST_FILES)
    else f'{len(roster)} of {len(PYTEST_FILES)} modules'
  )
  return f'pytest over {scope}'


def unit_stage(roster: Sequence[str] = PYTEST_FILES) -> None:
  if len(roster) > 0:
    step(f'pytest, {len(roster)} modules in the worker pool')
    run(*pytest_command(sys.executable), '-n', 'auto', *roster)


@dataclass(frozen=True)
class Selection:
  """the gate work a change can reach: what each narrowed stage runs, and what is dropped whole."""

  unit: Sequence[str]
  sandbox: Sequence[str]
  distributions: Sequence[Distribution]
  dropped: frozenset[str]


def touched_distributions(changed: Sequence[str]) -> list[Distribution]:
  """the distributions whose own files a change lands in.

  Distribution directories nest, and both `sync-scripts` and deptry stop at a
  nested project's root, so the innermost directory holding a path covers it.
  """

  def covering(path: str) -> str:
    directories = [
      distribution.directory
      for distribution in DISTRIBUTIONS
      if distribution.directory == '.' or path.startswith(f'{distribution.directory}/')
    ]
    return max(directories, key=len)

  covered = {covering(path) for path in changed}
  return [distribution for distribution in DISTRIBUTIONS if distribution.directory in covered]


def select(base: str) -> Selection:
  """the work a change against `base` can reach, stage by stage."""
  source_roots = distribution_roots(DIR, [project.directory for project in PROJECTS])
  changed = changed_paths(DIR, base)
  log.info('%d paths changed against %s', len(changed), base)
  seeds = {name for path in changed if (name := module_name(source_roots, DIR / path)) is not None}
  hit = reachable(import_graph(DIR, source_roots), seeds)

  def project_reached(project: Project) -> bool:
    return (
      not hit.isdisjoint(module_names(DIR / project.directory, source_roots).values())
      or any(path.startswith(f'{project.directory}/') for path in changed)
      # the stage's `uv sync --locked` reads the metadata of every project the
      # project installs from a path source, so a change to any of them can
      # leave the lock committed beside it stale
      or any(path.endswith('pyproject.toml') for path in changed)
    )

  def reached(test: str) -> bool:
    return (
      not (DIR / f'{test.removesuffix("_test.py")}.py').exists()
      or module_name(source_roots, DIR / test) in hit
    )

  sandbox = (
    SANDBOX_PYTEST_FILES
    if any(
      path.startswith(('bro/files/', 'filetypes/'))
      or path in ('local/bro/local/run_tests.py', '.github/workflows/tests.yml')
      for path in changed
    )
    else [test for test in SANDBOX_PYTEST_FILES if module_name(source_roots, DIR / test) in hit]
  )
  return Selection(
    unit=[test for test in PYTEST_FILES if reached(test)],
    sandbox=sandbox,
    distributions=touched_distributions(changed),
    dropped=frozenset(
      [project.stage for project in PROJECTS if not project_reached(project)]
      + ([] if sandbox else ['sandbox'])
    ),
  )


def project_stage(project: Project) -> None:
  directory = DIR / project.directory
  environment = directory / '.venv'
  # naming the environment uv is about to sync keeps it from reporting the
  # workspace venv this gate runs from as one it is ignoring
  in_environment = {'VIRTUAL_ENV': str(environment)}
  step(f'uv sync into {environment}')
  run('uv', 'sync', '-q', '--locked', '--all-groups', cwd=directory, extra_env=in_environment)
  python = str(environment / 'bin' / 'python')
  step('pyright')
  run(python, '-m', 'pyright', cwd=directory, extra_env={**in_environment, **node_env()})
  step('pytest')
  run(*pytest_command(python), *project.pytest_files, cwd=directory, extra_env=in_environment)


def docker_stage() -> None:
  step('the trails-server image')
  run(str(DIR / 'oops' / 'trails' / 'server' / 'verify_image.sh'))
  step('the container entrypoint smoke')
  run(str(DIR / 'ride' / 'ride' / 'setup' / 'container' / 'test_smoke.sh'))
  step('pytest against the host docker daemon')
  run(*pytest_command(sys.executable), *DOCKER_PYTEST_FILES)


def broker_e2e_stage(shard: Optional[Shard] = None) -> None:
  step('pytest' if shard is None else f'pytest, shard {shard}')
  dealt = () if shard is None else (f'--shard={shard}',)
  run(*pytest_command(sys.executable), BROKER_E2E_PYTEST_FILE, *dealt)


def webview_e2e_stage() -> None:
  step('pytest')
  run(*pytest_command(sys.executable), *WEBVIEW_E2E_PYTEST_FILES)


class StageUnavailable(Exception):
  pass


def sandbox_unavailable() -> Optional[str]:
  command = (
    sys.executable,
    '-c',
    """
import os, sys
from bro.files import confinement
try:
  limits = confinement.SandboxLimits()
  confinement.arm_parent_death(os.getppid(), limits)
  confinement.apply(limits)
except RuntimeError as error:
  print(error)
  sys.exit(77)
os._exit(0)
""",
  )
  process = subprocess.run(command, capture_output=True, text=True, timeout=10)
  if process.returncode == 77:
    return process.stdout.strip()
  process.check_returncode()
  return None


def sandbox_scope(roster: Sequence[str]) -> str:
  scope = (
    'the whole confinement roster'
    if len(roster) == len(SANDBOX_PYTEST_FILES)
    else f'{len(roster)} of {len(SANDBOX_PYTEST_FILES)} confinement modules'
  )
  return f'pytest over {scope}'


def sandbox_stage(roster: Sequence[str] = SANDBOX_PYTEST_FILES) -> None:
  step('probe kernel confinement')
  reason = sandbox_unavailable()
  if reason is not None:
    if 'GITHUB_ACTIONS' in os.environ:
      raise subprocess.CalledProcessError(1, ('sandbox-probe',), output=reason + '\n')
    raise StageUnavailable(reason)
  step(f'pytest, {len(roster)} confinement modules in the worker pool')
  run(*pytest_command(sys.executable), '-n', 'auto', *roster)


def postgres_stage() -> None:
  step('probe PostgreSQL startup')
  command = (sys.executable, '-m', 'bro.trails.server.postgres_test_helper')
  process = subprocess.run(command, capture_output=True, text=True, cwd=DIR)
  if process.returncode == 77 and 'GITHUB_ACTIONS' not in os.environ:
    raise StageUnavailable(process.stderr.strip())
  if process.returncode:
    raise subprocess.CalledProcessError(process.returncode, command, output=process.stderr)
  step('pytest over the PostgreSQL roster')
  run(*pytest_command(sys.executable), '-n', '2', *POSTGRES_PYTEST_FILES)


def llm_stage() -> None:
  step('pytest')
  run(*pytest_command(sys.executable), *LLM_PYTEST_FILES)


def conformance_stage() -> None:
  step('pytest')
  run(*pytest_command(sys.executable), *CONFORMANCE_PYTEST_FILES)


# the work of a stage that runs everything it covers, which spans any narrowed share of it
WHOLE = 'whole'


def work_digest(members: Sequence[str]) -> str:
  """a short name for a narrowed stage's share of its work."""
  return hashlib.sha256('\n'.join(sorted(members)).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Stage:
  name: str
  run: Callable[[], None]
  scope: str
  host_only: bool = False
  ci_only: bool = False
  opt_in: bool = False
  work: str = WHOLE


STAGES = [
  Stage('lint', lint_stage, lint_scope(DISTRIBUTIONS)),
  Stage('types', types_stage, 'pyright'),
  Stage('unit', unit_stage, unit_scope(PYTEST_FILES)),
  Stage('sandbox', sandbox_stage, sandbox_scope(SANDBOX_PYTEST_FILES)),
  Stage('postgres', postgres_stage, 'pytest over the PostgreSQL roster'),
  *(
    Stage(
      project.stage,
      functools.partial(project_stage, project),
      f'uv sync, pyright, pytest in {project.directory}/.venv',
    )
    for project in PROJECTS
  ),
  Stage(
    'docker',
    docker_stage,
    'the container entrypoint smoke, pytest against the host docker daemon',
    host_only=True,
    ci_only=True,
  ),
  Stage(
    'broker_e2e',
    broker_e2e_stage,
    'pytest over the broker-supervised container launch seam',
    host_only=True,
    ci_only=True,
  ),
  Stage(
    'webview_e2e',
    webview_e2e_stage,
    'pytest over the browser worker route',
    host_only=True,
    ci_only=True,
  ),
  Stage('llm', llm_stage, 'pytest over the live-LLM behavior probes', opt_in=True),
  Stage(
    'conformance',
    conformance_stage,
    'pytest over the harness × recipe conformance probes',
    opt_in=True,
  ),
]


def narrow(stage: Stage, selected: Selection) -> Stage:
  """the stage over the selection's share of its work."""
  if stage.name == 'lint':
    directories = [distribution.directory for distribution in selected.distributions]
    return replace(
      stage,
      run=functools.partial(lint_stage, selected.distributions),
      scope=lint_scope(selected.distributions),
      work=WHOLE if len(directories) == len(DISTRIBUTIONS) else work_digest(directories),
    )
  if stage.name == 'unit':
    return replace(
      stage,
      run=functools.partial(unit_stage, selected.unit),
      scope=unit_scope(selected.unit),
      work=WHOLE if len(selected.unit) == len(PYTEST_FILES) else work_digest(selected.unit),
    )
  if stage.name == 'sandbox':
    return replace(
      stage,
      run=functools.partial(sandbox_stage, selected.sandbox),
      scope=sandbox_scope(selected.sandbox),
      work=(
        WHOLE
        if len(selected.sandbox) == len(SANDBOX_PYTEST_FILES)
        else work_digest(selected.sandbox)
      ),
    )
  return stage


def main(argv: list[str]) -> Optional[int]:
  names = [stage.name for stage in STAGES]
  ci_only = [stage.name for stage in STAGES if stage.ci_only]
  parser = Parser(description='run the repository test gate')
  parser.add_argument(
    '--only',
    action='append',
    choices=names,
    metavar='STAGE',
    help=f'run only the named stage, repeatable ({", ".join(names)})',
  )
  parser.add_argument(
    '--skip',
    action='append',
    choices=names,
    metavar='STAGE',
    help='skip the named stage, repeatable',
  )
  parser.add_argument(
    '--changed',
    action='store_true',
    help=f'narrow the gate to the work the diff can reach, leaving {", ".join(ci_only)} to CI',
  )
  parser.add_argument('--base', help=f'the ref --changed diffs against (default: {DEFAULT_BASE})')
  parser.add_argument(
    '--rerun',
    action='store_true',
    help='run a stage even where it already passed on this tree',
  )
  parser.add_argument(
    '--shard',
    metavar='K/N',
    help='run the K-th of N shards of the broker_e2e stage; pass --only broker_e2e alone',
  )
  parser.add_argument(
    '--color',
    default='auto',
    choices=['auto', 'always', 'never'],
    help='color output (default: auto = on if stderr is a TTY and NO_COLOR is unset)',
  )
  parser.add_exclusive_groups(['only'], ['skip'])
  args = parser.parse(argv)
  only = args['only']
  skip = args['skip'] if args['skip'] is not None else []
  if args['base'] is not None and not args['changed']:
    parser.error('--base names the ref --changed diffs against; pass --changed too')
  if args['changed']:
    for name in only or []:
      if name in ci_only:
        parser.error(f'--changed leaves the {name} stage to CI; run it without --changed')
  problems = roster_problems()
  if len(problems) > 0:
    raise SystemExit(
      '\n'.join(
        ('the rosters must name every test module once:', *(f'  {problem}' for problem in problems))
      )
    )
  shard: Optional[Shard] = None
  if args['shard'] is not None:
    if only != ['broker_e2e']:
      parser.error('--shard deals the broker_e2e stage; pass --only broker_e2e alone')
    try:
      shard = parse_shard(args['shard'])
    except ValueError as error:
      parser.error(str(error))
  stages = STAGES
  dropped: dict[str, str] = {}
  if args['changed']:
    selected = select(args['base'] or DEFAULT_BASE)
    stages = [narrow(stage, selected) for stage in STAGES]
    dropped = {
      **dict.fromkeys(selected.dropped, '--changed: the diff reaches nothing it runs'),
      **dict.fromkeys(ci_only, '--changed leaves it to CI'),
    }
  if shard is not None:
    stages = [
      replace(stage, run=functools.partial(broker_e2e_stage, shard), work=f'shard {shard}')
      if stage.name == 'broker_e2e'
      else stage
      for stage in stages
    ]
  in_container = Path('/.dockerenv').is_file()
  tree = green_trees.clean_tree(DIR)
  green = green_trees.passed(DIR, tree) if tree is not None and not args['rerun'] else frozenset()
  display = gate_display.choose(
    sys.stderr, color=should_color(args['color'], sys.stderr), verbose=log.verbose_enabled()
  )

  verdicts: list[tuple[str, str]] = []
  failures: list[tuple[str, str, subprocess.CalledProcessError]] = []
  with display.running(), _displayed(display):
    for stage in stages:
      if only is not None and stage.name not in only:
        continue
      if stage.opt_in and only is None:
        display.skipped(stage.name, f'opt-in; run it with --only {stage.name}')
        continue
      if stage.name in skip:
        display.skipped(stage.name, '--skip')
        continue
      # unlike --skip, this narrowing is the gate's own deduction, so it owes a
      # verdict rather than going missing from the closing line
      if stage.name in dropped:
        display.skipped(stage.name, dropped[stage.name])
        verdicts.append((stage.name, 'skipped'))
        continue
      if stage.host_only and in_container:
        if only is not None:
          parser.error(f'the {stage.name} stage drives the host docker daemon; run it on the host')
        display.skipped(stage.name, 'inside container; run on host')
        continue
      if (stage.name, WHOLE) in green or (stage.name, stage.work) in green:
        display.skipped(stage.name, 'passed on this tree already; --rerun runs it again')
        verdicts.append((stage.name, 'ok'))
        continue
      display.stage_started(stage.name, stage.scope)
      started = time.monotonic()
      try:
        stage.run()
        verdict = 'ok'
      except StageUnavailable as error:
        display.skipped(stage.name, str(error))
        verdict = 'skipped'
      except subprocess.CalledProcessError as error:
        failed_step = display.step_text
        assert failed_step is not None, 'a command ran outside a step'
        failures.append((stage.name, failed_step, error))
        verdict = 'FAILED'
      display.stage_ended(verdict, time.monotonic() - started)
      verdicts.append((stage.name, verdict))
      # a stage that rewrote the worktree passed on a tree it no longer names
      if verdict == 'ok' and tree is not None and green_trees.clean_tree(DIR) == tree:
        green_trees.record(DIR, tree, stage.name, stage.work)

  for name, failed_step, error in failures:
    display.failure(name, failed_step, error)
  display.verdict(verdicts)
  return 1 if failures else None


if __name__ == '__main__':
  sys.exit(main(sys.argv))
