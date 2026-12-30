# Mail Assistant

Local, offline-first mail intelligence dashboard for a personal mailbox,
running entirely on a Snapdragon X2 Elite laptop (Windows 11 + WSL2 Ubuntu).
It ingests mail over IMAP into a local SQLite store, classifies every message
with small local models, and serves a single-page dashboard with KPIs, a
flag-driven TODO list with extracted action items, CZ/PL/EN translation,
attachment listings, and a Q&A agent.

Built on 2026-11-09 from an existing `mail-digest` pipeline project; this
document describes the complete system as built, with verification commands
so any claim can be re-checked.

> **Runtime:** the production implementation is now the **Rust** build in
> `rust/` (same ports, SQLite schema, config and dashboard API). The Python
> modules in this folder are kept as a rollback backup and are started with
> `mailctl-python.sh`; see `rust/README.md`.

## Setup

This folder lives inside the `ElitoolsX2` project; see the top-level
[README](../README.md) for the full stack (WSL, GPU/NPU servers, panel).

```bash
cd mail-assistant
cp config.example.toml config.toml      # edit IMAP host / username / me
printf '%s\n' 'YOUR_IMAP_PASSWORD' > imap.secret
chmod 600 imap.secret
bash mailctl.sh start                  # Rust gateway :8080 + dashboard :8090
```

`mailctl.sh` builds the release binary automatically if Cargo/Rust is available,
or build it explicitly with `(cd rust && cargo build --release)`. To roll back
to the Python runtime: `./mailctl.sh stop && ./mailctl-python.sh start`.

All scripts resolve their own paths from this directory, so the checkout can
live anywhere (`~/llmnpu/mail-assistant` is the default expected by
`llmnpu/scripts/start_panel.sh`). Configuration, credentials, the SQLite
database, logs and runtime state are local-only and ignored by git.

## Architecture

```
 Browser
   │  http://localhost:8188/panel   (llmnpu panel — control UI, toolbar, status lights)
   │  http://localhost:8090         (mail dashboard, static/index.html + /api/*)
   ▼
 gateway.py  :8080                 (single OpenAI-compatible origin, model routing)
   │
   ├── :8081  llama-server  gemma-4-26B-A4B-it   (GPU; kept for the legacy
   │                                              mail-digest pipeline)
   ├── :8083  llama-server  tev1-4b              (decision judge; the panel may
   │                                              load it on :8081/:8082 instead —
   │                                              the gateway routes by model name)
   ├── :18181 geniex (Hexagon NPU)               (NPU/Qwen3-8B:W4A16 —
   │                                              translation, action items, Q&A)
   └── :18182 geniex v0.11 (Hexagon NPU)          (Liquid d1-2B decision model —
                                                   judge verdicts, /v1/decisions)

 ingest.py → IMAP (imap.example.com) → mailstore.db (SQLite + FTS5)
```

## File inventory

