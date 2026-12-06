# Agent-Team

Two agents, one workflow. A **MANAGER** works through a queue of prompt files in
`tasks/`, hands each one to a **WORKER** agent, waits for it to finish, verifies
that the work really happened — log in `logs/`, artefacts in `work/` — and only
then moves to the next task.

Built for exactly the use cases that break single-agent scripts:

- **Image batches from master images** — one reference artwork in `ref/`
  becomes ten on-model variations through `/v1/images/edits`.
- **Long coding tasks split into prompts** — `p01` reviews, `p02` refactors,
  `p03` tests; each task only runs once the previous one is verified.

Pure Python 3.9+ standard library. No dependencies, no build step, no framework.

```
tasks/P01.md ──▶ MANAGER ──▶ WORKER ──▶ work/ + logs/p01.log
                    ▲                        │
                    └────── verify ◀─────────┘
                              │ pass
                              ▼
                         tasks/P02.md …
```

## Quick start

```bash
cp example.env .env          # add your endpoint + keys
pip install -r requirements-optional.txt   # optional: browser TLS + image downscaling
python agent_team.py doctor  # checks config, folders, prompts, endpoints
python agent_team.py run     # executes the queue in order
```

No keys yet? Test the whole pipeline offline:

```bash
python agent_team.py run --simulate
```

`--simulate` never touches the network: the mock worker writes placeholder
files where the real worker would put artwork or code, so you can watch the
delegation, logging and verification flow end to end. Delete those placeholders
(`git clean -fd work logs` handles the ignored ones) before a real run.

## Two endpoints, two personalities

Each agent has its own base URL, API key, model and sampling settings, so the
manager can be a cheap fast model while the worker is a strong vision model —
even from different providers.

```ini
MANAGER_BASE_URL=https://api.openai.com/v1
MANAGER_API_KEY=sk-...
MANAGER_MODEL=gpt-4o-mini
MANAGER_TEMPERATURE=0.2

WORKER_BASE_URL=https://openrouter.ai/api/v1
WORKER_API_KEY=sk-or-...
WORKER_MODEL=anthropic/claude-sonnet-4
WORKER_MAX_TOKENS=8192
```

Any OpenAI-compatible `/v1` endpoint works: OpenAI, OpenRouter, LiteLLM,
together.ai, vLLM, Ollama (`http://localhost:11434/v1`), LocalAI, llama.cpp
server, LM Studio, Azure-style proxies… See `example.env` for every option
(timeouts, `*_EXTRA_JSON`, round limits, retries, log size floor, folder paths).

## The workflow

1. `run` discovers `tasks/*.md`, sorts them naturally (`p1, p2, p10`) and takes
   them in order. `--tasks`, `--start` and `--max-tasks` narrow the queue.
2. For each task the **manager** gets the task text plus queue context and a
   toolset: `list_dir`, `read_file`, `read_image`, `send_task_to_worker`,
   `finish_task`.
3. `send_task_to_worker` runs a **worker** session that can
   `list_dir`, `read_file`, `write_file`, `read_image`, `generate_image`,
   `run_python`, `run_shell`, `write_log`, `append_log` and finally
   `finish_task`. The worker must write `logs/<id>.log` and put its output in
   `work/` before it may finish.
4. The manager is told the worker finalised, then inspects the log and `work/`
   itself and returns a verdict: `pass`, `retry` (with actionable notes),
   `skip` or `halt`.
5. **Endpoint failures are not task failures.** If a chat request fails at the
   transport level (403, 504, connection reset), the runner stops immediately:
   the current task is marked `error`, the rest `not-run`, and the message
   explains what to fix. It never marks a task failed for an infrastructure
   reason, and never lets the manager "explain away" an outage.
6. **The verdict is not the only gate.** Deterministic checks run after every
   attempt:
   - `logs/<id>.log` exists and is at least `MIN_LOG_BYTES` (default 400) of
     real content;
   - `work/` contains new or changed files (unless `REQUIRE_WORK_OUTPUT=false`);
   - every `expects:` path from the task front matter exists;
   - a task's `accept:` command exits successfully, when configured (its output
     is appended to the task log; tasks expecting Go files also run `go vet ./...`).
   A failed gate forces a retry even if the manager said `pass`.
