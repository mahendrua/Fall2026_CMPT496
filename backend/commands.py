"""
backend/commands.py

Backend command implementations for the Codebase Analysis project.

Each public method represents a command that can be dispatched from
dispatcher.py and called by the frontend.
"""

import contextlib
import logging
import sys
sys.stdout.reconfigure(
    encoding='utf-8',
    line_buffering=True
)
import os
import subprocess
from xml.parsers.expat import errors
import json
import time
import requests
from pathlib import Path
from backend.progress_logging import progress, pipeline_progress

from lsp.collector import collect_codebase_context_sync
from lsp.context_storage import save_codebase_context, load_codebase_context, ContextStorageError, StaleContextError
from lsp.symbols import lsp_enabled


# ---------------------------------------------------------
# Logging Configuration 
# ---------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)

logger = logging.getLogger(__name__)

from backend.progress_logging import progress


# ---------------------------------------------------------
# IMPORTS FROM AGENT
# ---------------------------------------------------------

from agent.BR_agent import BRAgent
from agent.IT_agent import ITAgent
from agent.UT_agent import UTAgent
from agent.UTV_agent import UTVAgent
from agent.gui_test_agent import GuiTestAgent
from agent.pr_analysis_agent import PullRequestAnalysisAgent
from agent.directory_agent import DirectoryAgent
from agent.file_summary_agent import FileSummaryAgent
from agent.llm import verify_llm_key
from agent.BR_input_loader import load_rule_candidates, deduplicate_rule_candidates
from agent.structured_output.UT_output import ValidatedRule
from agent.structured_output.UTV_output import UnitTest
from agent.consistency_checker import run_consistency_check
from agent.consistency_store import ConsistencyStoreError
from backend import consistency_review

from src.build_database import build_database
from src.build_database_JSON import build_database as build_summary_database

from backend.run_protection import protected_run
from utils.output_redaction import safe_text

from utils.uml_json_to_pdf import (
    build_report as uml_build_report,
    parse_args as uml_parse_args,
)


def skipped_diagrams_message(skipped):
    """
    Warning for the Complete screen naming the diagrams the UML step
    skipped, so a missing picture in the PDF doesn't look like a bug.
    """
    noun = "diagram was" if len(skipped) == 1 else "diagrams were"
    return (
        f"{len(skipped)} UML {noun} skipped because the AI wrote invalid "
        f"diagram text: {', '.join(skipped)}. Everything else was created, "
        "and the PDF marks where each skipped diagram would be."
    )


LSP_OFF_MESSAGE = (
    "Code navigation (LSP) is off, so no LSP context was created. To turn it "
    "on, add CHECKPOINT_LSP=on to .env and install the language server for "
    "the project's language (see lsp/README.md)."
)

LSP_MISSING_MESSAGE = (
    "Note: code navigation (LSP) is on, but no LSP context has been created for "
    "this project, so this step continues without it. Run \"Create LSP Context\" "
    "first to include it."
)

# Per-file LSP warnings shown on the Complete screen; the rest are counted.
MAX_LSP_WARNINGS_SHOWN = 5


def lsp_warning_message(warnings):
    """The collection's warnings in a few lines, for the Complete screen."""
    shown = list(warnings[:MAX_LSP_WARNINGS_SHOWN])
    if len(warnings) > len(shown):
        shown.append(f"... and {len(warnings) - len(shown)} more.")
    return "Code navigation (LSP) warnings:\n" + "\n".join(shown)


def load_lsp_context(codebase):
    """
    The saved LSP context for an agent step, or None.

    None when CHECKPOINT_LSP is off, even if context was saved while it was
    on, so turning LSP off stops every step from using it. A saved context
    that cannot be read, or whose source files changed since it was made
    (lsp/freshness.py), is a warning, never a failed step: the step carries
    on without LSP context. It is not refreshed here, because refreshing
    starts language servers; the "Create LSP Context" step does that.
    """
    if not lsp_enabled():
        return None

    try:
        context = load_codebase_context(codebase)
    except StaleContextError as exc:
        progress(f"Warning: {exc} This step continues without LSP context.")
        return None
    except ContextStorageError as exc:
        progress(f"Warning: Could not load LSP context: {exc}")
        return None
    if context is None:
        progress(LSP_MISSING_MESSAGE)
    return context


RAG_PIPELINES = ("simple", "adaptive", "corrective")


def rag_pipeline_name(rag_pipeline):
    """
    The retrieval pipeline the test agents should use: simple, adaptive or
    corrective. Missing means simple (the full pipeline and older callers do
    not choose one); anything else is a mistake in the request.
    """
    name = str(rag_pipeline or "simple").strip().lower()
    if name not in RAG_PIPELINES:
        raise ValueError(
            f"Unknown RAG pipeline '{rag_pipeline}'. "
            f"Choose one of: {', '.join(RAG_PIPELINES)}."
        )
    return name


