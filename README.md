# ElitoolsX2 — integrated local AI tools for Snapdragon X2 Elite

**Integrated tools for Snapdragon X2 Elite to run LLMs on CPU, GPU and NPU
together — with optional voice control and an email assistant. Use your laptop
fully locally, even without internet.**

A complete local AI stack for **Windows 11 ARM64 on Snapdragon X / X Elite / X2
Elite** (Adreno GPU + Hexagon NPU), controlled from one web panel:

- **Adreno GPU** via llama.cpp (OpenCL backend): selectable context **4K–64K**
  (16K default), any GGUF (Qwen3-Coder-30B-A3B, GPT-OSS-20B, Qwen3-8B, …)
- **Hexagon NPU** via Qualcomm GenieX: power-efficient W4A16 models, plus a
  Liquid d1 decision model for mail judging
- **Open WebUI**: chat UI with web search, RAG, multi-user auth
- **llmnpu Panel** (Rust `panel-rs`, Python fallback): start/stop servers,
  switch models, download GGUFs, quantize, pull NPU models, live logs and jobs
- **Gateway** (`:8080`): one OpenAI-compatible door with NPU-first routing,
  GPU queueing and a job ledger
- **Mail Assistant** (optional, `mail-assistant/`): **Rust** runtime (Python
  rollback provided) with IMAP ingest into local SQLite, local-model judging /
  action items / summaries / CZ-PL-EN translation, and a single-page dashboard
- **opencode integration** (optional): terminal coding agent on local GPU models

```
┌────────────────────────── your browser ──────────────────────────┐
│  http://localhost:8188/panel   (dashboard + Chat + Mail views)    │
│  http://localhost:8090         (Mail dashboard, if enabled)       │
└──────────┬──────────────────────────────────┬────────────────────┘
           │ HTTP + WebSocket proxy           │
           ▼                                  ▼
   Open WebUI (:3000, WSL)            mail-assistant (:8090, WSL)
           │                                  │
           └──────────────┬───────────────────┘
                          ▼
                gateway.py (:8080, WSL) ── OpenAI-compatible routing
                 │        │          │
                 ▼        ▼          ▼
     llama.cpp :8081  llama.cpp :8082  GenieX :18181 / :18182
     Adreno GPU       CPU lane (opt.)  Hexagon NPU (+ decision lane)
```

## Measured performance

Example numbers from a Snapdragon X2 Elite (48 GB RAM, Adreno GPU, OpenCL),
16K context, driver 32.0.149.0:

| Model | Type | Quant | tok/s (generation) |
|-------|------|-------|--------------------|
| **Qwen3-Coder-30B-A3B** | MoE 3B-active | Q4_0 | **~31** |
| GPT-OSS-20B | MoE | Q4_0 | ~26 |
| Qwen3-8B | dense | Q5_0 | ~22 |
| Mistral-Nemo-12B | dense | Q4_0 | ~17 |
| Qwen2.5-Coder-1.5B | dense | Q4_0 | ~90 |

The 30B MoE is the sweet spot: only ~3B parameters activate per token, so it is
faster than the dense 8B while being the strongest coder of the set. See
[docs/BENCHMARKS.md](docs/BENCHMARKS.md) for the full measurements, CPU
baselines and NPU notes.

## Requirements

Check these before starting — the 30B model in particular needs RAM and disk
headroom:

- Snapdragon X / X Elite / X2 Elite laptop (Windows 11 ARM64; 24 GB+ RAM,
  32 GB+ for the 30B model)
- Adreno GPU driver **32.0.149.0**. ⚠️ The entire **32.0.172.x family** breaks
  the OpenCL path used here (the OpenCL component `CB.dll` crashes
  `clGetPlatformIDs`), so everything silently falls back to CPU. Decline Adreno
  update prompts until Qualcomm ships a fix.
- WSL2 with Ubuntu ARM64 (`wsl --install -d Ubuntu`)
- ~60 GB free disk (models + GenieX + build)
- Windows build tools for llama.cpp: VS 2022 ARM64 build tools, LLVM, CMake,
  Git, Qualcomm OpenCL SDK 2.3.2 (walkthrough in
  [docs/SETUP.md](docs/SETUP.md))

## Quickstart (core stack)