| File | Purpose | Status |
|---|---|---|
| `rust/` | **production Rust implementation** (`gateway`, `server`, `ingest`, `judge`, `todos`, `summaries`, backfills) | working |
| `mailctl.sh` | control script for the Rust gateway + dashboard | working |
| `mailctl-python.sh` | rollback control script for the Python implementation | backup |
| `server.py` | stdlib HTTP server: `/api/kpis`, `/api/todos`, `/api/proposals`, `/api/task_done`, `/api/task_flag`, `/api/proposal_remove`, `/api/translate`, `/api/attachment`, serves `static/` on :8090 | working |
| `gateway.py` | OpenAI-compatible reverse proxy on :8080, routes by model name to backends | working |
| `schema.py` | creates `messages`, `classify`, `attachments`, `translations` tables in SQLite | working |
| `ingest.py` | IMAP fetch (FLAGS + RFC822) into SQLite, resumable per (folder, uid); refreshes flags each run | working |
| `judge.py` | LLM classification: needs_reply / due / urgency, written to `classify`; up to 100 pending messages per update, streamed progress; NPU d1-2B primary, tev1-4b escalation/fallback | working |
| `eval_decision_npu.py` | Bench: replays judge prompts on already-judged mail, compares an NPU candidate with tev1-4b (agreement + latency) | tool |
| `todos.py` | action-item extraction (`classify.todos`) for flagged mail, NPU/Qwen3-8B | working |
| `summaries.py` | one-line summaries (`classify.summary`) for proposed mail, NPU/Qwen3-8B | working |
| `mailutil.py` | shared thread keys + reply-state detection (`no_reply` / `closed` / `awaiting`) | working |
| `backfill_threads.py` | one-off backfill of `thread_key` / `asks_question` for existing mail | working |
| `langdetect.py` | heuristic CZ / PL / EN source detection for translation | working |
| `backfill_attachments.py` | one-off attachment metadata backfill for mail ingested before attachments existed | working |
| `backfill_my_role.py` | one-off `my_role` backfill: re-derives To/Cc role from real headers over IMAP (`BODY.PEEK[HEADER.FIELDS]`) | working |
| `check_servers.py` | probes backends, prints which are reachable | working |
| `static/index.html` | single-page dashboard UI | working |
| `config.toml` | local IMAP + LLM settings (`[detection]` thresholds for translation) | working |
| `imap.secret` | IMAP password, chmod 600, referenced by `password_file` in config | working |
| `test_translate.py` | manual live translation smoke test (not part of automated discovery) | tool |
| `tests/test_*.py` | offline stdlib regression suite: ingestion, backfills, TLS config, server safety, AI parsing, gateway, extraction | working |

## Data model (SQLite, `mailstore.db`)

```sql
messages(id, folder, uid, message_id, from_name, from_addr,
         subject, body_text, received, flags, fetched_at,
         status,            -- active | archived (gone from server / done)
         attach_checked,    -- attachment metadata extracted?
         thread_key,        -- normalized subject (reply detection)
         asks_question,     -- own text contains '?' (sent mail)
         to_cc,             -- merged "To; Cc" display recipients (search)
         my_role)           -- to | cc | neither | '' : where the user's own
                             -- address sits in the headers (To / only Cc /
                             -- Bcc-list / unknown). '' is treated as 'to'.
classify(msg_rowid PRIMARY KEY → messages.id,
         needs_reply INTEGER, due TEXT, urgency TEXT,
         reason TEXT, todos TEXT, summary TEXT, judged_by TEXT, judged_at TEXT,
         dismissed)         -- 1 = removed from "Suggested for TODO"
attachments(id, msg_rowid → messages.id, part_key, filename,
            content_type, size, encoding)   -- UNIQUE(msg_rowid, part_key)
translations(msg_rowid → messages.id, lang, subject, body, created_at)
            -- PRIMARY KEY(msg_rowid, lang); lang is en | pl | cs
sync_state(folder PRIMARY KEY, uidvalidity INTEGER, last_uid INTEGER, updated_at)
```

Ingestion is read-only on the server (`BODY.PEEK[]` select), so fetching never
marks mail as seen. Flag refresh is read-only too; the only write path is
marking a TODO done, which clears `\Flagged` over IMAP (see "TODO list").
Incremental: each folder keeps a `UIDVALIDITY`/`last_uid` watermark in
`sync_state`, so a run only fetches mail newer than the last one (one login +
a few commands when nothing is new). Each run also re-reads `FLAGS` for the
folder, so follow-up flags set or cleared in Outlook appear in the dashboard
without waiting for new mail. `--full` rebuilds a folder. The one-time
migration from the old full-mailbox ingest catches up recent mail and then
switches to UID sync.

Attachment metadata (filename, type, decoded size, MIME part key and transfer
encoding) is captured at ingest; the bytes themselves are not stored and are
fetched from IMAP on demand when downloaded. `backfill_attachments.py` filled
the metadata for mail ingested before this feature existed (raw messages were
never kept, so it peeks at the server again).

## Judge / decision routing

Every ingested **incoming** message is classified (judging skips
`INBOX/Sent` — verdicts on your own replies feed nothing):

