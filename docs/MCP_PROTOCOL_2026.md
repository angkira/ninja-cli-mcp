# MCP 2026-07-28 Surface

Task-oriented guide to what the ninja servers speak on the wire in 2.0.0. Every
JSON fragment below was copied from the running servers, not from the upstream
specification; the test suite in `tests/test_mcp_protocol_extensions.py` and
`tests/test_common/mcp_ext/` asserts the same shapes.

- **SDK floor**: `mcp>=2.3.0,<3.0.0` (`pyproject.toml`).
- **Modern era**: protocol revision `2026-07-28`.
- **Legacy era**: `2024-11-05` … `2025-11-25`, served by the *same* server
  object, without the extension methods.

## 1. Connecting

One process serves one server over any transport; the protocol era is
negotiated per connection, not per process.

| Transport | How | Era |
| --- | --- | --- |
| stdio | `ninja-coder` / `python -m ninja_coder.server` (default) | negotiated |
| Streamable HTTP | `ninja-coder --http --port 8100`, endpoint `POST /mcp` | `2026-07-28` |

HTTP mode binds one port and serves Streamable HTTP at `/mcp` plus a
`GET /healthz` probe from one app (`src/ninja_common/mcp_http.py`). Default ports: coder `8100`, researcher `8101`,
secretary `8102`, agent `8103`.

```bash
# Point the host at the streamable endpoint
ninja-coder --http --port 8100
#   -> http://127.0.0.1:8100/mcp      (2026-07-28)
#   -> http://127.0.0.1:8100/healthz  (liveness JSON)
```

### Transport

Servers speak **Streamable HTTP only**, at `/mcp`. The legacy HTTP+SSE
transport (`/sse` + `/messages`) is no longer served: it has been deprecated
since protocol 2025-03-26 and is being removed from the spec (SEP-2596).

- **Long work** uses the Tasks extension (submit, then poll `tasks/get`) and
  progress notifications streamed over the `/mcp` response, not a separate
  long-lived SSE channel.
- **Health**: `GET /healthz` returns
  `{"status":"ok","server":...,"version":...,"transport":"streamable-http","endpoint":"/mcp"}`.
- **stdio-only clients** either run the server directly over stdio, or attach to
  a running daemon through the bridge `ninja-mcp daemon connect <module>`
  (stdio to `http://127.0.0.1:<port>/mcp`), or - if the client supports
  Streamable HTTP - point straight at `http://127.0.0.1:<port>/mcp`.
- **Migration**: a client configured for `http://127.0.0.1:<port>/sse` must be
  changed to `/mcp` (type `http`/`streamable-http`).

A `2026-07-28` client sees the extension blocks in the server capabilities; a
legacy client sees the plain surface only (`subscribe`/`listChanged` all
`false`, no `extensions`):

```json
{
  "resources": { "subscribe": true, "listChanged": true },
  "tools": { "listChanged": true },
  "extensions": {
    "io.modelcontextprotocol/skills": {},
    "io.modelcontextprotocol/tasks": {}
  }
}
```

At `2026-07-28` the SDK derives `listChanged` / `subscribe` from whether
`subscriptions/listen` is served, and every server serves it for task push
(§4.3). The tool, prompt and resource lists are static, so those filter kinds
are **omitted from the acknowledgement** of a listen stream (the spec's rule
for unsupported types); only `taskIds` is honoured.

## 2. Capability matrix

| Server | `skills` | `tasks` | `files` | Resources | Prompts |
| --- | --- | --- | --- | --- | --- |
| `ninja-coder` | yes (4 bundles) | yes (4 tools) | no | skill files | not implemented |
| `ninja-researcher` | yes (3 bundles) | yes (3 tools) | no | skill files | not implemented |
| `ninja-secretary` | yes (2 bundles) | yes (2 tools) | opt-in (1 tool) | skill files | not implemented |
| `ninja-agent` | yes (2 bundles) | yes (2 tools) | no | skill files | not implemented |

Extensions are advertised only to modern clients, i.e. they never appear in a
legacy connection's capabilities. Server-initiated push requests are not used
on `2026-07-28` at all — see §6.

