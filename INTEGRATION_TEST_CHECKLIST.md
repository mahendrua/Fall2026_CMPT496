# Integration test checklist (Wyatt/Ian integration)

Manual, real-world checks for `wyatt-ian-integration-fixed`. The automated
suites cover these paths only with mocks, fakes and temporary sample projects
unless a row says otherwise. Tick each item and note the run's output folder.

**Common prerequisites:** a configured AI provider key in `.env`, Node.js on
PATH, `npm install` done, and the Python virtualenv in `.venv`. Each section
lists what else it needs. Settings are lines in `.env`: `CHECKPOINT_LSP=on`
and `CHECKPOINT_DOWNLOADS=on` (both off by default).

## 1. Application startup
- [ ] **Development start.** Run `npm start`. Expected: the window opens, the backend log prints "Executable not found, falling back to Python script", and no error dialog appears.
- [ ] **Settings off by default.** With no `CHECKPOINT_LSP` and no `CHECKPOINT_DOWNLOADS` line in `.env`, start the app. Expected: "Create LSP Context" says LSP is off and how to turn it on, and nothing is downloaded at startup.

## 2. RAG strategies (real LLM)
Prerequisites: a small project with an existing summary database (for example ConsoleTables).

- [ ] **Simple.** Generate unit tests. Expected: tests are generated and run, and no grading or web-search calls appear in the log.
- [ ] **Adaptive.** Generate unit and integration tests. Expected: the log shows rules classified in batches of up to 25, and extra retrieval only for "complex" rules. Each rule's LSP and web context is kept.
- [ ] **Corrective.** Generate unit and integration tests. Expected: each rule or workflow is graded. Grading or web-search failures fall back with a warning instead of crashing (C1, C2).
- [ ] **Token estimate.** Run "Estimate tokens" for each pipeline, with LSP on and off. Expected: the upper bound grows for Adaptive, Corrective and LSP on. Then compare it with the real usage shown on the token report.
- [ ] **Accuracy and cost.** Run all three pipelines on one project. Record tests passed, tests dropped and tokens used. Expected: the numbers are recorded for comparison; no fixed result is expected.

## 3. Unit and integration tests per language (real toolchains)
For each language, use a small sample project. Generate unit tests, then integration tests, then run "Validate unit tests". Expected for every language:
- tests run;
- tests that fail to compile or collect are repaired at most twice, then dropped with a reason;
- assertion failures are reported, not rewritten;
- the project folder is unchanged afterwards.

- [ ] **Python.** Needs pytest in `.venv`.
- [ ] **JavaScript.** Needs Vitest via `npm install`. Afterwards, no `checkpoint-generated-tests-*` folder is left.
- [ ] **TypeScript (new).** A project with `.ts` sources. Generated files are `UT_n.test.ts` and import `../src/x.ts`; Vitest runs them without a tsconfig change.
- [ ] **Java with Gradle.** Run it once with dependencies cached and once from a clean `~/.gradle`. With downloads off, the cached run works offline. The clean run fails with "every dependency … must already be in the local Gradle or Maven cache".
- [ ] **Java with Maven.** Same two runs as for Gradle.
- [ ] **Plain Java.** Needs the JUnit console jar in `~/.cache/checkpoint/java` or `CHECKPOINT_JUNIT_CONSOLE_JAR`. Without it, the error says exactly where to put it.
- [ ] **Kotlin with Gradle and plain Kotlin.** Same offline behaviour as Java. Plain Kotlin needs the Kotlin Gradle plugin cached.
- [ ] **C.** Needs CMake or gcc/clang, plus Unity in `~/.cache/checkpoint/c/unity-2.6.1/src` or `CHECKPOINT_UNITY_DIR`. Without Unity, the error names both options; with `CHECKPOINT_DOWNLOADS=on`, it says download is disabled because no reviewed SHA-256 exists.
- [ ] **C++.** Needs CMake and GoogleTest. Unit and integration tests run; `.h` headers are read as C++ when included from `.cpp`.
- [ ] **C#.** Needs the .NET SDK and xUnit. Unchanged behaviour.
- [ ] **Go and Rust.** Expected: a clear "Checkpoint indexes Go code … cannot generate tests for it yet" message, and no crash.