| Field | Model | Prompt |
|---|---|---|
| `needs_reply` | d1-2B on the NPU via :8080 → :18182, tev1-4b fallback | "…decide if the recipient needs to reply, act, or pay. Answer with exactly one letter." |
| `due` | d1-2B (NPU) | when does it require attention (today / week / none) |
| `urgency` | d1-2B (NPU) | high / medium / low |

Judge routing (since 2026-11-16): one `/v1/decisions` request to the
**Liquid d1-2B** decision model on the Hexagon NPU answers all three questions
(~0.5 s/email, probabilities included). When `needs_reply` confidence is below
`JUDGE_DECIDE_CONF` (default 0.6) the email is re-judged by **tev1-4b on the
GPU** if that model is loaded; if the decision server is down or the request
fails, the whole message falls back to tev1-4b. `judged_by` records which model
produced each verdict (`d1-2b` / `tev1-4b`). Env knobs:
`JUDGE_DECIDE=0` disables the NPU lane, `JUDGE_DECIDE_MODEL`,
`JUDGE_DECIDE_CONF`, `JUDGE_DECIDE_BODY_CHARS` (2000 — the d1-2B decision
server has a hard **~1024-token input cap** and rejects oversize states with a
400; when that happens the body slice is halved and retried, down to
`DECIDE_MIN_BODY_CHARS` = 250, before falling back to the GPU judge. A message
both lanes cannot answer is skipped, not mis-verdicted.)

Routing is **slot-independent**: `judge.py` requests the real model name
(`tev1-4b`) through the gateway `:8080`, which forwards to whichever GPU slot
the llmnpu panel loaded it on (`:8081`, `:8082` or `:8083`) — the old
`:8083`-only assumption is gone. For compatibility the gateway still accepts
`model: "judge"` as an alias for `tev1-4b` (`MODEL_ALIASES` in `gateway.py`).
Availability for the dashboard is likewise decided by asking the gateway's
`/v1/models` list for `tev1-4b`, not by probing a port.

The judge is told when the recipient already replied in the thread (newest
`INBOX/Sent` message, matched by `thread_key`): "reply closed the conversation"
suppresses a needs-reply verdict, while "replied with a question, still waiting
for an answer" keeps the thread open. `mailutil.reply_state` owns that logic.

The judge reads the message's **own words**: quoted history (reply headers,
`>`-quotes, Outlook `From:/Sent:` blocks, `____` separators — `langdetect
.clean_text` via `mailutil.own_text`) is stripped before the prompt is built,
on both lanes. Without it a "thanks, indeed" reply on a thread quoting
"…deadline today" was judged as if it were the deadline mail itself.

The judge is also told where **you** sit in the recipients. When `my_role = 'cc'`
(your address only in Cc, not in To), `mailutil.addressing_note` appends "you
are only in the Cc list of this email (not in To)" to the prompt, so all three
verdicts take the addressing into account — a Cc-only FYI is far less likely to
come back as `needs_reply` than the same text addressed to you. Direct mail
(`my_role = 'to'`, or unknown `''`) gets no note and keeps its prompt unchanged.

## TODO list and Outlook flags

The dashboard TODO list is driven by **Outlook's follow-up flag** (`\Flagged`
over IMAP), not by judge verdicts:

- Mail flagged in Outlook appears in the single TODO list after **Update mail**
  refreshes flags. Unflagged mail is not in the list, even if the judge said it
  needs a reply. Due-today mail sorts first (before urgency), so the item behind
  the `Due today` count is never buried at the bottom.
- The four summary cards are filters: click **Due today**, **Urgent** or
  **Needs reply** to show only the matching flagged messages (expanded), and
  click again (or **Flagged**) to clear. Filtered messages are always visible,
  even when a newer message exists in the same thread.
- Clicking a thread header (not just its `+` button) expands the whole thread;
  double-click still opens the message in Outlook. Threads containing a
  due-today message start expanded, and the message row carries a `due today`
  badge.
