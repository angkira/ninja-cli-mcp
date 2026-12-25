# Changelog

## 3.0.2 - 2026-12-23

### Fixed
- Coder: a provider refusal is now reported as what it is. opencode's JSON `error`
  events were never read, so an HTTP 402 "Your OpenCode Go limit is used up" surfaced
  as a bare "Task failed" after 4 s. `ninja_coder.provider_errors` classifies them
  (`quota_exhausted`, `credits_empty`, `not_signed_in`, `unknown_model`, `rate_limited`,
  `provider_unavailable`, `other`), keeps the provider's own sentence (cleaned of keys,
  tokens, ids and long payloads) plus the reset time when given, and returns it as
  `error` on `coder_simple_task`, `coder_execute_plan_*`, the multi-agent tool and the
  `coder_submit_*` job result. Quota, credit, auth and unknown-model errors are never
  retried and never trigger a silent switch to a fallback model; only rate limits and
  provider outages are.
- Coder: an unknown opencode failure now returns the exit code and the last meaningful
  output lines instead of "Task failed".
- Researcher: `deep_research` could never finish behind a relay. No researcher tool
  declared a timeout, so the KnotGate adapter fell back to its 60 s default
  (`mcpExecuteDeadline.ts`) and a legitimate multi-minute run died with
  `MCP tool "ninja-researcher__researcher_deep_research" timed out after 60.0s`.
  Every long-running tool now advertises `timeout_seconds` in its input schema
  (researcher deep/quick/batch/report/fact-check/summarize: 300/180/600/180/120/180)
  and honours it: searches, enrichment and synthesis are narrowed to the remaining
  budget, and the call returns partial findings with a typed
  `error.kind == "timeout"` instead of being killed outside it.
- Agent: `agent_exec_command` / `agent_run_and_diagnose` advertised `timeout` with no
  default, so a call that omitted it was relayed with the 60 s fallback while the tool
  itself allowed 120 s. The schema now declares `default: 120` (min 1, max 3600).
- Coder: `coder_*` plan tools advertised no timeout at all; they now declare
  `timeout_seconds` (simple 600, sequential 900, parallel/multi-agent 1200) and pass it
  to the driver as the budget for the whole call, retries and model fallbacks included.

### Added
- `ninja_common.timeouts`: one `Deadline` for per-call budget arithmetic plus the
  shared `timeout_seconds` JSON-schema builder, so every server advertises the same
  shape a relay needs (`type`, `minimum`, `maximum`, `default`).
- `timeout_seconds` on `agent_exec_pipeline` (default 600): each step's own timeout is
  narrowed to what is left, and steps that no longer fit are reported as skipped.

## 3.0.1 - 2026-12-06

### Fixed
- CI: `test_task_push` idle-stream assertion no longer closes its own connection while
  asserting silence (frames are read by a background task); `test_sigusr1_dump` sends the
  platform's `signal.SIGUSR1` (signal 10 is SIGBUS on macOS) and waits for the dump
  instead of sleeping.
- `_get_inactivity_timeout` docstring states the real defaults (900 s / 600 s).

## 3.0.0 - 2026-12-06

### Added
- Task status push for the MCP Tasks extension: `subscriptions/listen` with
  `notifications.taskIds` streams `notifications/tasks` (full task state, same render as
  `tasks/get`) on every status/statusMessage change; snapshot after the ack, periodic
  reconcile against the store, clean close when all watched tasks are terminal. Clients
  that did not declare `io.modelcontextprotocol/tasks` get `-32021`. Idle listens are
  capped separately so they cannot starve task streams. Polling via `tasks/get` is unchanged.
- Opt-in OpenTelemetry export (`pip install 'ninja-mcp[otel]'` + standard `OTEL_*` env):
  `ninja.job` spans around job execution, W3C `TRACEPARENT`/`TRACESTATE` propagated into
  spawned CLI subprocesses. Setup failures never crash startup and are logged at WARNING.
- `SIGUSR1` dumps all coder thread stacks to stderr.

### Fixed
- Coder: git, not CLI text, decides "no file changes" in worktree runs; blocking git/psutil
  work moved off the event loop; inactivity watchdog measures the whole process tree
  (defaults 900 s sequential / 600 s parallel).

### Changed
- **Breaking:** the legacy HTTP+SSE transport (`/sse`, `/messages`) is removed. HTTP mode
  serves Streamable HTTP only at `/mcp`, plus `GET /healthz` (JSON liveness probe).
  Clients configured for `/sse` must switch to `/mcp`.
- `ninja-mcp daemon connect <module>` now bridges stdio to the daemon's Streamable HTTP
  `/mcp` endpoint using the MCP SDK transports (`stdio_to_streamable_http_bridge`
  replaces `stdio_to_http_proxy`); an unreachable daemon exits 1 with a clear stderr message.
- Daemon status URLs and the container healthcheck now use `/mcp` and `/healthz`.

## 2.1.1 - 2026-11-26

### Fixed
- Importing a server module no longer mutates `os.environ`. `ninja_coder.server` called
  `ConfigManager().export_env()` at import time, so merely importing it copied the user's
  `~/.ninja-mcp.env` into the process environment — which silently changed the behaviour of
  unrelated code and tests in the same process. The call now happens in the CLI entry
  point, where the server actually starts.
- `test_structured_logging_integration` counted log entries with a fixed `limit=1000`,
  which saturated once the log file grew past 1000 lines, so the test failed regardless of
  the run. It now counts entries for the specific task id.

## 2.1.0 - 2026-11-26

### Added
- `secretary_codebase_report` now honours `include_patterns` and `exclude_patterns`
  (gitignore-style globs via pathspec). Filtering is applied once, and every aggregate
  (`file_count`, `total_size`, `extensions`, `total_lines`) is derived from the filtered
  set, so the numbers agree.
- Tool schemas now expose options the executors already implemented: `analyse_file`
  (`search_pattern`, `include_structure`, `include_preview`), `file_search`
  (`max_results`), `codebase_report` (`include_metrics`, `include_dependencies`,
  `include_structure`), `session_report` (`action`, `updates`), `multi_agent_task`
  (`allowed_globs`, `deny_globs`).

### Fixed
- Task model resolution now falls back to the persisted config when `NINJA_MODEL_QUICK` /
  `_SEQUENTIAL` / `_PARALLEL` (and the `MODEL_CLASS_*` keys) are absent from the
  environment. Direct-driver callers previously used only `os.environ` and could resolve
  to an unrelated `NINJA_MODEL`, which is how a QA task ended up on an unavailable
  provider model. Server entry points were unaffected.
- `secretary_session_report` rejects `action=update|create` without `session_id` instead
  of silently returning the index.
- The test suite no longer depends on the developer's ambient model environment by
  accident.

### Changed
- `exclude_patterns` / `include_patterns` now actually filter; previously they were
  advertised but silently ignored, so an existing call that passed them will now return a
  smaller, filtered report.

