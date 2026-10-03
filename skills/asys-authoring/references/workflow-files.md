# Workflow files

A workflow file is YAML (`asys: workflow/1`) whose steps name the worker types
from its project definitions and the selected environment's programs. Programs
are commands the environment declares in `workers.json`; steps name those
programs or project workers. Write new
workflows this way; BPMN files still run on the BPMN engine while both formats
are supported.

## Complete minimal file

```yaml
asys: workflow/1
name: Deliver a verified change
start: deliver
steps:
  deliver:
    run: goal                      # a project worker in workers/goal.json
    input: {request: "${request}"}
    next: done
  done: {end: Delivered}
```

```sh
asys workflow check workflow.yaml --environment ./env/development
asys-run ./env/development ./workflow.yaml --input request.md --workspace ./project
```

`--input FILE` supplies `request`. `asys-run` validates the file and every
file it calls against the environment before anything starts, and saves the
resolved files with the run.

## Steps

Every step has exactly one kind key. Any step may add `next`, `on_error`,
`timeout` with `on_timeout`, `undo` and `description`. A top-level step needs
`next` or is an `end`; inside a group or branch, reaching the last step
finishes it.

| Kind | Example | Result |
| --- | --- | --- |
| `run` | `run: reviewer`, `input: {...}`, `args: [...]` (programs only) | the job's result |
| `parallel` | `parallel: [search, implement]`, `join: evidence` | the branches' own results |
| `group` | `group: {start: draft, steps: {...}}` | a map of its steps' results |
| `call` | `call: review-loop.yaml`, `input: {request: ...}` | the called file's `output` |
| `switch` | `switch: [{when: review.approved = true, next: done}]`, `default: revise` | none |
| `repeat` | `repeat: {step: {run: editor, ...}, until: "${step.approved}", max: 5}` | the latest iteration |
| `choose` | `choose: {coordinator: planner, input: {...}, actions: [a, b], until: ...}` | each action's results, and `report` |
| `wait` | `wait: approved` (a message name) | the message payload |
| `delay` | `delay: PT10M` | none |
| `compensate` | `compensate: all` or a step ID | none |
| `worktree` | `worktree: {name: kernel, base: HEAD}` | path, branch, base, full commit ID and clean state |
| `merge` | `merge: {commit: "${component.commit}", into: "${candidate.path}"}` | before, source and resulting commit IDs |
| `end` | `end: Accepted` | ends this scope |

`run`, `group` and `call` take `for_each: ${list}`, `as: name` (default
`item`; `index` counts from 1), `sequential: true` and `until`; the result is
the list of finished items' results. `run`, `group`, `call` and `choose` also
take `workspace: ${checkout.path}`. A scope passes that directory to its nested
jobs, actions, iterations and calls; called files still see only their declared
inputs as expression names. The normal filesystem job queue and worker process
handle the selected workspace.

## Git workspaces

These are native `workflow/1` activities, with ordinary step events, checkpointing,
`on_error` and timeouts. They do not require an environment Git worker or extension.
The supplied workspace must have a Git commit. Each run creates a private bare
repository and linked worktrees under `RUN/worktrees/RUN_ID/`. They share objects
and branch refs, while each checkout has its own HEAD, index and build directory.
The launcher mounts the original Git paths at matching absolute paths in both
containers so the host can also inspect the checkouts.

`worktree` accepts `name`, `base`, `snapshot` and `submodules`. Names use ASYS name
syntax; omitted names are derived from the activity execution. `base` defaults to
the current scope's HEAD and is resolved to a full commit before creation. `snapshot:
true` includes pending tracked and nonignored untracked files in a private commit,
without changing the original index or HEAD. Untracked ASYS session files are excluded.
Initialized submodules are populated recursively from local source caches in fresh
module checkouts; native activities do not download dependencies. Tracked changes
inside a dependency must be committed first. Source acquisition keeps the worker
environment's existing egress policy.

A named worktree is retained across visits and resume. Reopening it returns its
current `commit` and `clean` state; it never resets unfinished work or the branch,
and a newly supplied base does not replace an existing checkout. Use `merge` to
bring an updated baseline into a continuing team. Worktrees remain after a failure
or cancellation. All workers can still access mounted directories: workspace
selection prevents accidental checkout/index sharing, and is not a security boundary.

```yaml
steps:
  team_checkout:
    worktree: {name: kernel, snapshot: true}
    next: implement
  implement:
    call: surgeon-team.yaml
    workspace: ${team_checkout.path}
    input: {request: "${request}"}
    next: candidate
  candidate:
    worktree: {name: integration}
    next: merge_component
  merge_component:
    merge: {commit: "${implement.commit}", into: "${candidate.path}"}
    on_error: repair
    next: test_candidate
  repair:
    run: integrator
    workspace: ${candidate.path}
    input: {request: "Resolve and commit this candidate merge: ${merge_component}"}
    next: test_candidate
  test_candidate:
    run: verifier
    workspace: ${candidate.path}
    input: {request: Test the committed candidate and return its full commit ID.}
    next: admit
  admit:
    merge: {commit: "${test_candidate.commit}", mode: ff-only}
    next: done
  done: {end: Tested candidate published}