- Judge verdicts and extracted action items are badges/details on the flagged
  rows.
- **Done** clears `\Flagged` on the server (`STORE -FLAGS`, read-write, the only
  mail mutation in the project) and archives the row locally. Unflagging
  server-side is what makes the status stick: the item cannot reappear at the
  next screening unless it is deliberately re-flagged in Outlook.
- `todos.py` extracts concrete action items for flagged mail with
  `NPU/Qwen3-8B` via the gateway and stores them in `classify.todos` as a JSON
  list. It runs after judge on every update and skips messages that already
  have a list (including `[]` for "nothing to do").

### Suggested for TODO

Between the TODO list and Recent mail the dashboard shows judge suggestions:
active mail received in the last `PROPOSAL_DAYS` (7) days that the judge marked
`needs_reply`, `due=today` or `urgency=hi`, is not flagged, not in Sent and not
removed by the user. This is what the old verdict-driven TODO views used to
show all at once; it is now a proposal list instead.

**Cc-only mail is never proposed.** Messages whose `my_role = 'cc'` (your
address only in Cc, not in To) are excluded from both proposal sources, so the
suggestion list only surfaces mail addressed directly to you. The TODO list is
deliberately **not** filtered this way — it stays purely Outlook-flag-driven, so
if you flag a Cc-only mail yourself it still appears there.

**Out-of-office mail is never proposed** (`mailutil.is_auto_reply`): subject
markers like "Automatyczna odpowiedź", "Out of office", "Automatic reply",
"[Autoresponder]" or "Auto:" are excluded from both sources. They are still
judged and still show in Recent mail.

Suggestions are **grouped by thread** like the other lists. The thread header
shows the union of verdict badges, a short gray summary line (the newest
message's one-sentence summary; the judge's `reason` is used as a fallback),
and one Flag / Remove pair that applies to every message in the thread.
Expanding a thread shows the messages and their detail panels (attachments,
translate, summarize).

- **Flag** (`POST /api/task_flag`) sets `\Flagged` on the IMAP server and
  verifies the read-back, then updates the local flags — the thread moves into
  the TODO list immediately.
- **Remove** (`POST /api/proposal_remove`) sets `classify.dismissed = 1`; the
  suggestion never comes back at the next screening (deliberately flagging the
  mail in Outlook and then unflagging it offers it again).
- **Summarize** (`POST /api/summarize`) generates a one-sentence summary with
  `NPU/Qwen3-8B` on demand and caches it in `classify.summary`; the button is
  available in every message detail panel, not just proposals.
- **Reply state matters**: a thread whose latest reply of yours closed the
  conversation (no open question) is excluded from proposals. Threads you
  still owe an answer carry an `awaiting your reply` badge; a reply of yours
  that asks a question with no answer yet keeps the thread proposed with an
  `awaiting clarification` badge and its date.
- Both list actions leave `messages.status` untouched (no archiving).

## Translation (CZ / PL / EN)

`POST /api/translate` translates one message to `en` (default), `pl` or `cs`,
cached per (message, language). It uses **Hy-MT2 1.8B on the Hexagon NPU**
(`NPU/Hy-MT2-1.8B:Q4_0`, served by GenieX) through the local gateway on :8080,
so the Adreno GPU and its large model stay free. The backend, body length cap
and sampling settings live in `[llm.translate]` in `config.toml` — change
`model` there to switch back to `NPU/Qwen3-8B:W4A16` or to a GPU model. Because
GenieX's NPU window is fixed at 4096 tokens, bodies over `max_body_chars`
(4000) are truncated before translation.

`langdetect.py` applies the predecessor's heuristic idea — diacritics density
plus stopword hits — extended to Polish and English, after dropping quoted
reply text. If the detected source language equals the requested target, the
call returns `already: true` and does not hit the model. Detection is heuristic
only; there is no LLM verification step (unlike the old `mail-digest`
pipeline). Thresholds live in `[detection]` in `config.toml`.

## Double-click to open in Outlook

