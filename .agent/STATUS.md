# STATUS.md - Session Status

## Session Information

**Session ID:** mcp-2026-07-28
**Started At:** 2026-11-25
**Last Updated:** 2026-12-06
**Session Type:** Feature/Major release - MCP SDK 2.3.0 port + protocol 2026-07-28 (Skills, Tasks, Elicitation, File Uploads)

## Latest Session (2026-12-06): ci-flakes-3.0.1 — fix the two red tests of CI run 47662457488

**Branch:** `fix/ci-flakes-3.0.1` (from `main` @ `a1c0682`). **Status:** done, not pushed.

- `test_task_push.py` idle-stream test: the test timed out `next_frame()`, which
  cancelled the SSE read. httpcore closes the connection on a cancelled body read, so
  the server cancelled the idle handler. Product ordering was already correct (slot
  before ack, `task_push.py:398-401`). `RawClient.listen` now reads frames in a
  background task and queues them.
- `test_sigusr1_dump.py`: it hard-coded signal `10`, which is SIGBUS on macOS
  (SIGUSR1=30). It was not an install race: `run()` registers the handler before
  `asyncio.run`. The test now sends `signal.SIGUSR1` and waits for the dump.
- **Open (env):** the shared `.venv` mixes `opentelemetry-api` 1.46.1 with sdk/exporters
  1.45.2, so two `test_telemetry.py` tests fail locally with an ImportError.

## Latest Session (2026-12-06): task-push-otel — task status push + OpenTelemetry

**Branch:** `feat/task-push-otel` (based on `main` @ `213c5b8`). **Status:** done, not merged.

- **Task push** (ext-tasks 2026-07-28 "Task Status Notifications"): `subscriptions/listen`
  with `notifications.taskIds` → `notifications/tasks` (full `DetailedTask`). Seam:
  `SqliteTaskStore(events=TaskEventSink)` publishes `TaskChanged`;
  `mcp_ext/task_push.py` (`InMemoryTaskEventBus`, `TasksListenHandler`) renders via
  `TasksExtension.render_task` (same code as `tasks/get`). Wired into all four servers
  through `build_protocol_extensions(..., task_events=)` → `on_subscriptions_listen`.
- **Telemetry**: `ninja_common/telemetry.py` (`configure_telemetry`, `job_span`,
  `with_trace_context`); optional extra `otel`. `ninja.job` wraps
  `TasksExtension._execute` and `JobManager`; CLI/shell children get `TRACEPARENT`.
- **Decisions:** `MethodBinding` refuses spec methods, so the listen handler is passed
  to `Server(...)` like the resource handlers. Only `taskIds` is acknowledged (lists are
  static); side effect: at 2026-07-28 the SDK now advertises `tools.listChanged` /
  `resources.subscribe` = true because `subscriptions/listen` is served. The stream
  closes gracefully once every acknowledged task is terminal; snapshots are sent first.
- **Not done:** `uv.lock` not regenerated for the `otel` extra (ORIENTATION: never
  `uv lock`; a lock run also bumps `opentelemetry-api` 1.45.2→1.46.1).
- **Pre-existing on main:** `tests/test_timeout_defaults.py::test_inactivity_timeout_defaults`
  fails (expects 180s; `63a5924` changed defaults to 900s).

## Latest Session (2026-11-25): mcp-2026-07-28 — MCP SDK 2.3.0 port + Skills/Tasks/Elicitation/File-Uploads

**Active Task:** Port all four servers to MCP SDK `2.3.0` / protocol revision
`2026-07-28` and implement the four capabilities shipped on top of it (Skills over
MCP, Tasks extension, MRTR elicitation, experimental File Uploads).
**Status:** COMPLETED and released. **v2.0.0** tagged and pushed, published to PyPI;
`main` == `origin/main` at `91ab555`.

**Deliverables:**
1. **Shared protocol-extension package — `src/ninja_common/mcp_ext/`:**
   - `protocol.py` — `2026-07-28` version constant, client-extension gating
     (`client_declares`, `require_extension`).
   - `models.py` — wire models for skills/tasks/files (snake_case attrs, camelCase wire).
   - `tasks_store.py` — `TaskStore` port + `SqliteTaskStore` (reuses the `tasks` table,
     MCP `taskId` == existing job id) + `InMemoryTaskStore`.
   - `tasks.py` — `TasksExtension`: `tasks/get`, `tasks/update`, `tasks/cancel`.
   - `tasks_client.py` — client-side task helper used by tests and examples.
   - `skills.py` — `SkillsExtension` + `SkillCatalog`: `skills/list`, `skills/get`,
     sha256/size manifests, files served through Resources.
   - `apply.py` — applies `Extension` objects to the lowlevel `Server`: registers
     `methods()` bindings, advertises `settings()`, refuses to replace handlers
     (the composition-tier `MCPServer` behavior, done by hand).
   - `wiring.py` — per-module skill root resolution (`NINJA_SKILLS_DIR` override),
     catalog loading, resource handlers, `build_protocol_extensions`.
   - `files.py` — `FileUploads`: `x-mcp-file` schema helper, inline decode + digest/size
     validation, download targets in `_meta` only.
2. **Transports — `src/ninja_common/mcp_http.py`:** `build_asgi_app` serves modern
   Streamable HTTP at `/mcp` side by side with the legacy `/sse` + `/messages` on the
   same port; used by all four modules.
3. **All four `src/ninja_*/server.py`** ported to the v2 lowlevel API
   (constructor-registered handlers, `on_list_tools`/`on_call_tool`/…), serving both
   the `2026-07-28` and legacy revisions from one server object.
4. **Skill bundles — `src/ninja_common/dist/skills/<module>/`:** 11 `SKILL.md`
   directories (coder 4, researcher 3, secretary 2, agent 2).
