# Workers, environments and project files

An environment supplies reusable software: installed programs, skills, shared
extensions, a Dockerfile and component interfaces. A project supplies behaviour:
workflows, named agents, goals, Senates, swarms, role instructions and world rules.
The workspace is the existing directory those workers operate on. Saved run state
is separate from these authoring files.

## Layout and commands

```text
project/
  workflow.yaml
  subsystem.yaml
  workers/editor.json
  workers/review.json
  agents/editor/prompt.md
  worlds/search/world.json
  extensions/checks/index.mjs
env/development/
  Dockerfile
  component.dcomp
  workers.json
  programs/check.py
  skills/checking/SKILL.md
  extensions/shared.mjs
```

```sh
asys-environment init ./env/development
asys-workers add ./project agent editor
asys-workers add ./project goal repair
asys-workers add ./project senate review
asys-workers add ./project swarm explore
asys-workers list ./project
asys-workers describe ./project explore
asys-workers edit ./project explore
asys workflow check ./project/workflow.yaml --environment ./env/development
asys-run ./env/development ./project/workflow.yaml --input request.md --workspace ./workspace
asys-run ./env/development editor "Edit the assigned files" \
  --definitions ./project --workspace ./workspace
```

The generated worker definitions are starting points: configure prompts,
participants, models and evaluation before running. `asys-workers` creates no
environment. `asys-environment` initializes software packaging and program bindings.
`ENVIRONMENT/workers.json` holds command vectors for programs and Human handlers;
`PROJECT/workers/NAME.json` describes named agentic workers. Asys combines them
into a per-run dispatch map and rejects conflicting names. Built-in `simple` and
`goal` remain available when no project definition or program overrides them.

For workflows, the definitions package defaults to the root workflow directory;
for standalone workers, it defaults to the workspace. `--definitions DIRECTORY`
selects another package for execution, checking and resolution. Called workflows
use the same selected definitions package. Keep reusable role prompts short;
put sequencing, assignments and acceptance conditions in the workflow.

## Additional host mounts

Both named workers and workflows accept repeatable host bind mounts:

```sh
asys-run ./env/development ./project/workflow.yaml --workspace ./workspace \
  --mount ./references,/references,ro --mount ./cache,/cache,rw
```

The syntax is `SOURCE,TARGET,ro|rw`. Sources must already exist and resolve
relative to the launching shell's current directory. Targets are absolute
container paths. The mounts are available to the run's workers and workflow
engine; `rw` remains subject to the invoking host user's filesystem permissions.
Targets cannot overlap one another, ASYS's internal mounts, or dcomp's interface
paths. Commas in paths are unsupported by dcomp's bind argument syntax.

Resolved sources, targets and modes are saved in `run.json`. Resume and upgrade
restore those mounts; they do not accept new `--mount` arguments. Mount contents
remain live host files, and the sources must still exist when containers restart.

## Workflow extension requirements

Environment extensions provide shared tools. A YAML workflow can additionally
install local Pi extension packages for selected worker names:

```yaml
extensions:
  checks:
    source: ./extensions/checks
    entry: index.mjs
    workers: [editor, review]
```

The source path resolves relative to the declaring workflow, including a called
file. A package directory can contain helper modules and locked npm dependencies;
`entry` defaults to `index.mjs`. A single module file is also supported. Run
preparation snapshots the source and installs locked production dependencies in
an image derived from the selected environment. It uses the package's normal npm
lifecycle scripts. Git URLs and an extension registry are not supported.

Requirements apply to the selected workers executing in that workflow file.
Called files declare their own requirements. Agents, goal sessions and Senate
participants can load Pi extensions; swarm members use their bounded world
interface. See the [format reference](../skills/asys-authoring/references/workflow-files.md#worker-packages-and-extensions).

## Communication and continuing members

A `choose` coordinator receives `list_actions`, `start_action` and `wait_action`
automatically. Its request becomes the selected action's `message`; the action
runs a worker or called workflow, and its result is the reply. Expose the relevant
peer as an action for direct consultation. Versioned workspace records carry
shared decisions, evidence and handoffs. These calls do not provide unsolicited
messages to already-running agents. Workflow `wait` receives messages from the
embedding API, rather than supplying an agent inbox.

Senate supplies deliberation: separate participant conversations and a shared
public discussion, ending with a decision after consensus or its round limit.
Use it when that discussion protocol fits the work.

Agent jobs start fresh by default. Opt into continuity with
`input.parameters.session`, a stable asys name selected per member or team.
The same workspace, agent asset name and session key reopen the same Pi session;
different agent assets or keys retain separate private histories. Files live in
the run's `runtime/environments/ENV/sessions/WORKSPACE-HASH/AGENT/NAME/session.jsonl`, never in the
workspace. Concurrent writers are rejected.
A session retains working context and tool observations; it does not deliver
messages. Goal implementers and Senate participants use the same underlying Pi
session mechanism with controller-owned files. See
[worker definitions](../skills/asys-authoring/references/workers.md).

## Saved behaviour and updates

Run preparation saves definitions, role assets, worlds, resolved workflow files
and workflow extension sources separately from the environment. Resume and
upgrade reuse those versions. Editing authoring files affects new runs; it does
not silently change a saved run. Upgrade can rebuild environment programs on the
new installed base. Existing containers keep their original images until replaced.
Named agent sessions stay in the workspace; preserve their files when moving it.
Per-job conversation snapshots remain available for inspection.

New runs and resume reuse an environment image when its local build inputs and
installed ASYS bases are unchanged. Changed context contents, names, modes, links
or base bindings trigger a build; missing cached images are rebuilt. Host cache
records live under `ASYS_STATE_ROOT/images/environments`. The first launch after
installing image reuse builds once to record the inputs. Workflow and role edits
outside the environment do not invalidate its image.

## Migrate existing projects

1. Move `workers/`, `agents/` and `worlds/` out of the environment into the project
   containing the root workflow. Keep dependencies, skills, shared extensions,
   program commands, Dockerfile and component interfaces in the environment.
2. Remove named `--definition` dispatcher bindings from the environment's
   `workers.json`. Preserve ordinary program and Human command bindings.
3. Select the project through the default workflow-directory selection or
   `--definitions`. Standalone workers default to their workspace.
4. Remove coordinator wrappers that only load the old `extensions/bpmn.mjs`
   action adapter: action tools are automatic. Keep extensions that provide
   other tools; declare workflow-specific packages under YAML `extensions`.
5. Check the root workflow against its environment. Build the changed images
   and install host commands and skills using the original prefix. New runs use
   the new files. Resume and upgrade retain each saved run's definitions.

Exported skills are snapshots. Installation updates the bundled skills; review
local edits before deliberately refreshing exported copies.

The portable guides cover [environments](../skills/asys-authoring/references/environments.md),
[workers](../skills/asys-authoring/references/workers.md),
[YAML workflows](../skills/asys-authoring/references/workflow-files.md),
[coordination](../skills/asys-authoring/references/advanced-workflows.md),
[worlds](../skills/asys-authoring/references/worlds.md) and
[commands](../skills/asys/references/commands.md).
