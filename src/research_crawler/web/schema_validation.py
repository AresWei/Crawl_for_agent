"""Deterministic schema validation and execution on original HTML.

Crawl4AI commit 838869bdda93f25e6d50b3f50ae9577d9b19a586,
extraction_strategy.py:1366-1987. Apache-2.0; LICENSE.crawl4ai and NOTICE.
Changes: strict source-only selector grammar and original-HTML execution.
Model-based schema inference was removed together with the local model.
"""
from __future__ import annotations

import json
import re

from .extraction_strategy import JsonCssExtractionStrategy, JsonXPathExtractionStrategy, JsonLxmlExtractionStrategy

STRATEGIES = {"css": JsonCssExtractionStrategy, "xpath": JsonXPathExtractionStrategy,
              "lxml": JsonLxmlExtractionStrategy}

def validate_structure(schema):
    """Allow only source-derived fields; never execute generated expressions."""
    if not isinstance(schema, dict) or set(schema) - {"name", "baseSelector", "fields", "baseFields"}:
        raise ValueError("schema must contain only name, baseSelector, fields and optional baseFields")
    if not isinstance(schema.get("baseSelector"), str) or not 1 <= len(schema["baseSelector"]) <= 500:
        raise ValueError("baseSelector must be nonempty and at most 500 characters")
    if "name" in schema and (not isinstance(schema["name"], str) or len(schema["name"]) > 100):
        raise ValueError("schema name must be a short string")
    count = 0

    def fields_check(fields, depth=0):
        nonlocal count
        if depth > 4 or not isinstance(fields, list) or not fields:
            raise ValueError("fields must be a nonempty array with nesting depth at most 4")
        names = set()
        for field in fields:
            count += 1
            if count > 40 or not isinstance(field, dict):
                raise ValueError("schema supports at most 40 fields")
            if set(field) - {"name", "selector", "type", "attribute", "fields"}:
                raise ValueError("generated defaults, values, transformations and executable fields are forbidden")
            name, kind = field.get("name"), field.get("type")
            if not isinstance(name, str) or not 1 <= len(name) <= 100 or "." in name or name in names:
                raise ValueError("field names must be unique nonempty strings")
            names.add(name)
            if kind not in {"text", "html", "attribute", "nested", "list", "nested_list"}:
                raise ValueError("unsupported generated field type")
            if "selector" in field and (not isinstance(field["selector"], str) or not 1 <= len(field["selector"]) <= 500):
                raise ValueError("omit selector for self; other selectors must be nonempty and bounded")
            if kind == "attribute" and (not isinstance(field.get("attribute"), str) or not re.fullmatch(r"[\w:-]{1,100}", field["attribute"])):
                raise ValueError("attribute fields require an attribute name")
            if kind in {"nested", "list", "nested_list"}:
                if "selector" not in field:
                    raise ValueError("nested fields require a selector")
                fields_check(field.get("fields"), depth + 1)
            elif "fields" in field:
                raise ValueError("leaf fields cannot contain fields")
    fields_check(schema.get("fields"))
    if "baseFields" in schema:
        fields_check(schema["baseFields"])
        if {f["name"] for f in schema["fields"]} & {f["name"] for f in schema["baseFields"]}:
            raise ValueError("baseFields and fields cannot overwrite each other")
    return schema


def _target_paths(target, prefix=""):
    if isinstance(target, list):
        return _target_paths(target[0], prefix) if target and isinstance(target[0], (dict, list)) else ([prefix.rstrip(".")] if prefix else [])
    if isinstance(target, dict):
        result = []
        for key, value in target.items():
            name = prefix + key
            result.extend(_target_paths(value, name + ".") if isinstance(value, (dict, list)) and value else [name])
        return result
    return []


def _schema_paths(fields, prefix=""):
    result = []
    for field in fields:
        name = prefix + field["name"]
        result.extend(_schema_paths(field["fields"], name + ".") if "fields" in field else [name])
    return result


def _values(node, path):
    if isinstance(node, list):
        return [value for item in node for value in _values(item, path)]
    if not path:
        return [node]
    if not isinstance(node, dict):
        return []
    return _values(node.get(path[0]), path[1:])


def validate_extract(schema, html, selector_type, *, target_json=None, max_records=100, max_output_chars=200000):
    """Run migrated upstream extraction against ORIGINAL HTML, never model values.

    A schema is usable only if every declared leaf and target leaf has actual
    data somewhere. This is extraction coverage, not semantic correctness.
    """
    diagnostics = {"success": False, "issues": [], "base_elements_found": 0, "field_details": []}
    try:
        validate_structure(schema)
        strategy = STRATEGIES[selector_type](schema)
        select = strategy._get_elements
        remaining_nodes, selector_limited = 10000, False
        def bounded_select(element, selector):
            nonlocal remaining_nodes, selector_limited
            if remaining_nodes <= 0:
                selector_limited = True
                return []
            elements = select(element, selector)
            if len(elements) > remaining_nodes:
                selector_limited = True
            selected = elements[:remaining_nodes]
            remaining_nodes -= len(selected)
            return selected
        strategy._get_elements = bounded_select
        parsed = strategy._parse_html(html)
        bases = strategy._get_base_elements(parsed, schema["baseSelector"])
        diagnostics["base_elements_found"] = len(bases)
        if not bases:
            diagnostics["issues"].append("baseSelector matched zero elements")
            return [], diagnostics
        # Original _extract_item/_extract_single_field methods are retained;
        # avoid materializing every base record before applying record budget.
        records, output_chars = [], 0
        for element in bases[:max_records]:
            row = {f["name"]: strategy._extract_single_field(element, f) for f in schema.get("baseFields", [])}
            row.update(strategy._extract_item(element, schema["fields"]))
            if row:
                output_chars += len(json.dumps(row, ensure_ascii=False))
                if output_chars > max_output_chars:
                    diagnostics["output_limit_reached"] = True
                    break
                records.append(row)
        if selector_limited:
            diagnostics["issues"].append("selector_node_budget")
        paths = _schema_paths(schema.get("baseFields", []) + schema["fields"])
        missing = sorted(set(_target_paths(target_json)) - set(paths))
        if missing:
            diagnostics["issues"].append("target fields absent: " + ", ".join(missing))
        for path in paths:
            populated = sum(any(v is not None and v != "" and v != [] and v != {} for v in _values(row, path.split("."))) for row in records)
            diagnostics["field_details"].append({"name": path, "populated_count": populated, "total_count": len(records)})
            if not populated:
                diagnostics["issues"].append("field empty: " + path)
        diagnostics["success"] = bool(records) and not diagnostics["issues"]
        diagnostics["record_limit_reached"] = len(bases) > max_records
        return records, diagnostics
    except Exception as error:
        # Selector syntax errors and invalid schemas are diagnostics for bounded
        # correction. Never emit arbitrary source values in exception messages.
        diagnostics["issues"].append(str(error)[:300] if isinstance(error, ValueError) else type(error).__name__)
        return [], diagnostics


