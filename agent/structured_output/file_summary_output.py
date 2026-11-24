"""
@file file_summary_output.py
@brief This file defines the FileSummaryOutput class, which is used to represent the structured output of a summary of a file's contents.
@details This file defines a nested structured output format for LLM summarization of a code file's contents, including separate classes for
function and class summaries
"""

from typing import Optional, Literal, Any
from pydantic import BaseModel, Field, ConfigDict

Visibility = str
ParamDirection = Literal["in", "out", "inout"]
TypeKind = Literal[
    "class",
    "enum",
    "interface",
    "struct",
    "trait",
    "union",
    "type_alias",
    "named_type",
    "record",
    "other",
]
RelationshipType = Literal["inheritance", "composition", "aggregation", "association", "dependency"]


class ParameterSummary(BaseModel):
    """
    @brief A pydantic BaseModel representing a summary of a function parameter.
    """
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., description="Parameter name.")
    type: Optional[str] = Field(None, description="Parameter type if known.")
    direction: ParamDirection = Field(..., description="Whether the parameter is input only (in), output only (out), or both read and modified (inout).")
    default: Any = Field(
        None,
        description="The parameter's declared default value, if any.",
    )

class MethodSummary(BaseModel):
    """
    @brief Represents a method or constructor.
    """
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., description="The method name.")
    description: str = Field(..., description="A short description of what the method does.")
    visibility: Optional[Visibility] = Field(None,description=(
        "Visibility or access modifier as expressed by the source language. "
        "Preserve language-specific distinctions where applicable. "
        "Use None when no meaningful visibility classification exists."
    ),)
    return_type: Optional[str] = Field(None,description="The return type if known.")
    parameters: list[ParameterSummary] = Field(default_factory=list,description="Parameters accepted by the method.")
    is_static: bool = Field(False,description="True if the method is static.")
    is_constructor: bool = Field(False,description="True if the method is a constructor.")

class FunctionSummary(BaseModel):
    """
    @brief A pydantic BaseModel representing a summary of a function defined in a code file.
    """
    model_config = ConfigDict(extra="forbid")
    # Required fields
    name: str = Field(..., description="The name of the function.")
    description: str = Field(..., description="A concise description of what the function does.")
    parameters: list[ParameterSummary] = Field(default_factory=list, description="Parameters accepted by the function.")
    calls: list[str] = Field(default_factory=list, description="Other functions or methods called by this function.")

    # Optional fields
    visibility: Optional[Visibility] = Field(
    None,
    description=(
        "Visibility or access modifier as expressed by the source language. "
        "Preserve language-specific distinctions where applicable. "
        "Use None when no meaningful visibility classification exists."
    ),)
    return_type: Optional[str] = Field(None, description="The return type, if known.")

class PropertySummary(BaseModel):
    """
    @brief A pydantic BaseModel representing a summary of a class property/field.
    """
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., description="The property or field name.")
    type: Optional[str] = Field(None,description="The property or field type if known.")
    description: str = Field(...,description="A short description of the property or field.")
    visibility: Optional[Visibility] = Field(None,description=(
        "Visibility or access modifier as expressed by the source language. "
        "Preserve language-specific distinctions where applicable. "
        "Use None when no meaningful visibility classification exists."
    ),)
    is_static: bool = Field(False,description="True if the property or field is static.")

class RelationshipSummary(BaseModel):
    """
    @brief Represents a UML relationship between two types.
    """
    model_config = ConfigDict(extra="forbid")
    source: str = Field(...,description="The source type in the relationship.")
    target: str = Field(...,description="The target type in the relationship.")
    relationship_type: RelationshipType = Field(...,description="The UML relationship type: inheritance, composition, aggregation, association, or dependency.")

class TypeSummary(BaseModel):
    """
    @brief Represents a type defined in the file.
    """
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., description="The type name.")
    kind: TypeKind = Field(
        ...,
        description=(
            "The language-appropriate kind of type declaration: "
            "class, enum, interface, struct, trait, union, "
            "type_alias, named_type, record, or other."
        ),
    )
    description: str = Field(...,description="A short description of the type.")
    properties: list[PropertySummary] = Field(default_factory=list,description="Properties or fields defined in the type.")
    methods: list[MethodSummary] = Field(default_factory=list,description="Methods or constructors defined in the type.")
    enum_values: list[str] = Field(default_factory=list,description="Enum values if the type is an enum.")
    inherits_from: list[str] = Field(default_factory=list,description="Base classes this type inherits from.")
    plantuml: str = Field(...,description="Standalone PlantUML snippet describing this type.")

class BusinessRule(BaseModel):
    """
    @brief Represents a business rule extracted from source code.
    """
    model_config = ConfigDict(extra="forbid")
    rule: str = Field(..., description="A concise statement of a business rule implied by the code.")
    source_file: Optional[str] = Field(None, description="Source file path this rule was extracted from. Populated by agent code post-LLM call, not by the LLM.")

class FileSummaryOutput(BaseModel):
    """
    @brief Represents the structured summary of a source file.
    """
    model_config = ConfigDict(extra="forbid")
    path: str = Field(
    default="",
    description=(
        "The path of the file being summarized. "
        "Checkpoint supplies this from the known source file."
    ),
)
    summary: str = Field(...,description="A concise summary of the file contents.")
    dependencies: list[str] = Field(default_factory=list,description="External libraries and imports used in the file.")
    functions: list[FunctionSummary] = Field(default_factory=list,description="Top-level functions defined in the file.")
    types: list[TypeSummary] = Field(default_factory=list,description="Types defined in the file.")
    relationships: list[RelationshipSummary] = Field(default_factory=list,description="Relationships where both source and target types are defined in the file.")
    external_relationships: list[RelationshipSummary] = Field(default_factory=list,description="Relationships from types in this file to types defined outside the file.")
    relationship_plantuml: str = Field(default="", description="Standalone PlantUML diagram showing all in-file types and their relationships.")
    business_rules: list[BusinessRule] = Field(default_factory=list, description="Business rules evidenced by code in this file.")

# ---------------------------------------------------------------------------
# What the model is asked for when Checkpoint draws the UML itself
# (token optimization PARSER_STRUCTURE; agent/uml_from_summary.py)
# ---------------------------------------------------------------------------

from pydantic import create_model  # noqa: E402

# Same names as the full models: the provider sees the same tool and type names.
TypeSummaryDraft = create_model(
    "TypeSummary",
    # A stray plantuml from the model is ignored, not an error: Checkpoint redraws it.
    __config__=ConfigDict(extra="ignore"),
    __doc__="A type as the model describes it; its PlantUML is drawn by Checkpoint.",
    **{name: (field.annotation, field) for name, field in TypeSummary.model_fields.items() if name != "plantuml"},
)

FileSummaryDraft = create_model(
    "FileSummaryOutput",
    __config__=ConfigDict(extra="ignore"),
    __doc__="A file summary as the model writes it; Checkpoint adds the PlantUML diagrams.",
    **{
        name: ((list[TypeSummaryDraft], field) if name == "types" else (field.annotation, field))
        for name, field in FileSummaryOutput.model_fields.items()
        if name != "relationship_plantuml"
    },
)


def summary_from_draft(draft) -> "FileSummaryOutput":
    """A full FileSummaryOutput from the model's draft; diagrams are filled in afterwards."""
    data = draft.model_dump()
    for type_data in data.get("types", []):
        type_data["plantuml"] = ""
    data["relationship_plantuml"] = ""
    return FileSummaryOutput.model_validate(data)
