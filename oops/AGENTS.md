# bro-oops

`oops/` is the `bro-oops` uv workspace member.
It owns reusable deployment and operations machinery while account and service configuration stays with the consuming repository.
The root repository owns formatting, lint, typing, packaging policy, and the test gate.

## Components

- `bro/oops/assets.py` — validates and locates the shell assets shipped in the wheel
- `bro/oops/targets.py` — typed deploy-target declarations and the per-repository registry loader
- `bro/oops/mcp.py` — `infra` MCP operations over the repository's registered targets
- `bros/devoops/` — the operations persona and its target-driven deploy spell
- `bro/oops/config.py` — resolves the `infra` credential into typed deployment configuration and neutral defaults
- `bro/oops/wheel_staging.py` — resolves an image's framework declaration to the workspace distributions it stages
- `bro/oops/infra/deploy_lib.sh` — sourceable image-build, ECR, CodeBuild, wheel-staging, and CDK helpers
- `bro/oops/infra/monitor_ecs.sh` — ECS deployment-state monitor
- `bro/oops/infra/buildspec.yml` — consumer-configured CodeBuild image-build pattern
- `bro/oops/infra/server_base/` — local-only base image for Python services
- `trails/server/` — trails image, self-contained credential store with typed SSM annotations under `creds.json` `sources`, deployment, plan, bootstrap, local-run, and verification scripts
  `entries.json` declares the projectors, legacy formats, and wire decoders served by the image;
  staging builds their providers from this workspace or from the framework revision in a consumer's lock.
  `verify_image.sh` runs the image against a PostgreSQL container, records and projects both trail formats over `/v2`, and checks that a missing projector prevents startup.
  Run the image check on the host, through the `docker` gate stage.
- `image_build.sh` — the trails target used by the shared CodeBuild buildspec
- `deploy_targets.py` — this repository's trails-server operations declaration
- `cdk/` — the `bro-oops-cdk` project: the CDK stacks and this repository's CDK app, in an environment of their own (`cdk/AGENTS.md`)

Nothing this member ships imports the CDK, and it declares no CDK dependency:
the persona, the toolset, and the configuration run in every session's runtime, which must not carry it.

Build the member with `uv build --package bro-oops`.
Regenerate its console scripts and committed bridge with `sync-scripts --project oops`.
