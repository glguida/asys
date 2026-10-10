# Environments and programs

## Create an environment

```sh
asys-environment init ./env/development
asys-workers add ./project agent editor
asys-workers add ./project goal repair
asys-workers add ./project senate review
asys-workers list ./project
```

Environment initialization creates missing `Dockerfile`, `component.dcomp` and
`workers.json`. Worker authoring creates project definitions and role assets.
Existing names are errors; existing files are preserved.

```text
project/
  workflow.yaml
  workers/editor.json
  workers/repair.json
  workers/review.json
  agents/editor/prompt.md
env/development/
  Dockerfile
  component.dcomp
  workers.json
  tools.md
  skills/checking/SKILL.md
  extensions/shared.mjs
  programs/check.py
```

The environment is reusable software. The definitions package holds project
behavior; it defaults to the workflow directory or standalone workspace and can
be selected with `--definitions`. The workspace is the existing project the
workers operate on. Run state snapshots definitions, prompts, worlds and workflow
extension sources; resume does not reread their authoring files.

## Additional host files

Use repeatable `--mount SOURCE,TARGET,ro|rw` options on `asys-run` to expose extra
host files or directories to the run's workers and workflow engine. For example,
`--mount ./references,/references,ro --mount ./cache,/cache,rw`. Host sources must
exist and resolve relative to the launching shell; targets are absolute container
paths. Select the mode explicitly. Targets cannot overlap other mounts or the
ASYS/dcomp internal paths, and paths cannot contain commas. ASYS saves resolved
mounts with the run and restores them on resume and upgrade. The mounted files
remain live host files rather than snapshots; recovery requires the sources to
remain available. Resume and upgrade do not accept replacement mounts.

## Package dependencies

```dockerfile
FROM asys-workers
USER root
RUN apt-get update && apt-get install -y --no-install-recommends make gcc \
    && rm -rf /var/lib/apt/lists/*
COPY . /opt/asys/environment
USER node
```

Name the base without a tag. asys builds the environment on the installed
release's `asys-workers` image, so the environment follows the installation; a
plain `docker build` cannot resolve it. The former `FROM asys-workers:dev`
resolves the same way, with a notice to update it.

Retain the base entrypoint. The host runs components with the invoking UID/GID;
installed programs must work for that identity. Build-time installation is the
place for dependencies. An optional `tools.md` inventories available tools and
versions for agent prompts; it neither installs tools nor registers extensions.

```text
docker project-development
input cyclo.provider.v1.Provider inference
input asys.human.v1.Human human
```

The manifest's docker line names the image. With a Dockerfile, new runs and
resume reuse an existing environment image when the local context and installed
ASYS base images are unchanged. Context contents, file names, modes and links,
release bindings and available local external-base image IDs form the cache key.
A missing image or changed input triggers a Docker build. Cache records live in
`ASYS_STATE_ROOT/images/environments`; the environment source stays untouched.
The first launch after installing this cache builds once to record the inputs.
Ignored files are conservatively included in the context hash; parameterized
`FROM` references are built without image reuse. Without a Dockerfile, the image must
already exist. Program-only environments may omit unused inputs. The generated
environment declares inference and human, so remove inference explicitly if a
pure program environment should run without an inference endpoint.

By default, host preparation links inference to `@inference_endpoint` and Human
to `@human_endpoint`. `-L INPUT=TARGET` overrides a declared input. Worker
`egress` defaults to false; enable it in workers.json only when the tools need
outbound network access. Inference RPC does not need worker egress.

## Command bindings

```json
{
  "version": 1,
  "name": "development",
  "egress": false,
  "types": {
    "check": {"command": ["python3", "/opt/asys/environment/programs/check.py"], "timeout": 300},
    "program": {"command": ["/opt/asys/asys-workers/tools/asys-program"]},
    "human": {"command": ["/opt/asys/asys-workers/tools/asys-human"]}
  }
}
```

Named workers are compiled into a per-run dispatch map alongside these bindings.
Their names must not collide with environment programs. A command is a string
array, with task args appended. No shell syntax is interpreted unless the array
explicitly invokes a shell. Optional `env` supplies environment variables and
`timeout` is the whole-program limit in seconds. A relative executable containing
`/` resolves beside workers.json; a bare executable uses PATH. Relative arguments
belong to the program, usually relative to its workspace.

## Write a program

Runtime supplies JSON on stdin and in `ASYS_INPUT`, sets the working directory
to the workspace, and provides `ASYS_RESULT` for structured output. It also
provides `ASYS_JOB_ID` and `ASYS_JOB_DIR`. This check fails if the report is absent:

```python
import json
import os
from pathlib import Path
import sys

assignment = json.load(sys.stdin)
report = Path(assignment.get("path", "deliverables/report.md"))
contents = report.read_text(encoding="utf-8")
if "## Evidence" not in contents:
    raise SystemExit("Report has no Evidence section")
Path(os.environ["ASYS_RESULT"]).write_text(json.dumps({
    "path": str(report), "bytes": len(contents.encode()), "checked": True
}))
```

Stdout/stderr are logs. Use a nonzero exit when execution failed. A custom
program's input is its own contract; the generic named-worker dispatcher accepts
only `request` and optional `parameters`. In a workflow, bind the check with its
native input object rather than forcing every program through agent semantics.

## Agent knowledge and extensions

Put stable responsibilities, file ownership and reporting conventions in
`PROJECT/agents/NAME/prompt.md`. Put the current assignment and feedback in `request`.
Optional `memory.md` contains deliberately retained knowledge; ordinary execution
does not promote its own lessons into that file.

```sh
asys-environment add-skill ./env/development ./skills/checking
asys-environment edit ./env/development tools.md
asys-environment dockerfile ./env/development ./Dockerfile
asys-workers edit ./project editor
```

Skill import copies the complete directory, including references and assets.
Shared skills live in `ENVIRONMENT/skills/`; shared extensions live in
`ENVIRONMENT/extensions/`. Package their dependencies in the environment image.
Workflows can declare additional extension packages for selected workers; see
[workflow extensions](workflow-files.md#worker-packages-and-extensions). Extensions
add callable tools or behavior; documenting a tool does not implement it.

## Migrate an environment containing worker definitions

Move named `workers/`, role `agents/` and swarm `worlds/` into the project beside
the root workflow. Remove their `--definition` bindings from the environment's
`workers.json`, preserving program and Human commands. Keep skills, shared
extensions and installed software in the environment. Use `--definitions` when
the desired package differs from the default workflow directory or workspace.

Remove extensions that only wrap the old coordinator action adapter: action
tools are automatic. Workflow-specific Pi tools can be declared under YAML
`extensions`, with local sources and locked dependencies. Check the root workflow
against the environment. New runs snapshot these definitions and requirements;
resume and upgrade retain saved definitions. Rebuild changed execution images,
install using the original prefix, and deliberately refresh exported skill copies.
