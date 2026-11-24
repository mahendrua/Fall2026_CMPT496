"""
@file IT_output.py
@brief Defines structured output models for the Integration Test generation agent (G3).
@details Includes models for condensed validated rules with evidence and unit tests.
"""

from pydantic import BaseModel, Field, ConfigDict, field_validator
from agent.UT_agent import ValidatedRule
from typing import Literal

class Explanation(BaseModel):
    """
    @brief Contains evidence and reasoning that support a validated integration test
    """
    model_config = ConfigDict(extra="forbid")
    evidence: dict[str, list[str]] = Field(..., description="Dictionary mapping filenames to lists of code snippets that support the tests.")
    reasoning: str = Field(..., description="Explanation of how the retrieved code snippets imply or support the tests.")

class WorkflowGroupOutput(BaseModel):
    workflow_name: str = Field(...,description="Name of the workflow to be tested")
    workflow_description: str = Field(...,description="description of the workflow to be tested")
    rule_ids: list[int] = Field(..., description="List of rules ids pertinent to the workflow")
class WorkflowGroup(BaseModel):
    """
    @brief Represents a single workflow's group of related business rules.
    """
    workflow_name: str = Field(...,description="Name of the workflow to be tested")
    workflow_description: str = Field(...,description="description of the workflow to be tested")
    rules: list[ValidatedRule] = Field(..., description="List of rules pertinent to the workflow")

class WorkflowGroups(BaseModel):
    """
    @brief Represents multiple workflow groups.
    """
    workflows: list[WorkflowGroupOutput]

class IntegrationTest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow_name: str
    workflow_description: str
    rule_ids: list[int] = Field(default_factory=list)
    imports: list[str] = Field(default_factory=list)
    source_file_paths: list[str] = Field(default_factory=list)

    @field_validator("imports")
    @classmethod
    def clean_imports(cls, imports):
        cleaned = []

        for imp in imports:
            imp = imp.strip()

            if not imp:
                continue

            # Normalize C# using directives.
            if imp.startswith("using "):
                imp = imp[6:].rstrip(";").strip()

                if "/" in imp or "\\" in imp:
                    continue

            cleaned.append(imp)

        return cleaned

    integration_test: str = Field(..., description="Executable integration test method for the workflow.")

class CorrectorOutput(BaseModel):
    """
    @brief Represents Output from the corrective node
    """
    model_config = ConfigDict(extra="forbid")
    decision: Literal["correct", "ambiguous", "incorrect"] = Field(..., description = "correct: sufficient to write the test. ambiguous: partly relevant or missing key pieces. incorrect: irrelevant or does not contain the code under test.")
    reasoning: str = Field(..., description = "Reasoning behind the decision selected")

class WebQueries(BaseModel):
    queries: list[str] = Field(description="1-3 concise web search queries.")

# Adaptive RAG decisions are shared with the unit test agent.
from agent.structured_output.UT_output import AdaptiveDecision, AdaptiveDecisions  # noqa: E402,F401

class MultiRetrievalOutput(BaseModel):
    """
    @brief Represents the multi-retrieval step output
    """
    sufficient: bool = Field(description="True if the retrieved context is enough to write the unit test")
    missing: str = Field(description="What is still missing, or an empty string")
    queries: list[str] = Field(description="Short follow-up search queries, one per missing piece; empty if sufficient")


class GeneratedIntegrationTest(BaseModel):
    """
    @brief What the model writes for one integration test.
    @details The workflow's name, description, rule IDs and source files are
    already known, so the model is not asked to repeat them; IntegrationTest
    is assembled from this and the workflow (and cleans the imports).
    """
    model_config = ConfigDict(extra="forbid")
    imports: list[str] = Field(default_factory=list, description="Import statements the test needs, one per entry.")
    integration_test: str = Field(..., description="Executable integration test method for the workflow.")
