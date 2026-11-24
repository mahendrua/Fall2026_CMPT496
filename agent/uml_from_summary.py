"""
agent/uml_from_summary.py

PlantUML for a file summary, drawn from its structured fields (token
optimization PARSER_STRUCTURE).

The file-summary model used to write every type twice: once as structured
fields (properties, methods, parameters, visibility) and once as a PlantUML
snippet "that must match the structured fields exactly", plus a relationship
diagram repeating the relationships. Here both diagrams are generated from
the fields themselves, after source grounding has removed anything invented,
so the diagrams always match the summary and the model writes neither.

The notation follows the rules the prompt gave the model.
"""

from __future__ import annotations

import re

from backend.run_report_diagram import uml_visibility

_SYMBOL = {"public": "+", "private": "-", "protected": "#", "package": "~"}
_ARROWS = {
    "inheritance": "--|>",
    "composition": "*--",
    "aggregation": "o--",
    "association": "-->",
    "dependency": "..>",
}
_KEYWORD = {"class": "class", "enum": "enum", "interface": "interface", "struct": "struct"}


def _get(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _line(text) -> str:
    return " ".join(str(text or "").split())


def _name(text) -> str:
    """A name safe in a PlantUML declaration; quoted when it is not a plain identifier."""
    text = _line(text) or "Unnamed"
    return text if re.fullmatch(r"[A-Za-z_][\w.]*", text) else f'"{text}"'


def _visibility(member) -> str:
    return _SYMBOL.get(uml_visibility(_get(member, "visibility")), "")


def _parameter(param) -> str:
    direction = _get(param, "direction") or "in"
    text = f"{direction} {_line(_get(param, 'name'))}"
    if _get(param, "type"):
        text += f" : {_line(_get(param, 'type'))}"
    default = _get(param, "default")
    if default is not None and default != "":
        text += f" = {_line(default)}"
    return text


def _declaration(type_summary) -> str:
    kind = _get(type_summary, "kind") or "class"
    keyword = _KEYWORD.get(kind, "class")
    stereotype = "" if kind in _KEYWORD else f" <<{kind}>>"
    return f"{keyword} {_name(_get(type_summary, 'name'))}{stereotype}"


def type_plantuml(type_summary) -> str:
    """A standalone snippet for one type: its fields, methods and enum values."""
    lines = [_declaration(type_summary) + " {"]
    for value in _get(type_summary, "enum_values") or []:
        lines.append(f"  {_line(value)}")
    for prop in _get(type_summary, "properties") or []:
        text = f"{_visibility(prop)}{_line(_get(prop, 'name'))}"
        if _get(prop, "type"):
            text += f" : {_line(_get(prop, 'type'))}"
        lines.append("  " + ("{static} " if _get(prop, "is_static") else "") + text)
    for method in _get(type_summary, "methods") or []:
        params = ", ".join(_parameter(p) for p in _get(method, "parameters") or [])
        text = f"{_visibility(method)}{_line(_get(method, 'name'))}({params})"
        if _get(method, "return_type") and not _get(method, "is_constructor"):
            text += f" : {_line(_get(method, 'return_type'))}"
        lines.append("  " + ("{static} " if _get(method, "is_static") else "") + text)
    lines.append("}")
    return "\n".join(lines)


def relationship_plantuml(types, relationships) -> str:
    """The file's diagram: every in-file type declared, then its in-file relationships."""
    kinds = {_line(_get(t, "name")): _get(t, "kind") for t in types or []}
    lines = ["@startuml"]
    lines += [_declaration(t) for t in types or []]
    for rel in relationships or []:
        source, target = _line(_get(rel, "source")), _line(_get(rel, "target"))
        if not source or not target:
            continue
        kind = _get(rel, "relationship_type")
        arrow = _ARROWS.get(kind, "-->")
        if kind == "inheritance" and kinds.get(target) == "interface" and kinds.get(source) != "interface":
            arrow = "..|>"
        lines.append(f"{_name(source)} {arrow} {_name(target)}")
    lines.append("@enduml")
    return "\n".join(lines)


def fill_plantuml(summary):
    """Set every type's plantuml and the file's relationship_plantuml from the summary's fields."""
    for type_summary in summary.types:
        type_summary.plantuml = type_plantuml(type_summary)
    summary.relationship_plantuml = relationship_plantuml(summary.types, summary.relationships)
    return summary
