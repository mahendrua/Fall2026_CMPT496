"""
Deterministic Python declaration checks for LLM file summaries.

Filters invented types, class-body methods, and module-level functions
using Tree-sitter. Does not rewrite summary text, PlantUML, relationships,
dependencies, properties, or business-rule prose.

Directory-level (G2) rules are filtered against live Python sources under the
directory being summarized. Chroma summary paths are not treated as provenance.
"""
from __future__ import annotations

import os
import re
import tokenize
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

import tree_sitter_language_pack as tslp
from tree_sitter import Node, Parser

from agent.crawl_config import ACCEPTABLE_EXTENSIONS, prune
from agent.structured_output.directory_output import BusinessRulesOutput
from agent.structured_output.file_summary_output import FileSummaryOutput
from backend.progress_logging import progress

_DROPPED_RULE_LIMIT = 80

_PARSER: Parser | None = None


@dataclass
class PythonDeclarations:
    """
    Qualified class names -> direct method names; module-level functions.

    Also used for JavaScript (language="javascript"). uncertain_names holds
    top-level names a collector could not classify (JavaScript objects,
    constructor functions, CommonJS exports); grounding never drops a summary
    entry with one of those names. Python never fills it.
    """

    classes: dict[str, set[str]] = field(default_factory=dict)
    module_functions: set[str] = field(default_factory=set)
    parse_error: bool = False
    open_classes: set[str] = field(default_factory=set)
    extra_members: dict[str, set[str]] = field(default_factory=dict)
    language: str = "python"
    uncertain_names: set[str] = field(default_factory=set)

    # Language-neutral names, as in Ian's SourceDeclarations.
    @property
    def types(self) -> dict[str, set[str]]:
        return self.classes

    @property
    def functions(self) -> set[str]:
        return self.module_functions

    @property
    def open_types(self) -> set[str]:
        return self.open_classes


def _python_parser() -> Parser:
    global _PARSER
    if _PARSER is None:
        _PARSER = Parser(tslp.get_language("python"))
    return _PARSER


def _node_name(node: Node) -> str | None:
    for child in node.children:
        if child.type == "identifier":
            return child.text.decode("utf-8")
    return None


def _unwrap_definition(node: Node) -> Node | None:
    if node.type in ("function_definition", "class_definition"):
        return node
    if node.type != "decorated_definition":
        return None
    for child in node.named_children:
        if child.type in ("function_definition", "class_definition"):
            return child
    return None


def _iter_block_definitions(owner: Node):
    block = None
    for child in owner.named_children:
        if child.type == "block":
            block = child
            break
    if block is None:
        return
    for child in block.named_children:
        inner = _unwrap_definition(child)
        if inner is not None:
            yield inner


_OPEN_LOOKUP_METHODS = frozenset({"__getattr__", "__getattribute__"})


def _class_is_open(class_node: Node) -> bool:
    """True when inheritance, metaclass, or class decorators make members unverifiable."""
    if class_node.parent is not None and class_node.parent.type == "decorated_definition":
        return True
    for child in class_node.named_children:
        if child.type == "argument_list" and child.named_child_count > 0:
            return True
    return False


def _direct_call_name(node: Node) -> str | None:
    if node.type != "call" or not node.named_children:
        return None
    func = node.named_children[0]
    if func.type == "identifier":
        return func.text.decode("utf-8")
    return None


def _statement_has_exec_call(node: Node) -> bool:
    for child in _walk_nodes(node):
        if _direct_call_name(child) == "exec":
            return True
    return False


def _class_body_has_exec(class_node: Node) -> bool:
    """True when the class body itself calls exec(), injecting members dynamically."""
    block = None
    for child in class_node.named_children:
        if child.type == "block":
            block = child
            break
    if block is None:
        return False
    for child in block.named_children:
        inner = _unwrap_definition(child)
        if inner is not None:
            continue
        if _statement_has_exec_call(child):
            return True
    return False


def _assignment_name(node: Node) -> str | None:
    if node.type == "identifier":
        return node.text.decode("utf-8")
    if node.type == "pattern_list":
        return None
    return None