5. **Tests:** `tests/test_mcp_protocol_extensions.py`, `tests/test_mcp_elicitation.py`,
   `tests/test_common/mcp_ext/` (`test_tasks.py`, `test_skills.py`,
   `test_skill_bundles.py`, `test_files.py`).
6. **Docs:** new `docs/MCP_PROTOCOL_2026.md`; `docs/MCP_TASKS.md` rewritten for the
   extension verbs; corrected `docs/RESOURCES_API.md`, `docs/PROMPTS_API.md`, and the
   secretary/researcher docs that described surfaces which did not exist.

**Commits (main, pushed):** `0705f20` … `d068025` (merge of `feat/mcp-2026-07-28`),
`91ab555` chore(release): bump version to 2.0.0 (tag `v2.0.0`).

**Verification:**
- Full suite in the primary checkout: **1953 passed, 26 skipped**, plus 5 known
  pre-existing environment failures (see below) — none caused by this port.
- `ruff check src` / `ruff format --check src`: clean (131 files formatted);
  `mypy src`: no issues in 127 source files. (Ruff/mypy project config excludes
  `tests/`.)
- Live `/mcp` handshake with a `2026-07-28` client proven against a running server
  (`server/discover`, extension advertisement, `resultType` envelope).
- PyPI `ninja-mcp==2.0.0` published and verified via the JSON API.
- Known pre-existing failures (environment, not regressions):
  1. `tests/test_integration.py::test_multi_agent_task_execution`
  2. `tests/test_integration.py::test_structured_logging_integration`
  3. `tests/test_auto_updater.py::test_find_editable_repo_detects_real_layout`
  4. `tests/test_ninja_fixed.py::test_no_old_servers_running`
  5. `tests/test_coder/test_opencode_e2e.py::TestMetadata::test_metadata_structure`
     and `::TestCommandStructure::test_command_order` (full-suite order only)

**Decisions (non-obvious ones):**
1. **Skills and Tasks are hand-written extensions.** `mcp 2.3.0` ships no `Skills`
   class and no tasks dispatch (`mcp_types` has the task models, nothing routes
   `tasks/*`). Both are implemented as our own `Extension`s in `mcp_ext/` rather than
   waiting for SDK support.
2. **Tasks and custom `resultType` are `2026-07-28` only.** Returning them to a legacy
   client errors inside the SDK, so task creation and `resultType` are gated on the
   client declaring the extension in `_meta`.
3. **File uploads are inline-only and opt-in** (`NINJA_MCP_ENABLE_FILE_UPLOADS=1`).
   Out-of-band upload was rejected: extensions cannot add HTTP routes and the SDK's
   `custom_route` is unauthenticated, so accepting an upload URL would be an
   unauthenticated write path.
4. **Elicitation uses MRTR on `2026-07-28`** (`InputRequiredResult` + sealed
   `request_state`, client retries with `inputResponses`) and push elicitation on
   legacy connections; one code path, era-dependent behavior.
5. **`tasks/result` and `tasks/list` no longer exist** in the extension. Results are
   returned inside `tasks/get` when the task reaches a terminal state.

## Latest Session (2026-10-11): Pi integration (pi.dev)

**Active Task:** Add Pi (pi.dev) as a possible ninja CLI to run (coder strategy) and as an init/integration target (`ninja-mcp init pi`).
**Status:** COMPLETED and released (v1.5.1 released and pushed to origin/main).

**Commits (main, pushed):**
1. `2de71e3` feat(pi): Pi (pi.dev) CLI operator and MCP init integration
2. `b83dff6` chore(release): bump version to 1.5.1 (tag v1.5.1)

**Components delivered:**
1. **Init Target (`ninja-mcp init pi`):**
   - `src/ninja_common/init_targets/pi.py`: `JsonMcpTarget` for `~/.pi/agent/mcp.json` with detection at `~/.pi/`.
   - `src/ninja_common/init_cli.py`: registered `pi` target in `ninja-mcp init` and `ninja-mcp init detect`.
2. **Pi Strategy & Driver Integration:**
   - `src/ninja_coder/strategies/pi_strategy.py`: `PiStrategy` implementing `CLIStrategy`, with non-interactive `pi -p --mode json [--model <model>] [--thinking <level>] "<prompt>"`, JSONL tool execution events parsing (`write`/`edit`), retryable error classification, timeout management.
   - `src/ninja_coder/strategies/__init__.py`: exported `PiStrategy`, `check_pi_auth`.
   - `src/ninja_coder/strategies/registry.py`: registered `pi` with safe binary-name detection (`pi`, `pi.exe`, `pi-*`).
   - `src/ninja_coder/driver.py`: passes `thinking` flag for Pi via `resolve_pi_thinking(task_type)`.
3. **Defaults, Discovery & Operator Models:**
   - `src/ninja_common/defaults.py`: `PI_MODELS`, `PI_THINKING_LEVELS` (`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`), `OPERATOR_DEFAULT_MODELS["pi"] = "deepseek-v4.1-flash"`, `OPERATOR_STATIC_MODELS["pi"]`, `PROVIDER_MODELS["pi"]`.
   - `src/ninja_common/pi_discovery.py`: dynamic discovery via `pi --list-models` table parsing, `~/.pi/agent/settings.json` (`defaultModel`), and static fallback with TTL caching.
   - `src/ninja_common/operator_models.py`: `OPERATOR_NATIVE_MODELS["pi"]`, `is_model_compatible`, `resolve_operator_model`, `normalize_pi_model`, `resolve_pi_thinking`.