## 2.0.2 - 2026-11-25

### Fixed
- Agent task cancellation now stops the work. `tasks/cancel` on `agent_run_and_diagnose`
  and `agent_exec_pipeline` previously only marked the task `cancelled` after a 15 s grace
  while the child process kept running to completion. Subprocesses now run in their own
  process group and are SIGTERM/SIGKILLed as a group; the task is cancelled in about a second.
- `secretary_file_search` advertised `repo_root` as optional while the request model
  required it, so any schema-conforming call failed. The schema and description now match
  the model, and a structural test asserts schema/model agreement for every tool.
- Framework-level failures (unknown tool, missing or wrong-typed arguments, unhandled
  handler exceptions) now return `isError: true`. They used to return `isError: false`,
  so clients branching on that flag read them as success. The JSON body is unchanged.
- `coder_job_status` and the other job tools reject a non-string `job_id` instead of
  silently coercing it.

### Changed
- Tool failure payloads keep the same JSON shape; only the `isError` flag changed.

## 2.0.1 - 2026-11-25

### Fixed
- `ninja-mcp daemon restart` is a no-op on systemd-managed installs: it only acted on
  PID files, so it reported success while every `MainPID` stayed unchanged and the
  process kept running the previous release's code. Restart now detects systemd
  ownership, restarts the `ninja-mcp@<module>.service` unit, verifies that `MainPID`
  actually changed, and waits for the port to answer before reporting success.
  `stop` no longer reports success when it stopped nothing.
- Version reporting no longer claims the running daemon's version. `ninja-mcp version`
  and `daemon status` now report the on-disk version, the daemon's start time, and a
  `stale_code` verdict when a daemon started before the installed package changed.

## 2.0.0 - 2026-11-25

Port to MCP SDK `2.3.0` and protocol revision `2026-07-28`. One server object
serves both eras: modern clients get the `io.modelcontextprotocol/skills` and
`io.modelcontextprotocol/tasks` extensions, legacy clients keep the synchronous
surface they already had. The extension work lives in
`src/ninja_common/mcp_ext/`; the protocol guide is
[docs/MCP_PROTOCOL_2026.md](docs/MCP_PROTOCOL_2026.md).

### Breaking
- **`mcp>=2.3.0,<3.0.0` is required**, targeting protocol `2026-07-28`. Legacy
  revisions (`2024-11-05` … `2025-11-25`) are still served by the same server
  object, but only `2026-07-28` carries the extension surface.
- **All four servers were rewritten to constructor-registered handlers**
  (`Server(on_list_tools=…, on_call_tool=…, on_list_resources=…,
  on_read_resource=…)`) instead of decorator registration. Tool names,
  arguments, results and annotations are unchanged, so clients see no
  behavioural difference.
- **Task handling changed.** The 1.x experimental Tasks API is gone:
  `server.experimental.enable_tasks`, `ninja_common.mcp_tasks.install_tasks`,
  `tasks/result` and `tasks/list` no longer exist. Tasks are now the
  `io.modelcontextprotocol/tasks` extension, bound at `2026-07-28` only, with
  `tasks/get`, `tasks/update` and `tasks/cancel`; the result comes back inside
  `tasks/get` (`result` when `completed`, `error` when `failed`). Clients that
  called `tasks/result` or `tasks/list` must move to `tasks/get`. A task handle
  is returned only to a client that declared the extension, and only on
  `2026-07-28`; every other client keeps the synchronous call.
- **Elicitation on `2026-07-28` is MRTR-based.** There is no server-initiated
  request mid-call, so `coder_branch_discard` answers with
  `resultType: "input_required"`, an `inputRequests` map and a sealed
  `requestState`; the client retries the same call with `inputResponses` and the
  echoed `requestState`. Push-style elicitation remains only on legacy
  connections.

### Added
- **Skills extension** (`io.modelcontextprotocol/skills`) on all four servers:
  `skills/list` (paginated, 50 per page), `skills/get`, and the optional
  `resources/directory/read` (defined, not enabled). Skill files are served
  through the base resources primitive (`resources/list`, `resources/read`,
  text or base64 blob), addressed by `skill://<skill>/<path>` URIs.
- **11 packaged skill bundles** in `src/ninja_common/dist/skills/<module>/` —
  coder 4 (`sequential-plan-authoring`, `submit-and-poll`, `tasks-vs-jobs`,
  `worktree-review-merge`), researcher 3 (`arxiv-and-papers`,
  `citation-fact-check`, `deep-research-playbook`), secretary 2
  (`codebase-orientation`, `session-handoff`), agent 2
  (`guarded-shell-operations`, `pipeline-diagnosis`). `NINJA_SKILLS_DIR`
  overrides the served directory; a missing directory yields an empty catalog
  instead of a startup failure.
- **Tasks extension** (`io.modelcontextprotocol/tasks`) over the durable SQLite
  store, shared with the `coder_submit_*` job API: `tasks/get`, `tasks/update`,
  `tasks/cancel`, 500 ms advertised poll interval, 15 s cooperative cancel wait.
- **Streamable HTTP transport at `/mcp`** on `--http`, served by the same
  Starlette app and port as the legacy `/sse` + `/messages` transport.
- **Opt-in file uploads** (`io.modelcontextprotocol/files`) on ninja-secretary,
  enabled with `NINJA_MCP_ENABLE_FILE_UPLOADS=1`: inline-only, `maxInlineBytes`
  8 MiB, one tool (`secretary_ingest_file`) that validates name, MIME type,
  size, SHA-256 digest and returns the first 32 bytes in hex without echoing
  content. No out-of-band upload and no download targets; file output travels as
  embedded resources.
- [docs/MCP_PROTOCOL_2026.md](docs/MCP_PROTOCOL_2026.md): transports, capability
  matrix, worked `skills/list` and task-lifecycle exchanges, the MRTR
  elicitation flow, and the file-upload opt-in, with wire shapes copied from the
  implementation.

### Changed
- Task-capable tools are now exactly the `TASK_TOOLS` constants: coder
  (`coder_simple_task`, `coder_execute_plan_sequential`,
  `coder_execute_plan_parallel`, `coder_multi_agent_task`), researcher
  (`researcher_deep_research`, `researcher_deep_research_batch`,
  `researcher_paper_fetch`), secretary (`secretary_codebase_report`,
  `secretary_analyse_file`), agent (`agent_run_and_diagnose`,
  `agent_exec_pipeline`).
- Tasks and jobs share one durable store (`NINJA_TASKS_DB`), so a task handle
  and its job row observe the same record; stale `working` rows are reconciled
  on startup by owner identity.
- `ninja_common.mcp_tasks` is now SDK-free plumbing (cancellation scope,
  progress bridge) plus store re-exports; the store and wire models moved to
  `ninja_common.mcp_ext.tasks_store` / `ninja_common.mcp_ext.models`.