def _record_class_body_bindings(class_node: Node, qualname: str, declarations: PythonDeclarations) -> None:
    members = declarations.extra_members.setdefault(qualname, set())
    block = None
    for child in class_node.named_children:
        if child.type == "block":
            block = child
            break
    if block is None:
        return
    for child in block.named_children:
        stmt = child
        if stmt.type == "expression_statement" and stmt.named_child_count:
            stmt = stmt.named_children[0]
        if stmt.type in ("assignment", "augmented_assignment", "typed_assignment"):
            left = stmt.named_children[0] if stmt.named_children else None
            name = _assignment_name(left) if left is not None else None
            if name:
                members.add(name)


def _walk_nodes(node: Node):
    yield node
    for child in node.children:
        yield from _walk_nodes(child)


def _record_dynamic_attachments(root: Node, declarations: PythonDeclarations) -> None:
    simple_index = _simple_name_index(list(declarations.classes))

    def resolve_owner(name: str) -> str | None:
        if name in declarations.classes:
            return name
        matches = simple_index.get(name, [])
        if len(matches) == 1:
            return matches[0]
        return None

    for node in _walk_nodes(root):
        if node.type == "assignment" and node.named_children:
            left = node.named_children[0]
            if left.type == "attribute" and left.named_child_count >= 2:
                obj = left.named_children[0]
                attr = left.named_children[-1]
                if obj.type == "identifier" and attr.type == "identifier":
                    owner = resolve_owner(obj.text.decode("utf-8"))
                    if owner:
                        declarations.extra_members.setdefault(owner, set()).add(
                            attr.text.decode("utf-8")
                        )
        if node.type == "call":
            func = node.named_children[0] if node.named_children else None
            args = None
            for child in node.named_children:
                if child.type == "argument_list":
                    args = child
                    break
            if (
                func is not None
                and func.type == "identifier"
                and func.text == b"setattr"
                and args is not None
                and args.named_child_count >= 2
            ):
                target, member = args.named_children[0], args.named_children[1]
                if target.type == "identifier" and member.type == "string":
                    owner = resolve_owner(target.text.decode("utf-8"))
                    raw = member.text.decode("utf-8").strip("'\"")
                    if owner and raw.isidentifier():
                        declarations.extra_members.setdefault(owner, set()).add(raw)


def _class_qualname(class_node: Node) -> str | None:
    name = _node_name(class_node)
    if not name:
        return None
    parts = [name]
    current = class_node.parent
    while current is not None:
        if current.type == "class_definition":
            parent_name = _node_name(current)
            if parent_name:
                parts.append(parent_name)
        current = current.parent
    return ".".join(reversed(parts))


def collect_python_declarations(source_text: str) -> PythonDeclarations:
    """
    Walk one Python file's Tree-sitter AST.

    Nested functions are ignored. Methods of nested classes are stored under
    a dotted owner (Outer.Inner) so they are not treated as Outer methods.
    """
    source = source_text.removeprefix("\ufeff")
    tree = _python_parser().parse(source.encode("utf-8"))
    if tree.root_node.has_error:
        return PythonDeclarations(parse_error=True)

    declarations = PythonDeclarations()
    root = tree.root_node

    def walk_class(class_node: Node) -> None:
        qualname = _class_qualname(class_node)
        if not qualname:
            return
        methods: set[str] = set()
        for inner in _iter_block_definitions(class_node):
            if inner.type == "function_definition":
                method_name = _node_name(inner)
                if method_name:
                    methods.add(method_name)
            elif inner.type == "class_definition":
                walk_class(inner)
        declarations.classes[qualname] = methods
        _record_class_body_bindings(class_node, qualname, declarations)
        if (
            _class_is_open(class_node)
            or bool(_OPEN_LOOKUP_METHODS & methods)
            or _class_body_has_exec(class_node)
        ):
            declarations.open_classes.add(qualname)

    for child in root.named_children:
        inner = _unwrap_definition(child)
        if inner is None:
            continue
        if inner.type == "function_definition":
            func_name = _node_name(inner)
            if func_name:
                declarations.module_functions.add(func_name)
        elif inner.type == "class_definition":
            walk_class(inner)

    _record_dynamic_attachments(root, declarations)
    return declarations



# ---------------------------------------------------------------------------
# JavaScript declarations (audit M13)
# ---------------------------------------------------------------------------
# Ported from Ian's collector (8e927fc), which ff87720 removed. JavaScript
# declares things in more ways than a parser can classify for certain
# (constructor functions, object-literal modules, CommonJS exports), so every
# top-level name it cannot classify is recorded in uncertain_names, and
# grounding keeps anything with one of those names instead of dropping it.