4. **Configuration, TUI & UI:**
   - `src/ninja_config/model_selector.py`: `discover_pi_models`, `_load_pi_models`, `_get_pi_models`, added to `OPERATORS` and `NATIVE_OPERATOR_PROVIDERS`, `check_operator_auth`.
   - `src/ninja_config/ui/model_cache.py`: `cached_get_pi_models`.
   - `src/ninja_config/ui/model_autocomplete.py`: autocomplete and native provider matching for `pi`.
   - `src/ninja_config/config_shared.py`: `OperatorDef("pi", ...)`, `detect_tools`.
   - `src/ninja_config/modern_tui.py`: host-auth handling for `pi`.
   - `src/ninja_config/tui_installer.py`: `OPERATOR_REQUIRED_KEYS["pi"] = ()`.
   - `src/ninja_config/ui/operator_config.py` & `src/ninja_config/ui/base.py`: detection and interactive selection.
   - `src/ninja_config/settings_registry.py`: `NINJA_PI_TIMEOUT`, `NINJA_PI_THINKING`, `NINJA_PI_THINKING_QUICK/SEQUENTIAL/PARALLEL`.
5. **Tests:**
   - `tests/test_init_targets.py` & `tests/test_init_cli.py`: `TestPiTarget` and `TestPi` testing fresh install, dry run, merge, conflict, backup.
   - `tests/test_pi_strategy.py`: 22 unit tests for command generation, auth check, registry, JSONL output parsing, error classification, driver flag attachment, timeout, thinking resolution.
   - `tests/test_pi_discovery.py`: unit tests for `pi --list-models` output parsing, settings current model reading, catalog caching.

**Verification:**
- Quality gates: `ruff check` clean on all touched files, `ruff format --check` clean, `mypy` 0 errors on all touched files.
- Pytest: 133/133 tests passed across pi strategy, pi discovery, init targets, init cli, codex, and junie strategy.
- Live probe: `ninja-mcp init pi --dry-run` generated valid `mcp.json`, `ninja-mcp init detect` detected live `~/.pi/agent/mcp.json`, `discover_pi_models()` discovered 6 models live, and live `NinjaDriver` execution in isolated temp repo successfully invoked `pi` to create files and parsed touched files.

## Latest Session (2026-09-19): delivery — all work committed

**Commits (main, NOT pushed):**
1. `bbc84e6` feat(researcher): P0+P1 — typed errors (ErrorKind/ErrorInfo),
   bs4→base deps, researcher_arxiv_search, paper_fetch, deep_research_batch,
   domain filters, enrichment/source_type, docs sync. 20 files.
2. `f78cfe9` fix(coder): orphan prevention — JobManager.run_tracked (durable
   rows for sync tools), request_key idempotency, signal-kill classification
   (no more SIGTERM→"Authentication failed"), startup sweep of stale working
   jobs, progress refresh. 9 files. Separate commit per user request.
3. `5a5189d` fix(researcher): quote arXiv free-text terms (phrase search, was
   OR-ed by arXiv), map arXiv HTTP 406 → rate_limited/retry 30s.
4. `7d7353c` feat(coder): NINJA_FALLBACK_MODELS chain — retryable model-side
   failures (429/503/quota/overload) swap to next model; 22 tests, gates green.
5. `cd61711` refactor(mcp): handshake trim — coder instr 5253B→746B,
   researcher 3127B→632B; descriptions ~23KB→~2.7KB total. Schemas untouched.
6. `5568ab7` refactor(mcp): all-tool descriptions 4571B→3471B (4 servers),
   usage guards kept (submit→status→result, serial rule, misused params).

**Verified:** ruff+mypy+pytest green on all touched files both in worktrees and
on main. Live: summarize_sources returns real bs4-parsed summary (P0-2 fixed
in prod env bs4 4.15.0); registry sweep proven (zombie e3a438da → failed
"lost: daemon restart before completion", 0 working rows of 101 jobs); new
tools (arxiv_search/batch/paper_fetch) registered on live researcher daemon.
Researcher daemon PID 3173620, coder 549476 (both restarted today); agent
untouched. Worktrees/branches for all three plan runs pruned.

**Notes:**
- arXiv IP throttled this host during testing (HTTP 406 storm). Quoted-query
  fix is unit-covered; live end-to-end for arxiv_search still pending a
  clean-window probe: single `researcher_arxiv_search(query="attention is all
  you need", categories=["cs.CL"], max_results=3)` expected to return
  1706.03762. Do NOT burst.
- MCP submit-timeout incident (see .session post-mortem): orphan killed,
  root-caused, fixed in f78cfe9.
- Session's own coder/researcher MCP client pipes died with the daemon
  restarts; ninja-coder tools detached from this session afterward. New
  sessions re-handshake automatically and will see the new tools.
- Pre-existing failures left untouched: test_provider_factory_default
  (default perplexity vs asserted duckduckgo), ruff debt in
  tests/test_strategies.py, logger lines not reaching daemon logs at startup
  (stderr plumbing), sqlite ResourceWarning leak in provider path.

## Latest Session (2026-09-19): ninja-researcher post-mortem

**Context:** User supplied a usage post-mortem (visual-student research session) +
prioritized API spec. Explore agent verified all claims against code.

**Confirmed root causes:**
1. `bs4` only in `[researcher]` extra; live daemon env (uv tool, bare install) lacks it
   → `No module named 'bs4'` leaks into `combined_summary` (tools.py:487, 582-587).
2. No typed errors — failures surface as `sources_found:0` / `status:"error"` with
   message buried in summary fields (tools.py:189-195 etc.).
3. Providers swallow exceptions → [] (search_providers.py:94-96, 169-174, 276-281);
   burst rate-limit overflow indistinguishable from "no results".
