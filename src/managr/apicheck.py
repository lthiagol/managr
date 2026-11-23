"""Check the action map against Herdr's API schema.

The action map was written by reading the documentation. Nothing ever checked
it against a running server, and Herdr's request objects do not forbid extra
fields -- so a call with the wrong parameter name is *accepted and ignored*.
`pane.close` with `pane` instead of `pane_id` is not refused: it closes
nothing, and the overlay says "pane closed" all the same.

This module is the reusable half. It takes a schema and the action map and
says what does not line up:

* every method the map uses has to exist in the schema;
* every parameter it sends has to be one the schema defines, of the right
  type, and every required parameter has to be there;
* every action the plugin claims is unreachable has to stay unreachable.

`scripts/api_check.py` runs it against the live server and executes the safe
actions. `tests/test_api_check.py` runs it against the recorded 0.9.5 schema,
so the check works with no server and no network.

The recorded schema is a snapshot of `herdr api schema --json` from herdr
0.9.5. The live schema is the truth, but a check that needs a server only
runs when somebody remembers to run it.
"""

import json
import os
import subprocess

from . import actions as actions_mod

# The recorded schema: `herdr api schema --json` from herdr 0.9.5.
SCHEMA_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "api-schema.json"
)


def recorded_schema(path=None):
    """The recorded 0.9.5 schema."""
    with open(path or SCHEMA_FILE, "r", encoding="utf-8") as handle:
        return json.load(handle)


def live_schema(herdr="herdr"):
    """The schema of the installed herdr, as `herdr api schema --json` prints it."""
    try:
        proc = subprocess.run(
            [herdr, "api", "schema", "--json"], capture_output=True, text=True
        )
    except OSError as exc:
        raise RuntimeError("`%s` could not be run (%s)" % (herdr, exc))
    if proc.returncode != 0:
        raise RuntimeError(
            "`%s api schema --json` failed: %s" % (herdr, (proc.stderr or "").strip())
        )
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError("the schema is not JSON: %s" % exc)


class Schema:
    """Herdr's request schema, as a table of methods and their parameters."""

    def __init__(self, raw):
        self.raw = raw
        request = (raw.get("schemas") or {}).get("request") or {}
        self.defs = request.get("$defs") or {}
        self.methods = {}
        for entry in request.get("oneOf") or []:
            properties = entry.get("properties") or {}
            name = (properties.get("method") or {}).get("const")
            if not name:
                continue
            self.methods[name] = properties.get("params") or {}

    def __contains__(self, method):
        return method in self.methods

    def method_names(self):
        return sorted(self.methods)

    def params(self, method):
        """(properties, required) of a method's parameters."""
        fragment = self._resolve(self.methods.get(method) or {})
        return fragment.get("properties") or {}, list(fragment.get("required") or [])

    def _resolve(self, fragment):
        """Follow `$ref`s into the schema's own definitions."""
        seen = 0
        while isinstance(fragment, dict) and "$ref" in fragment:
            name = str(fragment["$ref"]).rsplit("/", 1)[-1]
            fragment = self.defs.get(name) or {}
            seen += 1
            if seen > 20:
                break
        return fragment

    def types(self, fragment):
        """(types, values) a parameter schema accepts.

        `types` are JSON type names. `values` is the set of allowed values
        when the schema is an enum -- the direction of a focus move, say.
        """
        fragment = self._resolve(fragment)
        types = set()
        values = set()
        kind = fragment.get("type")
        if isinstance(kind, list):
            types.update(kind)
        elif isinstance(kind, str):
            types.add(kind)
        for item in fragment.get("enum") or []:
            values.add(item)
        if "const" in fragment:
            values.add(fragment["const"])
        for branch in fragment.get("anyOf") or []:
            branch_types, branch_values = self.types(branch)
            types.update(branch_types)
            values.update(branch_values)
        if not types and "properties" in fragment:
            types.add("object")
        return types, values