_JS_PARSERS: dict[str, Parser] = {}

GROUNDED_SUFFIXES = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
}

# JavaScript and TypeScript files import each other, so a directory mixing
# them is still one grounding scope.
JS_FAMILY = frozenset({"javascript", "typescript", "tsx"})

# Calls that add members to a class at run time: a class named in one is open.
_JS_DYNAMIC_MEMBERS = re.compile(
    r"\bObject\.(?:assign|defineProperty|defineProperties|setPrototypeOf)\(\s*([A-Za-z_$][\w$]*)"
)


def _javascript_parser(grammar: str = "javascript") -> Parser:
    if grammar not in _JS_PARSERS:
        _JS_PARSERS[grammar] = Parser(tslp.get_language(grammar))
    return _JS_PARSERS[grammar]


def _js_text(node: Node | None) -> str | None:
    return node.text.decode("utf-8") if node is not None else None


_TS_NAMED_DECLARATIONS = (
    "interface_declaration", "type_alias_declaration", "enum_declaration",
    "internal_module", "module", "ambient_declaration",
)


def _js_member_root(node: Node) -> Node:
    """The leftmost object of a.b.c (a), for module.exports.x / exports.x."""
    while node is not None and node.type == "member_expression":
        node = node.child_by_field_name("object")
    return node


def collect_typescript_declarations(source_text: str) -> PythonDeclarations:
    """TypeScript (.ts): the JavaScript collector with the TypeScript grammar."""
    return collect_javascript_declarations(source_text, grammar="typescript")


def collect_tsx_declarations(source_text: str) -> PythonDeclarations:
    """TypeScript with JSX (.tsx)."""
    return collect_javascript_declarations(source_text, grammar="tsx")


