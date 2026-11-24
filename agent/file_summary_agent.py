"""
@file file_summary_agent_fast.py
@brief Defines the FileSummaryAgent, a LangGraph-based agent for generating structured summaries of source code files.
@details Implements a crawler-summarizer-writer workflow that traverses a directory, uses an LLM to produce structured file summaries, and saves the results as JSON outputs.
"""
import logging
logger = logging.getLogger(__name__)

from agent.states.file_summary_agent_state import FileGraphState
from langgraph.graph import StateGraph, START, END
from agent import llm_controls
from agent.structured_output.file_summary_output import FileSummaryDraft, FileSummaryOutput, summary_from_draft
from agent.uml_from_summary import fill_plantuml
from agent.file_summary_grounding import (
    filter_business_rules_against_source,
    validate_file_summary_against_source,
)
from agent.llm import make_llm
from langchain_core.messages import AIMessage
import os
import sys
import asyncio
from pathlib import Path
from collections import deque
from backend.progress_logging import progress
from agent.crawl_config import is_source_file, prune
from utils.output_redaction import save_json
from lsp.context import CodebaseContext, FileContext
from lsp.formatter import format_file_context

BATCH_SIZE = 4
MAX_CONCURRENCY = 3

class FileSummaryAgent:
    """
    @brief LangGraph-based agent for generating structured summaries of source code files.

    @details
    The FileSummaryAgent constructs and executes a LangGraph workflow that:
    - Crawls a directory to discover source code files.
    - Uses a large language model to generate structured summaries.
    - Outputs summaries in JSON format.

    The agent internally manages:
    - The language model configuration
    - Structured output formatting
    - Graph construction and execution

    The directory to analyze is provided when calling the run() method.
    """
    def __init__(self, llm = None):
        """
        @brief Initializes the FileSummaryAgent.

        @details
        This constructor:
        - Loads environment variables.
        - Configures the language model.
        - Enables structured output using SummaryOutput.
        - Builds and compiles the LangGraph workflow.

        @return None
        """
        progress("Initializing file summary agent...", 5)

        if llm is not None:
            self.llm = llm
        else:
            self.llm = make_llm()
        # With PARSER_STRUCTURE on, the model writes the structured fields and
        # Checkpoint draws the PlantUML from them (agent/uml_from_summary.py).
        self.draw_uml = llm_controls.enabled("PARSER_STRUCTURE")
        self.structured_llm = self.llm.with_structured_output(
            FileSummaryDraft if self.draw_uml else FileSummaryOutput
        )
        self.graph = self.build_graph()


    def build_graph(self):
        """
        @brief Builds and compiles the LangGraph workflow.

        @details
        Creates a state graph with three nodes:
        - crawler: collects files to summarize
        - summarizer: generates summaries using the LLM
        - writer: saves summaries to disk

        Execution starts at the crawler node and proceeds sequentially.
        The workflow repeats summarization until no files remain.

        @return Compiled execution graph.
        """

        builder = StateGraph(FileGraphState)

        # define nodes
        builder.add_node("crawler", self.crawler_node)
        builder.add_node("summarizer", self.summarizer_node)
        builder.add_node("writer", self.write_file_summary_node)
        builder.add_node("business_rules_writer", self.write_business_rules_node)

        # set path
        builder.set_entry_point("crawler")  # start
        builder.add_edge("crawler", "summarizer")
        builder.add_edge("summarizer", "writer")
        builder.add_conditional_edges(
            "writer",
            lambda state: "summarizer" if state["files"] else "business_rules_writer",
        )
        builder.add_edge("business_rules_writer", END)
        
        return builder.compile()
    
    def run(self, directory_path, lsp_context: CodebaseContext | None = None):
        """
        @brief Executes the FileSummaryAgent workflow on a given directory.

        @details
        Initializes the starting state with the target directory, then
        runs the compiled LangGraph to crawl files, generate summaries,
        and write output to disk.

        @param directory_path str: Absolute path to the codebase to analyze.
        @return dict: Final state of the graph after execution.
        """
        progress("Running file summary agent...", 10)
        # Initialize starting GraphState
        initial_state = {
            "directory_path": directory_path,
            "files": deque(),
            "filename_counters": {},
            "file_summaries": [],
            "current_files": [],
            "business_rules_by_file": {},
            "failed_files": [],
            "lsp_context": lsp_context,
        }

        self._loop = asyncio.new_event_loop()
        try:
            return self.graph.invoke(initial_state)
        finally:
            self._loop.close()
            self._loop = None



    def crawler_node(self, state: FileGraphState):
        """
        @brief Recursively collects all code files from the target directory.

        @details
        Traverses the directory tree defined in `state["directory_path"]`,
        filtering for common code file extensions. Populates a deque of file
        paths and returns the total number of discovered files.

        @param state GraphState: Current graph state containing at least:
            - directory_path (str): Path of the directory to scan.
        
        @return dict: Updated state containing:
            - files (Deque[str]): Queue of discovered file paths.
            - total_number_of_files (int): Count of files found.
        """
        progress(
            "Scanning codebase for source files...",
            15
        )
        files = deque()

        codebase_name = Path(state["directory_path"]).name

        # recursively loop through all files in the directory path
        for root, dirs, filenames in os.walk(state["directory_path"]):
            # Skip generated and vendored folders. Without this the crawler
            # descends into bin/, obj/, node_modules/ and .venv/ and spends
            # one LLM call per file it finds there.
            prune(root, dirs)
            filenames.sort()
            for f in filenames:
                if is_source_file(f):
                    # add file to queue
                    files.append(os.path.join(root, f))

        progress(
            f"File scan complete. Found {len(files)} files.",
            25
        )
        # update the GraphState
        return {
            "files": files,
            "total_number_of_files": len(files),
            "codebase_name": codebase_name
        }
    
    def summarizer_node(self, state):

        progress(
            "Generating file summaries...",
            35
        )
        # pop a batch
        batch = []
        while state["files"] and len(batch) < BATCH_SIZE:
            batch.append(state["files"].popleft())

        async def run_batch():
            sem = asyncio.Semaphore(MAX_CONCURRENCY)
            async def guarded(fp):
                
                async with sem:

                    lsp_context = state.get("lsp_context")
                    file_context = (lsp_context.get_file_context(fp) if lsp_context else None)

                    logger.info(
                        "LSP context for %s: %s",
                        Path(fp).name,
                        "available" if file_context else "unavailable"
                    )

                    return await _summarize_one(
                        self.structured_llm, fp, file_context=file_context, draw_uml=self.draw_uml,
                        lsp_root=getattr(lsp_context, "codebase_path", None),
                    )
            return await asyncio.gather(*(guarded(fp) for fp in batch))

        results = self._loop.run_until_complete(run_batch())

        progress(
            f"Generated summaries for {len(batch)} files.",
            60
        )

        root = state.get("directory_path")
        summaries = []
        failed = []
        for file_path, output, err in results:
            if err is not None:
                # Kept for the step's warning, which used to say nothing.
                failed.append(f"{os.path.relpath(file_path, root) if root else Path(file_path).name}: {err}")
                summaries.append(FileSummaryOutput(path=file_path, summary=f"Error generating summary: {err}"))
            elif isinstance(output, FileSummaryOutput):
                summaries.append(output)
            elif isinstance(output, AIMessage):
                summaries.append(FileSummaryOutput(path=file_path, summary=output.content))
            else:
                summaries.append(FileSummaryOutput(path=file_path, summary=str(output)))

        batch_rules = {}
        for summary in summaries:
            if summary.business_rules:
                batch_rules[summary.path] = summary.business_rules

        return {
            "file_summaries": summaries,
            "current_files": [Path(p).name for p in batch],
            "business_rules_by_file": batch_rules,
            "failed_files": failed,
        }

        
    def write_file_summary_node(self, state: FileGraphState):

        progress(
            "Writing file summary JSON outputs...",
            80
        )
                
        base_output_dir = "./agent/file_summary_agent_output"
        codebase_subdir = os.path.join(base_output_dir, f'{state["codebase_name"]}')
        os.makedirs(codebase_subdir, exist_ok=True)

        counters = state["filename_counters"]

        for summary in state["file_summaries"]:
            source_path = summary.path
            base = os.path.basename(source_path)          # config.py
            stem = base.replace(".", "-")                  # config-py

            # increment counter
            count = counters.get(stem, 0) + 1
            counters[stem] = count

            safe_name = f"{stem}__{count}.json"
            full_path = os.path.join(codebase_subdir, safe_name)

            # The model's answer, or the error that replaced it, can repeat
            # a secret: only a cleaned copy is saved (T-078).
            save_json(full_path, summary.model_dump(mode="json"), ensure_ascii=False)
        progress(
            "File summaries written successfully.",
            90
        )
        return {"filename_counters": counters}

    def write_business_rules_node(self, state: FileGraphState):
        """
        @brief Writes the aggregated business rules to a JSON file.

        @details
        Serializes the business_rules_by_file dict and writes it to a
        dedicated subdirectory under the codebase output folder.

        @param state FileGraphState: Current graph state.
        @return dict: Unchanged state.
        """

        progress("Writing extracted business rules...", 95)
        base_output_dir = "./agent/file_summary_agent_output"
        br_dir = os.path.join(base_output_dir, state["codebase_name"], "business_rules")
        os.makedirs(br_dir, exist_ok=True)

        output_path = os.path.join(br_dir, "business_rules.json")

        serializable = {
            path: [rule.model_dump(mode="json") for rule in rules]
            for path, rules in state["business_rules_by_file"].items()
        }

        save_json(output_path, serializable)

        progress(
            "Business rules saved.",
            98
        )
        return {}