### Fixed
- `docs/MCP_TASKS.md` documented the removed `tasks/result`, `tasks/list`,
  `server.experimental.enable_tasks` and `install_tasks`, and listed nine agent
  tools, four researcher tools and `researcher_generate_report`,
  `researcher_fact_check`, `researcher_summarize_sources` as task-capable — all
  rewritten for the extension and the real `TASK_TOOLS`.
- `docs/RESOURCES_API.md` documented `resource_codebase`, `resource_config` and
  `resource_docs`; none of those tools exist. Rewritten to describe the real
  `resources/list` / `resources/read` support (skill files only) and to state
  that `resources/subscribe`, templates and change notifications are absent.
- `docs/PROMPTS_API.md` documented `prompt_registry`, `prompt_suggest` and
  `prompt_chain`; the servers implement no prompts at all
  (`prompts/list` → `-32601`). Rewritten as a "not implemented" page.
- `docs/secretary/README.md` advertised `secretary_read_file`,
  `secretary_grep`, `secretary_file_tree` and git tools that are not served,
  plus fictional per-tool rate limits. Rewritten for the six served tools, with
  the verified result shapes, the required-`repo_root` quirk of
  `secretary_file_search` and the ignored `include_patterns` /
  `exclude_patterns` arguments of `secretary_codebase_report`.
- `researcher_web_search` (a tool that never existed) replaced with
  `researcher_quick_research` in `docs/researcher/README.md`,
  `docs/RESEARCHER.md`, `docs/RESEARCHER_SPEC.md`,
  `docs/MCP_ARCHITECTURE.md`, `docs/EDITOR_INTEGRATIONS.md` and the archive
  notes; the researcher result shapes now match `QuickResearchResult`
  (`answer` + `sources`, not a raw `results` list).
- `docs/MCP_ARCHITECTURE.md` claimed MCP runs over stdio only; it now documents
  `/mcp` plus `/sse` + `/messages` and links the protocol guide.
- `docs/EDITOR_INTEGRATIONS.md` pointed at `secretary_file_tree` for project
  structure; it now points at `secretary_codebase_report`.
- `README.md` described secretary as "git-aware context" (no git tools are
  served) and researcher as "web search" (no raw search tool exists).

### Removed
- The experimental SDK task store and helpers the 1.x servers imported from
  `mcp.server.experimental` / `mcp.shared.experimental`.
- Protocol surfaces the 2026-07-28 revision dropped and that these servers no
  longer answer: `ping`, `logging/setLevel`, `roots`, `sampling`,
  `resources/subscribe`, and server-initiated requests on modern connections
  (each returns `-32601`).
- Documentation for the never-shipped `ninja-resources` and `ninja-prompts`
  modules, replaced with a note in the archive report and real pages for
  resources and prompts.

### Tests
- `tests/test_mcp_protocol_extensions.py`: capability advertisement on all four
  servers, resource listing/reading, the legacy synchronous surface, the task
  round-trip, and the opt-in files extension.
- `tests/test_mcp_elicitation.py`: MRTR elicitation of `coder_branch_discard` on
  `2026-07-28` (sealed `request_state`, declined and forged-state retries) and
  the legacy push path.
- `tests/test_common/mcp_ext/`: skills catalog and wire shape per era, task
  store/extension, client polling, and inline file validation.

## 1.9.2 - 2026-11-12

Agent write-guard false positives: read-only audits with stderr/null
redirects or quoted comparisons no longer require `allow_write`.

### Fixed
- `looks_like_write()` (`src/ninja_agent/runner.py`) no longer flags
  `2>&1`, `2>/dev/null`, `>/dev/null` — fd duplication and the null sink
  write nothing observable, but the naive `>` regex refused every audit
  using them (`cat … 2>/dev/null`, `… 2>&1 | tail`, loops over services).
- Quoted spans are masked before matching (`_strip_quoted`): `grep "a=>b"`,
  `grep 'a->b'`, `awk '$1 > 5'` are comparisons/arrows in patterns, not
  shell redirects. `$(…)` content inside double quotes is still scanned;
  `$((…))` arithmetic is masked everywhere.
- Redirect detection now also catches spaceless (`cmd>f`) and
  post-substitution (`$(…)>f`) targets, while unquoted arrows (`a->b`,
  `a=>b`) still never match. Genuine file writes (`> f`, `2> f`, `&> f`)
  still require `allow_write=True`.

### Tests
- `tests/test_agent_runner.py`: redirect exemptions, quoted
  angles/comparisons, arithmetic expansion, real-redirect retention
  (31 edge cases + unit suite green).

## 1.9.1 - 2026-11-11

Daemon/systemd reconnect fixes plus hang observability for long MCP tasks.

### Fixed
- **`daemon status` / `daemon connect` see systemd singletons**: `DaemonManager`
  no longer reports `running:false` / exits 1 when the servers are supervised
  by `ninja-mcp@*.service` without PID files. Status falls back to port-owner
  detection plus `systemctl --user is-active` (`source: systemd|port`), and
  `connect` dials a live ninja server instead of printing `daemon not running`
  (the opencode disconnects seen on this machine).
- **Port scan no longer mistakes clients for the server**: `lsof -ti` lists
  connected clients (claude/opencode) too. Owner resolution now scans all PIDs
  on the port and picks the one running `ninja_<module>.server`; `start()` no
  longer reallocates the port and `_cleanup_zombies()` no longer signals a
  client when our own server holds the port.

### Added
- **Sync-call heartbeat**: when the MCP client passes a `progressToken`,
  synchronous coder/agent/researcher tools bind a progress scope, so the
  driver's ~10s streaming ticks reach the client as `notifications/progress`
  instead of silence (coder/agent/researcher `server.py`).
- **Submit/poll guidance**: coder server instructions now steer tasks expected
  over ~60s to `coder_submit_*` + `coder_job_status`/`coder_job_result`
  polling, since sync tools block the MCP connection for the whole run.

### Tests
- New `tests/test_common/test_daemon_systemd_fallback.py` (7 tests): systemd
  fallback, port-owner fallback, client-PID skipping, pid-file preference.

## 1.9.0 - 2026-11-05

Full current-standard MCP surface: titles, annotations, outputSchema +
structuredContent, icons, elicitation, resource links.

### Added
- **Tool metadata everywhere** (all 4 servers): human-readable `title`,
  behavioral `annotations` (`readOnlyHint`/`destructiveHint`/`idempotentHint`),
  per-server SVG data-URI `icons` (tool-level and server-level), `website_url`,
  and server `instructions` (coder/agent/secretary had none).
- **`outputSchema` + `structuredContent`** on every tool (`ninja_common.mcp_meta`):
  text blocks keep the historical pretty-JSON (old parsers unaffected);
  schema-aware clients get validated structured payloads. Error envelopes are
  part of every schema, so graceful errors never trip output validation.
  Stored job results keep their structured payloads; `coder_job_result`
  passes them through.