def collect_javascript_declarations(source_text: str, grammar: str = "javascript") -> PythonDeclarations:
    """
    Collect JavaScript classes, methods, and file-level functions.

    Nested classes are stored using qualified names. Classes with inheritance
    are marked open because inherited members cannot be verified from this
    file alone. Methods attached later (Account.prototype.x = function,
    Account.create = function) are recorded as extra members.
    """
    source = source_text.removeprefix("\ufeff")
    tree = _javascript_parser(grammar).parse(source.encode("utf-8"))

    if tree.root_node.has_error:
        return PythonDeclarations(parse_error=True, language=grammar)

    declarations = PythonDeclarations(language=grammar)
    root = tree.root_node

    def walk_class(class_node: Node, parent_qualname: str | None = None, declared_name: str | None = None) -> None:
        name = declared_name or _js_text(class_node.child_by_field_name("name"))
        if not name:
            return
        qualname = f"{parent_qualname}.{name}" if parent_qualname else name
        methods: set[str] = set()

        body = class_node.child_by_field_name("body")
        if body is None:
            body = next((child for child in class_node.named_children if child.type == "class_body"), None)
        if body is not None:
            for child in body.named_children:
                if child.type == "method_definition":
                    method_name = _js_text(child.child_by_field_name("name"))
                    if method_name:
                        methods.add(method_name)
                    find_nested_classes(child, qualname)
                elif child.type in ("class_declaration", "abstract_class_declaration"):
                    walk_class(child, qualname)
                else:
                    find_nested_classes(child, qualname)

        declarations.classes[qualname] = methods
        if any(child.type == "class_heritage" for child in class_node.named_children):
            declarations.open_classes.add(qualname)

    def find_nested_classes(node: Node, parent_qualname: str) -> None:
        for child in node.named_children:
            if child.type in ("class_declaration", "abstract_class_declaration"):
                walk_class(child, parent_qualname)
            else:
                find_nested_classes(child, parent_qualname)

    def object_keys(node: Node) -> None:
        for pair in node.named_children:
            key = pair.child_by_field_name("key") if pair.type == "pair" else (
                pair.child_by_field_name("name") if pair.type == "method_definition" else
                pair if pair.type == "shorthand_property_identifier" else None)
            if key is not None:
                declarations.uncertain_names.add(_js_text(key).strip("'\""))

    def variable_declarators(statement: Node) -> None:
        for declaration in statement.named_children:
            if declaration.type != "variable_declarator":
                continue
            name_node = declaration.child_by_field_name("name")
            value_node = declaration.child_by_field_name("value")
            if name_node is None or name_node.type != "identifier":
                continue
            name = _js_text(name_node)
            declarations.uncertain_names.add(name)
            if value_node is None:
                continue
            if value_node.type == "class":
                walk_class(value_node, declared_name=name)
            elif value_node.type in ("arrow_function", "function_expression", "function"):
                declarations.module_functions.add(name)

    for child in root.named_children:
        # Exported declarations wrap the actual declaration.
        if child.type == "export_statement":
            inner = next(
                (node for node in child.named_children if node.type in (
                    "function_declaration", "generator_function_declaration", "class_declaration",
                    "abstract_class_declaration", "lexical_declaration", "variable_declaration",
                    *_TS_NAMED_DECLARATIONS)),
                None,
            )
            if inner is None:
                continue
            child = inner

        if child.type in ("function_declaration", "generator_function_declaration"):
            name = _js_text(child.child_by_field_name("name"))
            if name:
                declarations.module_functions.add(name)

        elif child.type in ("class_declaration", "abstract_class_declaration"):
            walk_class(child)

        elif child.type in _TS_NAMED_DECLARATIONS:
            # interface / type / enum / namespace: real names, but not classes
            # with methods this collector can check, so kept as uncertain.
            name = _js_text(child.child_by_field_name("name"))
            if name:
                declarations.uncertain_names.add(name)

        elif child.type in ("lexical_declaration", "variable_declaration"):
            variable_declarators(child)

        elif child.type == "expression_statement":
            assignment = next((node for node in child.named_children if node.type == "assignment_expression"), None)
            if assignment is None:
                continue
            left = assignment.child_by_field_name("left")
            right = assignment.child_by_field_name("right")
            if left is None or right is None or left.type != "member_expression":
                continue

            object_node = left.child_by_field_name("object")
            property_node = left.child_by_field_name("property")
            root_name = _js_text(_js_member_root(left))

            # CommonJS: module.exports = {...}, module.exports.x = ..., exports.x = ...
            if root_name in ("module", "exports"):
                if right.type == "object":
                    object_keys(right)
                if property_node is not None and _js_text(property_node) != "exports":
                    declarations.uncertain_names.add(_js_text(property_node))
                continue

            if right.type not in ("function_expression", "arrow_function", "function") or property_node is None:
                if object_node is not None and object_node.type == "identifier":
                    declarations.uncertain_names.add(_js_text(object_node))
                continue

            if object_node is not None and object_node.type == "identifier":
                # Account.create = function() {}
                class_name = _js_text(object_node)
            elif object_node is not None and object_node.type == "member_expression":
                # Account.prototype.withdraw = function() {}
                prototype_object = object_node.child_by_field_name("object")
                prototype_property = object_node.child_by_field_name("property")
                if (
                    prototype_object is None
                    or prototype_property is None
                    or _js_text(prototype_property) != "prototype"
                    or prototype_object.type != "identifier"
                ):
                    continue
                class_name = _js_text(prototype_object)
            else:
                continue

            declarations.extra_members.setdefault(class_name, set()).add(_js_text(property_node))

    # Object.assign(Cart.prototype, mixin) and similar add members this
    # collector cannot list: such a class is open.
    for match in _JS_DYNAMIC_MEMBERS.finditer(source):
        name = match.group(1)
        for qualname in list(declarations.classes):
            if qualname.rsplit(".", 1)[-1] == name:
                declarations.open_classes.add(qualname)
        declarations.uncertain_names.add(name)

    return declarations


DECLARATION_COLLECTORS = {
    "python": collect_python_declarations,
    "javascript": collect_javascript_declarations,
    "typescript": collect_typescript_declarations,
    "tsx": collect_tsx_declarations,
}


def collect_source_declarations(source_text: str, language: str) -> PythonDeclarations | None:
    """Declarations from the collector for `language`; None when there is none."""
    collector = DECLARATION_COLLECTORS.get(language)
    return collector(source_text) if collector else None


def _grounding_language(file_path: str) -> str | None:
    return GROUNDED_SUFFIXES.get(Path(file_path).suffix.lower())