def test_run_result(test_run, **extra):
    """
    Result for a test step: counts for the UI, plus a warning for the
    Complete screen when tests were dropped, failed, or never ran -- the step
    itself still succeeds so the rest of the pipeline carries on.
    """
    if test_run is None:
        return dict(
            extra,
            message="Test execution was skipped.",
            tests=None,
            test_execution_skipped=True,
        )

    result = dict(extra, message=test_run.message(), tests=test_run.summary())

    if test_run.needs_attention():
        result["warning"] = (
            test_run.message()
            + " Reasons are in test_report.json under the test outputs."
        )

    return result


def no_rules_result(kind):
    """
    Result for a test step with no validated rules to work from: the step is
    skipped with a warning, so a run where no rule passed validation still
    finishes instead of stopping here.
    """
    message = f"No validated business rules to test, so no {kind} tests were generated."
    return {"message": message, "warning": message}


def failed_summaries_message(failed, total=None):
    """
    Warning for the file summary step when the AI failed on some files: their
    summaries only record the error, so later steps get no real summary for
    them. The step itself still succeeds, so the pipeline carries on.
    """
    shown = "; ".join(entry[:200] for entry in failed[:5])
    if len(failed) > 5:
        shown += f"; and {len(failed) - 5} more"
    count = f"{len(failed)} of {total} files" if total else f"{len(failed)} file(s)"
    return (
        f"{count} could not be summarized, so their summaries only record the "
        f"error ({shown}). Run this step again to retry them."
    )

from backend.run_report import write_run_report
from backend.mutation_testing import run as run_mutation_testing, TIME_LIMIT_MINUTES
from backend.token_estimate import estimate_pipeline
from backend.token_usage import (
    record_usage,
    record_to_log,
    suggest_constants,
    emit_stage_total,
    track_command,
    status_code,
    current_run_redactions,
    current_run_log_path,
    RUN_LOG_NAME,
)


class StepFailedError(RuntimeError):
    """
    A pipeline step failed. Carries the step's error code (429, 503, ...) up
    to the pipeline, which only sees the step's result dict, not its error.
    """

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------
# Application directory
# ---------------------------------------------------------

if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).parent
else:
    APP_DIR = Path(__file__).resolve().parent.parent