## 4. LSP: symbols, definitions and references
Prerequisites: `CHECKPOINT_LSP=on`, and a language server on PATH (`csharp-ls`, `pyright-langserver`, `clangd` or `jdtls`).

- [ ] **Collection.** Run "Create LSP Context". Expected: it finishes within 300 s, and the saved `context.json` contains `definitions` and `references` with `symbol` set, all pointing to other files inside the project.
- [ ] **A server without definitions or references.** Use one that lacks them. Expected: symbols are still collected, and the log says the request type is off for that language.
- [ ] **Prompts are private.** Generate tests with LSP on, then read the saved prompt or debug output. Expected: paths are project-relative, with no `C:\Users\…` or `/home/…`. Lines read like "Used in other files (references): - src/x.py: line 4 (Cart)".
- [ ] **Freshness.** Change a source file, then run a step. Expected: "LSP context is out of date …" and the step continues without it. With no context created, the step prints the "no LSP context has been created" note.

## 5. Grounding
- [ ] **JavaScript or TypeScript file summaries.** Generate file summaries for a JS/TS project. Expected: invented classes or functions are dropped (logged as "Dropped ungrounded declarations"). Interfaces, types, constructor functions, CommonJS exports and subclasses are kept.
- [ ] **Directory rules.** Use a folder where the class is declared in one file and used in another. Expected: rules citing a missing `Class.method()` are dropped; rules about imported or dynamically extended classes are kept.
- [ ] **Python.** Expected: the same results as before the integration.

## 6. GUI testing
- [ ] **Express or Vite app.** Use "Generate Test Cases Using AI" on a Node app. Expected: the app starts and stops, and when it stops no `node` process from the app remains in Task Manager or `ps`.
- [ ] **Startup timeout.** Use an app that never listens. Expected: a startup timeout error, and no leftover processes.

## 7. Cancellation and process cleanup
- [ ] **Cancel during Vitest.** Cancel while JavaScript tests run. Expected: after the backend restarts, no `node`/`vitest` processes remain (on Windows they are killed by the Job Object when the backend exits), and the next run removes any leftover marked folder.
- [ ] **Vitest timeout.** Use a test that hangs, with `TEST_TIMEOUT_SECONDS` temporarily lowered locally. Expected: a timeout error that includes Vitest's earlier output, with workers stopped.
- [ ] **Gradle or Maven timeout.** Expected: the wrapper and its JVM are both stopped; check Task Manager for `java.exe`.
- [ ] **A user file in the generated folder.** Put a file of your own in `checkpoint-generated-tests-*` during a run. Expected: it is kept, and a warning names the folder.

## 8. Dependency handling
- [ ] **Downloads off (default).** Nothing is fetched. Missing Unity, JUnit or a wrapper distribution give actionable errors.
- [ ] **`CHECKPOINT_DOWNLOADS=on`.** Unity and JUnit are still refused, with "no reviewed SHA-256". Gradle and Maven run without `--offline`/`-o`.
- [ ] **Adding a pinned SHA-256.** After a reviewed SHA-256 is added to `agent/dependency_cache.py` (a maintainer task), the download is announced, verified and cached, and a tampered cache is refused.

## 9. Packaged Electron app
Prerequisites: build the backend with PyInstaller (`releases/main` from `main.spec`), then run `npm run dist`. This needs network access the first time, for electron-builder.

- [ ] **Install and start.** Install the NSIS build and start it. Expected: the backend starts from `resources/backend`.
- [ ] **JavaScript tests without Node.js.** On a machine with no Node.js on PATH, generate JavaScript tests. Expected: they run with Checkpoint's own Electron runtime (`CHECKPOINT_NODE`) and `resources/app.asar.unpacked/node_modules/vitest`.
- [ ] **A missing unpacked Vitest.** Delete `app.asar.unpacked/node_modules/vitest`. Expected: "Checkpoint's bundled Vitest was not found … reinstall Checkpoint".