def _simple_name_index(qualified_names: list[str]) -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    for qualname in qualified_names:
        simple = qualname.rsplit(".", 1)[-1]
        index.setdefault(simple, []).append(qualname)
    return index


def _matching_class_owners(type_name: str, declarations: PythonDeclarations) -> list[str]:
    """Qualified owners that could match an LLM type name. Exact key first."""
    if type_name in declarations.classes:
        return [type_name]
    return list(_simple_name_index(list(declarations.classes)).get(type_name, []))


def validate_file_summary_against_source(
    summary: FileSummaryOutput,
    file_path: str,
    source_text: str,
) -> FileSummaryOutput:
    """
    Drop Python and JavaScript types, methods, and top-level functions that
    are not declared.

    Other languages are unchanged. Syntax errors skip filtering.
    """
    language = _grounding_language(file_path)
    if language is None:
        return summary

    try:
        declarations = collect_source_declarations(source_text, language)
    except Exception as exc:
        progress(
            f"Skipped declaration grounding for {Path(file_path).name}: parse failed ({exc})"
        )
        return summary

    if declarations.parse_error:
        progress(
            f"Skipped declaration grounding for {Path(file_path).name}: source has syntax errors"
        )
        return summary

    dropped: list[str] = []
    kept_types = []
    for type_summary in summary.types:
        owners = _matching_class_owners(type_summary.name, declarations)
        if not owners:
            if type_summary.name in declarations.uncertain_names or type_summary.name in declarations.extra_members:
                kept_types.append(type_summary)    # declared, just not as a class: keep as written
                continue
            dropped.append(f"type {type_summary.name}")
            continue
        if len(owners) > 1:
            for method in type_summary.methods:
                dropped.append(f"method {type_summary.name}.{method.name}")
            type_summary.methods = []
            kept_types.append(type_summary)
            continue
        allowed_methods = declarations.classes[owners[0]]
        if declarations.language in JS_FAMILY and owners[0] in declarations.open_classes:
            # extends something, or gets members at run time: inherited
            # methods cannot be checked from this file, so none are dropped.
            kept_types.append(type_summary)
            continue
        if declarations.language in JS_FAMILY:
            allowed_methods = allowed_methods | declarations.extra_members.get(owners[0], set())
        kept_methods = []
        for method in type_summary.methods:
            if method.name in allowed_methods:
                kept_methods.append(method)
            else:
                dropped.append(f"method {type_summary.name}.{method.name}")
        type_summary.methods = kept_methods
        kept_types.append(type_summary)
    summary.types = kept_types

    kept_functions = []
    for function in summary.functions:
        if function.name in declarations.module_functions or function.name in declarations.uncertain_names:
            kept_functions.append(function)
        else:
            dropped.append(f"function {function.name}")
    summary.functions = kept_functions

    if dropped:
        progress(
            "Dropped ungrounded declarations in "
            f"{Path(file_path).name}: {', '.join(dropped)}"
        )
    return summary