- **Elicitation** (`coder_branch_discard`): deleting a branch with unmerged
  commits now asks the user for confirmation via `elicit_form` when the
  client supports it, and falls back to the previous refuse message otherwise.
- **Resource links**: plan results attach a `file://` link to the patch
  artifact (`agent-output.patch`) when present.

### Fixed
- `ResourceLink.type` must be `"resource_link"`; pydantic `$defs` hoisted to
  the wrapper schema root so `$ref`s resolve during output validation.

### Tests
- New `tests/test_mcp_meta.py` (10 tests): metadata on all tools, schema
  validation of real payloads with the same `jsonschema` the SDK uses,
  elicitation fallback paths, icons, server metadata. Full suite: 1819
  passed; the only 5 failures are pre-existing live-model/environment tests
  that fail identically on clean HEAD.

### Notes
- Deliberately NOT adopted (deprecated by SEP-2577, removal track): Roots,
  Sampling, Logging protocol. Not applicable: `completions` (no
  prompts/resources to complete), OAuth/CIMD (local stdio servers),
  `server/discover` + stateless core (SDK transport level, arrives with SDK
  upgrade). Tasks stay on the experimental API + our submit/poll fallback
  until the SDK ships the `io.modelcontextprotocol/tasks` extension.

## 1.8.2 - 2026-11-05

The model obeyed the per-step JSON format, but the parser still failed on
real CLI output: opencode's `--format json` envelope keeps the answer's
newlines escaped, and envelope internals carry their own `id`s.

### Fixed
- **Envelope-aware parsing** (`result_parser.py`): decode the CLI JSON
  envelope's `text` fields first, so fenced blocks are extracted as the model
  wrote them; step objects now require `id` + `status` + content field, which
  filters envelope internals (`prt_*`/`call_*`) out of results; first-block
  extraction skips envelope parts. Verified on the real live stdout:
  `success`, `s1`/`s2` `ok` with real summaries.
- Ruff `PLW2901` in the new envelope decoder.

### Tests
- Real-envelope replay test (escaped fenced blocks + native envelope parts).
  Parser suite 54/54; affected suites 190 passed.

## 1.8.1 - 2026-11-05

Fix the prompt/parser contract: the model obeyed the new per-step JSON format,
but the parser only accepted the legacy aggregate schema, so every plan fell
back to "Completed (details in output)" with empty steps.

### Fixed
- **Result parser accepts the format prompts actually request**
  (`src/ninja_coder/result_parser.py`): collects ALL ```json blocks (not just
  the first) via fenced-block extraction plus a string-aware balanced-brace
  scan; parses per-step objects `{id, status, summary, ...}` (single, list or
  `{"steps": [...]}` wrapper), derives `overall_status` (error→failed,
  fail→partial), unions touched paths, attaches `{"strategy": ...}` merge
  reports to notes; ignores the prompt's example JSON echoed back. Legacy
  aggregate `{overall_status, steps_completed, step_summaries}` still parses.
  Verified by replaying the live e2e stdout: `success`, both steps `ok`.
- **Prompt disambiguation** (`prompt_builder.py`): "one ```json block per step,
  in step order; no outer wrapper object".
- **Stale e2e scope** (`scripts/e2e_live.*`): `--delegate` called the removed
  `agent_delegate_coder`; replaced with a cheap `coder_simple_task` smoke
  (`--quick`).
- **Dead code** (`src/ninja_agent/tools.py`): removed now-unused
  `_check_long_lines` and `_parents_of` (errors-only review).
- **Stale daemons after update**: daemons keep serving the pre-update code
  (found 1.7.1 processes reporting 1.8.0). Restart after reinstall:
  `ninja-mcp daemon restart`.

### Tests
- `tests/test_result_parser.py`: multi-block, live-output replay, template
  echo, merge block, `{"steps": [...]}` wrapper; malformed JSON now reports
  "Invalid plan result structure". Full affected suites green (225 passed).

## 1.8.0 - 2026-11-04

Slim prompts across coder, agent and researcher: -54% input tokens.

### Changed
- **Coder prompts** (`driver.py`, `prompt_builder.py`): emoji/ASCII dividers and
  the 5-step "reasoning phase" lecture removed; single runtime-spec template
  (task / scope / rules / tests / strict JSON output). Test mandate is now
  conditional ("add tests only for new behavior") instead of absolute. Plan
  prompts lost the Frontend/Backend/DB keyword-router lists; context files are
  inlined as truncated excerpts with a 12KB total budget
  (`MAX_TOTAL_CONTEXT_CHARS`, 4KB per file) instead of full dumps.
  Tool description for `coder_execute_plan_parallel` slimmed.
- **Agent** (`server.py`, `tools.py`): tool descriptions now say when-to-use
  (`exec` vs `run_and_diagnose` vs `pipeline`, `tail` vs `distill_logs`).
  `agent_review` is errors-only: long-block and missing-docstring `info` noise
  removed, syntax errors (critical) and empty-except (warning) kept.
- **Researcher** (`synthesis.py`, `search_providers.py`, `tools.py`,
  `server.py`): Perplexity-aligned. `PerplexityProvider.search` tries the
  Search API (`POST /search`, ranked raw results) first, chat-completions
  citations as fallback; default model `sonar-pro`. Synthesis prompts require
  a direct 1-2 sentence answer first, cite every factual sentence inline, max
  5 sections, per-type token budgets (summary/executive 1024, comprehensive/
  technical 4096). `fact_check` no longer guesses from URL keywords — LLM
  verdict when an engine is configured, explicit `uncertain` otherwise.
  Server instructions and tool descriptions slimmed (config/policy details
  moved out of prompts).

### Added
- `scripts/benchmark_prompts.py`: new-vs-HEAD prompt size/token/$ comparison.
- `tests/test_prompt_e2e_new.py`: e2e coverage for the slim prompts.

### Tests
- `tests/test_prompt_builder.py`, `tests/test_agent.py` updated to the slim
  expectations. Full suite green (one flaky `test_metadata_structure` under
  full-suite load, passes in isolation; unrelated — strategies untouched).

## 1.7.1 - 2026-11-01

Fix: secrets for passwordless stores; packaging: systemd --user template.

### Fixed
- A passwordless secret store (`~/.ninja/credentials.db`) is no longer unlocked
  with a prompted/forwarded non-empty password. `DaemonManager` tries the empty
  password first, prompts only when the store cannot be opened without one (and
  stdin is a TTY), and never writes an empty value to `NINJA_CREDENTIAL_FD`.
  Previously decryption failed silently and Perplexity reported
  "API key is not configured".
- A resolved password that cannot decrypt no longer masks a passwordless store.
- `get_secret()` logs a failed store read at warning level (never the value).
- `PerplexityProvider` re-resolves its API key when it was empty at init.