```

Gate admission on the verifier's approval and unchanged candidate commit in a
production workflow. `merge.commit` is a full SHA-1 or SHA-256 commit ID, never a
moving branch name. `into` defaults to the current scope's workspace. `mode` is
`merge` (a merge commit) or `ff-only`. Git activities serialize preparation and
mutation within a run. Target edits made after preparation are rejected. The
merge result includes `path`, `before`, `source` and `commit`; a conflict carries
`conflicts`, `status: conflict` and `exception` through `on_error`, while its
unresolved index remains in that candidate for the assigned resolver. An unrelated
baseline checkout is unaffected. Publishing into the originally supplied workspace
requires `ff-only` and a clean target; pending user files are preserved on refusal.
Resume reuses the recorded worktree and merge intent, including a merge that Git
committed just before a lost workflow checkpoint.

## Expressions

Expressions are FEEL in `${...}`, and bare in `when`, `until` and `output`.
They read the inputs (`request`), every finished step's result by its ID, the
current item, and `message` inside a `choose` action. A string that is exactly
one `${...}` keeps the value's type; otherwise values are written into text:

```yaml
input:
  request: >-
    Write deliverables/report.md for: ${request}
    Previous review: ${if review = null then "First pass." else review.reason}
  limits: ${{attempts: 3, files: brief.files}}
```

A step that runs again, as in a revision loop, replaces its result, so later
steps read the latest one. When several steps update one value, such as a
repair budget, give each `result: budget`: the result is also stored under that
shared name, and readers see whichever step wrote last. A called file sees only its inputs and its steps.

## Human steps

A `run` of the environment's human type takes `title`, `prompt`, `summary`,
`files`, `context` and a `form`: a JSON Schema inline or a file beside the
workflow. A `switch` comparing an answer with a literal must use a value the
form allows; `asys workflow check` reports it otherwise.

## Seeing, editing and running

`asys-flow-view [-environment dir] workflow.yaml` (the environment defaults to
`$ASYS_ENVIRONMENT_DIR`, as for `asys workflow check`) shows the workflow on
X11, edits it while keeping comments and order, and starts runs of the saved
file (Ctrl+R), each in a window that follows it live; `asys-flow-view -run
RUN` follows any run, entering called files from their call steps and showing
each job's summary, transcript, logs and result. See `asys-flow-view(1)`.

## From BPMN

In an asys checkout, `tools/asys-bpmn-convert DIRECTORY` (not installed)
converts every BPMN workflow of a project to a
workflow file beside it, validates it, and lists the files that still mention
BPMN (tests, docs) for you to change; the BPMN keeps running meanwhile.
`asys workflow convert workflow.bpmn -o workflow.yaml` converts one file and writes the equivalent
file for everything that has one: tasks, flows, gateways, subprocesses,
coordinators, message and timer waits, loops, compensation, and error and timer
boundary events. It refuses what a workflow file cannot express, saying why:
an inline script must become a program the environment declares (see the team
template's `check-report`), a call into another process of the same file must
become a file of its own, and FEEL script tasks, data objects, signals,
conditional events and inclusive gateways have no equivalent. Notes report
approximations, such as a job without `input`, which BPMN gave all variables
and the file gives `{request}`. Check the result with
`asys workflow check --environment`.

## Worker packages and extensions

Named definitions live in `workers/NAME.json` beside the root workflow, with
role instructions in `agents/NAME/` and swarm rules in `worlds/`. To use a package
elsewhere, supply `--definitions DIRECTORY` to `asys-run` or `asys workflow check`.
The environment contains program bindings, skills, shared extensions and its
Docker setup. Conflicting worker and program names are errors.

A workflow can install local Pi extension packages for selected workers:

```yaml
extensions:
  contract_checks:
    source: ./extensions/contract-checks
    entry: index.mjs                # optional; this is the default
    workers: [implementer, reviewer]
```

`source` resolves relative to the file declaring it, including called files.
A directory contains the entry module, helper files and optional `package.json`
and `package-lock.json`. A single `.mjs`, `.js`, `.cjs` or `.ts` file is also
accepted as `source`; use a directory when it imports local helpers. Dependencies
require a lock file. Run preparation snapshots sources and installs locked
production dependencies with `npm ci --omit=dev` in an image derived from the
selected environment. Npm installation follows the package's normal lifecycle
scripts. Sources must contain regular files and directories; local symlinks are
rejected. There is no Git URL or extension registry resolver.

The declaration affects jobs of those workers in that workflow file. A called
workflow declares its own requirements; its extensions do not affect the caller.
These Pi extensions apply to agents, goals and Senate sessions. Swarm members use
a bounded inference interface rather than Pi, so Pi extension declarations do
not apply to them. Shared environment extensions still load independently.

Resume and upgrade use saved worker definitions, role assets, worlds and workflow
extension sources. They do not install a changed authoring package implicitly.
Upgrade may rebuild environment programs on the currently installed base.
`choose` coordinator action tools are supplied automatically and need no
extension declaration or wrapper module.

For continuing members, `run.input.parameters.session` and
`choose.input.parameters.session` select an agent conversation by stable key.
Action tools carry requests and replies; a session preserves private working
context. See [communication and continuity](advanced-workflows.md#communication-and-continuity).