7. On success the next task starts in a fresh manager session that sees what
   has already been completed. On failure the workflow halts by default
   (`CONTINUE_ON_FAILURE=true` to push on) and the run exits non-zero.

Every run also writes a timestamped log to `logs/run-*.log`, with a colourless
event trail of every manager and worker decision.

### Resuming after a crash, outage or failure

Progress is saved to `logs/.agent_team_state.json` before and after every task.
It is written atomically, so a Ctrl-C, endpoint outage, failed task or killed
process always leaves an accurate record. Continue with:

```bash
python agent_team.py run --resume     # skips verified tasks, continues at the first unfinished one
python agent_team.py status           # shows each task's state and the next unfinished task
```

- A task is skipped only if it was verified **and** its evidence still holds:
  the log still exists at `MIN_LOG_BYTES` or more, every `expects:` file is
  still there, and the task file hasn't been edited since. Otherwise it re-runs,
  and the console says why.
- Tasks that were `failed`, `skipped`, `interrupted`, `error` or still marked
  `running` (hard kill) are run again.
- **A cut-off task continues where it stopped.** The worker's conversation is
  saved to `logs/.checkpoints/<id>.worker.json` after every completed round, so
  a long build (say `WORKER_MAX_ROUNDS=100`) killed at round 90 picks up at
  round 91 with all of its earlier context, not at round 1:
  - the worker gets the restored conversation plus a note saying where it was
    cut off, and a fresh round budget;
  - the manager is told the worker is resuming, and the worker's report
    includes `worker_resumed_from_round`. The final check runs as usual;
  - only the first hand-off to the worker continues the old conversation;
    manager retries start fresh;
  - the checkpoint is deleted once the worker finishes. It's ignored (with a
    warning) if the task file was edited, and a plain `run` without `--resume`
    discards it and starts fresh;
  - inline images aren't stored, and the worker can `read_image` again.
    `WORKER_CHECKPOINTS=false` turns the whole feature off.
- With checkpoints off, or for tasks that were never checkpointed, the manager
  is told `work/` and the log may hold partial output, so the worker inspects
  and finishes it instead of starting blind or trusting it.
- `--resume` combines with `--tasks`, `--start` and `--max-tasks`. A failed or
  interrupted run prints the resume command.
- A verified chat build of a queued task (`--chat … --task p03`) also counts,
  so you can fix a stuck task in chat and then `run --resume`.

## Writing tasks

`tasks/P01.md`:

```markdown
---
id: p01
title: Generate five variations from the master image
expects:
  - work/images/*.png
---

# Generate five variations from the master image

`ref/master_image.png` is the approved master artwork …
```

- **File name** sets the order; the **id** (front matter, else file stem,
  lowercased) names the log: `p01` → `logs/p01.log`. Keep one log per task.
- `expects:` pins required deliverables (glob patterns, relative to the project
  root). A task must declare `expects:`, a non-empty `accept:` command, or
  `work: false` in front matter.
- `accept:` is a shell command run from the project root with the
  `ACCEPT_TIMEOUT` limit; its output is appended to the task log. Tasks that
  expect Go files also run `go vet ./...` from `work/`.
- Without `expects:`, any new/changed file in `work/` passes the output check.
- Everything else is free-form instruction text — that is the prompt the worker
  sees. Be explicit about deliverables, constraints and acceptance criteria.
- `work: false` in front matter disables the "must produce work output" rule
  for a pure-analysis task that is meant to write only a log.

Scaffold the next one with `python agent_team.py new-task --title "…"`.

### Splitting a long coding job

Write the queue as a sequence of dependent prompts, one per file, and let each
finish before the next starts:

```
p01  review ref/master.py         → work/master_review.md
p02  refactor + tests from p01     → work/master_refactored.py, tests
p03  generate docs/usage examples  → work/docs/*.md
```

The worker sees the whole queue in its context and reads previous deliverables
from `work/`, so later prompts can build on earlier results.

### Generating many images from master images