### Added
- `scripts/systemd/ninja-mcp@.service` and `scripts/ninja-mcp-serve`: supervised
  `systemd --user` units (`Restart=always`); see `docs/SYSTEMD.md`.

## 1.7.0 - 2026-10-16

Researcher: fast + deep research with real report synthesis via Perplexity.

### Added
- **`researcher_quick_research`**: single-pass research. With Perplexity selected it
  returns Perplexity's cited answer directly; with other providers it gathers results
  and writes a short cited answer when a synthesis engine is configured.
- **Report synthesis engine** (`ninja_researcher.synthesis`): Perplexity-native answers
  plus an OpenRouter fallback, selected from `NINJA_RESEARCHER_LLM`
  (`off`/`auto`/`perplexity`/`openrouter`) and `NINJA_RESEARCHER_MODEL`.
- `researcher_deep_research` now resolves its provider per request
  (`search_provider`, else `NINJA_SEARCH_PROVIDER`, else auto) and, when synthesis is
  available, returns a written `report` synthesized from the gathered sources
  (`synthesize`, `report_type`).
- `researcher_generate_report` now synthesizes with an LLM when one is configured,
  falling back to the deterministic template (`use_llm` to force on/off).

### Fixed
- **Perplexity's answer was discarded**: the provider kept only citation URLs, so
  reports were bare link lists. The synthesized, cited answer is now preserved
  (`PerplexityProvider.research`).
- **Provider selection ignored `NINJA_SEARCH_PROVIDER`** for deep research; the factory
  now honours it when the named provider is available, and respects
  `NINJA_RESEARCHER_MODEL` for the Perplexity model.

### Tests
- Added `tests/test_researcher_quick.py` (quick research, Perplexity deep research,
  LLM report synthesis + fallbacks) and `tests/test_researcher_synthesis.py`
  (engine resolution and completion).

## 1.6.3 - 2026-10-16

OpenCode provider autocomplete robustness.

### Fixed
- **OpenCode provider models hidden when `opencode` is not on `PATH`**: the
  config TUI resolved the OpenCode binary with a plain
  `shutil.which("opencode")`. When the TUI/MCP host ran with a minimal `PATH`
  that omitted OpenCode's install dir (`~/.opencode/bin`, which the installer
  only exports on the interactive shell `PATH`), model discovery silently
  returned nothing while the provider dropdown still showed the static list
  (e.g. "OpenCode Go") — so typing `deep` in the model autocomplete found no
  models. `_run_opencode_models`/`get_provider_models` now resolve the binary
  via `_which_binary` (PATH → `~/.opencode/bin` → other common install dirs) and
  honour an explicit `OPENCODE_BIN` override.
- **Path-based `NINJA_CODE_BIN`**: `get_provider_models` accepted only the bare
  `opencode` id; a full binary path (e.g. `/home/…/.opencode/bin/opencode`)
  returned no models. Operator values are now normalized before dispatch.

### Tests
- Extended `tests/test_opencode_provider_autocomplete.py` (33 tests) with
  off-`PATH` discovery, the `OPENCODE_BIN` override, path-based operator
  resolution, and `_extra_bin_dirs` coverage.

## 1.6.2 - 2026-10-16

OpenCode model autocomplete & provider discovery fix.

### Fixed
- **OpenCode provider model autocomplete**: in OpenCode v2, `opencode models` rejects
  positional provider arguments (`opencode models <provider>` exited 1 with
  `Unexpected positional argument: "<provider>"`), which broke autocomplete for
  all OpenCode providers (including OpenCode Go, Anthropic, OpenAI, LiteLLM, Google).
  Now fetches the full catalog via `opencode models` once and filters by provider
  prefix in-process.
- **OpenCode Go provider coverage**: models under both `opencode-go/` and `opencode/`
  prefixes are matched when searching under the OpenCode Go provider in the config UI.

### Tests
- Added comprehensive unit and integration test suite (`tests/test_opencode_provider_autocomplete.py`,
  27 tests) covering dynamic provider discovery, model fetching for all canonical
  providers (`opencode`, `opencode-go`, `anthropic`, `openai`, `google`, `openrouter`,
  `litellm`, `github-copilot`, `gitlab`), search/filter queries, and failure/timeout handling.

## 1.6.1 - 2026-10-15

OpenCode v2 (2.0.x) integration.

### Changed
- **OpenCode v2 run flags**: `opencode run` uses `--auto` instead of the removed
  `--dangerously-skip-permissions`. Verified against `opencode` 2.0.28.
- **Model references**: bare model ids are no longer prefixed with
  `opencode-go/`. Ids are used as given (`provider/model[#variant]`). Set
  `NINJA_CODER_OPENCODE_PROVIDER` to prefix bare ids explicitly.
- **LiteLLM provider config**: written to the v2 global
  `~/.config/opencode/opencode.jsonc` (`providers.litellm` with `settings.baseURL`
  and `modelID`). Existing JSONC comments and other keys are preserved.

### Removed
- The project LSP-disabling override. It relied on `XDG_CONFIG_HOME`, which
  OpenCode v2 does not read, so it never took effect.

### Fixed
- Routing tests no longer depend on locally installed `codex`/`junie` catalogs.

### Verified
- Live task through LiteLLM via `opencode run` (`litellm/anthropic/claude-haiku-5-5`)
  returned `OK`.

### Known issue
- The LiteLLM model `Agentic-Models-Qwen3.6-27B-FP8` fails with `Jwt is expired`
  from the proxy backend. This is a server-side token issue, not a client change.

## 1.6.0 - 2026-10-15

Isolated-run cleanup, direct branch tools, and no safety commits.

### Added
- **Branch tools for isolated work**: `coder_branches_list`, `coder_branch_merge`
  and `coder_branch_discard` act on `ninja/*` branches only. A conflicting merge
  is aborted and leaves the repository unchanged; discard refuses unmerged work
  unless `force` is set.

### Changed
- **No safety commits**: AUTO mode never commits on the user's branch. Changes
  stay uncommitted and HEAD is tagged as the recovery point. The
  `[ninja-auto-save]` commit and its `auto_committed` action are removed.
- **Generated commit messages**: agent output commits use the task text as the
  subject and list the changed files in the body (no fixed placeholder).

### Fixed
- **Agent output commit failed without git identity**: every ninja commit now
  uses the fallback identity `ninja-coder <ninja@localhost>` when none is
  configured.
- **Worktree checkouts leaked disk space**: after each isolated run the leftover
  output is committed and the checkout directory is removed. The `ninja/*` branch
  is kept, so the work stays reachable. Previously each checkout (often with a
  multi-GB `node_modules`) stayed until the 2-day age prune.

## 1.5.1 - 2026-10-12

Pi coding agent (pi.dev) CLI operator & MCP init integration.