Message rows (and thread headers) in all three lists open Outlook on
double-click. New Outlook for Windows exposes no per-message or search URI
(its manifest registers only `ms-outlook`, `mailto`, `webcal`), and the OWA
web endpoints are not reachable from this machine's network, so the dashboard:

1. copies the message subject (Re:/Fwd: prefixes stripped, Unicode preserved)
   to the Windows clipboard;
2. launches `ms-outlook:` through `cmd.exe start` (WSL interop).

Outlook then needs `Ctrl+E` (search), `Ctrl+V` (paste), `Enter`; the dashboard
shows that hint after launching. An exact-message jump would require Microsoft
Graph (`message.webLink`, delegated auth + app registration) — not wired up.

## Task routing (gateway :8080)

Every LLM client (Vibe, OpenCode, the dashboard, Open WebUI) now goes through
the gateway, which is the single door and enforces:

1. **NPU-first** — a request for an `NPU/*` model runs on geniex (:18181) when
   the estimated prompt + output fits the NPU's fixed 4096-token window.
   Larger requests are refused (HTTP 413) rather than sent.
2. **One GPU model, one task** — a GPU request is served only if its model is
   the one loaded. If a different model is loaded it is **refused** (HTTP 503)
   with a message naming what holds the GPU. If the right model is loaded but
   another task is in flight, the request is **queued in arrival order** and
   only refused after `LLMNPU_GPU_QUEUE_WAIT` seconds (default 120) or when
   `LLMNPU_GPU_QUEUE_MAX` requests (default 8) are already waiting; those 503s
   carry `Retry-After`. Queueing matters because Open WebUI fires title/tags/
   follow-up completions alongside the chat — an instant refusal used to fail
   the user's own chat while a 1.5 s housekeeping call held the GPU. The Adreno
   GPU shares system RAM, so two loaded models OOM the machine (2026-11-10).
3. **Job ledger** — every queued, running, refused or failed task is appended
   to `~/llmnpu/run/jobs.json`, which the llmnpu panel renders in its Jobs card
   (queued and running first, then the most recent finished ones). That file
   keeps only the last 100 entries, so every finished job is also appended as
   one JSON line to the append-only daily archive
   `~/llmnpu/run/jobs-YYYY-MM-DD.jsonl` (~200 B/job, no rotation) — the panel's
   counters and `/api/jobs/history` read the archive. Where the backend reports
   it, each job carries real `usage` (prompt/completion tokens) and llama.cpp
   `timings` (`predicted_per_second`), so throughput trends survive server
   restarts. A client that disconnects mid-answer is recorded as **aborted**
   (not `error`); a backend that dies or times out is an `error`. A gateway
   restart closes any orphaned `queued`/`running` entries it finds.

   The NPU path also learns its tokenizer: completed `NPU/*` jobs feed an
   EWMA of chars-per-token in `~/llmnpu/run/npu_calib.json` (seeded at 2.5,
   converges to ~3.3 on Qwen3), used for the 4096-token fit check and the 413
   refusal message.

Streaming (`"stream": true`) is passed straight through.

## API

```
POST /v1/chat/completions      → routed: NPU-first, GPU queue, 503/413 on refusal
GET  /v1/models                → merged model list (GPU + NPU)
GET  /health                   → backend reachability
GET  /api/kpis                 → total / judged / flagged / proposed totals,
                                 folder counts, recent mail grouped by thread
GET  /api/todos                → single "flagged" list (thread groups) of active
                                 mail with \Flagged, plus verdicts, action items
                                 and attachment metadata
GET  /api/proposals            → judge suggestions for the last 7 days, grouped
                                 by thread (not flagged, not removed, not Sent)
GET  /api/search?q=...         → FTS5 search with snippets
GET  /api/update               → status of the manual mail update job:
                                 phase, live judge progress {done,total}, and a
                                 judge block {pending, backend_up, last_result}
POST /api/update               → start ingest (+ judge if tev1-4b is available, +
                                 action items for flagged mail via the NPU), async
POST /api/task_done {msg_ids}  → clear \Flagged over IMAP, archive locally
POST /api/task_flag {msg_ids}  → set \Flagged over IMAP (verified read-back)
POST /api/proposal_remove {msg_ids}
                               → permanently dismiss judge suggestions
POST /api/open_in_outlook {msg_id}
                               → copy the message subject to the Windows
                                 clipboard and launch new Outlook (ms-outlook:)
POST /api/translate {msg_id, target_lang}
                               → {lang, subject, body, cached, source_lang,
                                 already}; target_lang is en (default), pl or cs
POST /api/summarize {msg_id}   → {summary, cached}: one-sentence NPU summary,
                                 stored in classify.summary
GET  /api/attachment?id=...    → attachment bytes (read-only IMAP fetch of the
                                 stored MIME part, max 25 MB)
GET  /api/ask?q=...            → {answer, sources}: RAG over msg_fts (OR-ranked
                                 excerpts) answered by NPU/Qwen3-8B (:18181)
```

