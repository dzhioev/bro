# bro-oops

`bro-oops` is the consumer-neutral deployment and operations member of the bro workspace.
It packages reusable shell machinery without adding deployment dependencies to the core or development distributions.

## Shell assets

Install `bro-oops` in the repository that owns a deployment, then resolve the packaged asset directory at runtime:

```bash
source "$(bro-oops-dir)/deploy_lib.sh"
```

`deploy_lib.sh` accepts region, repository, CodeBuild project, and CDK-directory values from its caller.
The caller resolves those values from its infrastructure config before invoking the helpers.
`monitor_ecs.sh` follows the same boundary by taking region, cluster, and service as arguments.

The packaged `buildspec.yml` is a CodeBuild pattern for consumer repositories.
The project supplies a checkout-relative `IMAGE_BUILD_SCRIPT` environment variable;
the script can source `deploy_lib.sh` through `bro-oops-dir` after `uv sync` installs the member.
`trigger_image_build` passes each build its `TARGET`, image repository and region, and the uv pin to install, so a consumer's copy of the buildspec reads nothing from the framework checkout.

`prepare_image_build`, behind `build_image` and `build_and_push`, stages framework wheels into `build/bro-wheel/` for the image's Dockerfile to install.
Staging builds the current working tree when run from the bro framework checkout.
In any other checkout it builds the exact bro revision resolved by the consumer's `uv.lock`.
The wheels staged are `bro` plus what the optional `entries.json` beside the Dockerfile declares, in a JSON list of items of two forms:
an entry, `{"group": "bro.credentials", "name": "openai"}`, stages the workspace distribution registering it;
a distribution, `{"distribution": "bro-filetypes"}`, stages that distribution.
Each staged distribution brings the workspace distributions it depends on, and a missing or empty declaration stages `bro` alone.
The Dockerfile installs every staged wheel in one command, so each wheel's framework dependencies resolve from the staged set rather than from an index.

## Operations

The `devoops` persona mounts the `infra` toolset for plan, verify, restart, ECS status, and HTTP probe operations.
It adds brog task tools only when a `brog` credential resolves, so the same persona works with any contributed brog backend.
Its credential manifest is the union of the active target registry, the optional brog component, and the selected harness tools.

Each consuming repository points `[devoops].target-registry` in its root `.bro/config.toml` at a `module:attribute` holding a `TargetRegistry`.
The registry declares its credential requirements and lazily produces named `DeployTarget` values with repository-relative deploy, plan, and verification commands.
Each runs in the repository's own environment, through `uv run` from the repository root, so a command reaches the console scripts that environment installs, such as `bro-oops-dir`;
`infra::list_targets` reports each command as that shell line.
A plan reports what deploying the target would change in the live account, and its exit status carries the verdict:
a change it judges unsafe exits with `bro.oops.targets.PLAN_UNSAFE_EXIT_CODE`, and any other non-zero status means the plan never reached a verdict at all.
The deploy spell runs it before every deploy and stops on either, so a target's plan command is where the veto over a destructive change lives.
A target that declares none has no veto, and the spell stops for the same explicit authorization rather than deploying it unplanned.
Targets may also declare ECS coordinates, changed-path prefixes, and an HTTP probe.
Probe authentication is data on the probe:
a fixed header value or an SSM parameter-backed header can be selected without target-specific tool code.

This repository's registry is `oops.deploy_targets:registry`.
Its `trails-server` target resolves region, cluster, service, and URL from the `infra` credential and runs `oops/trails/server/deploy.sh`, `oops/trails/server/plan.sh`, and `oops/trails/server/verify.sh`.

## Deployment configuration

`bro.oops.config.resolve()` reads the `infra` credential and applies the package's consumer-neutral defaults.
Deployment-specific overrides live under the credential's `oops` object;
other top-level fields remain available to the consuming repository.
The typed configuration carries the region, delegated subdomain, platform stack and cluster names, ECR stack definitions, image-build source and names, and trails resource names.
Unknown fields inside `oops` fail resolution so a misspelled live-resource name cannot silently select a default.

The CDK stacks built from this configuration ship separately, as `bro-oops-cdk` (`cdk/README.md`).

## Trails service

The repository app is `cdk/deployment/app.py`, which synthesizes in the `bro-oops-cdk` project's own environment, and `trails/server/deploy.sh` deploys its stacks in dependency order.
A managed session running the trails rollout scripts needs `infra` granted at launch.
`trails/server/bootstrap.sh` creates the runtime token parameter.
`verify_image.sh` smoke-tests the dual-store image, and `verify.sh` waits for the ECS rollout before probing health and an authenticated `/v2` read.
`plan.sh` diffs the stack roster `deployment_config.sh` declares
— the one `deploy.sh` rolls, in the two groups the image build sits between.
`cdk_diff` reports an unsafe plan for a resource the deploy would replace, destroy or orphan,
and for a resource loop the CLI renders without stating any impact.
An ECS task definition's replacement is the exception:
it is how every container or image change rolls out, so it passes.
It asks for the verdict CloudFormation itself gives, so a plan creates and deletes a change set on each stack through the deploy role rather than only reading the account.
The CLI's rendered text puts a logical id and an impact in the same field, so a resource named for one reads as carrying it and the scan errs toward reporting unsafe.
The image uses the shared `bro-server-base`, and `image_build.sh` stages the framework wheels through `deploy_lib.sh` before pushing both commit and latest tags.
Its baked `trails/server/creds.json` is a self-contained store config whose `sources` map annotates the `trails` and `trails_tokens` SSM names;
the image therefore ships the store shape beside the framework version that reads it (`bro/reference/ride.md`, "Session permissions and credentials").

The hosted deployment is one way to run the store.
See [Running your own PostgreSQL store](../bro/trails/AGENTS.md#running-your-own-postgresql-store) for an alternative that does not need AWS.
To exercise the dual-store configuration locally, set `TRAILS_POSTGRES_DSN` to a disposable database's libpq DSN and run `uv run -q oops/trails/server/run_local.sh --host 127.0.0.1`.
The script provisions the transition tables and keeps the local legacy store in a temporary directory;
use a fresh database for a fresh cutover.

## Development

The root repository owns formatting, lint, typing, packaging policy, and the test gate.
Build this member with `uv build --package bro-oops`;
regenerate its scripts and committed `bro/oops/_entrypoints.py` with `sync-scripts --project oops`.