4. Fake artifacts: "Search result N" titles, copied snippets, score ladder
   (search_providers.py:251-256). No arXiv code. Stale "(coming soon)" docs
   (server.py:215-232, docs/RESEARCHER.md, RESEARCHER_SPEC.md).

**Filed:**
- `.session/2026-09-19_ninja-researcher-postmortem.md` (full verdicts + P0/P1/P2 spec
  + operating rules for agents using ninja-researcher until fixed)
- ROADMAP.md: new CRITICAL task "ninja-researcher reliability & API overhaul"

**Pending user decision:** implementation scope (P0 vs P0+P1); approval to reinstall
live uv tool env + restart researcher daemon (required for bs4 fix; restart not reload).

## Previous Session (2026-09-16): Junie catalog / normalizer / effort

**Verified live first (3 cheap `say hi` probes, junie CLI):**
- `gpt-5.6-luna` → SUPPORTED (exit 0, "Hi!") — despite being a Codex-model id.
- `gemini-3.8-flash` → SUPPORTED (exit 0). `grok-4.6` → SUPPORTED (exit 0).
- `~/.junie/settings.json`: effortPerModel grok-4.6/gemini-3.8-flash/deepseek-v4-flash,
  modelForLaunch gemini-3.8-flash.

**Delivered (uncommitted, no commit per instructions):**
1. `src/ninja_common/defaults.py` — JUNIE_MODELS: versioned ids first
   (deepseek-v4-flash, gemini-3.8-flash, grok-4.6, gpt-5.6-luna) + legacy
   shorts kept; new JUNIE_MODEL_ALIASES (gpt/gemini-flash/grok → versioned),
   JUNIE_EFFORT_LEVELS; MODEL_DATABASE +3 junie entries. OPERATOR_STATIC_MODELS /
   PROVIDER_MODELS / OPERATOR_NATIVE_MODELS / OPERATOR_DEFAULT_MODELS sync for free
   (reference JUNIE_MODELS; default stays deepseek-v4-flash).
2. `src/ninja_common/operator_models.py` — normalize_junie_model (prefix-strip +
   alias + case-canonicalize, never raises), resolve_junie_model (loud ValueError
   with valid list), resolve_junie_effort (per-call → NINJA_JUNIE_EFFORT_<TYPE> →
   NINJA_JUNIE_EFFORT → None; invalid raises); resolve_operator_model normalizes
   junie ids before the compat check (silent fallback preserved).
3. `src/ninja_coder/strategies/junie_strategy.py` — build_command: loud model
   resolve + `--effort <v>` from extra/env, omitted when unset; metadata effort.
4. `src/ninja_coder/driver.py` — `_additional_flags_for_task(use_coding_plan,
   task_type)` (junie-gated effort), used at both build_command call sites.
5. `src/ninja_config/settings_registry.py` — NINJA_JUNIE_EFFORT (+_QUICK/_SEQUENTIAL/
   _PARALLEL), choice low|medium|high, default "" (TUI picks up automatically).
6. Tests: test_junie_strategy (normalize/alias/effort/unknown→ValueError/driver
   passthrough), test_operator_model_routing (junie pin kept, prefix/alias resolve),
   test_model_picker_operator (guess_provider junie ids → junie, static coverage).
7. `guess_provider` needed NO code change: with operator=junie all 4 versioned ids
   resolve via the synced native catalogue (previously gpt-5.6-luna → openai).

**Verification:** ruff check/format + mypy clean; 91 targeted + 212 adjacent tests pass
(existing failures: none new — pre-existing tree changes from another session in
CLAUDE.md/tests/conftest.py/test_driver.py/test_model_selector.py/test_driver_unit.py
untouched). Live e2e (NINJA_CODE_BIN=junie, MODEL=gemini-3.8-flash, EFFORT=low,
/tmp git repo, trivial hello-junie.txt task): SUCCESS, MODEL=gemini-3.8-flash,
file created with exact content, /tmp cleaned. In-process chain check:
`--model gemini-3.8-flash ... --effort low` confirmed in built command.

## Notes for Next Session
- Pre-existing uncommitted changes from ANOTHER session (env-isolation fixtures etc.)
  were left untouched; this session's files: defaults.py, operator_models.py,
  junie_strategy.py, driver.py, settings_registry.py + 3 test files. No commit made.
- Bare `sonnet`/`opus` still pass through to Junie un-remapped (no verified
  versioned target; budget allowed only 3-4 probes).
- `~/.ninja-mcp.env` not modified (env overrides used only in launch environment).

## Latest Session (2026-09-13): Codex models in config + daemon autostart

**Active Task:** Codex models missing from config model picker; operator
availability checks; daemons not starting with the system. All COMPLETED.

**Root causes found & fixed:**
1. **Codex models invisible in the Models tab** — `ModelRolePicker._operator()`
   did not know `codex`, so `NINJA_CODE_BIN=codex` fell back to `opencode`;
   provider options came only from `opencode models` discovery (never a
   `codex` provider); `guess_provider("gpt-5.6-luna")` mapped to `openai`.
   - `src/ninja_config/model_selector.py` — added `NATIVE_OPERATOR_PROVIDERS`,
     `normalize_operator()`, `native_provider_for_operator()`.
   - `src/ninja_config/ui/model_autocomplete.py` — operator-aware
     `guess_provider(model_id, operator)`; native provider offered in
     `_initial_options`/`_apply_providers`; `on_operator_changed()`;
     `_operator()` delegates to `normalize_operator`. Also fixed pre-existing
     **Textual 7.5 crash**: `Select.NULL` → `Select.BLANK`.
   - `src/ninja_config/modern_tui.py` — operator-aware provider buttons,
     `_guess_provider`, plus operator status/availability/selection UI.