def _source_text_is_blank(contents: str) -> bool:
    """
    True when the decoded file has no source after a leading UTF-8 BOM
    and surrounding whitespace. str.strip() does not remove U+FEFF.
    """
    return not contents.removeprefix("\ufeff").strip()


def _empty_file_summary(file_path: str) -> FileSummaryOutput:
    return FileSummaryOutput(
        path=file_path,
        summary="Empty source file.",
    )


# The model's PlantUML instructions (used only when it writes the diagrams).
PLANTUML_RULES = '### PlantUML rules\n\nFor each type, the PlantUML must match the structured fields exactly.\n\nVisibility mapping:\n- `public` and equivalent unrestricted public access: `+`\n- `private`: `-`\n- `protected`: `#`\n- Language-specific visibility that does not directly map to UML should be preserved in the structured output. Use the closest appropriate UML visibility symbol in the diagram without misrepresenting the original access semantics.\n- When visibility is None or cannot be meaningfully classified, do not invent a visibility modifier.\n- If a language-specific visibility modifier cannot be represented accurately using UML visibility symbols, omit the UML visibility symbol rather than inventing an equivalent.\n\nFields:\n- `+name : Type`\n\nMethods:\n- `+method(in x : Type) : ReturnType`\n\nConstructors:\n- Do not include a return type.\n\nStatic members:\n- Place `{static}` before the visibility symbol.\n- Correct: `{static} +Name : Type`\n- Incorrect: `+{static} Name : Type`\n\nRelationships, written source first:\n- Inheritance: `Child --|> Parent`\n- Interface implementation: `Class ..|> Interface`\n- Composition: `Whole *-- Part`\n- Aggregation: `Whole o-- Part`\n- Association: `Source --> Target`\n- Dependency: `Source ..> Target`\n\n### File-level relationship diagram\nGenerate `relationship_plantuml` as a standalone diagram with `@startuml`/`@enduml`.\n- Declare all in-file types\n- Include only `relationships` (not external)\n- If no relationships exist, still declare the types\n\n'
PLANTUML_SOURCE_LINE = '- Structured data is the source of truth. Generate PlantUML from the structured fields, not the other way around.\n'