## 3. Skills (`io.modelcontextprotocol/skills`)

Advertised by all four servers with empty settings. Three methods exist, all
bound at `2026-07-28` only; a legacy connection gets
`-32601 METHOD_NOT_FOUND`.

| Method | Purpose |
| --- | --- |
| `skills/list` | Page through the skill catalog |
| `skills/get` | One skill by the URI of its `SKILL.md` |
| `resources/directory/read` | Optional; **not enabled** by the ninja servers today |

Skill *content* is never inlined in `skills/list`; every file is a base
resource served through `resources/list` / `resources/read` (see
[RESOURCES_API.md](RESOURCES_API.md)).

### 3.1 `skills/list`

Request (empty params, optional cursor):

```json
{ "method": "skills/list", "params": {} }
```

Result, truncated to one skill:

```json
{
  "resultType": "complete",
  "skills": [
    {
      "uri": "skill://sequential-plan-authoring/SKILL.md",
      "frontmatter": {
        "name": "sequential-plan-authoring",
        "description": "Write coder_execute_plan_sequential steps that actually succeed, covering step granularity, context_paths, allowed_globs and deny_globs, test_plan and ordering."
      },
      "resources": [
        {
          "uri": "skill://sequential-plan-authoring/SKILL.md",
          "digest": "sha256:88f217ff9708c7ac4748c2c8b82f21a95ff8960e5d887fafb7ba1644aff01b71",
          "size": 3931
        }
      ]
    }
  ],
  "ttlMs": 0,
  "cacheScope": "private"
}
```

- `resources` is the complete manifest (`SKILL.md` included), or the literal
  `"dynamic"` for a generated skill. Per skill: at most 512 entries and 16 MiB.
- `nextCursor` is absent on the last page; page size is 50.
- Cursors are opaque and server-minted (`offset:<n>`); anything else is
  `-32602 INVALID_PARAMS`.
- `ttlMs`, `cacheScope` and `resultType` are 2026-only envelope fields and are
  stripped for a legacy peer.

### 3.2 `skills/get`

```json
{ "method": "skills/get", "params": { "uri": "skill://submit-and-poll/SKILL.md" } }
```

```json
{
  "resultType": "complete",
  "skill": {
    "uri": "skill://submit-and-poll/SKILL.md",
    "frontmatter": { "name": "submit-and-poll", "description": "Run ninja-coder work in the background with coder_submit_* and the coder_job_status / coder_job_result loop instead of blocking on a synchronous tool call." },
    "resources": [
      { "uri": "skill://submit-and-poll/SKILL.md", "digest": "sha256:ee06…678d", "size": 3591 }
    ]
  },
  "ttlMs": 0,
  "cacheScope": "private"
}
```

An unknown URI is `-32602` with `unknown resource: <uri>`.

### 3.3 Reading a skill file

```json
{ "method": "resources/read", "params": { "uri": "skill://submit-and-poll/SKILL.md" } }
```

```json
{
  "contents": [
    {
      "uri": "skill://submit-and-poll/SKILL.md",
      "mimeType": "text/markdown",
      "text": "---\nname: submit-and-poll\ndescription: Run ninja-coder work ..."
    }
  ]
}
```

### 3.4 Bundles shipped in 2.0.0

Bundles live in `src/ninja_common/dist/skills/<module>/`; `NINJA_SKILLS_DIR`
overrides the directory a server serves (a missing directory yields an empty
catalog, not a startup failure).

**coder (4)**

| Skill | What it covers |
| --- | --- |
| `sequential-plan-authoring` | Writing `coder_execute_plan_sequential` steps that succeed: granularity, `context_paths`, `allowed_globs`/`deny_globs`, `test_plan`, ordering. |
| `submit-and-poll` | Running work in the background via `coder_submit_*` + `coder_job_status`/`coder_job_result` instead of blocking a sync call. |
| `tasks-vs-jobs` | Choosing between the Tasks extension (`resultType: "task"`, `tasks/get`, `tasks/cancel`) and the always-available submit/poll job tools. |
| `worktree-review-merge` | Reviewing, merging or discarding the `ninja/*` isolation branches plans leave behind. |