## Running / stopping (manual, no boot autostart)

Nothing in this project starts at boot. The stack is launched by hand, either
from the llmnpu panel launcher (`start_panel.sh` / `start_all.bat`, which now
also brings up the mail dashboard) or directly:

```bash
./mailctl.sh start      # gateway :8080 + dashboard :8090, detached, logged
./mailctl.sh status     # includes LLM backend reachability
./mailctl.sh restart
./mailctl.sh stop
```

**Mail updates are manual too**: click **Update mail** in the dashboard (it
runs the incremental ingest, judges new mail only if the judge model `tev1-4b`
is loaded (any GPU slot), then — when gateway `:8080` is up — extracts action
items for flagged mail and one-line summaries for proposed mail), or run
`python3 ingest.py` yourself. The old 30-minute
`MailAssistant refresh` scheduled task is **disabled** (kept, not deleted, so
the cadence can be restored later); `refresh.sh` is likewise retained for that.

**Judging is visible while and after it runs.** `judge.py` judges up to 100
pending incoming messages per update (the rest waits for the next run; your own
`INBOX/Sent` mail is never queued) and prints `total=…` / `done=…` lines, which
the update worker streams into `/api/update`. The dashboard therefore shows
`judging 42 / 110…` live, and when idle reports the true backlog: `110 waiting
to be judged · start tev1-4b in the llmnpu panel` (amber, linked to the panel)
or `up to date · all judged`. The `Judged` KPI card also gains an
`Awaiting judge` card whenever a backlog exists. If the gateway is unreachable
the line says so instead of claiming "up to date"; if judging started but
crashed, it says `update failed` and `judge_last` is `failed`.