# When Checkpoint draws the diagrams from the structured fields
# (agent/uml_from_summary.py), the model is told not to write any.
PLANTUML_BY_CHECKPOINT = (
    "### Diagrams\n"
    "Do not write PlantUML. Checkpoint draws the type and relationship diagrams from the structured "
    "fields, so make those fields complete and exact.\n\n"
)


async def _summarize_one(structured_llm, file_path: str, file_context: FileContext | None = None, lsp_root=None,
                         draw_uml: bool = False):
    progress(f'Summarizing: {file_path}')
    plantuml_rules = PLANTUML_BY_CHECKPOINT if draw_uml else PLANTUML_RULES
    plantuml_source_line = "" if draw_uml else PLANTUML_SOURCE_LINE
    try:
        contents = Path(file_path).read_text(encoding="utf-8", errors="replace")
        lsp_context_str = format_file_context(file_context, root=lsp_root)
        if _source_text_is_blank(contents):
            return file_path, _empty_file_summary(file_path), None
        messages = [
            (
                "system",
                "You are a senior software architect. Analyze source code and return only structured output matching the schema."
            ),
            (
                "user",
                f"""### LSP Context

The following information was retrieved from the language server
for this file. Use it as additional structural evidence when analyzing
the source code.

{lsp_context_str if lsp_context_str else "No LSP context is available for this file. Analyze the source code directly."}
### Tasks
Analyze the file and produce:
1. A concise summary, dependencies, top-level functions, and all type definitions
2. UML-ready structured data and PlantUML diagrams
3. Business rules evidenced by the code
### Type extraction

Identify all type definitions and declarations supported by the source language. Use the most accurate `kind` value from the schema:

- `class`: Class declarations.
- `enum`: Enumerations and equivalent enumerated types.
- `interface`: Interfaces and interface-like declarations.
- `struct`: Struct declarations and value-type structures.
- `trait`: Rust traits and equivalent language constructs.
- `union`: Union declarations.
- `type_alias`: Explicit type aliases, such as TypeScript type aliases and Rust type aliases.
- `named_type`: Named types that do not fit another category, such as Go named types when their underlying declaration does not establish a more specific category.
- `record`: Record declarations and record-like types.
- `other`: Named type constructs that cannot accurately be classified using the other categories.

Do not force language-specific constructs into an inaccurate category.

For each type:
- Provide a concise description of its purpose.
- Identify its properties, fields, and other relevant data members.
- Preserve the source language's visibility or access modifier where one exists. Use None when no meaningful visibility classification exists.
- Identify methods and constructors where the language actually supports those concepts.
- Record whether a member is static only when the language's semantics support that classification.
- Include all parameters and their types when available.
- Use `in` as the default parameter direction. Use `out` or `inout` only when the language explicitly supports those semantics and the source demonstrates them.
- Include the return type when available.
- List base classes, implemented interfaces, or equivalent inheritance relationships in `inherits_from`.
- Include enum values where applicable.
- Generate a standalone PlantUML snippet describing the type.

Language-specific considerations:
- Python functions and methods should not be assigned visibility modifiers unless the source provides a meaningful classification. Underscore naming conventions may be described but should not be treated as enforced access modifiers.
- Go exported and unexported identifiers should retain their language-specific visibility distinctions.
- Rust visibility modifiers, including `pub`, `pub(crate)`, and `pub(super)`, should be preserved.
- C declarations should distinguish structs, unions, typedefs, and functions where supported by the source.
- JavaScript: Identify classes, functions, and other declarations supported by JavaScript.
- TypeScript: Identify classes, interfaces, enums, type aliases, and other supported declarations.
- TSX: Apply TypeScript declaration rules while also accounting for JSX components and their props.
- Java and C# records should use `record`.
- Do not invent constructors. For example, a Go function named `NewExample` is not automatically a constructor, and a Rust associated function named `new` is not automatically a constructor.
- Do not treat C's `static` linkage as a static class member.
- Go named types should be classified according to their underlying declaration. A named struct should be classified as struct, a named interface as interface, and other named types as named_type when no more specific category applies.

Constructor parameters must appear in the structured method entry exactly as in the PlantUML signature. Every method and constructor must include its full parameter list in the `parameters` field.
### Relationship extraction
Five relationship types are supported, from the UML class diagram standard. The source is the type that has, holds or uses; the target is the other type.
- inheritance: the source extends a base class or implements an interface (the target).
- composition: the source stores the target in a field or property AND creates or owns it (made in the source's constructor or field initializer, or a value-type member), so the part does not outlive the source.
- aggregation: the source stores a collection of targets in a field or property, and those objects are created elsewhere and passed in or added (a whole made of shared parts).
- association: the source stores a single reference to the target in a field or property that it did not create (for example a service passed into the constructor).
- dependency: the source does NOT store the target, but uses it as a method parameter, return type, local variable, creates it inside a method, or calls its static members.

Choosing a type:
- Create at most one relationship per source/target pair besides inheritance. Use the strongest that applies: composition, then aggregation, then association, then dependency.
- If it is unclear whether a stored object is owned or shared, use association.
- In test files, use dependency for the classes under test unless the test class stores them in a field.

Relationship placement:
- Both types in this file: place in `relationships`.
- Target type outside this file: place in `external_relationships`.
- No valid relationships: return empty lists.

Relationship filtering:
- Prefer relationships to named application/project types.
- Do not create relationships (other than inheritance) to generic containers, primitives, framework or library utilities, exceptions, or enum types.

{plantuml_rules}### Business rule extraction
Extract business rules that are **directly evidenced** by code in this file.

A business rule is a constraint, policy, threshold, validation, access control check, or behavioral requirement **that governs how the software product behaves for its users or within its problem domain**.

Do not treat every condition, error check, default, constant, or transformation
as a business rule. Include a candidate only when it expresses a meaningful,
independently testable domain policy or requirement about the product's data,
users, or workflow. It must affect what the product accepts, rejects,
calculates, permits, or does in a domain-relevant situation. A technical
implementation detail is not a business rule merely because it is enforced by
code.

**Do NOT extract** operational, infrastructure, or DevOps rules such as:
- CI/CD pipeline configuration (branch triggers, build matrix, deployment gates)
- Build system settings (SDK versions, build configurations, restore steps)
- Package publishing or release policies (NuGet, npm, PyPI publishing rules)
- Repository or version control policies (branch protection, PR rules, line ending settings)
- Environment setup or toolchain configuration

These are development-process rules, not product business rules. If a file contains only infrastructure or DevOps configuration (e.g., CI/CD YAML, build scripts, deployment manifests), return an empty business rules list.

Also exclude technical behavior that does not express a domain policy, including
logging, retries, timeouts, file formats, parsing details, internal data
structures, cache behavior, generic error handling, and framework or API
conventions. Describe a constraint only when the code shows it governs domain
behavior; do not promote a programmer-chosen limit or default into a product
requirement without domain evidence.

Rules:
- Treat a constant, formula, condition, range, threshold, or input/output
    constraint as a business rule only when it defines a domain policy or
    domain-specific outcome. Do not emit a separate rule for every branch or
    implementation constant.
- Describe requirements as behaviors observed in the current
  implementation, not as universal requirements for all
  possible implementations.
- Do not assume implementation-specific constants, coordinates,
  names, or design choices are instructor-defined requirements.
- When the original specification is unavailable, do not claim
  that an extracted rule is required by the assignment.
- Return an empty list when the file contains only technical behavior or when
    no meaningful domain policy or requirement is directly evidenced. Empty is
    preferable to classifying implementation details as business rules.
- Combine conditions that express one domain policy; split them only when they
    represent independently testable domain requirements.
- Only extract rules supported by code you can see. Do not speculate about cross-file behavior.
- For each rule, provide a concise statement of the business rule
- If no business rules are evident, return an empty list.

Positive example — extract rules like these:
Given this code:
```csharp
if (order.Total < 0)
    throw new ArgumentException("Order total cannot be negative");
if (order.Items.Count == 0)
    throw new InvalidOperationException("Cannot process empty order");
```

Return:
- rule: "Order total must be non-negative"
- rule: "An order must contain at least one item to be processed"

Negative example — do NOT extract technical implementation behavior:
Given this code:
```python
if len(items) > 100:
    items = items[:100]
logger.info("processed")
```
Do not call the list-size limit a business rule unless the source establishes
that 100 is a domain policy. Logging is not a business rule. Return an empty
list for these behaviors alone.

Negative example — do NOT extract rules like these:
Given this CI/CD configuration:
```yaml
branches:
  only:
    - master
deploy:
  on:
    branch: master
    appveyor_repo_tag: true
nuget:
  disable_publish_on_pr: true
```
These describe CI/CD pipeline behavior and deployment policies, not product domain logic. Return an empty business rules list for files like this.

### General rules
- Only include information supported by the code
- Do not invent members, relationships, or business rules
- Keep items in source order when possible
{plantuml_source_line}
File path:
{file_path}

Code:
{contents}
"""
            )
        ]
        out = await structured_llm.ainvoke(messages)
        if isinstance(out, FileSummaryDraft):
            out = summary_from_draft(out)
        if isinstance(out, FileSummaryOutput):
            out.path = file_path
            out = validate_file_summary_against_source(out, file_path, contents)
            out = filter_business_rules_against_source(out, file_path, contents)
            if draw_uml:
                # After grounding, so the diagrams show only what is declared.
                out = fill_plantuml(out)

            for rule in out.business_rules:
                rule.source_file = file_path
        return file_path, out, None
    except Exception as e:
        return file_path, None, e
    finally:
        progress(f"✔ finished: {file_path}")

if __name__ == "__main__":
    """
    @brief Script entry point for running FileSummaryAgent.

    @details
    Prompts the user for a target codebase, builds the directory path,
    runs the agent, and prints a completion message.

    @return None
    """

    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    PROJECT_ROOT = os.path.dirname(BASE_DIR)

    if len(sys.argv) != 2:
        progress("Usage: python file_summary_agent.py <codebase_name>")
        sys.exit(1)
    codebase = sys.argv[1]
    directory_path = os.path.abspath(codebase)

    agent = FileSummaryAgent()
    agent.run(directory_path)
    progress("FileSummaryAgent has completed its task!", 100, True)