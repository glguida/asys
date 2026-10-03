"""Project saved workflow connections for display without interpreting execution."""
import xml.etree.ElementTree as ET

BPMN = 'http://www.omg.org/spec/BPMN/20100524/MODEL'
SCOPES = {'process', 'subProcess', 'adHocSubProcess', 'transaction'}


def native_graph(view, worker_kinds):
    """Adapt the shared workflow/1 graph and recorded states for the dashboard."""
    diagram, states = view.graph(), view.states()
    types = {'run': 'task', 'choose': 'adHocSubProcess', 'group': 'subProcess',
             'repeat': 'subProcess', 'parallel': 'parallelGateway', 'switch': 'exclusiveGateway',
             'call': 'callActivity', 'end': 'endEvent', 'wait': 'intermediateCatchEvent',
             'delay': 'intermediateCatchEvent', 'worktree': 'serviceTask', 'merge': 'serviceTask'}
    nodes = []
    for step in diagram['nodes']:
        state = states.get(step['id'], {})
        node = {'id': step['id'], 'name': step['step'], 'type': types.get(step['kind'], 'task'),
                'kind': step['kind'], 'scope': step['scope'], 'file': view.root,
                'status': {'done': 'completed', 'waiting': 'not started'}.get(state.get('state'), state.get('state'))}
        if step.get('worker'):
            node.update(workerType=step['worker'], workerKind=worker_kinds.get(step['worker']))
        if step.get('call'):
            node['calledElement'] = step['call']
        if step.get('for_each'):
            node['for_each'] = True
        nodes.append(node)
    edges = [{'id': f'edge:{index}', 'source': edge['from'], 'target': edge['to'],
              'name': edge.get('label'), 'role': edge['role']}
             for index, edge in enumerate(diagram['edges'])]
    return {'source': 'saved-definition', 'format': 'workflow/1', 'nodes': nodes,
            'edges': edges, 'attachments': []}


def graph(source, worker_kinds):
    root = ET.fromstring(source)

    def kind(element):
        namespace, separator, name = element.tag.rpartition('}')
        return name if not separator or namespace == '{' + BPMN else ''

    elements = [element for element in root.iter() if kind(element)]
    parents = {child: parent for parent in root.iter() for child in parent}
    edges, endpoints = [], set()
    for element in elements:
        if kind(element) != 'sequenceFlow':
            continue
        source, target = element.get('sourceRef'), element.get('targetRef')
        endpoints.update((source, target))
        condition = next((''.join(child.itertext()).strip() for child in element
                          if kind(child) == 'conditionExpression'), None)
        edges.append({'id': element.get('id'), 'name': element.get('name'),
                      'source': source, 'target': target, 'condition': condition})

    nodes, attachments = [], []
    for element in elements:
        name, identity = kind(element), element.get('id')
        # Connections establish graph membership, including future BPMN node
        # types. The categories also retain unconnected executable activities.
        if not identity or not (identity in endpoints or name.endswith(('Task', 'Event', 'Gateway', 'Activity'))
                                or name in {'task', 'subProcess', 'adHocSubProcess', 'transaction'}):
            continue
        node = {'id': identity, 'name': element.get('name') or identity, 'type': name}
        for field in ('default', 'attachedToRef', 'calledElement'):
            if element.get(field):
                node['defaultFlow' if field == 'default' else field] = element.get(field)
        scope = parents.get(element)
        while scope is not None and kind(scope) not in SCOPES:
            scope = parents.get(scope)
        if scope is not None and scope.get('id'):
            node['scope'] = scope.get('id')
        events = [kind(child) for child in element if kind(child).endswith('EventDefinition')]
        if events:
            node['eventDefinitions'] = events
        # Only this activity's binding applies: a subprocess must never inherit
        # the first nested task's worker type.
        binding = element.find('./{*}extensionElements/{urn:asys:workflow:1}job')
        if binding is not None:
            node['workerType'] = binding.get('type')
            node['workerKind'] = worker_kinds.get(binding.get('type'))
        nodes.append(node)
        if node.get('attachedToRef'):
            attachments.append({'id': f'attachment:{identity}', 'source': node['attachedToRef'],
                                'target': identity, 'kind': 'attachment'})

    return {'source': 'saved-definition', 'nodes': nodes, 'edges': edges, 'attachments': attachments}
