# Managed workspace machinery

`ride.workspace` is the containerization and workspace layer beneath every managed launch.
A workspace is `<runtime-base>/workspaces/<name>/`:
a globally named tree plus its recorded typed attachments, lock, exit record, resume record, and host log.

## Design

- **Harness-neutral.**
  Workspace modules know no Claude or native-harness policy.
  Launch surfaces supply commands, environment, mounts, and credential tiers as plain launch data.
  `ride.session.started_party_launch` prepares either isolation before supervision starts `do-ride`, which owns the per-session setup.
- **Isolation is recorded.**
  `workspace.json` fixes boxed or unboxed isolation at creation.
  Attachment behavior is reached through `ride.attachments`; the workspace model and container layer run no git operations.
  A detached unboxed workspace may record an externally owned tree.
- **Core contracts point downward.**
  Runtime paths, project configuration, and git helpers remain in `bro.workspace`;
  this package imports those contracts, `bro.base`, and the broker interfaces.
  The framework never imports `ride`.
- **Broker gate cost.**
  `spawn.py` and the dispatcher machinery are imported only after the `containers.broker_enabled` gate.
  The constants-only `bro.broker.environment` module may be imported before the gate;
  `BROKER_DISABLED` short-circuits before any broker machinery loads.
- **No re-export hub.**
  Consumers and package code import submodules directly.

## Components

- `build_context.py` — normalized runtime image contexts, with each installed harness contributing runtime instructions, build arguments and namespaced files
- `docker.py` — runtime image hashing, locked builds and pruning, plus lazy per-ride container-runtime resolution with the daemon mount preflight;
  broker-free launch descriptions, root-bounded bind validation, loopback-only published ports, container creation, scoped-store copy, member-exec preparation and checked in-container kills,
  attach suspension, Docker inspection, and the bridge gateway a container reaches its launcher through
- `image_locks.py` — the stable host-wide lock paths and process-lifetime reservation, build, and removal protocol shared by runtime and worker images
- `metadata.py` — strict `workspace.json` records, typed attachments, boxed/unboxed isolation, optional external-tree identity and read errors
- `model.py` — workspace factories, namespace/session locking, external-tree ownership, attachment preparation and start-directory selection, marked unreadable records in enumeration, inspection, clean-exit records, and isolation-specific teardown.
  `Workspace.create_locked` takes the namespace lock before the session lock and releases the namespace after publication, so callers may hold the session lock for their full lifetime without blocking other creations.
- `clones.py` — the repo type's clone creation, upstream retargeting, base checkout, and submodule initialization
- `containers.py` — boxed execution and attachment plus the broker availability gate
- `spawn.py` — boxed, unboxed-process, and member-exec broker spawner adapters, each selected by the launch that owns it.
  They add the mission id and talk environment, bound child output, provide container, process and record-checked exec signals, and share the party-member registry.
  The module owns a started unboxed child's lifetime workspace lock and throwaway-workspace or joined-member record teardown.
  It also owns a boxed member's local-trail adoption into the ride's host store, private-credential teardown, terminal ownership, and launcher-log redirection.
- `store.py` — scoped credential tiers, directory materialization, and container tar packing
- `launch_smoke_test.py` — host-only cold-image launch check, run by the gate's Docker stage
- `host_docker_test_helper.py` — the checkout to build from, a throwaway root the daemon can bind-mount, the host's daemon endpoint, and the host-only skips
  — what a test driving the real docker daemon needs from the host it runs on