def explicit_method_calls(rule_text: str) -> list[tuple[str, str]]:
    """
    Tokenize rule text for call-like refs: Owner.method( or Outer.Inner.method(.

    Bare Class.member without '(' is ignored so ordinary dotted prose is kept.
    """
    try:
        tokens = [
            token
            for token in tokenize.tokenize(BytesIO(rule_text.encode("utf-8")).readline)
            if token.type not in (tokenize.ENCODING, tokenize.ENDMARKER, tokenize.NL, tokenize.NEWLINE)
        ]
    except tokenize.TokenError:
        return []

    calls: list[tuple[str, str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.type != tokenize.NAME:
            index += 1
            continue
        parts = [token.string]
        cursor = index + 1
        while (
            cursor + 1 < len(tokens)
            and tokens[cursor].string == "."
            and tokens[cursor + 1].type == tokenize.NAME
        ):
            parts.append(tokens[cursor + 1].string)
            cursor += 2
        if (
            len(parts) >= 2
            and cursor < len(tokens)
            and tokens[cursor].string == "("
        ):
            calls.append((".".join(parts[:-1]), parts[-1]))
            index = cursor + 1
            continue
        index += 1
    return calls


def _truncate_rule(rule_text: str) -> str:
    text = " ".join(rule_text.split())
    if len(text) <= _DROPPED_RULE_LIMIT:
        return text
    return text[: _DROPPED_RULE_LIMIT - 3] + "..."


def _rule_is_contradicted(rule_text: str, declarations: PythonDeclarations) -> bool:
    for owner, method in explicit_method_calls(rule_text):
        owners = _matching_class_owners(owner, declarations)
        if len(owners) != 1:
            continue
        qualname = owners[0]
        if qualname in declarations.open_classes:
            continue
        declared = declarations.classes.get(qualname, set())
        extra = declarations.extra_members.get(qualname, set())
        if method in declared or method in extra:
            continue
        return True
    return False


def filter_business_rules_against_source(
    summary: FileSummaryOutput,
    file_path: str,
    source_text: str,
) -> FileSummaryOutput:
    """
    Drop G1 rules that call a local class method that is not declared.

    Uncertain rules (imports, inheritance, dynamic members, attributes,
    ambiguous owners, syntax errors) are kept. Files other than Python and
    JavaScript are unchanged.
    """
    language = _grounding_language(file_path)
    if language is None:
        return summary

    try:
        declarations = collect_source_declarations(source_text, language)
    except Exception as exc:
        progress(
            f"Skipped business-rule grounding for {Path(file_path).name}: parse failed ({exc})"
        )
        return summary

    if declarations.parse_error:
        progress(
            f"Skipped business-rule grounding for {Path(file_path).name}: source has syntax errors"
        )
        return summary

    kept = []
    dropped: list[str] = []
    for rule in summary.business_rules:
        try:
            contradicted = _rule_is_contradicted(rule.rule, declarations)
        except Exception as exc:
            progress(
                f"Skipped business-rule grounding for {Path(file_path).name}: "
                f"rule analysis failed ({exc})"
            )
            kept.append(rule)
            continue
        if contradicted:
            dropped.append(_truncate_rule(rule.rule))
        else:
            kept.append(rule)
    summary.business_rules = kept
    if dropped:
        progress(
            "Dropped ungrounded business rules in "
            f"{Path(file_path).name}: {'; '.join(dropped)}"
        )
    return summary


_MIXED_LANGUAGE_EXTENSIONS = frozenset(ACCEPTABLE_EXTENSIONS) - {".py", ".md"}


@dataclass
class _DirectoryPythonScope:
    python_only: bool = False
    coverage_uncertain: bool = False
    file_declarations: list[PythonDeclarations] = field(default_factory=list)
    language: str = "python"


# Files that declare nothing a business rule can call, so they do not make a
# JavaScript/TypeScript directory mixed. (Python keeps its original rule:
# anything but .md is mixed.)
_JS_SCOPE_IGNORED = frozenset({".md", ".css"})


def _collect_directory_python_scope(directory_abs_path: str) -> _DirectoryPythonScope:
    """
    Walk live source files under a directory.

    The scope is grounded when every code file belongs to one family: Python,
    or JavaScript/TypeScript (which import each other). Coverage is uncertain
    when the walk or any read/parse fails. Anything else is mixed language
    and left unchecked.
    """
    root = Path(directory_abs_path)
    if not root.is_dir():
        return _DirectoryPythonScope(coverage_uncertain=True)

    paths: dict[str, list[Path]] = {"python": [], "js": []}
    other_suffixes: set[str] = set()
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            prune(dirpath, dirnames)
            for name in filenames:
                suffix = Path(name).suffix.lower()
                full = Path(dirpath) / name
                if suffix == ".py":
                    paths["python"].append(full)
                elif GROUNDED_SUFFIXES.get(suffix) in JS_FAMILY:
                    paths["js"].append(full)
                elif suffix in _MIXED_LANGUAGE_EXTENSIONS:
                    other_suffixes.add(suffix)
    except Exception as exc:
        progress(
            f"Skipped G2 business-rule grounding for {root.name}: "
            f"directory scan failed ({exc})"
        )
        return _DirectoryPythonScope(coverage_uncertain=True)

    if paths["python"] and not paths["js"] and not other_suffixes:
        family, files = "python", paths["python"]
    elif paths["js"] and not paths["python"] and not (other_suffixes - _JS_SCOPE_IGNORED):
        family, files = "javascript", paths["js"]
    else:
        return _DirectoryPythonScope(python_only=False)

    file_declarations: list[PythonDeclarations] = []
    for path in files:
        try:
            source_text = path.read_text(encoding="utf-8")
            declarations = collect_source_declarations(source_text, _grounding_language(str(path)))
        except Exception as exc:
            progress(
                f"Skipped G2 business-rule grounding for {root.name}: "
                f"{path.name} could not be read or parsed ({exc})"
            )
            return _DirectoryPythonScope(python_only=True, coverage_uncertain=True, language=family)
        if declarations is None or declarations.parse_error:
            progress(
                f"Skipped G2 business-rule grounding for {root.name}: "
                f"{path.name} has syntax errors"
            )
            return _DirectoryPythonScope(python_only=True, coverage_uncertain=True, language=family)
        file_declarations.append(declarations)

    # python_only means "one grounded family" (kept for existing callers).
    return _DirectoryPythonScope(
        python_only=True,
        file_declarations=file_declarations,
        language=family,
    )


def _directory_rule_is_contradicted(
    rule_text: str,
    file_declarations: list[PythonDeclarations],
) -> bool:
    """
    True when a call-like owner.method( is missing from every matching class.

    Each file's declarations stay separate so same-named classes are not merged.
    Unknown or module-prefixed owners that do not match a local class are kept.
    """
    for owner, method in explicit_method_calls(rule_text):
        matches: list[tuple[PythonDeclarations, str]] = []
        for declarations in file_declarations:
            for qualname in _matching_class_owners(owner, declarations):
                matches.append((declarations, qualname))
        if not matches:
            continue
        # Also declared some other way in the directory (a JavaScript
        # object, interface, or extra members): uncertain, so kept.
        if any(
            owner in declarations.uncertain_names or method in declarations.extra_members.get(owner, set())
            for declarations in file_declarations
        ):
            continue
        all_closed_and_missing = True
        for declarations, qualname in matches:
            if declarations.parse_error or qualname in declarations.open_classes:
                all_closed_and_missing = False
                break
            declared = declarations.classes.get(qualname, set())
            extra = declarations.extra_members.get(qualname, set())
            if method in declared or method in extra:
                all_closed_and_missing = False
                break
        if all_closed_and_missing:
            return True
    return False


def _filter_rule_texts(
    rules: list[str],
    file_declarations: list[PythonDeclarations],
    directory_name: str,
    field_name: str,
) -> list[str]:
    kept: list[str] = []
    dropped: list[str] = []
    for text in rules:
        try:
            contradicted = _directory_rule_is_contradicted(text, file_declarations)
        except Exception as exc:
            progress(
                f"Skipped G2 business-rule grounding for {directory_name}: "
                f"{field_name} analysis failed ({exc})"
            )
            kept.append(text)
            continue
        if contradicted:
            dropped.append(_truncate_rule(text))
        else:
            kept.append(text)
    if dropped:
        progress(
            "Dropped ungrounded G2 business rules in "
            f"{directory_name}: {'; '.join(dropped)}"
        )
    return kept


def filter_directory_business_rules_against_source(
    output: BusinessRulesOutput,
    directory_abs_path: str,
    codebase_root: str,
) -> BusinessRulesOutput:
    """
    Drop G2 rules that call a local class method that is not declared.

    Directories whose code is all Python, or all JavaScript/TypeScript, with
    complete, parseable coverage are filtered, across every file in the
    directory (a class used in one file and declared in another).
    Mixed-language scopes, missing Python files, syntax errors, unreadable
    files, and walk failures leave the rules unchanged. Non-call-like prose
    and unknown owners are kept.
    """
    del codebase_root
    try:
        scope = _collect_directory_python_scope(directory_abs_path)
    except Exception as exc:
        progress(
            f"Skipped G2 business-rule grounding for "
            f"{Path(directory_abs_path).name}: scan failed ({exc})"
        )
        return output

    if not scope.python_only or scope.coverage_uncertain or not scope.file_declarations:
        return output

    directory_name = output.directory_name or Path(directory_abs_path).name
    output.observed_rules = _filter_rule_texts(
        output.observed_rules,
        scope.file_declarations,
        directory_name,
        "observed_rules",
    )
    output.inferred_rules = _filter_rule_texts(
        output.inferred_rules,
        scope.file_declarations,
        directory_name,
        "inferred_rules",
    )
    return output