2. **Operator installed/available checks** — `_operator_buttons` now lists all
   operators with installed ✗/✓, host-auth vs API key, and current marker;
   a background worker `_check_operator_availability` probes `check_operator_auth`
   and shows available/unavailable; `_populate_operator_buttons` mounts one
   button per installed operator; `_select_operator` guards uninstalled ones
   and refreshes all model pickers.
3. **Daemons did not start with the system** — the installed unit was stale
   (ran legacy `run_daemon.sh` HTTP :8947, sourced the wrong env file) and was
   `disabled`. Rewrote `scripts/ninja-cli-mcp.service` as a module-daemon
   `Type=oneshot`/`RemainAfterExit` unit; added `scripts/run_daemons.sh`
   (PATH + `~/.ninja-mcp.env` bootstrap) and `scripts/install_service.sh`.
   Verified: `enabled`, `active`, `Linger=yes`, restart cycle brings all three
   daemons (coder :8100 / researcher :8101 / agent :8103) back with operator
   PATH (`~/.opencode/bin`, nvm node bin) inherited.

**Verified live:** TUI headless tests (codex provider options + models +
operator switch), 107 targeted tests pass, live daemons + systemd restart.

## Current Focus

**Active Task:** Multi-part session (all COMPLETED and pushed to `origin/main`)
**Priority:** HIGH
**Status:** COMPLETED

**Delivered (commits):**
1. `9ccd946` feat(config): module toggler + installer in TUI, enable agent
   - `src/ninja_config/modern_tui.py` — **Modules** tab (`7`): ListView of all 4 modules
     with enabled ✓/○, daemon ●/○, binary ✓/✗, port; Enable/Disable/Start/Stop/Install buttons.
   - `src/ninja_common/daemon.py` — `_save_enabled_modules` now updates BOTH plain + export
     `NINJA_ENABLED_MODULES` lines (stale-duplicate bug fix).
2. `39e5b16` fix(ci): ruff-format modern_tui + localize `import subprocess` into `_install_worker`
   (test_auto_updater asserts modern_tui has NO module-level subprocess).
3. `4eee54f` feat(update): version-aware updater with github/pypi/brew channels
   - `src/ninja_config/auto_updater.py` — rewritten: channel auto-detect (github=pypi=brew),
     version comparison (PEP 440), Rich spinners + summary table, `--channel` override.
   - `src/ninja_common/daemon.py` `upgrade()` — now installs from PyPI (was stale GitLab registry).
   - `_installed_version` robust fallback chain: pkg_metadata → ninja_agent → "0.0.0-dev".
4. `282d265` feat(coder): Codex CLI strategy + default to DeepSeek V4.1
   - `src/ninja_coder/strategies/codex_strategy.py` — host-auth strategy (ChatGPT login, no keys),
     `codex exec --json`, parses JSONL file_change events, native subagents via
     `build_command_with_multi_agent`.
   - Wired into registry/__init__/config_shared/model_selector/ui/tui_installer.
   - Default model roles → `openrouter/deepseek/deepseek-v4.1-flash`; CODEX_MODELS
     (gpt-5.6-luna default), NINJA_CODEX_TIMEOUT setting.
   - Default-model VALUE assertions removed from tests (structural checks only — no test churn
     on model changes).
5. `c8a4506` chore(release): bump version to 1.0.5
6. `4058142` feat(release): automate local release flow (`scripts/release.sh`)
   - `scripts/release.sh`: preflight (main/clean/tag-free/changelog), version bump across all
     versioned files (uv.lock edited directly, never `uv lock`), quality gates, build, commit+push,
     tag, local PyPI publish (token from UV_PUBLISH_TOKEN/PY_PI_TOKEN/.env), PyPI verification.
   - Make targets: `release`, `release-dry-run`, `release-tag-only`, `publish-local`.
   - just targets: `release-local`, `release-dry-run`, `release-tag-only`, `publish-local`.
   - Docs: `docs/RELEASING.md`, README release rows.

## Verification
- ruff format/check + mypy (101 src files): all clean.
- pytest: 192+ relevant tests pass (updater, codex, strategies, config_shared, defaults,
  model_selector, modern_tui modules/api-keys).
- Live e2e: `ninja-mcp update` (up-to-date + force paths), codex real task execution + JSONL
  parse, agent daemon running on 8103.
- `test_no_old_servers_running` fails ENVIRONMENTALLY (pre-existing): asserts zero
  `ninja_*server` under `~/.local/share/uv/tools/ninja-mcp/`, but user's own coder/researcher
  daemons run from there.

## Release 1.0.5 — DONE
- GitHub Release v1.0.5 created; CI green.
- PyPI `ninja_mcp-1.0.5` (wheel + sdist) published LOCALLY with all-projects token
  (GitHub `PYPI_API_TOKEN` secret is still the invalid project-scoped one → always publish
  locally via `./scripts/release.sh <version>`).

## Notes for Next Session
- `.gitlab-ci.yml`, `docs/superpowers/`, `training/` are from OTHER agents/sessions — untouched.
- `test_no_old_servers_running` conflict with running uv/tools daemons (backlog).
- `install.sh` auto-mode comment still references `ninja-daemon module enable agent`.
- See `.agent/ORIENTATION.md` for how the repo is organized.

---

# Previous Session (archived below)

## Session Information

**Session ID:** tui-module-toggler-20260913
**Started At:** 2026-09-13
**Last Updated:** 2026-09-13
**Session Type:** Feature - Modules tab (toggler + installer) in config TUI + enable ninja-agent

## Current Focus

**Active Task:** Worktree-based isolation for ninja-coder task execution
**Priority:** CRITICAL (user branch pollution)
**Status:** COMPLETED (no git commits, per instructions)