### Added
- **Pi init target (`ninja-mcp init pi`)**: Merge Ninja MCP servers directly into `~/.pi/agent/mcp.json` with `exposure: "direct"` and automatic host detection at `~/.pi/`.
- **Pi CLI strategy (`PiStrategy`)**: Native support for Pi as a coding operator in `ninja-coder` (`NINJA_CODE_BIN=pi`) using non-interactive JSON mode (`pi -p --mode json`), JSONL tool event parsing for `write` and `edit`, retryable error handling, and timeout configuration.
- **Pi thinking levels & dynamic discovery**: Supports `--thinking` (`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`) with per-task overrides, dynamic model discovery from `pi --list-models` and `~/.pi/agent/settings.json`, and full TUI model selection / autocomplete integration.

## 1.5.0 - 2026-10-09

Worktree transfer and job-status fidelity.

### Added
- **Post-run commit**: agent output in a worktree is committed to the `ninja/*`
  feature branch after each run, so `git merge ninja/<branch>` actually
  transfers the work (it previously carried only the pre-task snapshot).
- **Git-grounded results**: `files_modified` is computed from
  `git diff <baseline>..HEAD` instead of agent-claimed paths (fixes bare-path
  phantoms like `pytest.ini`); new `patch_path` artifact (`git diff --binary`
  under `<cache>/ninja-mcp/patches/`) attached to plan results.
- **`parse_output` baseline fix**: under worktree mode the diff baseline is the
  snapshot commit, not HEAD~1 (fixes snapshot files misattributed as agent
  output).

### Fixed
- **Status fidelity**: `run_tracked` marks a job `failed` (with reason in the
  list view) when the returned payload reports `overall_status: failed` or
  `status: error|failed` — jobs no longer list `completed` for failed runs.
- **Auth false positive**: error classification scans only the last 8000 chars
  of CLI output; agents grepping strategy sources no longer self-sabotage
  successful runs into "Authentication failed".

## 1.4.1 - 2026-10-01

Dynamic model discovery for OpenAI Codex CLI.

### Added
- **Codex dynamic discovery**: Multi-source model discovery for Codex operator:
  reads active model and NUX flags from `~/.codex/config.toml`, scans embedded
  JSON models from the `codex` binary, and queries recent models from SQLite history.
  Adds full native support for `gpt-6-luna`, `gpt-6.1-sol`, `gpt-6-sol`, `gpt-6-astra`.

## 1.4.0 - 2026-09-20

Researcher overhaul, coder robustness, and MCP efficiency.

### Added
- **Researcher overhaul (post-mortem)**: typed errors `{error_kind, message,
  retry_after_s}` with providers raising instead of returning silent `[]`;
  fixed `summarize_sources` (beautifulsoup4 now in base deps); new tools
  `researcher_arxiv_search`, `researcher_deep_research_batch`,
  `researcher_paper_fetch`; domain filters; real titles/snippets/source_type
  (fake score ladder removed); stale "coming soon" docs removed.

### Changed
- **Coder robustness**: durable job rows for sync tools (no orphan runs on
  client timeout); `request_key` idempotency; signal kills no longer misreported
  as auth failures; startup sweep of stale working jobs; progress refresh;
  `NINJA_FALLBACK_MODELS` chain for 429/503/quota/overload.
- **MCP efficiency**: handshake instructions and all tool descriptions trimmed
  (~30KB to ~4KB total); schemas and behavior unchanged.

### Tests
- New suites for errors/arxiv/enrichment/domain/batch/paper-fetch/fallback;
  hermetic model-routing test; basename touched-path assertions.

### Caveat
- export.arxiv.org throttles aggressively — space calls ≥3s; restart daemons
  to pick up; PyPI published locally (GitHub token broken, known).

## 1.3.1 - 2026-09-18

[1.3.1] - 2026-09-18: Native JetBrains Junie MCP host integration, CLI version flag support, and init target test coverage.

### Added
- **Native Junie MCP integration**: Added `ninja-mcp init junie` target with automated detection of `~/.junie` and configuration merge into `~/.junie/mcp/mcp.json` containing all 4 MCP servers (`ninja-coder`, `ninja-researcher`, `ninja-secretary`, `ninja-agent`).
- **CLI version flags**: Support for `--version` and `-v` flags in `ninja-mcp` CLI in addition to the `version` subcommand.
- **Init target test coverage**: Added comprehensive unit test suite in `tests/test_init_targets.py` verifying detection, installation, dry-run previews, and config merging for the Junie target.

### Verified (live)
- `tests/test_init_cli.py`, `tests/test_init_targets.py`, `tests/test_container_config.py`, and `tests/test_agent_e2e.py` passing 100%.

## 1.3.0 - 2026-09-16

Autonomous compound routines and context distillation for `ninja-agent`.

### Added
- **`run_and_diagnose` compound routine**: `agent_run_and_diagnose` (MCP) and
  `ninja-mcp agent run-and-diagnose` (CLI) execute test suites or build commands,
  automatically extracting failures, root causes, clean tracebacks, and test counts
  (`passed`, `failed`, `skipped`, `errors`), stripping noisy passing logs and ANSI codes.
- **`exec_pipeline` compound routine**: `agent_exec_pipeline` (MCP) and
  `ninja-mcp agent pipeline` (CLI) run an ordered batch of commands in a single
  round-trip with configurable `fail_fast` policy, per-step timing, and write guards.
- **`distill_logs` context condensation**: `agent_distill_logs` (MCP) and
  `ninja-mcp agent distill-logs` (CLI) tail, cluster, and deduplicate repetitive log lines,
  extracting unique patterns, recurrence counts, and isolated error traces.
- **End-to-end test suite**: `tests/test_agent_e2e.py` covering in-process
  executor operations, live stdio JSON-RPC MCP ClientSession calling autonomous routines,
  and real-world smoke scenarios.

### Changed
- **`ninja-agent` autonomous runner**: Transformed from atomic command executor
  into an outcome-driven autonomous runner tool with rate balancing and telemetry monitoring.
- JetBrains Junie CLI model discovery and effort configuration support.

### Verified (live)
- `tests/test_agent.py`, `tests/test_agent_cli.py`, `tests/test_agent_runner.py`,
  `tests/test_agent_e2e.py`, and `tests/test_container_config.py` passing with 100% pass rate.

## 1.2.0 - 2026-09-15

Background jobs that work in **every** MCP host, not just Tasks-capable ones.

### Added
- **submit/poll job tools** (coder): `coder_submit_simple`,
  `coder_submit_sequential`, `coder_submit_parallel` return
  `{job_id, status:"working", poll_interval_ms}` immediately and run in the
  background; `coder_job_status`, `coder_job_result`, `coder_job_cancel`,
  `coder_jobs_list` inspect/stop them. Runs on ordinary tool calls, so it works
  in opencode, Claude Code, Codex, Antigravity and anything else.