The repository is named `ElitoolsX2`, but the scripts expect it at
`%USERPROFILE%\llmnpu` (Windows) and `~/llmnpu` (WSL). Cloning into `llmnpu` is
the easiest path; all scripts also accept `LLMNPU_ROOT` / `LLMNPU_WIN_ROOT` if
you use another location.

```bat
REM 1. clone into your user folder as "llmnpu"
git clone https://github.com/zabojad75/ElitoolsX2 %USERPROFILE%\llmnpu
cd %USERPROFILE%\llmnpu

REM 2. one-time WSL setup (venv + Open WebUI + panel deps; copies the repo into WSL)
wsl -e bash -c "cp -r /mnt/c/Users/%USERNAME%/llmnpu ~/llmnpu && bash ~/llmnpu/scripts/setup_wsl.sh"

REM 3. install GenieX (NPU engine)
scripts\windows\install_geniex.bat

REM 4. build llama.cpp with the Adreno OpenCL backend
git clone https://github.com/ggml-org/llama.cpp llama.cpp
scripts\windows\build_opencl.bat

REM 5. download models (~40 GB, resumable)
wsl -e bash -c "bash ~/llmnpu/scripts/download_models.sh"

REM 6. start everything and open the panel
scripts\windows\start_all.bat
```

Then open **http://localhost:8188/panel**. On the first Open WebUI login screen,
**sign up** — the first account becomes admin. Pick a model in the panel
dashboard and start the GPU lane. Full step-by-step details (build
prerequisites, NPU models, firewall restriction, troubleshooting) are in
[docs/SETUP.md](docs/SETUP.md).

## Optional: Mail Assistant

The Mail Assistant lives in [`mail-assistant/`](mail-assistant/README.md) and
runs on top of the same gateway and local models. It is optional — ignore this
section if you only want local chat/coding.

```bash
cd ~/llmnpu/mail-assistant
cp config.example.toml config.toml      # edit IMAP host, username, me
printf '%s\n' 'YOUR_IMAP_PASSWORD' > imap.secret
chmod 600 imap.secret
(cd rust && cargo build --release)     # optional: mailctl.sh auto-builds if Cargo is present
bash mailctl.sh start                   # Rust gateway :8080 + dashboard :8090
```

The Python implementation is kept as a rollback backup
(`./mailctl.sh stop && ./mailctl-python.sh start`).

Open **http://localhost:8090** and click **Update mail** to ingest and judge
new mail. `scripts/start_panel.sh` starts `mail-assistant/mailctl.sh`
automatically when it is present, so the panel's Mail view comes up with the
stack. See [`mail-assistant/README.md`](mail-assistant/README.md) for routes,
data model, translation and troubleshooting.

## How it works

- **Panel** (`panel-rs/`, Rust) on `127.0.0.1:8188`: serves `/panel` (Chat,
  Mail, Dashboard cards) and reverse-proxies everything else to Open WebUI,
  including WebSockets. `panel/panel.py` is the Python fallback.
- **Gateway** (`mail-assistant/gateway.py`, `127.0.0.1:8080`): all model calls
  go through one OpenAI-compatible origin. `NPU/*` requests run on GenieX when
  they fit its fixed 4096-token window; GPU requests run only when the matching
  model is loaded, and are queued one task at a time. Every task is recorded in
  the job ledger (`~/llmnpu/run/jobs.json` and daily archives).
- **GPU lane** (`:8081`, llama.cpp/OpenCL) and optional **CPU lane** (`:8082`,
  Unsloth build) serve GGUFs; one large GPU model at a time (Adreno uses shared
  system RAM).
- **NPU lane** (`:18181`, GenieX) serves W4A16 models; `:18182` is the decision
  lane used by the Mail Assistant judge. NPU context is hard-locked to 4096.
- **WSL networking**: in default NAT mode WSL reaches Windows via the gateway
  IP (never `localhost`). Scripts derive it at runtime; `scripts/fix_hostip.sh`
  re-patches `opencode`/Vibe configs after reboots.

## Ports

