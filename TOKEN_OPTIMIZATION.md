# Token optimization (branch `token-optimization`)

Every optimization can be turned off with a line in `.env` (or an environment
variable). Turning one off restores the behaviour of `wyatt-ian-integration-fixed`
for that step. All settings are read on every use; no restart is needed.

| Setting | Default | `off` restores |
|---|---|---|
| `CHECKPOINT_MAX_REQUESTS_PER_MINUTE` | 10 for Google, no limit otherwise | `0` = no spacing of requests |
| `CHECKPOINT_THINKING` | `stages` | `provider` = never set a thinking level |
| `CHECKPOINT_OPT_BATCH_VALIDATION` | on | one validation call per business rule |
| `CHECKPOINT_OPT_BATCH_UNIT_TESTS` | on | one generation call per business rule |
| `CHECKPOINT_OPT_LEAN_TEST_OUTPUT` | on | the model also returns the rule's/workflow's known fields |
| `CHECKPOINT_OPT_PARSER_STRUCTURE` | on | the model writes the file-summary PlantUML |
| `CHECKPOINT_OPT_GROUPING_EVIDENCE` | on | workflow grouping gets each rule's full explanation |
| `CHECKPOINT_OPT_TRIM_EXPLANATIONS` | on | test generation gets the full explanation (evidence + reasoning) |
| `CHECKPOINT_OPT_DEDUPE_CONTEXT` | on | repeated chunks in a merged (batched) context are kept |
| `CHECKPOINT_OPT_DIRECTORY_SCALING` | on | root summary always asks for "multiple dense paragraphs" |
| `CHECKPOINT_OPT_SKIP_CONTEXT_ANALYSIS` | on | the context analyser runs even when nothing more can be retrieved |

Example: `CHECKPOINT_OPT_BATCH_VALIDATION=off`.

Low thinking (`CHECKPOINT_THINKING=stages`) applies only to Gemini models that
support it (Gemini 3: `thinking_level=low`; Gemini 2.5 Flash: a 512-token
budget) and only to the condenser, directory context analysis and judgement,
workflow grouping, Adaptive classification, Corrective grading and web-query
writing. Summaries, rule extraction, validation, test generation and repair
keep the provider default.

A confirmed daily-quota 429 stops every later request in the same run (no
more requests are sent); per-minute 429s are still waited out and retried.

## Measuring

`last_run_log.json` (written after every command) now reports, overall and
per stage: `successful_calls`, `failed_calls`, `input_tokens`,
`output_tokens` (provider-reported, thinking included), `thinking_tokens`,
`visible_output_tokens`, `total_tokens`, `tokens_by_step`, `retries`,
`rate_limit_wait_seconds`, `request_spacing_seconds`,
`requests_blocked_by_daily_quota`, `optimization_events` (batches and their
sizes, fallbacks, skipped calls) and `rag_pipelines`. All token counts are
what the provider reported; calls without usage are counted in
`calls_missing_usage`, never estimated.

## Benchmark (before/after)

1. On `wyatt-ian-integration-fixed` (or with every switch above `off`), run
   the full pipeline on BankingTest with Simple, Adaptive and Corrective RAG.
   Save `last_run_log.json` and the agent outputs after each run.
2. Repeat on `token-optimization` with the defaults.
3. Repeat both on a larger multi-directory project (for example ConsoleTables).
4. Compare per stage: requests, input/visible/thinking tokens, waits.
5. Compare quality: the validated and discarded rule texts (by content, not
   IDs), unit-test pass/fail counts, integration workflows and results,
   mutation score, consistency-review findings, and the UML PDF.
6. Run each configuration at least twice; LLM output varies between runs.