- `ninja_common.jobs.JobManager` — background runner built on the durable
  `SqliteTaskStore`: jobs survive restarts and are visible across sessions;
  `coder_job_cancel` actually interrupts the CLI process group.

### Why
- Verified via client handshake that opencode 1.18, Claude Code 2.1, Codex 0.154
  and Antigravity v1.0 all initialize with `capabilities.tasks = null` — the
  standard MCP Tasks path stays implemented and will light up automatically, but
  submit/poll is what makes background execution usable today.

### Verified (live)
- `NINJA_CODE_BIN=codex`: submit → `working` → poll → `completed` → result
  (file written); a second job `coder_job_cancel` → `cancelled` (process group
  terminated) with the server still serving calls.
- `tests/test_mcp_jobs.py` + `tests/test_mcp_tasks.py` — 17 passed.

## 1.1.0 - 2026-09-15

Background execution: long-running tools now run as **standard MCP Tasks** —
start a run, get a task id, keep working, and fetch or cancel the result later.

### Added
- **MCP Tasks across coder, agent and researcher.** Long tools advertise
  `execution.taskSupport = "optional"`; a task-augmented `tools/call` returns a
  task handle (`CreateTaskResult`), and the client follows up with `tasks/get`,
  `tasks/result`, `tasks/list`, `tasks/cancel`. Clients without the capability
  keep the exact synchronous behavior.
- **Durable task store** (`SqliteTaskStore`, `NINJA_TASKS_DB`, default
  `~/.ninja/tasks.db`): tasks survive restarts and are shared across sessions.
- **Real cancellation**: `tasks/cancel` interrupts the running work by
  terminating the CLI subprocess group (SIGTERM → SIGKILL), and safely no-ops for
  unknown/terminal tasks.
- **Progress notifications** (`notifications/progress`) emitted from the CLI
  streaming loop (~every 10s), best-effort.
- Docs: [docs/MCP_TASKS.md](docs/MCP_TASKS.md).

### Fixed
- Guarded the SDK's stale-completion race so a cancelled task can no longer tear
  down the server's task support.

### Verified (live)
- Task mode end-to-end with real operators **codex, claude, opencode and agy**:
  handle → poll → `completed` → `tasks/result`, expected files written.
- Cancellation interrupts in-flight work; a task is still queryable via
  `tasks/get`/`tasks/result` after a server restart.

### Notes
- The MCP Tasks capability is experimental in the SDK/protocol; live result
  waiters are in-process, and the store is local (not distributed).

## 1.0.17 - 2026-09-15

- **Replaced the deprecated Gemini CLI operator with Antigravity (`agy`).**
  New `AgyStrategy` runs `agy --add-dir <repo> --dangerously-skip-permissions
  --output-format stream-json -p <prompt>` (stream-json keeps the watchdog alive
  and yields a structured result). Models are discovered dynamically via `agy
  models` (no hardcoded list); the default omits `--model` and lets agy choose.
  Operator detection, config UI, operator/default/compatibility maps and the
  settings registry all switched gemini → agy; the MCP-host target is
  Antigravity.
- **Fixed the Claude Code operator:** pass the prompt via `-p` (a bare
  positional was dropped) and use version aliases (`sonnet`/`opus`/`haiku`)
  instead of expired dated model ids.
- Verified live: with `agy` (e.g. model `claude-sonnet-4-6`) the sequential,
  parallel and delegate flows all succeed and write the expected files; Claude
  sequential also passes.

## 1.0.16 - 2026-09-15

- **OpenCode provider sub-selection (dynamic, OpenCode only).** The model picker
  now exposes a provider dropdown for OpenCode — the one operator with many
  providers (Anthropic, OpenAI, Google, Z.AI, OpenRouter, …). Providers are
  discovered from `opencode models` (no hardcoded list; the previous Anthropic
  exclusion is removed) and models per provider from `opencode models
  <provider>`. The dropdown is hidden for native operators and Aider, which have
  a single provider. Configure a provider (e.g. `opencode auth`) and it shows up
  automatically; you can also type any `provider/model` id directly.

## 1.0.15 - 2026-09-14

- **Model list follows the selected operator.** For a native operator
  (codex/junie/claude/gemini) the picker shows that operator's provider even if
  the stored model still carries another operator's prefix (e.g. an OpenRouter
  id under codex); Aider is pinned to OpenRouter.
- Fixed Aider model parsing (`- provider/model` rows yielded `-` as the id) —
  deduped chat models now list correctly; Gemini/Claude catalogues come from the
  single source of truth and match the operator-compatible ids.

## 1.0.14 - 2026-09-14

- **Config TUI: no more "ended queue object" I/O error when enabling a module.**
  The TUI started/stopped daemons via an in-process `os.fork()` while Textual's
  event loop and worker threads were running, corrupting their queues. Daemon
  start/stop now go through `ninja-mcp daemon …` in a background worker, and
  worker→UI posts become no-ops once the app stops.
- **Config TUI: the operator picker now lists every operator, not just those on
  the TUI process's PATH.** CLIs are also discovered in common install dirs
  (`~/.local/bin`, npm/bun/cargo globals, nvm, Homebrew, `/usr/local/bin`), so
  claude/junie/gemini/aider show up even under a minimal service PATH;
  uninstalled ones are labelled and selecting them is refused with a clear
  message (and the picker resets).

## 1.0.13 - 2026-09-14

- **Fix `ninja-mcp update` hanging on the encrypted-store password.** With a
  password-protected store the daemon restart inherited the updater's TTY,
  found no password, and blocked on a `getpass` prompt until the subprocess
  timeout — surfacing as "Daemon restart timed out". The updater now resolves
  (and prompts once for) the store password itself and hands it to the restart
  via `NINJA_CREDENTIAL_PASSWORD`; the daemon strips it from its child env and
  passes it through an inherited fd. Restart stdin is closed and the timeout is
  120s.
- `secrets_store.ensure_store_unlocked()` added (absent/passwordless/prompt
  aware) and the updater reuses the resolved password when rewriting MCP config.

## 1.0.12 - 2026-09-14

- **Models auto-route to the active operator.** A single source of truth
  (`ninja_common.operator_models`) knows what each coding CLI can run. The model
  selector and `NinjaConfig.from_env` now fall back to the operator's own
  default instead of leaking an OpenRouter id into Codex/Claude/Gemini/Junie;
  text tasks (agent/secretary) pin a compatible model too.
- **Operator-relative model autocomplete.** The config picker shows only the
  selected operator's catalogue: native operators expose a single provider
  (codex, junie, claude, gemini), Aider lists OpenRouter, and static fallbacks
  never suggest another operator's ids.
- CI: repaired stale Modules/API-Keys TUI tests (moved to the inline
  `ModuleRow`/`DaemonRow`/`APIKeyRow` API) and made search-provider tests
  hermetic so a developer keyring can't leak in. Lint and all test jobs pass.

