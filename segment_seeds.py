"""Per-take sampler seeds; retries reuse the intent persisted before submission."""
import secrets

SEED_FIELDS = {'SelfLiftAvatarH3Sampler':'seed', 'SamplerCustom':'noise_seed',
               'RandomNoise':'noise_seed', 'KSampler':'seed', 'KSamplerAdvanced':'noise_seed'}


def seed_values(graph, bound_seeds=None):
    values = {}
    for key, node in graph.items():
        field = SEED_FIELDS.get(node.get('class_type'))
        if not field:
            continue
        value = node.get('inputs', {}).get(field)
        if isinstance(value, list):
            value = (bound_seeds or {}).get(key)
        if type(value) is int and 0 <= value < 2**64:
            values[key] = value
    return values


def apply_seed_overrides(graph, row, bound_seeds=None, *, backend='local'):
    overrides = row.get('seed_overrides', {})
    reroll = row.get('reroll_pending')
    if not overrides and not reroll:
        return seed_values(graph, bound_seeds)

    # A saved literal can also supply the seed of a linked sampler on retry.
    values = seed_values(graph, {**overrides, **(bound_seeds or {})})
    samplers = {key: graph[key]['class_type'] for key in values}
    previous = row.get('seed_override_context', {})
    incompatible = (overrides.keys() != values.keys() or previous.get('backend', backend) != backend
                    or previous.get('samplers', samplers) != samplers
                    or any(type(v) is not int or not 0 <= v < 2**64 for v in overrides.values()))
    if reroll or incompatible:
        if not values:
            raise ValueError('未找到可更换种子的采样节点；请使用固定整数种子后再抽卡。')
        changed = {}
        for key, current in values.items():
            value = secrets.randbits(53)  # Exact in browser JSON and copyable from the panel.
            while value == current or value in overrides.values():
                value = (value + 1) % 2**53
            changed[key] = value
        row['seed_overrides'] = overrides = changed
        row.pop('reroll_pending', None)
    for key, value in overrides.items():
        graph[key]['inputs'][SEED_FIELDS[samplers[key]]] = value
    row['seed_override_context'] = {'backend': backend, 'samplers': samplers}
    return dict(overrides)


def save_seed_intent(target, source):
    """Persist alongside the task ID, including a chosen seed that survives failure."""
    if 'seed_overrides' in source:
        target['seed_overrides'] = dict(source['seed_overrides'])
        if 'seed_override_context' in source:
            target['seed_override_context'] = source['seed_override_context']
    target.pop('reroll_pending', None)