**researcher (3)**

| Skill | What it covers |
| --- | --- |
| `arxiv-and-papers` | `researcher_arxiv_search` plus section/number extraction from a paper with `researcher_paper_fetch`, paced. |
| `citation-fact-check` | Verifying a claim with `researcher_fact_check` and reporting verified/disputed/uncertain honestly. |
| `deep-research-playbook` | Sequencing `quick_research` → `deep_research` → `deep_research_batch` → `summarize_sources` → `generate_report`, including typed rate-limit errors. |

**secretary (2)**

| Skill | What it covers |
| --- | --- |
| `codebase-orientation` | Orienting in an unfamiliar repo with `secretary_codebase_report`, narrowing with `secretary_file_search`, reading one file with `secretary_analyse_file`. |
| `session-handoff` | Closing a session with `secretary_session_report` and `secretary_update_documentation` so decisions survive. |

**agent (2)**

| Skill | What it covers |
| --- | --- |
| `guarded-shell-operations` | Single guarded commands with `agent_exec_command`, triage with `agent_tail_logs`/`agent_processes`/`agent_jobs_overview`. |
| `pipeline-diagnosis` | Choosing between `agent_run_and_diagnose` and `agent_exec_pipeline`, reading distilled failures, escalating at the right point. |

## 4. Tasks (`io.modelcontextprotocol/tasks`)

Advertised by all four servers with empty settings. The extension is **not**
the 1.x experimental Tasks API: there is no `tasks/result` and no
`tasks/list`. The result travels inside `tasks/get`.

| Method | Purpose |
| --- | --- |
| `tasks/get` | Poll one task; returns status plus `result`, `error` or `inputRequests` |
| `tasks/update` | Answer outstanding `inputRequests` (acknowledgement only) |
| `tasks/cancel` | Cooperative cancel; idempotent on terminal tasks |

### 4.1 When a task handle is returned

A handle is returned **only** when both hold:

1. the client declared `io.modelcontextprotocol/tasks` in
   `ClientCapabilities.extensions`, and
2. the connection negotiated `2026-07-28`.

Otherwise the tool runs synchronously and returns its ordinary result — the
surface pre-2026 clients already know.

Task-enabled tools (`TASK_TOOLS` in each `server.py`):

| Server | Tools |
| --- | --- |
| coder | `coder_simple_task`, `coder_execute_plan_sequential`, `coder_execute_plan_parallel`, `coder_multi_agent_task` |
| researcher | `researcher_deep_research`, `researcher_deep_research_batch`, `researcher_paper_fetch` |
| secretary | `secretary_codebase_report`, `secretary_analyse_file` |
| agent | `agent_run_and_diagnose`, `agent_exec_pipeline` |

Every other tool — including `coder_submit_*`, `coder_job_*`, `researcher_quick_research`,
`secretary_file_search`, `secretary_session_report`, `agent_exec_command` — is
always synchronous.

### 4.2 Worked lifecycle

**Start** (an ordinary `tools/call` for a task-enabled tool):

```json
{
  "method": "tools/call",
  "params": {
    "name": "agent_exec_pipeline",
    "arguments": { "repo_root": "/tmp", "steps": [{ "command": "true" }] }
  }
}
```

The call returns a task handle instead of the pipeline result:

```json
{
  "taskId": "8c5144e5-25e6-44e2-bfb7-b95f093e1ffd",
  "status": "working",
  "createdAt": "2026-11-25T16:15:45.868690+00:00",
  "lastUpdatedAt": "2026-11-25T16:15:45.868690+00:00",
  "pollIntervalMs": 500,
  "resultType": "task"
}
```

**Poll** at `pollIntervalMs`:

```json
{ "method": "tasks/get", "params": { "taskId": "8c5144e5-25e6-44e2-bfb7-b95f093e1ffd" } }
```