def value_type(value):
    """The JSON type of a declared parameter value."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if value is None:
        return "null"
    if isinstance(value, list):
        return "array"
    return "object"


def declared_type(spec):
    """The JSON type a declared parameter will have when it is sent.

    A literal has its own type; a reference to the context has the type the
    reference produces.
    """
    if isinstance(spec, str) and spec.startswith("$"):
        known = actions_mod.CONTEXT_VALUES.get(spec)
        return known[0] if known else "unknown"
    return value_type(spec)


def check_call(call, schema):
    """What is wrong with one call, as a list of sentences."""
    problems = []
    if call.method not in schema:
        problems.append("there is no method %r in the schema" % call.method)
        return problems

    properties, required = schema.params(call.method)
    _check_fields(call.method, call.params, properties, required, schema, "", problems)
    return problems


def _check_fields(method, params, properties, required, schema, prefix, problems):
    """Check one object's fields: the call's own, or those of an object inside it.

    `prefix` names the object in the sentences ("destination." for a field of
    pane.move's destination), so a problem inside a nested object says where
    it is.
    """
    for name in required:
        if name not in params:
            problems.append(
                "%s needs %r, and the call does not send it" % (method, prefix + name)
            )
    for name, spec in params.items():
        label = prefix + name
        if name not in properties:
            # Herdr does not forbid extra fields, so this is accepted and
            # ignored: the action would do nothing and say it worked.
            problems.append("%s has no parameter %r" % (method, label))
            continue
        if isinstance(spec, dict):
            _check_object(method, label, properties[name], spec, schema, problems)
            continue
        types, values = schema.types(properties[name])
        kind = declared_type(spec)
        if kind == "unknown":
            problems.append("%r is not a known context value" % spec)
            continue
        if types and kind not in types and not (kind == "integer" and "number" in types):
            problems.append(
                "%s wants %r to be %s, the call sends %s"
                % (method, label, "/".join(sorted(types)), kind)
            )
            continue
        if values and isinstance(spec, str):
            problem = _enum_problem(method, label, spec, values)
            if problem:
                problems.append(problem)


def _enum_problem(method, label, spec, values):
    """Why a string sent to an enum parameter is not allowed, or None.

    A literal is its own value. A context value is checked by the values its
    CONTEXT_VALUES entry lists: each must be in the enum. A context value that
    lists none is the user's own text or an id, which can be anything, so it
    is flagged as a literal outside the enum would be.
    """
    allowed = ", ".join(sorted(values))
    if not spec.startswith("$"):
        if spec in values:
            return None
        return "%s wants %r to be one of %s" % (method, label, allowed)
    listed = actions_mod.CONTEXT_VALUES[spec][2]
    if listed is None:
        return "%s wants %r to be one of %s, and %s can send anything" % (
            method,
            label,
            allowed,
            spec,
        )
    outside = [value for value in listed if value not in values]
    if outside:
        return "%s wants %r to be one of %s, and %s can send %s" % (
            method,
            label,
            allowed,
            spec,
            ", ".join(outside),
        )
    return None


def _object_shapes(schema, fragment):
    """The object schemas a value of this fragment may take, one per branch."""
    fragment = schema._resolve(fragment)
    if "properties" in fragment:
        return [fragment]
    shapes = []
    for branch in (fragment.get("oneOf") or []) + (fragment.get("anyOf") or []):
        shapes.extend(_object_shapes(schema, branch))
    return shapes


def _check_object(method, label, fragment, params, schema, problems):
    """Check an object-valued parameter against the object its schema names.

    A oneOf has one shape per branch, and the field `type` says which branch
    the object is: pane.move's destination is a tab, a new tab or a new space,
    and each has its own fields. Without picking the branch, the fields of
    the destination are never measured at all.
    """
    shapes = _object_shapes(schema, fragment)
    if not shapes:
        types, _values = schema.types(fragment)
        if types and "object" not in types:
            problems.append(
                "%s wants %r to be %s, the call sends an object"
                % (method, label, "/".join(sorted(types)))
            )
        return

    shape = shapes[0]
    if len(shapes) > 1:
        if "type" not in params:
            problems.append(
                "%s needs %r, and the call does not send it" % (method, label + ".type")
            )
            return
        allowed = set()
        chosen = None
        for candidate in shapes:
            tag = (candidate.get("properties") or {}).get("type", {})
            _types, tag_values = schema.types(tag)
            allowed.update(tag_values)
            if isinstance(params["type"], str) and params["type"] in tag_values:
                chosen = candidate
        if chosen is None:
            problems.append(
                "%s wants %r to be one of %s"
                % (method, label + ".type", ", ".join(sorted(allowed)))
            )
            return
        shape = chosen

    _check_fields(
        method,
        params,
        shape.get("properties") or {},
        list(shape.get("required") or []),
        schema,
        label + ".",
        problems,
    )


def check_action(action, schema):
    """What is wrong with one action, as a list of sentences."""
    problems = []
    for call in action.calls:
        problems.extend(check_call(call, schema))
    return problems


def check_actions(schema, actions=None):
    """{action name: problems} for the whole map."""
    actions = actions if actions is not None else actions_mod.ACTIONS
    return {name: check_action(action, schema) for name, action in actions.items()}


def check_unreachable(schema, unreachable=None):
    """{action name: (problems, matches)} for the hint rows.

    `matches` is every method whose name holds one of the action's search
    fragments -- the noun of the action. A match that is not in the action's
    `known` list means Herdr has a method for it now, so the hint row is
    wrong and has to become an executor.
    """
    unreachable = (
        unreachable if unreachable is not None else actions_mod.UNREACHABLE
    )
    out = {}
    for name, entry in unreachable.items():
        matches = {}
        for method in schema.method_names():
            for fragment in entry.search:
                if fragment in method:
                    matches[method] = entry.known.get(method, "")
                    break
        problems = []
        for method, reason in sorted(matches.items()):
            if not reason:
                problems.append(
                    "the schema has %r, so this action is reachable" % method
                )
        out[name] = (problems, matches)
    return out