**Problem:** `GitSafetyChecker.auto_commit_changes()` ran `git add -A` + `git commit`
with `cwd=repo_root`, committing everything (incl. unrelated user changes) onto the
user's CURRENT branch in their MAIN tree. The CLI subprocess also ran in repo_root.

## Recent Work

**Last Completed:**
- 2026-07-21: COMPLETED - worktree-based isolation (3 files modified, 2 created)
  - `src/ninja_coder/worktree.py` (NEW): `WorktreeManager.create()` builds branch
    `ninja/<slug>-<ts>-<uid>` at HEAD + detached worktree under
    `$XDG_CACHE_HOME/ninja-mcp/worktrees/<repo-hash>/<branch>`; snapshots dirty
    state (`git diff HEAD --binary` | `git apply` for tracked, shutil copy for
    untracked respecting .gitignore) and commits it on the feature branch with the
    `[ninja-auto-save]` format; `prune()` manual helper; never raises (None = fall
    back to legacy path). `NINJA_WORKTREE_MODE=off` kill-switch.
  - `src/ninja_coder/safety.py`: `validate_task_safety(..., skip_auto_commit=False)`;
    when True, AUTO mode skips the main-repo auto-commit (action_taken =
    "worktree_isolation") but still tags HEAD. Fully backward compatible.
  - `src/ninja_coder/driver.py`: `execute_async` creates the worktree before the
    safety check, resolves `execution_dir` (worktree or repo_root) and uses it for
    prompt building, `build_command` (subprocess cwd) and `parse_output`
    (touched-file verification); `NinjaResult` gains `worktree_branch`/
    `worktree_path` + merge hint in notes on all return paths.
    `execute_sync`, `execute_async_with_opencode_session` and the opencode
    serve-pool path deliberately unchanged (documented limitations).
  - `tests/test_worktree.py` (NEW): 10 tests — dirty/clean/non-git/no-HEAD repos,
    .gitignore handling, mode off, skip_auto_commit, 3 driver integration tests
    with mocked subprocess (cwd capture, legacy-off path, non-git fallback).
  - Verification: import check OK; test_worktree+test_safety 19/19; test_smoke 9/9;
    ruff clean on all touched files. test_driver/test_coder show only the 9
    pre-existing failures (proven identical at pristine HEAD via git stash).
  - tests/test_safety.py: UNCHANGED — no old assertion was invalidated
    (skip_auto_commit defaults to False = legacy behavior).

### Decisions Made
- **Decision:** `NINJA_WORKTREE_MODE=off` preserves full legacy behavior (AUTO
  auto-commit on current branch). Rationale: explicit opt-out, zero behavior
  change for existing deployments, existing tests depend on it.
- **Decision:** Worktree location = XDG cache (not inside repo) so the repo and
  its .gitignore'd dirs stay clean; repo-hash key style matches get_internal_dir.
- **Decision:** Sequential/parallel plans need no worktree-sharing plumbing:
  tools.py executes all plan steps in ONE execute_async call (single-process).
- **Decision:** Snapshot failures degrade to a clean-HEAD worktree (warn, never
  fail the task); worktree-creation failure falls back to legacy safety path.

## E2E Verification (2026-07-21, clean isolated repo)

**COMMIT-PRESERVATION ISOLATION: VERIFIED WORKING** ✅ — single-client run in a
fresh dirty repo (`/tmp/opencode/ninja-qa-clean`):
- main HEAD unchanged; main branch still `master`; main `git status` identical
  (`M tracked.txt`, `?? untracked_wip.txt`); dirty file content unchanged in main.
- NO `[ninja-auto-save]` commit on the main branch.
- Worktree created under `~/.cache/ninja-mcp/worktrees/<repo-hash>/ninja__<slug>-<ts>-<uid6>`.
- Feature branch `ninja/<slug>-<ts>-<uid6>` created at main HEAD.
- Snapshot commit (with `[ninja-auto-save]` message) on the feature branch contains
  the dirty main-tree state (verified: `EXTRA-DIRT` present in `HEAD:tracked.txt`).
This is exactly the requested behaviour: commit preservation now lands on a feature
branch inside an isolated worktree instead of polluting the user's main tree/branch.

**KNOWN SECONDARY ISSUES (result reporting, NOT commit preservation):**
1. `suspected_touched_paths` misattributes the snapshot files (`.git`, pre-existing
   files) instead of the AI's output, because strategy `parse_output` diffs against
   the commit parent — under worktree mode the snapshot commit shifted the baseline.
   Effect: misleading "✅ Modified N file(s)" summary and occasional false
   "no files touched" → retry. Fix: parse_output must diff against the snapshot
   commit (HEAD), not HEAD~1, when a worktree is active.
2. opencode `run` launched with `cwd=<worktree>` does not reliably write the AI's
   files into the worktree (file absent from worktree AND main in the clean run,
   though a concurrent retry contaminated the test). Likely opencode project-root
   canonicalisation across linked worktrees. Needs targeted opencode investigation.
Both are scoped follow-ups; the user's explicit ask (worktree + feature branch for
commit preservation) is delivered and verified.

## Notes for Next Session
- `.gitlab-ci.yml`, `docs/superpowers/`, `training/` are from OTHER agents/sessions
  — do not touch, do not commit.
- Worktrees and `ninja/*` branches accumulate by design (review/merge manually);
  `WorktreeManager.prune(max_age_days)` exists but is wired to nothing.
- Pre-existing test debt unchanged: TestTimeoutEstimation, TestResultConversion
  schema, env-leaking config tests, test_mcp_timeout_integration (stale imports).

---

# Previous Session (archived below)

## Session Information

**Session ID:** coder-mcp-hotfix-20260719
**Started At:** 2026-07-19 13:30:00
**Last Updated:** 2026-07-19 15:50:00
**Session Type:** Critical Bug Fix - MCP server crash + duplicate execution