Put the approved artwork in `ref/` and ask for concrete counts and names. The
worker studies the master with `read_image`, then calls `generate_image` with
`references: ["ref/master.png"]`, which routes to `/v1/images/edits` (multiple
masters are supported). `count` up to 8 per call, or several calls with
per-variant prompts.

Image backend selection (`IMAGE_MODE`):

| mode            | behaviour                                                                 |
| --------------- | ------------------------------------------------------------------------- |
| `auto` (default)| `/v1/images/edits` for referenced images, `/v1/images/generations` for text-only, falls back to multimodal chat if the images API rejects the request |
| `images`        | images API only                                                            |
| `chat`          | multimodal `/v1/chat/completions` only (OpenRouter, Gemini-style endpoints) |

Sizes, quality, the multipart field name (`image` vs `image[]` on some servers)
and the response format are all configurable in `.env`. Generated files land in
`work/` — the tool never writes to `ref/`.

## Interactive chat

Talk to either agent directly and have it build things live, using exactly the
same tools, sandbox and verification gate as `run`:

```bash
python agent_team.py --chat              # asks: manager or worker?
python agent_team.py --chat worker       # hands-on: the worker builds for you
python agent_team.py --chat manager      # the manager delegates to the worker and verifies
python agent_team.py --chat worker --task p01   # work on a queued task conversationally
python agent_team.py chat manager --simulate    # subcommand form; offline dry run
```

Every tool call is executed for real and its result goes back to the model, and
the console shows the same trail as a queued run:

```
you › add a levelled logger under work/proteus/internal/log
2026-12-02 14:28:08 [worker] chat-20261202-142801 → read_file({"path": "work/proteus/go.mod"})
2026-12-02 14:28:15 [worker] chat-20261202-142801 → run_shell({"command": "cd work/proteus && go build ./..."})
2026-12-02 14:28:43 [worker] chat-20261202-142801 → write_file({"path": "work/proteus/internal/log/level.go", "content": "package log\n…)
2026-12-02 14:28:55 [worker] chat-20261202-142801 → finish_task({"summary": "logger added, go build passes", "status": "done"})
2026-12-02 14:28:55 [ok] chat-20261202-142801 verified — log and work/ output confirmed
2026-12-02 14:28:55 [worker] chat-20261202-142801 ⇢ reply
  finish_task (done): logger added, go build passes
you ›
```

