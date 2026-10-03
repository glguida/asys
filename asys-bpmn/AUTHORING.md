# Author environments and workflows

The authoring documentation is shared by people and the installed
[asys-authoring skill](../skills/asys-authoring/SKILL.md). Start with the
acceptance criteria, choose the worker types, and define exact input/output
contracts before drawing control flow.

1. [Create the environment](../skills/asys-authoring/references/environments.md):
   dependencies, command mappings, programs, skills and shared extensions.
2. [Define workers](../skills/asys-authoring/references/workers.md): agents, goals,
   professional Senate roles, swarm members and world configuration.
3. [Write the workflow](../skills/asys-authoring/references/workflow-files.md): YAML
   steps, FEEL inputs, called files, extension requirements, revision and failures.
   The [BPMN reference](../skills/asys-authoring/references/workflows.md) covers
   the earlier supported format.
4. [Prepare Human help](../skills/asys-authoring/references/human.md): concrete
   evidence, typed choices, comments and a real revision path.
5. [Use advanced patterns](../skills/asys-authoring/references/advanced-workflows.md)
   when collections, ad-hoc coordination, data mappings or called processes help.
6. [Validate the result](../skills/asys-authoring/references/validation.md):
   bindings, deterministic checks, meaningful acceptance and recorded evidence.

The [team template](../skills/asys-authoring/assets/team/workflow.yaml) includes
program and agent environments with matching bindings. Its deterministic
fixture exercises a rejected review followed by revision. The
[goal template](../skills/asys-authoring/assets/goal.yaml) binds the same named
goal used by the public runner. The [mixed review example](examples/mixed-review/README.md)
adds parallel swarms, an independent checker, a Senate and Human feedback.

```sh
asys-workers add ./project agent editor
asys-workers add ./project goal repair
asys-workers add ./project senate review
asys-environment init ./env/development
asys-run ./env/development ./project/workflow.yaml --input request.md --workspace ./project
```

Workflow steps determine execution order; named definitions determine worker
behaviour. `choose` coordinators receive action tools automatically. Use
`parameters.session` for continuing member conversations and shared versioned
records for handoffs; see [communication and continuity](../skills/asys-authoring/references/advanced-workflows.md#communication-and-continuity). A shared
workspace carries artifacts; job results carry compact routing and handoff data.
A review must inspect the specification and artifacts independently. Keep
revision feedback in the next request and repeat validation before acceptance.

For reusable domains, also read [world packages](../skills/asys-authoring/references/worlds.md).
For presentation, read [dashboard design packages](../skills/asys-authoring/references/design.md).
Neither requires changing the workflow execution semantics.