## Current Focus

**Active Task:** Fix None-result crash, dedup race, missing outcome logs in ninja-coder MCP
**Priority:** CRITICAL (Production outage)
**Status:** COMPLETED (awaiting daemon restart by user)

**Root Cause:** `RequestDeduplicator.deduplicate` (ninja_common/security.py) did not
catch `asyncio.CancelledError` (BaseException). Client-timeout cancellation left no
outcome recorded → coalesced retry read `_inflight_results.get(key)` → `None` →
`result.model_dump()` AttributeError at server.py:605. Post-cleanup retries found no
cache/inflight trace → spawned duplicate opencode subprocesses. Secondary: TOCTOU race
between inflight check and registration (two lock acquisitions).

## Recent Work

**Last Completed:**
- 2026-07-19 15:50: COMPLETED - coder MCP hotfix (4 files, no git commits)
  - `src/ninja_common/security.py`: Task-based RequestDeduplicator — atomic
    check-and-register, `asyncio.shield` so caller cancellation never kills the
    shared execution, outcomes (result/exception/cancellation) always cached,
    ttl=0 constructor bug fixed (pre-existing test failure).
  - `src/ninja_coder/server.py`: process-global deduplicator singleton
    (`_get_deduplicator`); `call_tool` returns MCP error envelope on None/invalid
    executor result instead of AttributeError traceback.
  - `src/ninja_coder/tools.py`: `_log_outcome` helper writes guaranteed outcome
    (task_id, success, error/timeout reason) to structured JSONL for
    simple_task + both plan tools, incl. validation failure, execution error,
    timeout (driver success=False), and BaseException/CancelledError paths.
  - `tests/test_common/test_deduplicator.py`: +3 regression tests (creator-cancel
    waiter-gets-real-result, retry-coalesces-inflight, waiter-gets-exception).
  - Verification: dedup 10/10, test_common 217/217, smoke 9/9, test_coder 108 passed
    with 7 pre-existing failures (proven failing at pristine HEAD: stale
    TestResultConversion schema tests, opencode_e2e, env-leaking driver config test).
    Sanity script /tmp/opencode/sanity_dedup.py: concurrent+cancellation proofs OK.
  - **ACTION REQUIRED (user):** restart coder daemon to load fix:
    `ninja-mcp daemon restart coder` (or `just daemon-restart`; direct:
    `uv run ninja-daemon restart coder`). Verify: `ninja-mcp daemon status coder`,
    logs at ~/.cache/ninja-mcp/logs/coder.log.

### Decisions Made
- **Decision:** Shared-execution survives caller cancellation (asyncio.shield).
  Rationale: dedup only works if retries can still join the in-flight execution.
- **Decision:** Outcome logging at ToolExecutor level (not driver.py — off-limits,
  and executor level covers validation/exception/cancellation paths uniformly).
- **Decision:** Fixed pre-existing `ttl=0` constructor bug — in-scope (dedup
  eviction correctness) and encoded by existing repo test.

## Notes for Next Session
- `.gitlab-ci.yml` modifications + untracked `docs/superpowers/`, `training/` are
  from ANOTHER agent/session — do not touch, do not commit.
- Pre-existing test debt: TestResultConversion tests assert old StepResult schema
  (`notes`, status "error", `suspected_touched_paths`) — needs separate cleanup task.
- driver.py timeout path (returns early ~line 1693) logs no structured outcome;
  now covered at ToolExecutor level. Consider driver-level fix in future (driver.py
  was off-limits this session).

---

# Previous Session (archived below)

## Current Focus

**Active Task:** Research "Oh My OpenCode" and analyze relationship with ninja-coder
**Priority:** HIGH (Strategic Planning)
**Status:** COMPLETED

**Context:**
Comprehensive investigation into "Oh My OpenCode" (oh-my-opencode) multi-agent orchestration framework to determine if it should replace, enhance, or coexist with ninja-coder. Investigation included codebase analysis, web research, feature comparison, and architectural assessment.

## Recent Work

**Last Completed:**
- 2026-02-12 11:45: COMPLETED - Oh My OpenCode Research & Analysis
  - Investigation scope:
    - Codebase search for oh-my-opencode references
    - Web research on GitHub repository and documentation
    - Feature comparison matrix (oh-my-opencode vs ninja-coder)
    - Architecture analysis of both systems
    - Integration possibilities assessment
    - Strategic recommendation
  - Files analyzed:
    - `src/ninja_coder/server.py` (found coder_multi_agent_task tool)
    - `src/ninja_coder/multi_agent.py` (311 lines, 7 specialized agents)
    - `docs/OPENCODE_INTEGRATION_PLAN.md` (1700+ lines)
    - `RELEASE_NOTES_v0.4.0.md` (oh-my-opencode integration confirmed)
  - Documentation created:
    - `.agent/OH_MY_OPENCODE_ANALYSIS.md` (comprehensive 900+ line report)

**Investigation Findings:**
- **Oh My OpenCode:** Multi-agent orchestration layer for OpenCode (6+ specialized agents)
- **Current Integration:** Ninja-coder ALREADY integrates oh-my-opencode via OpenCode strategy
- **Architecture:** Complementary tools, not competing ones
- **Recommendation:** Maintain status quo (ninja-coder as orchestration, oh-my-opencode as strategy)
- **Strategic Value:** Best of both worlds - multi-backend flexibility + multi-agent power
- **Migration Risk:** Replacing ninja-coder would be HIGH risk with NEGATIVE value

## Current State

### Files Created/Modified
- `.agent/OH_MY_OPENCODE_ANALYSIS.md` - Comprehensive research report (CREATED)
- `.agent/STATUS.md` - This file (UPDATED)
- `.agent/ROADMAP.md` - Updated with research findings (PENDING)