```json
{
  "taskId": "8231e14f-fb1b-451b-9636-7403b80321c8",
  "status": "completed",
  "createdAt": "2026-11-25T16:15:39.485761+00:00",
  "lastUpdatedAt": "2026-11-25T16:15:39.497371+00:00",
  "pollIntervalMs": 500,
  "resultType": "complete",
  "result": {
    "content": [{ "type": "text", "text": "{ \"success\": true, … }" }],
    "structuredContent": {
      "success": true,
      "summary": "Pipeline succeeded: 1/1 steps succeeded in 0.01s.",
      "total_duration_seconds": 0.006,
      "steps": [{ "command": "true", "success": true, "returncode": 0, "skipped": false }]
    },
    "isError": false,
    "resultType": "complete"
  }
}
```

`status` is `working`, `input_required`, `completed`, `failed` or `cancelled`.
Depending on it, `tasks/get` carries exactly one of:

- `result` — the stored `CallToolResult` (the same payload the synchronous call
  returns), when `completed`;
- `error` — a JSON-RPC error object (`code`, `message`, optional `data`), when
  `failed`;
- `inputRequests` — the outstanding structured requests, when `input_required`
  (the ninja servers do not raise this today; the field exists for parity).

**Answer** outstanding input (only if `inputRequests` was returned):

```json
{
  "method": "tasks/update",
  "params": {
    "taskId": "…",
    "inputResponses": { "<key>": { "…": "…" } }
  }
}
```

The result is an acknowledgement, `{"resultType": "complete"}`. Responses for
keys the server never asked about are ignored, not rejected.

**Cancel**:

```json
{ "method": "tasks/cancel", "params": { "taskId": "…" } }
```

Cancellation is cooperative: the running work is signalled, and the server waits
up to 15 s for it to observe the cancellation before recording `cancelled` and
stopping the detached work. On an already-terminal task it is **not** an error —
you get the current `tasks/get`-shaped state back, so you can see why nothing
was cancelled. An unknown id is `-32602`.

**Client helpers**: `ninja_common.mcp_ext.tasks_client.TasksClient` plugs into
`Client(extensions=[...])` and polls `tasks/get` transparently, so `call_tool`
returns the final `CallToolResult`. `mcp.client.advertise(TASKS_EXTENSION_ID)`
declares the extension but leaves the raw envelope in your hands.

> **Warning — advertise is not enough.** Declaring
> `io.modelcontextprotocol/tasks` without also registering a claim resolver is a
> footgun: the server returns a task handle, the SDK tries to claim it, finds no
> resolver, and rejects the handle, so the call fails even though the task is
> running server-side and will complete. Advertising the extension only tells the
> server you understand task envelopes; the resolver is what turns one into a
> result. Either use `TasksClient` (which wires the resolver for you) or register
> the resolver yourself before the first task-returning call.


### 4.3 Push: `subscriptions/listen` + `notifications/tasks`

Defined by the ext-tasks specification (2026-07-28, *Task Status
Notifications*); no extra capability setting exists for it — advertising
`io.modelcontextprotocol/tasks` in `server/discover` plus serving
`subscriptions/listen` is the whole contract.

| Piece | Wire value |
| --- | --- |
| Filter key (request and acknowledgement) | `params.notifications.taskIds: string[]` |
| Notification method | `notifications/tasks` |
| Notification params | full `DetailedTask` = the `tasks/get` result minus `resultType`, plus `_meta.io.modelcontextprotocol/subscriptionId` |
| Non-declaring client asks for `taskIds` | `-32021`, `data.requiredCapabilities.extensions["io.modelcontextprotocol/tasks"]` |

Raw HTTP (Streamable HTTP, `POST /mcp`, response is `text/event-stream`):

```bash
curl -N http://127.0.0.1:8103/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2026-07-28' \
  -H 'Mcp-Method: subscriptions/listen' \
  -d '{"jsonrpc":"2.0","id":7,"method":"subscriptions/listen","params":{
        "notifications":{"taskIds":["<taskId>"]},
        "_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28",
                 "io.modelcontextprotocol/clientCapabilities":{"extensions":{"io.modelcontextprotocol/tasks":{}}}}}}'
```

