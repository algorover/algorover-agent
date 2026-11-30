"""Small JSON Schema 2020-12 subset used by accepted Runtime operation contracts."""

from __future__ import annotations

from datetime import datetime
import math
from urllib.parse import urlparse

from .errors import ContractError


_SUPPORTED = {
    "$schema", "$id", "$defs", "$ref", "title", "description", "default", "examples",
    "type", "const", "enum", "anyOf", "oneOf", "allOf", "not", "properties",
    "required", "additionalProperties", "propertyNames", "minProperties", "maxProperties",
    "items", "prefixItems", "minItems", "maxItems", "uniqueItems", "minLength",
    "maxLength", "pattern", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "multipleOf", "format",
}


def ensure_supported_schema(schema: dict[str, object], path: str = "$") -> None:
    unknown = set(schema) - _SUPPORTED
    if unknown:
        raise ContractError("unsupported_schema_keyword", f"{path} uses {sorted(unknown)}")
    for key, child in schema.items():
        if key in {"properties", "$defs"} and isinstance(child, dict):
            for name, nested in child.items():
                if isinstance(nested, dict):
                    ensure_supported_schema(nested, f"{path}.{key}.{name}")
        elif key in {"items", "propertyNames", "not", "additionalProperties"} and isinstance(child, dict):
            ensure_supported_schema(child, f"{path}.{key}")
        elif key in {"anyOf", "oneOf", "allOf", "prefixItems"} and isinstance(child, list):
            for index, nested in enumerate(child):
                if isinstance(nested, dict):
                    ensure_supported_schema(nested, f"{path}.{key}[{index}]")


def validate_instance(value: object, schema: dict[str, object], path: str = "$", *, _root: dict[str, object] | None = None) -> None:
    root = schema if _root is None else _root
    reference = schema.get("$ref")
    if reference is not None:
        if not isinstance(reference, str) or not reference.startswith("#/$defs/") or "/" in reference.removeprefix("#/$defs/"):
            raise ContractError("unsupported_schema_reference", f"{path} uses an unsupported reference")
        definitions = root.get("$defs")
        target = definitions.get(reference.removeprefix("#/$defs/")) if isinstance(definitions, dict) else None
        if not isinstance(target, dict):
            raise ContractError("unsupported_schema_reference", f"{path} reference is missing")
        validate_instance(value, target, path, _root=root)
    if "const" in schema and value != schema["const"]:
        raise ContractError("schema_validation", f"{path} does not match const")
    if "enum" in schema and value not in schema["enum"]:
        raise ContractError("schema_validation", f"{path} is outside enum")
    alternatives = schema.get("anyOf")
    if alternatives is not None:
        if not any(_accepts(value, branch, path, root) for branch in alternatives):
            raise ContractError("schema_validation", f"{path} matches no anyOf branch")
    alternatives = schema.get("oneOf")
    if alternatives is not None:
        if sum(_accepts(value, branch, path, root) for branch in alternatives) != 1:
            raise ContractError("schema_validation", f"{path} does not match exactly one branch")
    for branch in schema.get("allOf", []):
        validate_instance(value, branch, path, _root=root)
    if "not" in schema and _accepts(value, schema["not"], path, root):
        raise ContractError("schema_validation", f"{path} matches forbidden schema")
    declared = schema.get("type")
    if declared is not None and not _matches_type(value, declared):
        raise ContractError("schema_validation", f"{path} has invalid type")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = set(schema.get("required", []))
        missing = required - set(value)
        if missing:
            raise ContractError("schema_validation", f"{path} is missing {sorted(missing)}")
        if schema.get("additionalProperties") is False:
            unknown = set(value) - set(properties)
            if unknown:
                raise ContractError("schema_validation", f"{path} has unknown fields {sorted(unknown)}")
        elif isinstance(schema.get("additionalProperties"), dict):
            for key in set(value) - set(properties):
                validate_instance(value[key], schema["additionalProperties"], f"{path}.{key}", _root=root)
        if isinstance(schema.get("propertyNames"), dict):
            for key in value:
                validate_instance(key, schema["propertyNames"], f"{path}.<property>", _root=root)
        for key, child in value.items():
            child_schema = properties.get(key)
            if isinstance(child_schema, dict):
                validate_instance(child, child_schema, f"{path}.{key}", _root=root)
        if len(value) < int(schema.get("minProperties", 0)):
            raise ContractError("schema_validation", f"{path} has too few properties")
        if len(value) > int(schema.get("maxProperties", len(value))):
            raise ContractError("schema_validation", f"{path} has too many properties")
    if isinstance(value, list):
        minimum = int(schema.get("minItems", 0))
        maximum = int(schema.get("maxItems", len(value)))
        if not minimum <= len(value) <= maximum:
            raise ContractError("schema_validation", f"{path} array length is invalid")
        if schema.get("uniqueItems") and len({repr(item) for item in value}) != len(value):
            raise ContractError("schema_validation", f"{path} array items are not unique")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, child in enumerate(value):
                validate_instance(child, item_schema, f"{path}[{index}]", _root=root)
        for index, child_schema in enumerate(schema.get("prefixItems", [])):
            if index < len(value):
                validate_instance(value[index], child_schema, f"{path}[{index}]", _root=root)
    if isinstance(value, str):
        if len(value) < int(schema.get("minLength", 0)) or len(value) > int(schema.get("maxLength", len(value))):
            raise ContractError("schema_validation", f"{path} string length is invalid")
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            import re
            if re.fullmatch(pattern, value) is None:
                raise ContractError("schema_validation", f"{path} does not match pattern")
        format_name = schema.get("format")
        if format_name == "uri" and (not urlparse(value).scheme or not urlparse(value).netloc):
            raise ContractError("schema_validation", f"{path} is not an absolute URI")
        if format_name == "date-time":
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as error:
                raise ContractError("schema_validation", f"{path} is not date-time") from error
    if type(value) in {int, float}:
        if isinstance(value, float) and not math.isfinite(value):
            raise ContractError("schema_validation", f"{path} must be finite")
        if "minimum" in schema and value < schema["minimum"]:
            raise ContractError("schema_validation", f"{path} is below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            raise ContractError("schema_validation", f"{path} exceeds maximum")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            raise ContractError("schema_validation", f"{path} is not above exclusive minimum")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            raise ContractError("schema_validation", f"{path} is not below exclusive maximum")
        if "multipleOf" in schema and value % schema["multipleOf"] != 0:
            raise ContractError("schema_validation", f"{path} is not a valid multiple")


def _accepts(value: object, schema: object, path: str, root: dict[str, object]) -> bool:
    if not isinstance(schema, dict):
        return False
    try:
        validate_instance(value, schema, path, _root=root)
    except ContractError:
        return False
    return True


def _matches_type(value: object, declared: object) -> bool:
    names = declared if isinstance(declared, list) else [declared]
    return any(
        (name == "null" and value is None)
        or (name == "object" and isinstance(value, dict))
        or (name == "array" and isinstance(value, list))
        or (name == "string" and isinstance(value, str))
        or (name == "boolean" and type(value) is bool)
        or (name == "integer" and type(value) is int)
        or (name == "number" and type(value) in {int, float})
        for name in names
    )