### Completed Components

1. **Codebase Analysis**
   - Found 4 files referencing oh-my-opencode
   - Confirmed existing integration in multi_agent.py
   - Verified MCP tool exposure (coder_multi_agent_task)
   - Analyzed OpenCode strategy implementation

2. **Web Research**
   - Researched GitHub repository (code-yeongyu/oh-my-opencode)
   - Analyzed multi-agent architecture (6+ specialized agents)
   - Reviewed ultrawork mode documentation
   - Identified lifecycle hooks and tools (41 hooks, 25+ tools)

3. **Feature Comparison**
   - Created comprehensive comparison matrix
   - Identified overlapping capabilities
   - Documented unique strengths of each system
   - Analyzed pros/cons of both approaches

4. **Strategic Recommendation**
   - Recommended maintaining status quo
   - Documented integration possibilities
   - Assessed migration risks
   - Provided success metrics

### Open Issues/Blockers
- None - Research complete, recommendation provided

### Decisions Made
- **Decision 1:** Maintain current architecture (ninja-coder + oh-my-opencode integration)
  - Rationale: Already implemented, working, best of both worlds
  - Impact: No migration risk, preserves multi-backend flexibility
- **Decision 2:** Do NOT replace ninja-coder with oh-my-opencode
  - Rationale: Would lose MCP integration, multi-backend support, intelligent routing
  - Impact: Avoids high-risk breaking change with negative value
- **Decision 3:** Consider deep integration as future enhancement
  - Rationale: Could expose more oh-my-opencode features if user demand warrants
  - Impact: Phased approach allows gradual feature adoption
- **Decision 4:** Document existing oh-my-opencode integration
  - Rationale: Users may not know this capability exists
  - Impact: Better user awareness of multi-agent capabilities

## Session Goals

**Primary Goal:**
Research "Oh My OpenCode" and analyze relationship with ninja-coder

**Secondary Goals:**
- Comprehensive feature comparison
- Architecture analysis
- Strategic recommendation
- Document findings

**Success Criteria:**
- [x] Search codebase for oh-my-opencode references
- [x] Conduct web research on GitHub repository
- [x] Create feature comparison matrix
- [x] Analyze architecture of both systems
- [x] Assess integration possibilities
- [x] Provide strategic recommendation
- [x] Document findings in comprehensive report
- [x] Update STATUS.md with session details

## Dependencies

**Waiting For:**
- None - Core implementation complete

**Blocking:**
- None

## Tools Used This Session

- `Read` - Examined .agent files, codebase files (server.py, multi_agent.py, etc.)
- `Grep` - Searched for oh-my-opencode references across codebase
- `Glob` - Found pyproject.toml and package files
- `WebSearch` - Researched oh-my-opencode GitHub repo, documentation, articles
- `Write` - Created OH_MY_OPENCODE_ANALYSIS.md (900+ lines)
- `Edit` - Updated STATUS.md with research findings

## Notes

### Key Research Findings

1. **Oh My OpenCode Architecture:**
   - Multi-agent orchestration layer for OpenCode
   - 6+ specialized agents (Oracle, Librarian, Explorer, Frontend, Backend, Document Writer)
   - Activated via "ultrawork" or "ulw" keyword
   - 41 lifecycle hooks across 7 event types
   - 25+ tools (LSP, AST-Grep, delegation)

2. **Ninja-Coder Current Integration:**
   - Already integrates oh-my-opencode through OpenCode strategy
   - `src/ninja_coder/multi_agent.py` implements 7 specialized agents
   - `coder_multi_agent_task` MCP tool exposes multi-agent orchestration
   - Production-ready (v0.4.0): 14/14 multi-agent tests passing

3. **Complementary Roles:**
   - Oh-my-opencode: Specialized execution strategy for complex tasks
   - Ninja-coder: Orchestration layer with multi-backend support
   - Together: Best of both worlds (flexibility + power)

4. **Strategic Recommendation:**
   - ✅ Maintain current architecture
   - ✅ Ninja-coder as MCP orchestration layer
   - ✅ Oh-my-opencode as one of several execution strategies
   - ❌ Do NOT replace ninja-coder (high risk, negative value)

5. **Feature Comparison Winners:**
   - **Oh-my-opencode wins:** Autonomous execution, lifecycle hooks, AST/LSP tools
   - **Ninja-coder wins:** Multi-backend support, MCP integration, intelligent routing, structured logging
   - **Tie:** Multi-agent orchestration, session management

### Next Actions

1. **Documentation:** Document oh-my-opencode integration for users
   - Add section to README about multi-agent capabilities
   - Provide examples of ultrawork activation
   - Explain when to use multi-agent mode

2. **User Education:** Help users understand existing capabilities
   - Blog post about multi-agent orchestration
   - Tutorial on complex task delegation
   - Best practices guide

3. **Future Enhancement (Optional):** Deep integration if user demand warrants
   - Phase 1: Expose top 10 lifecycle hooks as MCP tools
   - Phase 2: Proxy AST/LSP tools
   - Phase 3: Full feature parity

### Report Highlights

**File:** `.agent/OH_MY_OPENCODE_ANALYSIS.md` (900+ lines)

**Sections:**
1. What is Oh My OpenCode?
2. What is Ninja-Coder?
3. Feature Comparison Matrix
4. Overlapping Capabilities
5. Integration Possibilities (4 options analyzed)
6. Architecture Analysis
7. Pros & Cons Analysis
8. Strategic Recommendation
9. Migration Path (if replacement chosen - NOT recommended)
10. Conclusion

**Sources:** 15+ web sources, 6+ codebase files analyzed

---

**Remember:** Update this file when switching tasks or making significant progress.