Stream order: acknowledgement (honoured `taskIds`; unknown ids omitted) → one
snapshot per task → one frame per status or `statusMessage` change (store
events, plus a re-read of pending tasks every 5 s without one) → the
`subscriptions/listen` response once every acknowledged task is terminal or
gone. A stream watching no task stays open until the client cancels it, under
its own cap of 32 (beyond it: `-32603`), so it never takes a task-stream slot;
a backlog overflow ends a stream with `-32603`. SSE comment lines are keepalives. There is no resumability: re-listen after a
drop. Details and the store→bus seam: [MCP_TASKS.md](MCP_TASKS.md#push-instead-of-poll-notificationstasks).

### 4.4 Durable state

Task rows live in SQLite (`NINJA_TASKS_DB`, default `~/.ninja/tasks.db`, WAL +
busy timeout + lazy TTL expiry) and are shared with the `coder_submit_*` job
API. On startup, rows still `working` whose owner process is demonstrably dead
are reconciled to `failed`; live sibling processes and rows with unknown
ownership are never touched.

### 4.5 Background work without the extension

Hosts that do not declare the Tasks extension still get background execution
through ordinary tools: `coder_submit_simple|sequential|parallel` →
`coder_job_status` → `coder_job_result` (or `coder_job_cancel`,
`coder_jobs_list`). See [MCP_TASKS.md](MCP_TASKS.md).

## 5. Elicitation

`2026-07-28` has no server-initiated requests mid-call, so a confirmation the
server needs is a **multi-round-trip** (MRTR) exchange: the tool call returns an
`input_required` result, the client collects the answer, and retries the same
call with the responses plus the server's sealed `requestState`.

`coder_branch_discard` is the one tool that asks. When the branch holds unmerged
commits and `force` is not set, the first call returns:

```json
{
  "resultType": "input_required",
  "inputRequests": {
    "confirm_branch_delete": {
      "method": "elicitation/create",
      "params": {
        "message": "Branch 'ninja/demo' has unmerged commits. Delete it anyway?",
        "mode": "form",
        "requestedSchema": {
          "type": "object",
          "properties": {
            "confirm": {
              "type": "boolean",
              "title": "Delete branch",
              "description": "Confirm: delete branch ninja/demo"
            }
          },
          "required": ["confirm"]
        }
      }
    }
  },
  "requestState": "v1.5M4ZRTJ66IpsALf8M6X8Jap4HNozb4YMUhaHqDFqyCum…"
}
```

`requestState` is sealed: the handler mints plain JSON naming the operation,
branch and repository, and the `RequestStateBoundary` encrypts it before it
reaches the wire. A client must echo it back **verbatim**; it is not readable
and not forgeable.

The client retries the same `tools/call` with both fields:

```json
{
  "method": "tools/call",
  "params": {
    "name": "coder_branch_discard",
    "arguments": { "repo_root": "/tmp", "branch": "ninja/demo" },
    "inputResponses": {
      "confirm_branch_delete": { "action": "accept", "content": { "confirm": true } }
    },
    "requestState": "v1.5M4ZRTJ66IpsALf8M6X8Jap4HNozb4YMUhaHqDFqyCum…"
  }
}
```

A confirmation now returns the ordinary result:

```json
{
  "structuredContent": {
    "status": "ok",
    "branch": "ninja/demo",
    "message": "Deleted branch ninja/demo (confirmed via elicitation)"
  },
  "isError": false,
  "resultType": "complete"
}
```

- Declining (`action` ≠ `accept`, or `confirm: false`) returns the original
  refusal unchanged; the branch stays.
- A retry without `requestState`, or with one minted for another operation,
  branch or repository, is `-32602 INVALID_PARAMS`.
- A retry that omits `inputResponses` re-asks, so a client can re-render the
  prompt safely.

On a **legacy** connection the same decision is still asked push-style (a
server-initiated `elicitation/create` mid-call, because pre-2026 revisions allow
it). Clients that cannot elicit keep the plain refusal — pass `force: true` to
skip the question.

## 6. File uploads (`io.modelcontextprotocol/files`, opt-in)

Off by default. Set `NINJA_MCP_ENABLE_FILE_UPLOADS=1` (`true`, `yes` or `on`
also work) on **ninja-secretary** to advertise the extension and the one tool
that accepts files. With the flag off, neither the capability nor the tool
exists, so a client sees the pre-2.0 surface.

```bash
NINJA_MCP_ENABLE_FILE_UPLOADS=1 ninja-secretary
```

```json
{ "io.modelcontextprotocol/files": { "maxInlineBytes": 8388608 } }
```

- **Inline only.** 8 MiB (`8388608` bytes) of decoded payload per request. The
  server never advertises `upload` and never mints an upload target; a file
  argument without `data` is rejected.
- **No download targets.** Downloads are not served (an extension cannot
  contribute an HTTP route, and the lowlevel `custom_route` is unauthenticated).
  Tools that produce files return embedded resources instead.

The advertised tool is `secretary_ingest_file`, whose `file` argument is an
object carrying `x-mcp-file`:

```json
{
  "properties": {
    "file": {
      "type": "object",
      "properties": {
        "id": { "type": "string", "minLength": 1, "maxLength": 128 },
        "name": { "type": "string" },
        "mimeType": { "type": "string" },
        "size": { "type": "integer", "minimum": 0 },
        "digest": {
          "type": "object",
          "properties": {
            "algorithm": { "const": "sha-256" },
            "value": { "type": "string" }
          },
          "required": ["algorithm", "value"]
        },
        "data": { "type": "string" }
      },
      "required": ["id", "mimeType", "size"],
      "x-mcp-file": {
        "accept": ["application/pdf", "text/csv", "text/plain", "image/png", "image/jpeg"],
        "maxSize": 8388608
      }
    }
  },
  "required": ["file"]
}
```

Call it with base64 bytes (`data`) and, optionally, for integrity checking, the
base64url-encoded SHA-256 digest of the original bytes:

```json
{
  "method": "tools/call",
  "params": {
    "name": "secretary_ingest_file",
    "arguments": {
      "file": {
        "id": "file-1",
        "name": "greeting.txt",
        "mimeType": "text/plain",
        "size": 23,
        "digest": { "algorithm": "sha-256", "value": "CjhSX3ciiv50Zr7BoYoyLVtJ7k5xoeqoMFCMClurFg4" },
        "data": "aGVsbG8sIGZpbGVzIGV4dGVuc2lvbgo="
      }
    }
  }
}
```

```json
{
  "structuredContent": {
    "name": "greeting.txt",
    "mime_type": "text/plain",
    "size": 23,
    "digest": "CjhSX3ciiv50Zr7BoYoyLVtJ7k5xoeqoMFCMClurFg4",
    "first_bytes_hex": "68656c6c6f2c2066696c657320657874656e73696f6e0a"
  },
  "isError": false
}
```

A size over the limit, an out-of-band file (no `data`), a size or digest
mismatch, or invalid base64 is an error result (`isError: true`) that names the
problem and never echoes file content back into the transcript. `accept` is an
advisory hint for the host's file picker; the server does not reject a media
type outside it.

## 7. What these servers deliberately do not use

Removed or deprecated by the protocol, and therefore absent from every server
(each answers `-32601 METHOD_NOT_FOUND` when asked anyway):

| Removed surface | Status in 2.0.0 |
| --- | --- |
| `ping` | not implemented, `-32601` |
| `logging/setLevel` | not implemented, `-32601` (logs go to stderr / the log files) |
| `roots` | not used; tool arguments carry `repo_root` explicitly |
| `sampling` | not used; servers call their own models |
| `resources/subscribe` | removed at `2026-07-28` (replaced by `subscriptions/listen`); `false` for legacy clients; resource/tool list changes are never published (static skill files), so those listen filter kinds are not acknowledged |
| server-initiated requests at `2026-07-28` | not used; replaced by MRTR (§5) |
| `tasks/result`, `tasks/list` | removed from the 1.x API; use `tasks/get` (§4) |
| `prompts` | not implemented at all |
| resource templates | not implemented; skill URIs are concrete |

## 8. Observability

### 8.1 Traces (OpenTelemetry, opt-in)

The SDK wraps every inbound request in a span and honours a W3C `traceparent`
the client sends in `_meta`; ninja adds a `ninja.job` span around every
durable job/task run and propagates the trace into the CLI subprocesses it
spawns. Nothing is exported unless you ask for it:

| Env var | Effect |
| --- | --- |
| `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | Enables export to that collector |
| `OTEL_TRACES_EXPORTER` | Comma list of `otlp` (default when only an endpoint is set) and `console` (written to **stderr**, never stdout); `none` disables export even with an endpoint; other values are ignored |
| `OTEL_EXPORTER_OTLP_PROTOCOL` / `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL` | `grpc` selects the gRPC exporter; anything else uses HTTP/protobuf |
| other `OTEL_EXPORTER_OTLP_*` (headers, timeout, …) | Read by the exporter itself |

Export also needs the optional extra. Telemetry never stops a server from
starting: without any `OTEL_*` configuration it logs once at debug level; if
export *was* requested but cannot be set up (extra missing, unsupported
exporter, exporter/provider construction error) it logs a **WARNING** and runs
without export:

```bash
pip install 'ninja-mcp[otel]'      # opentelemetry-sdk + opentelemetry-exporter-otlp
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 ninja-coder --http --port 8100
```

`service.name` is `ninja-coder`, `ninja-researcher`, `ninja-secretary` or
`ninja-agent` (`ninja_common.telemetry.configure_telemetry`, called from each
server's `run()` for both stdio and `--http`). Spans go through a
`BatchSpanProcessor`.

What is traced:

| Span | Where | Attributes |
| --- | --- | --- |
| `tools/call <tool>`, `tasks/get`, … (SDK) | every inbound request | `mcp.method.name`, `gen_ai.tool.name`, `jsonrpc.request.id`, … |
| `ninja.job` | `TasksExtension._execute` (MCP tasks, all servers) and `JobManager` (coder `coder_submit_*` jobs and the tracked synchronous coder tools) | `ninja.job.id` (task/job id), `ninja.module`, `ninja.tool` |

A `ninja.job` span is the child of the `tools/call` span that started it, so a
background task stays in the caller's trace after the handle was returned.
Synchronous runs without a durable id (e.g. `agent_exec_pipeline` on a client
that did not declare Tasks) are covered by the SDK's `tools/call` span.

Subprocesses: the coder CLI (`driver.py`) and the agent's shell steps
(`run_cancellable`) receive `TRACEPARENT` / `TRACESTATE` (W3C env-carrier
convention) from the current span **only while it is recording** (export
configured), so a CLI that understands them joins the trace. With telemetry
off nothing is injected — not even a `traceparent` the client sent in
`_meta` — and a `TRACEPARENT`/`TRACESTATE` the server inherited from its own
environment is removed from the child's environment unless it is exactly the
context currently being propagated. The long-lived `opencode serve` pool process is shared across jobs and
does not get a per-job trace context.

### 8.2 Watching a task

| Need | Use |
| --- | --- |
| Current state, any client | `tasks/get` (Tasks extension) or `coder_job_status` / `coder_job_result` (submit/poll) — the store is the source of truth |
| Push instead of poll | `subscriptions/listen` with `notifications.taskIds` → `notifications/tasks` (§4.3); job ids from `coder_submit_*` work too |
| Liveness of a long sync call | pass a `progressToken`; `notifications/progress` about every 10 s |
| Why it is slow / what it ran | the `ninja.job` span and its children in your trace backend |
| Raw output | daemon logs `~/.cache/ninja-mcp/logs/<module>.log`; per-task logs `~/.cache/ninja-mcp/<repo-hash>/logs/`; `coder_query_logs` |

## 9. Verifying a change to this document

```bash
# Every tool named here exists in some server
grep -rn 'name="coder_branch_discard"' src/

# The servers still import and build
uv run python -c "import ninja_coder.server, ninja_researcher.server, ninja_secretary.server, ninja_agent.server"

# The wire shapes above
uv run pytest tests/test_mcp_protocol_extensions.py tests/test_mcp_elicitation.py tests/test_common/mcp_ext/ tests/test_common/test_telemetry.py -q --no-cov
```