class Commands:
    """
    Implements every backend command that can be requested
    by the frontend.
    """

    def __init__(self):
        self.app_dir = APP_DIR

        # Set by the dispatcher so measured usage can be filed per codebase.
        self.current_codebase_name = "unknown"

    # -----------------------------------------------------
    # Internal helper
    # -----------------------------------------------------

    
    def _run_command(self, command_name: str, func, *args, individualStep = True, **kwargs):
        """
        Executes a command while timing it and returning a
        consistent response object.

        Every public command should call this helper instead
        of duplicating try/except logic.
        """

        start = time.perf_counter()

        # Times this command into last_run_log.json: the outermost command is
        # the run, the commands it calls are its stages. The protected run
        # remembers the secrets the run finds, so its outputs and errors are
        # cleaned of them even where they appear without context, and keeps
        # it out of LangSmith tracing (T-078); stages share the run's.
        with protected_run(), track_command(
            self.app_dir,
            self.current_codebase_name,
            command_name,
        ) as outcome:

            try:
                # Records real token usage for any LLM call made inside func,
                # streaming a running total to the frontend as it goes. Scopes
                # nest, so full_pipeline totals its stages as well as itself.
                # Stages that call no model record nothing.
                with record_usage(command_name, live=True) as usage:
                    result = func(*args, **kwargs)

                summary = usage.summary()

                if summary["calls"]:
                    emit_stage_total(summary)

                record_to_log(
                    self.app_dir,
                    self.current_codebase_name,
                    summary,
                )

                elapsed = time.perf_counter() - start

                return {
                    "success": True,
                    "command": command_name,
                    "elapsed": round(elapsed, 2),
                    "individualStep": individualStep,
                    "result": result,
                }

            except Exception as exc:

                outcome.fail(exc)

                elapsed = time.perf_counter() - start

                return {
                    "success": False,
                    "command": command_name,
                    "elapsed": round(elapsed, 2),
                    "individualStep": individualStep,
                    # Cleaned here, inside the run's scope: the pipeline
                    # passes it on as a step failure and a warning.
                    "error": safe_text(str(exc)),
                    "error_code": status_code(exc),
                }
        
    def _require_success(self, result):
        """
        Stops pipeline execution if a command fails.
        """

        if not result["success"]:
            raise StepFailedError(
                result.get(
                    "error",
                    "Unknown command failure"
                ),
                result.get("error_code"),
            )

        return result

    # -----------------------------------------------------
    # Usage Commands
    # -----------------------------------------------------

    def get_run_usage(self):
        """
        Return the last run's record for the Insights "AI Usage" view.

        Read-only and deliberately outside _run_command: looking at the log
        must not be logged as a run of its own.
        """

        path = self.app_dir / RUN_LOG_NAME

        if not path.exists():
            return {"success": True, "run_usage": None}

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "success": False,
                "error": f"Could not read {RUN_LOG_NAME}: {exc}",
            }

        return {"success": True, "run_usage": data}

    # -----------------------------------------------------
    # Consistency Review Commands
    # -----------------------------------------------------
    # Read saved results and save review decisions for the Consistency Review
    # screen. Like get_run_usage they are outside _run_command (viewing is not
    # a run), and none of them creates or calls a model.

    def get_consistency_result(self, codebase: str = "", scope: str = "full"):
        """Return the saved full or selected consistency check for a codebase."""
        return self._consistency_call(
            lambda: {"review": consistency_review.load_for_review(codebase, scope, self.app_dir)}
        )

    def save_consistency_review(
        self,
        codebase: str = "",
        scope: str = "full",
        check_id: str = "",
        finding_id: str = "",
        status: str = "",
        note: str = None,
    ):
        """Save a review status and optional note for one finding of the result being reviewed."""
        return self._consistency_call(
            lambda: {"saved": consistency_review.save_review(
                codebase, scope, check_id, finding_id, status, note, self.app_dir,
            )}
        )

    def get_consistency_targets(self, codebase: str = ""):
        """List the source files a consistency check can cover, with what was generated for each."""
        return self._consistency_call(
            lambda: {"targets": consistency_review.list_targets(codebase, self.app_dir)}
        )

    def get_consistency_methods(self, codebase: str = "", path: str = ""):
        """List the methods of one source file that a check can be limited to."""
        return self._consistency_call(
            lambda: {"methods": consistency_review.list_methods(codebase, path, self.app_dir)}
        )

    def get_consistency_artifact(
        self,
        codebase: str = "",
        scope: str = "full",
        check_id: str = "",
        finding_id: str = "",
        artifact_index: int = -1,
    ):
        """Return the current state and content of one artifact a finding refers to."""
        return self._consistency_call(
            lambda: {"artifact": consistency_review.read_artifact(
                codebase, scope, check_id, finding_id, artifact_index, self.app_dir,
            )}
        )

    def _consistency_review_stage(self, codebase_path, outputs_before):
        """
        The full pipeline's Consistency Review stage: its own stage in the
        pipeline's run (run ID, usage and timing), whole-codebase scope, and
        only this run's outputs. Not the independent check_consistency command.
        """

        def task():
            progress("Checking consistency of the outputs this run generated...")
            return consistency_review.review_pipeline_outputs(
                codebase_path, self.app_dir, outputs_before, run_consistency_check,
            )

        return self._run_command("consistency_review", task, individualStep=False)

    def check_consistency(
        self,
        codebase: str = "",
        scope: str = "full",
        targets: list = None,
        individualStep=True,
    ):
        """
        Run a Consistency Review check now, for the whole codebase or selected
        files (optionally one method each), and save its result.

        Uses the outputs already on disk: nothing is regenerated and no
        pipeline step runs. The request is validated before anything is
        logged, and the checker only creates a model for comparisons that
        have artifacts to compare, so missing outputs cost no call. It runs
        as its own command, so its run ID, AI calls, tokens and timing go to
        the run log like any other step.
        """
        try:
            root, checked_targets = consistency_review.prepare_check(codebase, scope, targets)
        except (consistency_review.ReviewRequestError, ConsistencyStoreError) as exc:
            return {
                "success": False,
                "command": "check_consistency",
                "individualStep": individualStep,
                "error": str(exc),
            }

        def task():
            what = "the whole codebase" if checked_targets is None else (
                f"{len(checked_targets)} selected file{'s' if len(checked_targets) != 1 else ''}"
            )
            progress(f"Checking consistency of {what} in {root.name}...")
            result = run_consistency_check(root, targets=checked_targets, app_dir=self.app_dir, save=True)
            return consistency_review.check_summary(result)

        return self._run_command("check_consistency", task, individualStep=individualStep)

    @staticmethod
    def _consistency_call(task):
        try:
            return {"success": True, **task()}
        except (consistency_review.ReviewRequestError, ConsistencyStoreError) as exc:
            return {"success": False, "error": str(exc)}
        except OSError as exc:
            return {"success": False, "error": f"Could not read the saved result: {exc}"}

    # -----------------------------------------------------
    # Calibration Commands
    # -----------------------------------------------------

    def token_calibration(self, codebase: str = None, individualStep = True):
        """
        Report measured token usage and the constants it suggests.
        """

        def task():
            progress("Reading recorded token usage...")

            name = Path(codebase).name if codebase else None

            result = suggest_constants(self.app_dir, name)

            if not result.get("success", False):
                raise RuntimeError(
                    result.get("error", "Calibration failed")
                )

            return result

        return self._run_command(
            "token_calibration",
            task,
            individualStep=individualStep,
        )

    # -----------------------------------------------------
    # Estimation Commands
    # -----------------------------------------------------

    def estimate_tokens(self, codebase: str, individualStep = True, rag_pipeline: str = "simple"):
        """
        Estimate token usage for a full pipeline run without calling any LLM.
        """

        def task():
            progress("Estimating token usage...")

            result = estimate_pipeline(codebase, app_dir=self.app_dir, rag_pipeline=rag_pipeline)

            # _run_command only marks a command failed when it raises, so a
            # returned failure dict would surface as success to the frontend.
            if not result.get("success", False):
                raise RuntimeError(
                    result.get("error", "Token estimate failed")
                )

            return result

        return self._run_command(
            "estimate_tokens",
            task,
            individualStep=individualStep,
        )

    # -----------------------------------------------------
    # Database Commands
    # -----------------------------------------------------

    def build_database(self, codebase: str, individualStep = True):
        """
        Build the source code vector database.
        """

        def task():
            progress("Building source code database...")
            return build_database(codebase)

        return self._run_command(
            "build_database",
            task,
            individualStep=individualStep,
        )

    def build_summary_database(self, codebase: str, individualStep = True):
        """
        Build the summary vector database.
        """

        codebase_name = Path(codebase).name

        def task():
            progress("Building summary database...")
            return build_summary_database(codebase_name)

        return self._run_command(
            "build_summary_database",
            task,
            individualStep=individualStep,
        )

    def generate_file_summaries(self, codebase: str, individualStep = True):
        """
        Generate file-level summaries.
        """

        def task():
            progress("Generating file summaries...")

            lsp_context = load_lsp_context(codebase)

            result = FileSummaryAgent().run(codebase,lsp_context=lsp_context)
            failed = result.get("failed_files") or []
            if failed:
                result["warning"] = failed_summaries_message(failed, result.get("total_number_of_files"))
            return result

        return self._run_command(
            "generate_file_summaries",
            task,
            individualStep=individualStep,
        )
    
    # -----------------------------------------------------
    # Summary / Agent Commands
    # -----------------------------------------------------

    def generate_lsp_context(self, codebase: str, individualStep=True):
        """
        Collect and save LSP context for the codebase, when CHECKPOINT_LSP is on.

        LSP is optional, so this step never stops the full pipeline:
        - off: skipped. The "Create LSP Context" button says how to turn it
          on; the full pipeline skips it quietly. It is never turned on here.
        - on, but no server could be used: succeeds with a warning saying why.
        - on, and the context cannot be saved: the button reports a failure;
          the full pipeline carries on without LSP context, with a warning.
        """

        def task():
            if not lsp_enabled():
                progress("Code navigation (LSP) is off; skipping LSP context.")
                result = {
                    "success": True,
                    "message": LSP_OFF_MESSAGE,
                    "lsp_enabled": False,
                    "skipped": True,
                    "files_collected": 0,
                    "languages": [],
                    "warnings": [],
                }
                # Only a click on the button asked for LSP: say why nothing
                # happened. A full run with LSP off is the normal case.
                if individualStep:
                    result["warning"] = LSP_OFF_MESSAGE
                return result

            progress("Generating LSP context...")

            # Collect LSP information from the codebase.
            context = collect_codebase_context_sync(codebase, enabled=True)

            result = {
                "success": True,
                "lsp_enabled": True,
                "skipped": False,
                "files_collected": len(context.files),
                "languages": sorted(context.languages),
                "warnings": context.warnings,
            }

            # Save the collected context for use by other agents.
            try:
                result["context_file"] = str(save_codebase_context(context))
            except ContextStorageError as exc:
                if individualStep:
                    raise
                message = f"LSP context could not be saved, so the run continued without it: {exc}"
                progress(f"Warning: {message}")
                return dict(result, message=message, warning=message)

            if context.files:
                result["message"] = f"Collected LSP context for {len(context.files)} file(s)."
            else:
                result["message"] = "No LSP context was collected."

            if context.warnings:
                result["warning"] = lsp_warning_message(context.warnings)

            return result

        return self._run_command(
            "generate_lsp_context",
            task,
            individualStep=individualStep
        )
    
    def generate_directory_summaries(self, codebase: str, individualStep = True):
        """
        Generate directory-level summaries.

        Refactor of old:
            run_directory()
        """

        def task():

            lsp_context = load_lsp_context(codebase)

            progress("Generating directory summaries...")
            return DirectoryAgent().run(codebase, lsp_context=lsp_context)

        return self._run_command(
            "generate_directory_summaries",
            task,
            individualStep=individualStep,
        )


    def validate_business_rules(
        self,
        codebase: str,
        rules_path: str = None,
        individualStep = True,
        directory_rules_path: str = None,
    ):
        """
        Validate generated business rules.

        Loads file-level and folder-level rules, merges exact
        duplicates, then validates them with the BR agent.

        With no paths given, the default file and directory agent
        outputs are used; whichever exists is validated and a missing
        one is returned as a warning. If either path is given, only
        the given inputs are loaded, and each must exist.

        Refactor of old:
            run_br()
        """

        codebase_path = Path(codebase)
        codebase_name = codebase_path.name

        # A custom path means a custom invocation: do not mix in
        # default outputs for the input that was not given.
        custom = rules_path is not None or directory_rules_path is not None
        skip = False if custom else None

        def task():

            progress("Validating business rules...")

            inputs = load_rule_candidates(
                codebase_path,
                rules_path if rules_path is not None else skip,
                directory_rules_path if directory_rules_path is not None else skip,
                app_dir=self.app_dir,
            )

            candidates = deduplicate_rule_candidates(inputs.candidates)

            progress(
                f"Loaded {len(inputs.candidates)} business rules "
                f"({len(candidates)} after merging exact duplicates)."
            )


            lsp_context = load_lsp_context(codebase)

            BRAgent().run(
                candidates,
                codebase_name,
                lsp_context=lsp_context
            )

            result = {
                "message": (
                    f"Business rule validation finished for {len(candidates)} "
                    f"rule{'' if len(candidates) == 1 else 's'}"
                ),
            }

            if inputs.missing_inputs:
                result["warning"] = "\n".join(
                    f"No {kind}-level business rules were found at {path}, "
                    "so only the other rules were validated."
                    for kind, path in inputs.missing_inputs.items()
                )

            return result


        return self._run_command(
            "validate_business_rules",
            task,
            individualStep=individualStep,
        )


    def generate_unit_tests(
        self,
        codebase: str,
        selected_rules: list,
        rag_pipeline: str,
        validated_rules_path: str = None,
        individualStep = True,
        rag_pipeline: str = "simple"
    ):
        """
        Generate unit tests from validated rules.

        Refactor of old:
            run_ut()
        """

        codebase_path = Path(codebase)
        codebase_name = codebase_path.name


        if validated_rules_path is None:
            validated_rules_path = (
                self.app_dir
                / "agent"
                / "BR_agent_output"
                / codebase_name
                / "validated_rules.json"
            )


        validated_rules_path = Path(validated_rules_path)


        def task():

            progress("Generating unit tests...")

            if not validated_rules_path.exists():
                raise FileNotFoundError(
                    f"Validated rules not found: {validated_rules_path}"
                )


            with open(
                validated_rules_path,
                "r",
                encoding="utf-8"
            ) as file:

                raw_rules = json.load(file)

            if selected_rules == []:
                input_rules = [
                    ValidatedRule.model_validate(rule)
                    for rule in raw_rules
                ]

            else:
                input_rules = []
                for rule in raw_rules:
                    if rule["id"] in selected_rules:
                        input_rules.append(ValidatedRule.model_validate(rule))

            if not input_rules:
                return no_rules_result("unit")


            lsp_context = load_lsp_context(codebase)

            final_state = UTAgent().run(
                input_rules,
                codebase_name,
                str(codebase_path),
                rag_pipeline_name(rag_pipeline),
                lsp_context=lsp_context
            )

            return test_run_result(final_state.get("test_run"))


        return self._run_command(
            "generate_unit_tests",
            task,
            individualStep=individualStep,
        )

    def generate_gui_test_cases(self, codebase: str, individualStep=True):
        """Generate Playwright GUI test files from an application source folder."""

        def task():
            return GuiTestAgent().run(codebase)

        return self._run_command(
            "generate_gui_test_cases",
            task,
            individualStep=individualStep,
        )

    def repair_gui_test_case(self, codebase: str, test_file: str, failure: dict, individualStep=True):
        """Attempt one source-confirmed locator repair for a failed generated GUI test."""

        def task():
            return GuiTestAgent().repair_failed_test(codebase, test_file, failure)

        return self._run_command(
            "repair_gui_test_case",
            task,
            individualStep=individualStep,
        )

    def analyze_pull_request(self, pull_request: dict, files: list, individualStep=True):
        """Explain with AI what a GitHub pull request added, changed and removed."""

        def task():
            return PullRequestAnalysisAgent().run(pull_request, files)

        return self._run_command(
            "analyze_pull_request",
            task,
            individualStep=individualStep,
        )
    
    def validate_unit_tests(
        self,
        codebase: str,
        test_path: str = None,
        individualStep = True
    ):
        """
        Generate unit tests from validated rules.

        Refactor of old:
            run_ut()
        """

        codebase_path = Path(codebase)
        codebase_name = codebase_path.name


        if test_path is None:
            test_path = (
                self.app_dir
                / "agent"
                / "UT_agent_output"
                / codebase_name
                / "unit_tests.json"
            )


        test_path = Path(test_path)


        def task():

            progress("Validating unit tests...")

            if not test_path.exists():
                raise FileNotFoundError(
                    f"Generated unit tests not found: {test_path}"
                )


            with open(
                test_path,
                "r",
                encoding="utf-8"
            ) as file:

                raw_tests = json.load(file)

            input_tests = []
            for test in raw_tests:
                input_tests.append(UnitTest.model_validate(test))

            lsp_context = load_lsp_context(codebase)

            final_state = UTVAgent().run(
                input_tests,
                codebase_name,
                str(codebase_path),
                lsp_context=lsp_context
            )

            return test_run_result(final_state["test_run"])


        return self._run_command(
            "validate_unit_tests",
            task,
            individualStep=individualStep,
        )
    


    def generate_integration_tests(
        self,
        codebase: str,
        selected_rules: list,
        rag_pipeline: str,
        validated_rules_path: str = None,
        individualStep=True,
        rag_pipeline: str = "simple"
    ):
        """
        Generate integration tests from validated business rules.

        Uses workflow grouping to combine multiple business rules
        into end-to-end integration tests.
        """

        codebase_path = Path(codebase)
        codebase_name = codebase_path.name


        if validated_rules_path is None:
            validated_rules_path = (
                self.app_dir
                / "agent"
                / "BR_agent_output"
                / codebase_name
                / "validated_rules.json"
            )


        validated_rules_path = Path(validated_rules_path)


        def task():

            progress("Generating integration tests...")


            if not validated_rules_path.exists():
                raise FileNotFoundError(
                    f"Validated rules not found: {validated_rules_path}"
                )


            with open(
                validated_rules_path,
                "r",
                encoding="utf-8"
            ) as file:

                raw_rules = json.load(file)


            # Convert JSON into ValidatedRule objects
            if selected_rules == []:

                input_rules = [
                    ValidatedRule.model_validate(rule)
                    for rule in raw_rules
                ]

            else:

                input_rules = []

                for rule in raw_rules:
                    if rule["id"] in selected_rules:
                        input_rules.append(
                            ValidatedRule.model_validate(rule)
                        )


            if not input_rules:
                return no_rules_result("integration")
            
            lsp_context = load_lsp_context(codebase)

            result = ITAgent().run(
                input_rules,
                codebase_name,
                str(codebase_path),
                rag_pipeline_name(rag_pipeline),
                lsp_context=lsp_context
            )


            return test_run_result(
                result.get("test_run"),
                rules_processed=len(input_rules),
                workflows_generated=len(
                    result.get("integration_tests", [])
                ),
            )


        return self._run_command(
            "generate_integration_tests",
            task,
            individualStep=individualStep,
        )

    # -----------------------------------------------------
    # Mutation Testing
    # -----------------------------------------------------

    def run_mutation_tests(
        self,
        codebase: str,
        time_limit_minutes: float = None,
        individualStep=True
    ):
        """
        Measure how many small code changes the generated unit tests catch
        (Stryker.NET), per rule. See backend/mutation_testing.py.

        Not part of full_pipeline: it takes minutes and needs Stryker.NET
        installed. Makes no AI calls. When it could not measure (Stryker
        missing, no passing tests, out of time) the step still succeeds and
        says why in a warning, like the test steps.
        """

        codebase_path = Path(codebase)

        def task():

            progress("Running mutation testing...")

            report = run_mutation_testing(
                codebase_path,
                self.app_dir,
                time_limit_minutes=time_limit_minutes or TIME_LIMIT_MINUTES,
            )

            result = {
                "message": report["message"],
                "status": report["status"],
                "mutation_report": report.get("report_path"),
            }

            if report["status"] != "finished":
                result["warning"] = report["message"]

            return result

        result = self._run_command(
            "run_mutation_tests",
            task,
            individualStep=individualStep,
        )

        # Rebuild the run report so it shows the new numbers. Like after the
        # full pipeline, a report problem only adds a warning.
        if result["success"]:
            report = write_run_report(codebase_path, self.app_dir)
            summary = result["result"]

            if report["path"]:
                summary["run_report"] = report["path"]
            else:
                note = f"The run report could not be updated: {report['error']}"
                summary["warning"] = "\n\n".join(filter(None, [summary.get("warning"), note]))

        return result

    # -----------------------------------------------------
    # UML Commands
    # -----------------------------------------------------

    def generate_uml(self, summary_path: str, individualStep = True):
        """
        Generate a UML PDF from a single JSON summary file.

        Refactor of the old inner function:
            run_uml()
        """

        summary_path = str(summary_path)

        def task():

            progress("Generating UML diagrams...")

            old_argv = sys.argv

            jar_path = self.app_dir / "plantuml.jar"

            if not jar_path.exists():
                jar_path = Path.home() / "plantuml.jar"


            if not jar_path.exists():
                raise FileNotFoundError(
                    "PlantUML jar not found."
                )


            sys.argv = [
                "uml_json_to_pdf",
                summary_path,
                "--plantuml-jar",
                str(jar_path),
            ]


            # uml_json_to_pdf prints "PDF written to: ..." for its own
            # terminal use. The app reads stdout as one JSON message per
            # line and rejects anything else ("Malformed response from
            # Python backend"), so send its prints to stderr instead.
            try:
                with contextlib.redirect_stdout(sys.stderr):
                    skipped = uml_build_report(uml_parse_args())

            finally:
                sys.argv = old_argv

            result = {"skipped_diagrams": skipped}

            if skipped:
                result["warning"] = skipped_diagrams_message(skipped)

            return result


        return self._run_command(
            "generate_uml",
            task,
            individualStep=individualStep,
        )


    def generate_all_uml(
        self,
        summary_dir: str = None,
        codebase: str = None,
        individualStep = True
    ):
        """
        Generate UML PDFs for every JSON summary
        in a directory.

        Refactor of old:
            uml_generation()
        """

        if summary_dir is None:
            if codebase is None:
                raise ValueError("Either summary_dir or codebase is required.")

            codebase_name = Path(codebase).name
            summary_dir = (
                self.app_dir
                / "agent"
                / "file_summary_agent_output"
                / codebase_name
            )

        summary_dir = Path(summary_dir)


        def task():

            progress("Generating UML diagrams...")

            if not summary_dir.exists():
                raise FileNotFoundError(
                    f"Summary directory not found: {summary_dir}"
                )


            generated = []


            for summary_file in summary_dir.glob("*.json"):

                result = self.generate_uml(
                    str(summary_file),
                    individualStep=False
                )

                generated.append(result)


                if not result["success"]:
                    raise RuntimeError(
                        result["error"]
                    )


            skipped = [
                label
                for result in generated
                for label in result["result"]["skipped_diagrams"]
            ]

            summary = {
                "generated_files": generated,
                "skipped_diagrams": skipped,
            }

            if skipped:
                summary["warning"] = skipped_diagrams_message(skipped)

            return summary


        return self._run_command(
            "generate_all_uml",
            task,
            individualStep=individualStep,
        )
    
        # -----------------------------------------------------
    # Configuration Commands
    # -----------------------------------------------------

    # Model the pipeline actually uses. Verifying against this one rather
    # than just checking the key also catches a key that is real but has
    # no access to this model -- a failure that would otherwise only show
    # up part-way through a run.
    VALIDATION_TIMEOUT_SECONDS = 15

    def verify_api_key(self, provider: str = "", model: str = "", api_key: str = "", base_url: str = ""):
        """
        Check an API key with one tiny real call.

        Read-only and deliberately outside _run_command: a key check must not
        be logged as a run of its own. It does not write .env; main.js owns
        that file and saves the key once this reports it is usable.
        """
        base = {"command": "verify_api_key", "individualStep": True}
        is_local = (provider or "").strip().lower() == "ollama"

        if not is_local and not (api_key or "").strip():
            return {**base, "success": False, "error": "No API key provided."}

        if not (model or "").strip():
            return {**base, "success": False, "error": "No model name provided."}

        try:
            check = verify_llm_key(
                provider,
                model.strip(),
                (api_key or "").strip(),
                base_url,
                timeout=self.VALIDATION_TIMEOUT_SECONDS,
                )
        except Exception as exc:
            return {**base, "success": False, "error": str(exc)}

        return {**base, "success": True, "result": check}

    def set_api_key(self, api_key: str):
        """
        Save the LLM API key.

        Refactor of old:
            get_api()

        The frontend now supplies the key instead of
        prompting the user through input().
        """

        def task():

            # Guarded in the frontend too, but an empty key must never
            # reach the file: a bare "GOOGLE_API_KEY=" reads back as
            # "no key" on the next launch while the running app believes
            # one is set.
            if not api_key or not api_key.strip():
                raise ValueError("No API key provided.")

            progress("Verifying API key...")

            check = self.verify_api_key(api_key.strip())

            if check["ok"] is False:
                raise ValueError(
                    "Google rejected this API key: " + str(check["detail"])
                )

            progress("Saving API key...")

            env_path = self.app_dir / ".env"

            with open(
                env_path,
                "w",
                encoding="utf-8"
            ) as env:

                env.write(
                    f"GOOGLE_API_KEY={api_key}\n"
                )


            if check["ok"] is None:
                return {
                    "message": (
                        "API key saved, but not verified. "
                        + str(check["detail"])
                    ),
                    "verified": False,
                    "model": None,
                    "tokens": None,
                }

            tokens = check["tokens"]
            unit = "token" if tokens == 1 else "tokens"
            cost = f" - {tokens} {unit} used" if tokens else ""

            return {
                "message": (
                    f"Key verified against {check['model']}{cost}. Saved."
                ),
                "verified": True,
                "model": check["model"],
                "tokens": tokens,
            }


        return self._run_command(
            "set_api_key",
            task,
        )


    

    # -----------------------------------------------------
    # Pipeline Command
    # -----------------------------------------------------

    def full_pipeline(self, codebase: str, rag_pipeline: str = "simple"):

        
        """
        Run the complete analysis pipeline.

        Replacement for the old menu option:

            1. Full Codebase Analysis Pipeline

        After the generation steps, a Consistency Review stage checks the
        whole codebase against the outputs this run wrote and saves the result
        (View Insights -> Consistency Review). A mismatch is a finding, and an
        incomplete or failed review is reported, but neither fails the
        pipeline or touches what was generated. A failed generation step stops
        the pipeline before the review, as before.
        """

        codebase_path = Path(codebase)

        progress(f"Pipeline codebase: {codebase}")
        

        if not codebase_path.exists():
            return {
                "success": False,
                "command": "full_pipeline",
                "error": (
                    f"Codebase does not exist: "
                    f"{codebase_path}"
                ),
            }

        progress(f"Resolved path: {codebase_path.resolve()}")
        codebase_name = codebase_path.name


        rules_path = (
            self.app_dir
            / "agent"
            / "file_summary_agent_output"
            / codebase_name
            / "business_rules"
            / "business_rules.json"
        )


        validated_rules_path = (
            self.app_dir
            / "agent"
            / "BR_agent_output"
            / codebase_name
            / "validated_rules.json"
        )


        summary_directory = (
            self.app_dir
            / "agent"
            / "file_summary_agent_output"
            / codebase_name
        )

        # This run's own record, filled in by task(): the report must show
        # this run, not whichever full run was logged last.
        run_log = []

        def task():

            steps = []

            # What the review stage could read before this run wrote anything,
            # so it can tell this run's outputs from leftovers.
            outputs_before = consistency_review.snapshot_outputs(codebase_name, self.app_dir)

            pipeline_progress("Building database...", 5)
            steps.append( self._require_success(self.build_database(str(codebase_path), False)))

            pipeline_progress("Generating LSP context...", 15)
            steps.append(self._require_success(self.generate_lsp_context(str(codebase_path), False)) )

            pipeline_progress("Generating file summaries...", 26)
            steps.append( self._require_success(self.generate_file_summaries(str(codebase_path), False)))

            pipeline_progress("Building summary database...", 35)
            steps.append( self._require_success(self.build_summary_database(str(codebase_path), False)))

            pipeline_progress("Generating directory summaries...", 50)
            steps.append( self._require_success(self.generate_directory_summaries(str(codebase_path), False)))
            
            pipeline_progress("Validating business rules...", 65)
            steps.append( self._require_success(self.validate_business_rules(str(codebase_path), individualStep=False)))

            pipeline_progress("Generating unit tests...", 85)
            steps.append( self._require_success(self.generate_unit_tests(str(codebase_path), [], individualStep=False, rag_pipeline=rag_pipeline)))

            pipeline_progress("Generating integration tests...", 90)
            steps.append(self._require_success(self.generate_integration_tests(str(codebase_path), [], individualStep=False, rag_pipeline=rag_pipeline)))

            pipeline_progress("Generating UML report...", 95)
            steps.append( self._require_success(self.generate_all_uml(str(summary_directory), individualStep=False)))


            failed = [
                step
                for step in steps
                if not step["success"]
            ]


            if failed:
                raise RuntimeError(
                    failed
                )

            # Not through _require_success: a review problem must not fail a
            # run whose generation succeeded.
            pipeline_progress("Checking consistency...", 97, step_percent=False)
            review = self._consistency_review_stage(codebase_path, outputs_before)

            summary = {
                "steps": steps,
                "consistency_review": review,
                "message": "Full pipeline completed",
            }

            # Pass on every step's warning (tests dropped or failing, UML
            # diagrams skipped), so the Complete screen can show them.
            warnings = [
                step["result"]["warning"]
                for step in steps
                if isinstance(step.get("result"), dict)
                and step["result"].get("warning")
            ]

            if not review["success"]:
                warnings.append(
                    "The Consistency Review stage did not finish: "
                    f"{review.get('error', 'unknown error')}. Everything generated before it was kept."
                )
            elif review["result"].get("warning"):
                warnings.append(review["result"]["warning"])

            if warnings:
                summary["warning"] = "\n\n".join(warnings)

            # For the Complete screen (US-034): how many secret occurrences
            # this run's AI requests had replaced, from this run's own record,
            # now that its last call has finished. Counts only.
            summary["redactions"] = current_run_redactions()
            run_log.append(current_run_log_path())

            pipeline_progress("Pipeline Complete", 100)
            return summary


        result = self._run_command(
            "full_pipeline",
            task,
            individualStep=True,
        )

        # US-049: one readable report for the run; the Complete screen's
        # "Open Report" button opens it from the path in run_report.
        # Built after _run_command so the run log is finished and the report
        # shows the final numbers. It makes no AI calls, and a report problem
        # only adds a warning: the run itself has already succeeded. Built
        # from this run's own log, not the newest one on disk.
        if result["success"]:
            report = write_run_report(codebase_path, self.app_dir, run_log_path=run_log[0] if run_log else None)
            summary = result["result"]

            if report["path"]:
                summary["run_report"] = report["path"]
            else:
                note = f"The run report could not be written: {report['error']}"
                summary["warning"] = "\n\n".join(filter(None, [summary.get("warning"), note]))

        return result