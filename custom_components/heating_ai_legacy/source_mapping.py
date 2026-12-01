"""Validated observation-source overrides, independent of the import archive."""
import math
import re

SOURCE_ROLES = ('room', 'outside', 'return', 'fireplace', 'weather')


def validate_source(role, entity_id, state):
    if role not in SOURCE_ROLES or not isinstance(entity_id, str):
        return False
    domain = 'weather' if role == 'weather' else 'sensor'
    if not re.fullmatch(domain + r'\.[a-z0-9_]+', entity_id) or entity_id.startswith('sensor.heating_'):
        return False
    if state is None or state.state in ('unknown', 'unavailable'):
        return False
    if role == 'weather':
        return True
    if state.attributes.get('device_class') != 'temperature' or state.attributes.get('unit_of_measurement') != '°C':
        return False
    try:
        value = float(state.state)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and (-70 <= value <= 80 if role == 'outside' else 0 <= value <= 100 if role == 'return' else 5 <= value <= 50)


def source_overrides(config, options):
    """Copy only explicit observation overrides; keep safety and actuators intact."""
    result = dict(config)
    for role in SOURCE_ROLES:
        value = options.get(role + '_source')
        if value:
            result[role] = value
    return result


def template_inputs(expressions):
    """Accept inspectable entity references, including inactive template branches."""
    from jinja2 import Environment, TemplateSyntaxError, nodes

    inputs = set()
    functions = {"states", "state_attr", "is_state", "is_state_attr", "has_value"}
    for source in expressions:
        try:
            tree = Environment().parse(source)
        except TemplateSyntaxError:
            return None
        names = {id(n) for n in tree.find_all(nodes.Name) if n.name in functions}
        for call in tree.find_all(nodes.Call):
            callee = call.node
            if not isinstance(callee, nodes.Name):
                return None
            if callee.name in functions:
                if not call.args or not isinstance(call.args[0], nodes.Const):
                    return None
                entity = call.args[0].value
                if not isinstance(entity, str) or not re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", entity):
                    return None
                if entity.startswith("climate.") and (callee.name != "state_attr"
                        or len(call.args) < 2 or not isinstance(call.args[1], nodes.Const)
                        or call.args[1].value != "current_temperature"):
                    return None
                inputs.add(entity)
                names.discard(id(callee))
            elif callee.name not in {"now", "utcnow", "as_timestamp", "namespace", "float", "int"}:
                return None
        for node in tree.find_all(nodes.Getattr):
            domain = node.node
            if isinstance(domain, nodes.Getattr) and isinstance(domain.node, nodes.Name) and domain.node.name == "states":
                inputs.add(f"{domain.attr}.{node.attr}")
                names.discard(id(domain.node))
        if names or any(node.name in functions and node.ctx != "load" for node in tree.find_all(nodes.Name)):
            return None
    return inputs or None


def observation_sources(hass, entity, *, active=(), templates=None):
    """Resolve the physical observations behind a UI template. Reject opaque graphs."""
    from homeassistant.helpers import entity_registry

    if not isinstance(entity, str) or entity in active or len(active) >= 8 or entity.startswith(("sensor.heating_", "weather.heating_")):
        return None
    entry = entity_registry.async_get(hass).async_get(entity)
    if entry is None:
        return None
    if entry.platform != "template":
        if entity.startswith("weather.") or entry.device_id and entry.platform not in {
                "group", "statistics", "min_max", "filter", "average", "heating_ai_legacy"}:
            return (entity,)
        return None
    config = hass.config_entries.async_get_entry(entry.config_entry_id)
    if config is None:
        return None
    options = {**config.data, **config.options}
    state = options.get("state")
    availability = (options.get("additional_options") or {}).get("availability")
    if not isinstance(state, str) or availability is not None and not isinstance(availability, str):
        return None
    inputs = template_inputs([state, availability] if availability else [state])
    if not inputs:
        return None
    if templates is not None:
        templates[config.entry_id] = (state, availability)
    leaves = set()
    for dependency in sorted(inputs):
        resolved = observation_sources(hass, dependency, active=(*active, entity), templates=templates)
        if resolved is None:
            return None
        leaves.update(resolved)
    return tuple(sorted(leaves))


def with_source_metadata(hass, original, options):
    """Compute a cohort identifier without storing entity names in measurements."""
    from hashlib import sha256

    config = source_overrides(original, options)
    changed = tuple(role for role in SOURCE_ROLES if config.get(role) != original.get(role))
    if not changed:
        return config
    leaves = {}
    templates = {}
    for role in changed:
        entity = config[role]
        # A room temperature sensor is an opaque HA measurement, including
        # template/group sensors. Never inspect its members or expression.
        if role == "room":
            if not isinstance(entity,str) or not re.fullmatch(r"sensor\.[a-z0-9_]+",entity) or entity.startswith("sensor.heating_"):
                raise ValueError("Expected a room temperature sensor")
            dependencies=(entity,)
        else:
            dependencies = observation_sources(hass, entity, templates=templates)
        if not dependencies:
            raise ValueError("An observation source has an unverifiable dependency")
        if role in ("return", "fireplace"):
            # A safety-relevant sample requires its own physical heartbeat.
            if dependencies != (entity,):
                raise ValueError("Expected a physical safety-relevant sensor")
            config[role + "_heartbeat"] = [entity]
        leaves[role] = dependencies
    bindings = [(role, config[role], leaves[role]) for role in changed]
    config["observation_cohort"] = sha256(repr((bindings, sorted(templates.items()))).encode()).hexdigest()[:16]
    config["observation_templates"] = templates
    if "room" in leaves:
        config["original_room"] = original["room"]
    return config