## 1.0.11 - 2026-09-14

- Fix text tasks (agent `plan`/`review`, secretary `codebase_report`/summary)
  ignoring the module's operator/model: provider-specific model-class/task env
  vars were sent to a different operator (e.g. an OpenRouter id to codex),
  failing the call. The module model is now pinned for text tasks.
- Parse codex assistant output (`item.completed`/`agent_message`) in addition to
  opencode's `text` parts. Verified live end-to-end through codex + gpt-5.6-luna.

## 1.0.10 - 2026-09-14

- **Per-module operators.** The coding CLI is now configurable per module —
  coder (`NINJA_CODE_BIN`, shared by quick/sequential/parallel), secretary
  (`NINJA_SECRETARY_OPERATOR`), agent (`NINJA_AGENT_OPERATOR`, new). Researcher
  keeps its own search engines. Pick each in its Models-tab section; changing one
  refreshes only that module's providers.
- **Secretary and agent execute through their own operator.** `agent.plan`
  (rationale), `agent.review` (summary), `secretary.codebase_report` (AI
  Insights) and `analyse_file` (summary) now run the module's operator + model;
  text tasks run in a throwaway git dir with context embedded, so the real repo
  is never modified. Heuristic/static fallback when the operator is unavailable.
- **Config TUI:** the Docker installer creates the workspace directory instead
  of rejecting a missing path; module/daemon toggles no longer crash when a
  daemon fails (clear notification + log path); operator pickers verified.
- Fixes and tests for the above.

## 1.0.9 - 2026-09-14

- **`ninja-mcp update` no longer silently no-ops.** The uv reinstall now passes
  `--refresh`, so a stale local index cache can no longer make `update` report
  success while leaving the old version installed (the failure seen on some
  machines).
- Bootstrap note: versions **≤ 1.0.8** carry the no-op bug, so a machine on an
  older build may need one manual `uv tool install --force --refresh ninja-mcp`
  before `ninja-mcp update` starts working.

## 1.0.8 - 2026-09-14

- **Keys: our key if present, otherwise the operator's own auth.** The child
  coding CLI is spawned with a sanitized environment — inherited API keys are
  stripped (a stale shell key can no longer leak in or shadow), ninja's key from
  the encrypted store is injected when available, and host-auth operators
  (Codex/Claude/Junie) never receive a key. So you are not prompted and not
  blocked when relying on the operator's login.
- **Encrypted store is primary** (OS keychain is the fallback, no shadowing);
  passwordless stores open without a prompt; the TUI key save reports real
  errors instead of silently falling back to plaintext.
- **`ninja-mcp update` robustness:** detects the install method (uv tool / pipx /
  pip) and upgrades that environment; pip retries with `--break-system-packages`
  on PEP 668 (externally-managed) hosts; clearer failure output. Fixes updates
  that failed or were a no-op on other machines.
- Tests isolate the encrypted store from the real HOME (`NINJA_CREDENTIALS_DB`).

## 1.0.7 - 2026-09-14

- **Secrets: the encrypted store is now the single source of truth.** API keys
  (`*_API_KEY`) are never written to `~/.ninja-mcp.env` and never exported into
  the process environment; they are read on demand from the AES-256-GCM store.
  Existing plaintext secrets are migrated in and scrubbed.
- **Cross-platform store-password delivery — never via env:** inherited fd from
  `daemon start`, systemd `LoadCredential` (Linux), password file (launchd),
  OS keychain/keyring (macOS Keychain / Secret Service), or interactive prompt.
  Added `scripts/provision_systemd_credential.sh`.
- **Config TUI is more compact** — borderless tables, underline inputs, chip
  buttons, fewer nested borders/paddings — with inline, keyboard-focusable
  module and daemon toggles and a per-provider inline API-key editor
  (↑/↓ navigation). Includes encrypted-store password set/change/reset controls.
- Archived stale report/investigation markdown into `docs/archive/`.

## 1.0.6 - 2026-09-13

- **Coder plan input is tolerant and self-explanatory.** `PlanStep.id` and
  `title` are now optional and auto-generated (`step_N` / first task line);
  only `task` is required. Malformed plans now return an indexed, model-readable
  error (e.g. `steps[0] is missing the required 'task' field …`) instead of the
  opaque client-side `Input validation error: 'id' is a required property`.
- **Codex models now appear in the config model picker**, the operator list
  shows installed/available status, and switching operator refreshes providers.
  Also fixed a Textual 7.5 crash (`Select.NULL` → `Select.BLANK`).
- **Daemons autostart with the system.** New systemd user unit for the module
  daemons plus `scripts/run_daemons.sh` (PATH + env bootstrap) and
  `scripts/install_service.sh`.
- Added local release automation (`scripts/release.sh`, make/just targets,
  `docs/RELEASING.md`) and live battle E2E scripts
  (`scripts/e2e_live.sh` / `scripts/e2e_live.py`).

## 1.0.5 - 2026-09-13

- Reworked `ninja-mcp update`: version-aware with channel detection
  (github / pypi / brew), PEP 440 comparison, Rich progress UI, and a
  `--channel` override. The daemon upgrade path now installs from PyPI.
- Added OpenAI Codex CLI as a host-auth coder strategy (ChatGPT login, no API
  keys) with native subagent orchestration via `codex exec --json`.
- Switched the default model roles to `openrouter/deepseek/deepseek-v4.1-flash`.

## 1.0.3 - 2026-09-13

- Added a Modules tab to the Textual config TUI (`ninja-config configure`, press `7`):
  enable/disable/start/stop per-module, plus a uv-based installer for missing
  module binaries.
- Fixed `DaemonManager._save_enabled_modules` so it rewrites every matching
  `NINJA_ENABLED_MODULES` line (plain and `export` forms) in `~/.ninja-mcp.env`,
  eliminating stale duplicate values.
- Enabled the `ninja-agent` module on the host (`NINJA_ENABLED_MODULES=coder,researcher,agent`)
  with its daemon running on port 8103.

## 1.0.1 - 2026-09-08

- Fixed the GitHub release workflow to publish to PyPI with the configured API
  token secret.
- Updated Docker image defaults and package metadata for the 1.0.1 release.

## 1.0.0 - 2026-09-08

- Added a non-root Python 3.12 container image with local package installation.
- Added Compose profiles for coder, researcher, secretary, and agent services.
- Added local-only port bindings, read-only mounts where safe, named config and
  cache volumes, and HTTP/SSE healthchecks.
- Documented runtime-only credentials and the limitation that host-authenticated
  coding CLIs are not included in the image.

### Security and migration notes

- Do not put API keys in the Dockerfile, Compose file, image, or build context.
- Existing host configuration is not automatically mounted; use the named
  volumes or pass `NINJA_CREDENTIAL_PASSWORD` at runtime.
- Coder worktrees are stored under the Ninja cache volume and must be merged or
  pruned deliberately.
