# Design: one meaning per bro entry

Task: [#1186](https://github.com/dzhioev/bro/issues/1186).
This design revises the host configuration of [#1150](https://github.com/dzhioev/bro/issues/1150) (`design/1150-model-selection.md` on its kept branch):
it retires that design's foreign entries (its V3 to V6 and decision N6).

## 1. Goal, scope and constraints

Several installations on one host read the same host configuration, `~/.bro.json`.
Today the entry `homes.H.bros.B` has two meanings:
in an installation of home H it is B's entry for that installation,
and, when H is B's home, it also applies to B in every other installation that installs B.
A value written for one installation therefore reaches all the others and is checked against each of them.
A grant naming a bro, mission type, option or credential kind that another installation does not register refuses B's starts there,
and that installation cannot revoke the grant, since its own layers may name only what it registers.
This repository's roster for `lead` in `homes.bro.bros.lead` (`@bro-dev`, `@bro-eyebro`, `@devoops`) therefore disables `lead` in every installation without those bros.

Goals:

- every configuration key has one meaning, whatever the bro's home;
- every value has a layer that applies in one installation only;
- a value reaches an installation only through a layer written for that installation, or through a layer every installation explicitly shares.

In scope:
the host configuration schema, the layer stack, what a root reads and validates, the failure messages of configuration layers, the reference documentation, and the constraints on moving the host to the new schema.

Out of scope:

- `defaults` keeps its keys and its full validation, beyond gaining `bros` (§3);
- home-qualified bro names, which [#1193](https://github.com/dzhioev/bro/issues/1193) adds;
- home settings keep their keys and take no bro entries;
- `user` and `operator` are unchanged.

Constraint:
backward compatibility is not a design constraint,
but installations of other homes read the same file, possibly with an older framework (§8).

## 2. Concepts

- **Installation**, **home**, **home settings** and **the installation's home** — as `bro/reference/ride.md` ("Home settings") defines them.
  I always names the home in the installation's `bro-installation-home` marker.
- **Registered** — a bro is registered in an installation when one of the installation's distributions declares it in a `bro.bros.<home>` entry-point group;
  mission types, options and credential kinds are registered by the installation's distributions the same way.
- **Layer** — one object of configuration in the schema of §3.
  A layer's **name** is its path in `~/.bro.json`, or `<home> home settings` for a home's packaged settings.
- **Bro entry** — a layer that applies to one bro.
  It comes in two kinds:
  - the **shared bro entry** `defaults.bros.B`, which applies to B in every installation that registers B;
  - the **installation bro entry** `homes.I.bros.B`, which applies to B only in installations of home I.
- **Shared layer** — a layer every installation reads:
  `defaults` and the shared bro entries.
- **Installation layer** — a layer only installations of one home read:
  I's home settings, `homes.I` and its installation bro entries.

A bro's home, the `<home>` of the group that registers it, plays no part in configuration.

## 3. Schema

- **S1.** `defaults` takes a `bros` key:
  an object from bro name to shared bro entry.
- **S2.** A shared bro entry takes the same keys as an installation bro entry.
- **S3.** A key of `bros` is a bro name;
  #1193 extends it to home-qualified names, as it does every other surface that takes a bro name.

| key | home settings | `defaults` | `defaults.bros.B` | `homes.I` | `homes.I.bros.B` |
|---|---|---|---|---|---|
| `default-bro` | yes | — | — | yes | — |
| `harness`, `summon-harness`, `summon-depth`, `llm`, `grant`, `revoke`, `limit` | yes | yes | yes | yes | yes |
| `creds` | — | — | yes | yes | yes |
| `bros` | — | yes | — | yes | — |

## 4. Layer stack

For a bro B launched from an installation of home I, least specific first:

1. I's home settings;
2. `defaults`;
3. `homes.I`;
4. `defaults.bros.B`;
5. `homes.I.bros.B`.

The combining rules are today's (`bro/reference/ride.md`, "Home settings"):
a scalar key takes the last value;
`llm` takes the last recipe per harness;
`creds` takes the last pick per kind, over the store's defaults;
authority folds each layer's caps and then its grants, in stack order;
an absent layer contributes nothing;
a summon resolves the child's stack.
For `summon-depth`, layers 1 to 3 set a root's allowance and the bro entries, layers 4 and 5, set the bro's cap, the last one setting it winning.

- **T1.** An installation never reads another home's `homes.H` section, its bro entries included.

## 5. Reading and validation

At a root's start the reading takes:

- the installation's marker and its home settings;
- from `~/.bro.json`:
  the top level, `defaults` with its `bros` object, the shared bro entry of every bro the installation registers, `homes.I` with every installation bro entry in it, `user` and `operator`.

- **V1.** Every layer the reading takes is validated in full, as the installation's own layers are today:
  an unknown key or a value of the wrong shape is refused;
  every bro, mission type, option and credential kind a value names must be registered;
  a recipe under an installed harness binds in full, and one under a harness the installation lacks is checked by its grammar alone.
  A value is validated even where a later layer shadows it.
- **V2.** An installation bro entry for a bro the installation does not register is refused, since `homes.I.bros.B` is written for I.
  A shared bro entry for such a bro is neither read nor checked.
  The `bros` object and its keys belong to `defaults`, so every installation checks their shape.
- **V3.** A failure refuses every launch from the installation, naming the layer and the key.

A shared layer therefore holds only what every installation reading it supports.
Whatever only some installations support belongs in their installation layers,
so V1 never leaves a value without a layer it can live in.

## 6. Failure messages

- **M1.** A failure is one line, `~/.bro.json: <layer>.<key>: <reason>`, naming once the key that holds the value:
  `grant`, `revoke`, `limit`, `creds`, `harness`, `summon-harness`, `llm.<harness>` or `default-bro`.
  No layer's failure suggests overriding its value in another layer.
- **M2.** When a shared layer fails on what the installation supports
  — what it registers, which providers it has, which models they admit —
  the message adds where such a value belongs:
  - for `defaults`: `; defaults applies in every installation, so a value only some installations support belongs in their homes.<home>`;
  - for `defaults.bros.B`: `; defaults.bros.B applies wherever B is installed, so a value only some installations support belongs in their homes.<home>.bros.B`.

  A shape error, which every installation finds alike, carries no addition.

## 7. Examples

Two installations:
`bro` registers `lead`, `bro-dev`, `bro-eyebro`, `devoops`, `eyebro` and `browser`;
`acme` registers `lead` and `browser`, and none of `bro-dev`, `bro-eyebro`, `devoops` and `eyebro`.

```json
{
  "defaults": {
    "harness": "claude",
    "bros": {
      "browser": {"creds": ["cookies+assistant"]},
      "eyebro": {"summon-depth": 0}
    }
  },
  "homes": {
    "bro": {
      "bros": {
        "lead": {"grant": ["@bro-dev", "@bro-eyebro", "@devoops"]},
        "eyebro": {"summon-depth": 1}
      }
    },
    "acme": {"bros": {"browser": {"creds": ["cookies+acme"]}}}
  }
}
```

- `lead` from `bro`:
  its stack ends with `homes.bro.bros.lead`, so it holds the roster;
  all three names are registered, so V1 passes.
- `lead` from `acme`:
  `homes.bro` is never read (T1), and neither `defaults.bros.lead` nor `homes.acme.bros.lead` exists,
  so `lead` starts without the roster.
- `browser`'s cookies pick:
  from `bro` it is `assistant`, from `defaults.bros.browser`;
  from `acme` it is `acme`, since `homes.acme.bros.browser` comes later in the stack.
- `eyebro`'s cap:
  from `bro` it is 1, since `homes.bro.bros.eyebro` comes after `defaults.bros.eyebro`;
  from an installation of any other home that registers `eyebro` it is 0;
  `acme` does not register `eyebro`, so it does not read the entry (V2).
- A refused shared value:
  with the roster moved into `defaults.bros.lead`, `acme`, which registers `lead`, validates the entry and refuses every launch with

  ```
  ~/.bro.json: defaults.bros.lead.grant: bro target 'bro-dev' is not installed; defaults.bros.lead applies wherever lead is installed, so a value only some installations support belongs in their homes.<home>.bros.lead
  ```

- A shadowed value is still validated:
  when `defaults.bros.lead.llm.bro` names a `deepseek` recipe and `acme` has the `bro` harness but no `deepseek` provider,
  `acme` refuses every launch, even with another recipe in `homes.acme.bros.lead.llm.bro` (V1).

## 8. Moving the host

- **C1.** A file that validates today stays valid:
  every `homes.H.bros.B` already validates in installations of H.
  Its meaning narrows, and nothing reports it:
  `homes.H.bros.B` no longer reaches installations of other homes.
- **C2.** A reader from before this design refuses `defaults.bros` with `~/.bro.json: defaults: unknown key(s): bros`, refusing every launch from its installation,
  and it keeps applying `homes.H.bros.B` to B in installations of other homes.
- **C3.** A value that must keep reaching another installation goes into that installation's `homes.I.bros.B`, which both readers accept;
  `defaults.bros` is written only once every installation reading the file runs this design.

## 9. Implementation mapping

- `bro/base/host_config.py`:
  `parse` takes the installation's registered bro names in place of `bro_homes`, and reads their entries under `defaults.bros` with a bro entry's keys;
  the loop that reads foreign entries goes;
  `defaults` takes a home entry's shape, one layer and its bro entries;
  `_read`, which serves commands outside sessions, passes no bro names and so reads no bro entries;
  the module docstring follows.
- `ride/ride/authority_reading.py`:
  `Policy.foreign`, `Installation.bro_homes` and the `bro_homes` parameter go;
  `bro_layers` yields `defaults.bros.B` and then `homes.I.bros.B`;
  `validate` validates the shared bro entries the reading took;
  `failure` drops its override hint and adds M2;
  `resolve` and `bind_policy` wrap a failure once (M1).
- `ride/ride/authority_scope.py` needs no change:
  the authority fold and recipe resolution go through `Reading.layers`.
- Tests:
  the foreign-entry tests of `ride/ride/authority_scope_test.py` and `bro/base/host_config_test.py` give way to tests of §4 to §6.
- Documentation:
  `bro/reference/ride.md` ("Home settings": the stack and the validation paragraph; "Summon allowance": the cap's layers),
  `bro/reference/permissions.md` ("Readings, bases, and configuration": base layer 3 and the paragraph on foreign entries),
  `bro/setup/AGENTS.md` ("Host config": the schema, its example and the stack),
  `bro/base/AGENTS.md` (`parse`),
  `bro/reference/llm_providers.md` (step 3's sentence on foreign values),
  and `dev/bros/lead/spells/orchestrate.md` (where a phase bro's credential picks come from).

## 10. Decisions

| # | decision |
|---|---|
| E1 | `homes.H.bros.B` means B in installations of H only, whatever B's home; a separate shared bro entry, `defaults.bros.B`, carries what applies to B in every installation. This was chosen over keeping one entry and reading its references to what an installation lacks as meaning nothing there, which keeps a key with two meanings and leaves no way to say "this installation only". |
| E2 | Shared layers are validated in full, as `defaults` is today, so that typos stay caught; with an installation layer available for every key, validation never strands a value. |
| E3 | The shared bro entries live under `defaults`, mirroring `homes.I.bros` under `homes.I`, and take `creds`, since shared picks such as a browser's cookies are what they are for. |
| E4 | `defaults` keeps its full validation: unlike the foreign entry, anything it holds that some installation lacks has another layer to go to. |
| E5 | A shared bro entry is keyed by bro name; until #1193 qualifies names by home, bros of one name from two homes share it. |