Logs go to `gateway.log`, `server.log`; PIDs live in `run/`. `mailctl.sh` only
ever touches this project's `server.py` / `gateway.py` (matched by cwd), so
panel/OpenWebUI/backends are unaffected. The Windows scheduled task
`llmnpu servers (logon)` was disabled so LLM backends are started explicitly
(`start_all.bat`, or the panel's GPU/NPU controls), not at logon.

### Local-only security defaults

- The dashboard and gateway bind **`127.0.0.1`** by default (`:8090` / `:8080`).
  `MAIL_ASSISTANT_HOST` / `GATEWAY_HOST` can override this only for deliberate
  LAN access; the dashboard also rejects foreign `Host`/`Origin` API requests
  and requires `Content-Type: application/json` for POSTs. Dashboard request
  bodies are capped at 1 MiB and gateway request bodies at 16 MiB.
- IMAP uses verified TLS by default (`tls_verify = true`). Your provider
  should pass normal certificate and hostname verification; setting
  `tls_verify = false` is an explicit legacy-server opt-out and logs a warning.
- `outlook_extract/archive_backup.jsonl` contains full private mail bodies and
  is ignored; it must not be committed or pushed.

## Verification (re-run these to audit)

Automated regression suite (temporary SQLite databases and synthetic data only;
no mailbox, secrets, network, or model calls):

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_*.py'
```

Manual live checks:

```bash
curl -s http://localhost:8090/api/kpis | python3 -m json.tool
# {"total": 737, "judged": 643, "needs_reply": 405, "flagged": 2, ...}
# (counts drift as mail arrives; judged lags while the judge backend is down)

python3 -c "import sqlite3; db=sqlite3.connect('mailstore.db'); \
  print(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0])"
python3 -c "import sqlite3; db=sqlite3.connect('mailstore.db'); \
  print(db.execute(\"SELECT COUNT(*) FROM messages WHERE instr(lower(flags),'\\\\flagged')>0\").fetchone()[0])"

# TODO list matches the server's \Flagged flags (same count as above)
curl -s http://localhost:8090/api/todos | python3 -m json.tool | head -20

# Judge suggestions: last 7 days, unflagged, not removed
curl -s http://localhost:8090/api/proposals | python3 -m json.tool | head -20

# Translation: en cache hit, pl triggers the NPU Hy-MT2 model
curl -s -X POST http://localhost:8090/api/translate \
  -H 'Content-Type: application/json' -d '{"msg_id":750,"target_lang":"en"}'
curl -s -X POST http://localhost:8090/api/translate \
  -H 'Content-Type: application/json' -d '{"msg_id":750,"target_lang":"pl"}'

# Judge smoke test through the gateway (slot-independent; tev1-4b loaded)
curl -s http://localhost:8080/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"tev1-4b","messages":[{"role":"user","content":"reply with just the letter B"}],"max_tokens":2}'
# Legacy alias still works while tev1-4b is loaded:
curl -s http://localhost:8080/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"judge","messages":[{"role":"user","content":"reply with just the letter B"}],"max_tokens":2}'
```

## Known issues

1. ~~Judge fallback wiring interrupted~~ fixed 2026-11-09: judge now runs via
   the gateway; tev1-4b may sit on any GPU slot (the model name is routed, not
   the port).
2. **gemma-4-26B wedges on long generations** through the OpenCL backend;
   restarting the server clears it. Shorter generations are stable.
3. ~~Translations render in all-lowercase~~ fixed 2026-11-09: the server was
   lowercasing model output *before* parsing it; parsing is now case-preserving.
4. The panel at :8188 is the llmnpu control UI (separate project); the mail
   dashboard only embeds nothing from it programmatically.
5. Only INBOX + INBOX/Sent are ingested; mailing-list folders are tagged as
   `list_tag = news` and excluded from reply/urgent views.
6. Source-language detection is heuristic only (no LLM verification). Mixed
   threads and heavy quoting can mislabel the source; when the source is
   uncertain (`und`) translation proceeds normally, and when it is wrongly
   equal to the target the endpoint reports `already` instead of translating.
7. The attachment backfill could not describe 24 messages that had already left
   the server (they stay archived without metadata). Downloads re-fetch the
   part from IMAP, so a message moved/deleted server-side fails to download;
   the endpoint refuses attachments larger than 25 MB.
8. Outlook-side flag edits only reach the dashboard on the next **Update mail**
   (the 30-minute refresh stays disabled). Flags set from the dashboard are
   applied locally immediately and on the IMAP server in the same request.
9. Reply-state detection is heuristic: a reply counts as an open question when
   its own text (quotes and URLs removed) contains `?`. Borderline replies
   (rhetorical questions, questions in signatures) can land on either side; the
   bias is deliberately toward keeping a thread visible rather than hiding it.
10. Judging covers incoming mail only (`INBOX/Sent` is skipped), so `Judged`
    will trail `Total indexed` by the amount of Sent mail that arrives without a
    verdict; verdicts created for Sent mail earlier are kept. The actionable
    number is the `Awaiting judge` backlog, which excludes Sent.
11. The Outlook cache importer remains heuristic. Its backup replacement,
    WAL final-record handling, duplicate deletion, and LOCAL UID allocation are
    now fail-safe and covered by synthetic tests, but LevelDB SST/WAL version
    ordering and compressed-record recovery are not a complete database
    implementation. Keep an independent backup before running these tools.
