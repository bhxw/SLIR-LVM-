"""Dependency-free strict JSON-Schema (draft-07 subset) validator.

Only the keywords we actually use in trustlogic/schemas/*.json are supported
(intentionally limited, so the same code can validate ASTs on a machine without
the third-party ``jsonschema`` package):

    type, properties, required, additionalProperties, items,
    enum, const, minimum, maximum, minLength, maxLength,
    minItems, maxItems, anyOf, oneOf, $ref, $defs

Anything else is *ignored* -- but our schema files never use anything else
(a selftest asserts that, so a forbidden keyword such as ``multipleOf`` or
``uniqueItems`` can never sneak into the prompt-facing schema).
"""
from __future__ import annotations

from typing import Any

_TYPE_CHECKS = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, (list, tuple)),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _type_ok(value: Any, name: str) -> bool:
    if name == "integer":
        return _is_int(value)
    if name == "number":
        return _is_number(value)
    fn = _TYPE_CHECKS.get(name)
    return bool(fn and fn(value))


def _short(value: Any, limit: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


class SchemaError(ValueError):
    """Raised when the schema itself is malformed (programmer error, not user input)."""


def resolve_ref(ref: str, root: dict) -> dict:
    if not ref.startswith("#/"):
        raise SchemaError(f"only local $ref supported: {ref}")
    node: Any = root
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or part not in node:
            raise SchemaError(f"unresolvable $ref: {ref}")
        node = node[part]
    if not isinstance(node, dict):
        raise SchemaError(f"$ref does not point to an object: {ref}")
    return node


def validate(instance: Any, schema: dict, *, root: dict | None = None, path: str = "$") -> list[str]:
    """Validate ``instance`` against ``schema``; returns a list of human-readable errors."""
    root = root if root is not None else schema
    errors: list[str] = []
    _validate(instance, schema, root, path, errors, depth=0)
    return errors


def _validate(instance: Any, schema: dict, root: dict, path: str, errors: list[str], depth: int) -> None:
    if depth > 200:
        errors.append(f"{path}: schema recursion too deep")
        return
    if not isinstance(schema, dict):
        raise SchemaError("schema node must be an object")

    if "$ref" in schema:
        target = resolve_ref(schema["$ref"], root)
        merged = dict(target)
        for k, v in schema.items():
            if k not in ("$ref",):
                merged[k] = v
        _validate(instance, merged, root, path, errors, depth + 1)
        return

    # anyOf / oneOf -----------------------------------------------------
    if "anyOf" in schema:
        branches = schema["anyOf"]
        matched = [i for i, b in enumerate(branches) if not validate(instance, b, root=root, path=path)]
        if not matched:
            sub = []
            for b in branches:
                sub.extend(validate(instance, b, root=root, path=path)[:2])
            errors.append(f"{path}: 值 {_short(instance)} 不满足 anyOf 任一分支；" + "；".join(sub[:4]))
            return
    if "oneOf" in schema:
        branches = schema["oneOf"]
        matched = [i for i, b in enumerate(branches) if not validate(instance, b, root=root, path=path)]
        if len(matched) != 1:
            if not matched:
                sub = []
                for b in branches:
                    sub.extend(validate(instance, b, root=root, path=path)[:1])
                errors.append(f"{path}: 值 {_short(instance)} 不匹配任何允许的节点形状；" + "；".join(sub[:4]))
            else:
                errors.append(f"{path}: 值 {_short(instance)} 同时匹配多个互斥分支 {matched}")
            return

    # const / enum ------------------------------------------------------
    if "const" in schema:
        want = schema["const"]
        if instance != want or (isinstance(want, bool) != isinstance(instance, bool)):
            errors.append(f"{path}: 期望常量 {_short(want)}，实际 {_short(instance)}")
            return
    if "enum" in schema:
        allowed = schema["enum"]
        ok = False
        for a in allowed:
            if instance == a and isinstance(a, bool) == isinstance(instance, bool):
                ok = True
                break
        if not ok:
            errors.append(f"{path}: 值 {_short(instance)} 不在允许集合 {_short(allowed, 120)} 中")
            return

    # type --------------------------------------------------------------
    if "type" in schema:
        types = schema["type"]
        if isinstance(types, str):
            types = [types]
        if not any(_type_ok(instance, t) for t in types):
            errors.append(f"{path}: 类型应为 {types}，实际 {type(instance).__name__} ({_short(instance)})")
            return

    # numeric / string / array bounds -----------------------------------
    if "minimum" in schema and _is_number(instance) and instance < schema["minimum"]:
        errors.append(f"{path}: {instance} 小于最小值 {schema['minimum']}")
    if "maximum" in schema and _is_number(instance) and instance > schema["maximum"]:
        errors.append(f"{path}: {instance} 大于最大值 {schema['maximum']}")
    if "minLength" in schema and isinstance(instance, str) and len(instance) < schema["minLength"]:
        errors.append(f"{path}: 字符串长度 {len(instance)} 小于 {schema['minLength']}")
    if "maxLength" in schema and isinstance(instance, str) and len(instance) > schema["maxLength"]:
        errors.append(f"{path}: 字符串长度 {len(instance)} 大于 {schema['maxLength']}")
    if isinstance(instance, (list, tuple)):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: 数组长度 {len(instance)} 小于 {schema['minItems']}")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(f"{path}: 数组长度 {len(instance)} 大于 {schema['maxItems']}")
        if "items" in schema:
            for i, item in enumerate(instance):
                _validate(item, schema["items"], root, f"{path}[{i}]", errors, depth + 1)

    # object ------------------------------------------------------------
    if isinstance(instance, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: 缺少必需字段 '{key}'")
        addl = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in props:
                _validate(value, props[key], root, f"{path}.{key}", errors, depth + 1)
            elif addl is False:
                errors.append(f"{path}: 不允许的字段 '{key}'（多余字段会被拒绝）")
            elif isinstance(addl, dict):
                _validate(value, addl, root, f"{path}.{key}", errors, depth + 1)


def collect_keywords(schema: dict, root: dict | None = None) -> set[str]:
    """Return every keyword used anywhere in a schema (for the 'safe keywords' selftest)."""
    root = root if root is not None else schema
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                found.add(k)
                if k in ("properties", "$defs") and isinstance(v, dict):
                    for sub in v.values():
                        walk(sub)
                elif k == "items":
                    walk(v)
                elif isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(schema)
    return found