| Port | Service | Binds |
|------|---------|-------|
| 8188 | llmnpu Panel (proxy) | 127.0.0.1 |
| 3000 | Open WebUI | localhost |
| 8081 | llama.cpp GPU server (OpenAI API) | 0.0.0.0 (restrict: `scripts\windows\restrict_lan.ps1`) |
| 8082 | llama.cpp CPU lane (optional) | 0.0.0.0 (restrict as above) |
| 18181 | GenieX NPU server (OpenAI API) | 0.0.0.0 (restrict as above) |
| 18182 | GenieX decision server (`/v1/decisions`) | 0.0.0.0 (restrict as above) |
| 8080 | Mail Assistant gateway | 127.0.0.1 (default) |
| 8090 | Mail Assistant dashboard | 127.0.0.1 (default) |

## Configuration, secrets and security

**Never commit these local-only files** (all covered by `.gitignore`):

- `mail-assistant/config.toml` — copy from `config.example.toml` and edit
- `mail-assistant/imap.secret` — IMAP password, `chmod 600`
- `mail-assistant/mailstore.db` — your mail database
- logs, `run/` state, models, downloaded binaries, build output

The model servers on `:8081` / `:18181` / `:18182` have **no authentication**.
On Windows, run the LAN restriction script once in an elevated PowerShell so
only this PC and WSL can reach them:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\windows\restrict_lan.ps1 -WhatIf  # preview
powershell -ExecutionPolicy Bypass -File scripts\windows\restrict_lan.ps1          # apply
```

The panel binds localhost only and its state-changing API calls are POST +
`X-LLMNPU: 1` protected. The Mail Assistant dashboard/gateway bind `127.0.0.1`
by default and reject foreign `Host`/`Origin` API requests. Mail data stays on
this machine; nothing is sent to a cloud service.

## Repository map

```
├── README.md              this file
├── LICENSE / NOTICE       MIT license and third-party credits
├── docs/                  SETUP, ARCHITECTURE, QUICKREF, BENCHMARKS, ...
├── scripts/               WSL-side shell/Python helpers
│   ├── windows/           Windows .bat/.ps1 launchers and builders
│   └── wsl/               optional benchmark scripts
├── panel/                 Python fallback panel
├── panel-rs/              Rust panel workspace (production)
├── mail-assistant/        Mail Assistant app (optional)
│   ├── rust/              production Rust runtime (gateway, server, ingest, judge, ...)
│   ├── config.example.toml
│   ├── tests/             offline stdlib regression suite
│   └── outlook_extract/   optional Outlook cache inspection tools
├── config/                opencode config example
└── llmnpu_panel.bat       Windows panel launcher
```

## Docs

- [docs/SETUP.md](docs/SETUP.md) — full walkthrough from a clean Windows install
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — how the pieces fit, NAT networking, WebSocket bridge, mail routing
- [docs/BENCHMARKS.md](docs/BENCHMARKS.md) — all measurements, GPU vs CPU
- [docs/QUICKREF.md](docs/QUICKREF.md) — cheat-sheet once everything is running
- [mail-assistant/README.md](mail-assistant/README.md) — Mail Assistant reference
- [docs/ADRENO-ROLLBACK-PLAN.md](docs/ADRENO-ROLLBACK-PLAN.md) — driver rollback notes

## Known limits

- **One GPU model at a time** — Adreno shared memory holds one model; switching
  reloads it (~15–60 s)
- **16K context** is the practical default at 32 GB RAM with the 30B model; up
  to 64K is selectable but KV cache grows with context
- **NPU models are context-locked at 4096** by GenieX — fine for chat/short
  tasks, not for agentic coding
- **`localhost` never works WSL→Windows** in NAT mode — always the gateway IP
  (scripts handle this)
- llama-quantize refuses re-quantizing already-quantized GGUFs — start from
  F16/BF16 sources
- The model servers have no auth — run `scripts\windows\restrict_lan.ps1`

## License & credits

MIT for this repo's code — see [LICENSE](LICENSE), [NOTICE](NOTICE).

Built on: [llama.cpp](https://github.com/ggml-org/llama.cpp) (MIT) ·
[Qualcomm GenieX](https://github.com/qualcomm/GenieX) (BSD-3) ·
[Open WebUI](https://github.com/open-webui/open-webui) (BSD-3) ·
[opencode](https://github.com/anomalyco/opencode) (MIT).

*Snapdragon, Adreno, Hexagon and Qualcomm are trademarks of Qualcomm
Technologies, Inc. This project is not affiliated with or endorsed by Qualcomm.*