- **Worker chat** — the worker answers questions in plain prose (that ends its
  turn) or works with its full tool set. When it calls `finish_task`, the
  deterministic gate runs (log present and substantial, `work/` output or the
  task's `expects:`), and the result is reported to you *and* to the worker on
  your next message.
- **Manager chat** — the manager still never builds anything itself: it
  delegates with `send_task_to_worker` (a full worker run, nested in the trail
  as `[worker]` lines), inspects the evidence, and returns a verdict. A `pass`
  that fails the gate, or a `retry`, is fed back automatically for up to
  `MAX_TASK_ATTEMPTS` attempts — the same loop `run` uses.
- **Session identity** — with `--task p01` the session id, log
  (`logs/p01.log`) and deliverable checks are the task's own. Otherwise the
  session is `chat-<timestamp>` (or `--session NAME`), logs to
  `logs/<session>.log`, and your messages are the brief. The transcript is
  mirrored to `logs/<session>.chat.md`; console output also goes to the usual
  `logs/run-*.log`.
- **Commands** — `/help`, `/status` (work/ files and log state), `/reset`
  (fresh conversation, files kept), `/exit` or Ctrl-D. End a line with `\` to
  keep typing.
- **Cut-offs keep progress** — Ctrl-C or an endpoint error mid-turn keeps every
  completed tool round in the conversation and drops only the unfinished one,
  so a long build (`WORKER_MAX_ROUNDS=100`) keeps its context. Type `continue`
  and the agent is told where it stopped. Files already written stay on disk.
- **Scripting** — `-m "message"` (repeatable) sends messages non-interactively
  and exits: `0` all builds verified, `1` a build was not verified, `3`
  endpoint failure. Piped stdin also works.
- A worker chat only needs (and preflights) the worker endpoint; a manager chat
  needs both. An endpoint failure mid-chat abandons that turn but keeps the
  session open.

## CLI

| command | what it does |
| --- | --- |
| `run` | execute the queue (`--tasks`, `--start`, `--max-tasks`, `--attempts`, `--simulate`, `--no-preflight`, `--resume`) |
| `doctor` | validate folders, prompts, endpoints, keys; `--ping` calls `/v1/models` |
| `status` | show tasks, verified/unfinished state, log sizes, expected deliverables, `work/` contents and the next task to resume |
| `new-task` | scaffold the next task file |
| `init` | create folders and copy `example.env` → `.env` |
| `selftest` | offline end-to-end test of the manager → worker → verify pipeline |
| `--chat [manager\|worker]` / `chat` | interactive session (`--task`, `--session`, `-m`, `--simulate`, `--no-preflight`, `--attempts`) — see [Interactive chat](#interactive-chat) |

Global flags: `--root <dir>`, `--verbose`, `--quiet`, `--version`.

## Folder layout

```
agent_team.py          the runner (single file, stdlib only)
manager.md             manager agent system prompt
worker.md              worker agent system prompt
example.env            all configuration, documented
.env                   your keys (git-ignored)
tasks/                 p01.md, p02.md, p03.md … the queue
ref/                   reference inputs: master images, source, briefs
logs/                  p01.log, p02.log … + run-*.log, <session>.chat.md,
                       .agent_team_state.json, .checkpoints/ (resume data)
work/                  everything the agents produce
```

## Tests

```bash
python -m unittest discover -s tests -v   # full suite, offline
python agent_team.py selftest             # full pipeline in a temp project
```

`tests/test_http_integration.py` starts a local mock OpenAI-compatible server
and drives a complete run through it, covering the real HTTP client, tool
calling, multipart `/v1/images/edits` with a master image, base64 saving and the
multimodal chat image fallback — all without keys or internet access.
`tests/test_chat.py` does the same for `--chat`: a scripted server drives worker
and manager conversations over real HTTP and the tests assert that the tool
calls execute, their results return to the model, the gate runs, and the
console trail matches `run`.

The shipped example queue is real work, not fixtures: `ref/master.py` contains
deliberate defects for P01/P02 to find and fix, and `ref/master_image.png` is a
master artwork for P03's image batch.

## Long tasks, streaming and gateway timeouts

A `504 Gateway Time-out` from a Cloudflare-fronted endpoint is usually the proxy
cutting a slow non-streaming request — Cloudflare allows roughly 100 seconds
before it gives up, which a local model can easily exceed while prefilling a
large prompt.

Agent-Team addresses this by default:

- **Streaming** (`STREAM=true`): responses arrive as SSE, so bytes keep flowing
  and the proxy does not time out mid-generation. Tool calls are reassembled
  from streamed fragments. Servers without SSE are detected and the client
  falls back to normal JSON automatically.
- **Context trimming** (`MAX_HISTORY_CHARS`, default 120k chars): old images are
  dropped first, then old tool output, keeping recent turns intact. This keeps
  prefill fast on local models.
- **Image downscaling** (`IMAGE_ATTACH_MAX_DIM`, needs Pillow): a 1.3 MB master
  PNG becomes a ~100k JPEG before it is attached to a vision message.
- **No pointless retries**: gateway timeouts are not retried by default
  (`RETRY_GATEWAY_ERRORS=false`), because the same oversized request will just
  time out again. Lower `WORKER_MAX_TOKENS`, split the task, or raise the
  origin timeout instead.
- **Preflight** (`PREFLIGHT_CHECK=true`): `/v1/models` is checked for both
  agents before the first task, so a dead endpoint fails in seconds instead of
  consuming attempts. `run --no-preflight` skips it.
- **Honest failure accounting**: an endpoint failure marks the current task
  `error` and the remainder `not-run`, prints a summary and exits with code 3 —
  no task is ever marked failed because the network was down, and no remaining
  task is silently skipped.

## Cloudflare / bot protection

Self-hosted endpoints behind Cloudflare often answer with:

```
HTTP 403 ... "title": "Error 1010: Access denied",
"detail": "The site owner has blocked access based on your browser's signature."
```

That is Cloudflare rejecting Python's default `Python-urllib/3.x` signature — it
is explicitly **not retryable**. Agent-Team handles it in three layers:

1. **Browser headers by default.** Every request sends a current desktop Chrome
   `User-Agent`, `Accept-Language`, `sec-ch-ua` client hints and cache headers.
   This alone clears most `1010` bans.
2. **Browser TLS fingerprint (optional).** `pip install curl_cffi` makes the
   transport impersonate Chrome end to end (JA3/JA4 included), which is what
   defeats signature checks that inspect the TLS handshake rather than headers.
   `HTTP_BACKEND=auto` (default) picks it up automatically; force with
   `HTTP_BACKEND=curl_cffi` or disable with `HTTP_BACKEND=urllib`.
3. **Actionable errors.** A block is reported once, with the exact fix list
   instead of a bare 403 — and never retried.

Overrides, when the endpoint needs something specific:

```ini
HTTP_USER_AGENT=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) ... Chrome/131.0.0.0
HTTP_HEADERS_JSON={"Cookie": "cf_clearance=..."}
WORKER_HEADERS_JSON={"CF-Access-Client-Id": "...", "CF-Access-Client-Secret": "..."}
```

`MANAGER_HEADERS_JSON`, `WORKER_HEADERS_JSON` and `IMAGE_HEADERS_JSON` are
merged per endpoint over the global headers, so a Cloudflare Access service
token can be attached to the worker only. API keys are never sent to image CDNs.

If all of that still fails, the endpoint's own Cloudflare rules are the
problem: exempt it from bot protection (WAF custom rule, IP allowlist) or put
it behind a tunnel that does not inject a challenge.

## Safety

- **Path sandbox:** every tool path is resolved against the project root;
  escaping paths are rejected. Writes are only allowed inside `work/` and
  `logs/` — `ref/`, `tasks/` and the prompts are effectively read-only to the
  agents.
- **Shell:** `run_shell` and `run_python` execute *as you*, with `cwd=work/`.
  Set `ALLOW_SHELL=false` for analysis/image-only workflows.
- **Cost:** each task can use dozens of model calls. `WORKER_MAX_ROUNDS` and
  `MANAGER_MAX_ROUNDS` bound each attempt; `MAX_TASK_ATTEMPTS` bounds retries.
- **Keys** live in `.env` (git-ignored) or the environment. They are never
  printed unmasked, and are only ever sent to the endpoint host — never to
  image download URLs.
- **Fingerprint:** requests identify as a desktop browser by default (that is
  the point — see Cloudflare above). Set `HTTP_BROWSER_HEADERS=false` if you
  would rather be honest about the client.

## Troubleshooting

- `IMAGE_MODEL is not set` — set it, or use `IMAGE_MODE=chat` with a
  multimodal model that returns images.
- Images API returns `HTTP 400/404` — the endpoint may not implement
  `/images/edits`; the `auto` mode falls back to chat. Set
  `IMAGE_EDIT_FIELD=image[]` for servers that expect the array notation.
- Task keeps failing verification — read `logs/<id>.log` and the run log; the
  gate's reasons are printed. Helpful fixes: lower `MIN_LOG_BYTES` for terse
  tasks, add `expects:` patterns, or steer the prompt with explicit file names.
- Worker never finalises — the task is probably too large for one attempt; split
  it into more files in `tasks/` and raise `WORKER_MAX_ROUNDS`.
- `HTTP 504` / `524` — the request is too slow for the proxy. Keep streaming on,
  lower `MAX_HISTORY_CHARS` and `WORKER_MAX_TOKENS`, avoid huge reference images,
  or split the task. See the gateway-timeout section above.
- Model ignores tools — pick a tool-calling capable model for the worker;
  `--verbose` shows every call and its result.

## Extending

The script is deliberately one readable file. The natural extension points:

- `TOOL_SCHEMAS` / `WorkerAgent.dispatch` — add a tool (web fetch, database,
  renderer…).
- `verify_task` — tighten the gate (schema validation, image dimensions,
  grep for TODOs).
- `ManagerAgent` — swap the LLM manager for a pure-Python policy if you want
  zero-cost orchestration.
- `ClientFactory` — plug in your own client for non-OpenAI transports.
