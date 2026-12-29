# Benchmarks

Hardware: Snapdragon X2 Elite CRD, 48 GB LPDDR5 (Adreno iGPU shares system RAM),
Windows 11 ARM64 + WSL2. Generation speed measured via `/v1/chat/completions`
(token usage ÷ wall time), single stream.

## llama.cpp on Adreno GPU (OpenCL backend) vs Ollama CPU baseline

Ollama ran CPU-only (its Adreno support lags llama.cpp). Same models, same
quants where possible. `pps` = prompt tok/s, `eps` = generation tok/s.

| Model | Quant | GPU eps (llama.cpp) | CPU eps (Ollama, ctx 8K) | Speedup |
|-------|-------|--------------------|--------------------------|---------|
| Qwen3-Coder-30B-A3B (MoE) | Q4_0 | **~31 tok/s** | 16.6 | ~1.9x |
| GPT-OSS-20B (MoE) | Q4_0 | ~26 tok/s | 7.9 | ~3.3x |
| Qwen3-8B (dense) | Q5_0 | ~22 tok/s | 21.0 | ~1.0x |
| Mistral-Nemo-12B (dense) | Q4_0 | ~17 tok/s | 13.5 | ~1.3x |
| Qwen2.5-Coder-1.5B (dense) | Q4_0 | ~90 tok/s | 90.7 | ~1.0x |

Reading the numbers honestly:

- **MoE models gain the most** on Adreno (3B-active 30B beats the dense 8B —
  31 vs 22 tok/s — while being far smarter for coding).
- Dense small models are **memory-bandwidth-bound**: the 8B runs at the same
  speed on CPU and GPU. The GPU win there is *headroom* (frees CPU cores),
  not raw speed.
- The 12B/20B sit in between (partial offload efficiency).

## Server tuning (2026-09-17, Snapdragon X2 Elite Extreme, driver 32.0.149.0)

`llama-bench -p 512 -n 128 -r 2 -ngl 99 -fa on` (raw log:
`logs/bench_review_2026-09-17.log`).

CPU threads with every layer on the GPU:

| Model | `-t 4` pp512 / tg128 | `-t 8` | `-t 18` (default) |
|-------|---------------------|--------|-------------------|
| Qwen3-Coder-30B-A3B Q4_0 | **525.5 / 35.6** | 525.7 / 35.2 | 501.8 / 34.6 |
| GPT-OSS-20B Q4_0 | 555.4 / **40.8** | – | 561.9 / 38.1 |
| Qwen3-8B Q5_0 | **265.7 / 18.5** | – | 207.7 ± 90 / 18.0 |

→ `-t 4` is as fast or faster, steadier, and leaves 14 cores idle (less power
and heat next to the NPU). Now the default in the panel and `serve_gpu.bat`.

KV cache quantization (`-ctk q8_0 -ctv q8_0`, 30B, `-t 8`): pp512 468.0,
tg128 **27.8** (−21 %). Not worth it on 48 GB: fp16 KV for the 30B at 64K is
only ~6.3 GB.

Speculative decoding, 30B served with `-c 16384 -t 4 -np 1`, temperature 0,
600 generated tokens. "gen" = write a new module; "edit" = reproduce ~8 KB of
existing code with a rename (what coding agents do all day):

| Mode | gen t/s | edit t/s | acceptance (edit) |
|------|--------:|---------:|-------------------|
| none (baseline) | 31.4 | 25.3 | – |
| `--spec-type ngram-mod` | 31.2 | **86.9** | 564/564 |
| draft Qwen3-0.6B Q8_0 on GPU | 12.0 | 13.1 | 531/537 |
| draft 0.6B on GPU + ngram-mod | 12.2 | 63.3 | 586/592 |
| draft 0.6B on CPU (`-devd none -td 4`) | 26.1 | 25.0 | – |

→ The draft model costs more than it saves: the Adreno GPU is memory-bandwidth
bound, so running a second model per token slows the 30B down. The draft-free
n-gram speculator is free on new text and **3.4× faster on edits**: enabled
by default.

### Qwen3.6-35B-A3B spec re-check (2026-11-16)

The 30B tuning was re-tested on the daily-driver 35B after a long opencode
session showed only 0.22 draft acceptance. Same method (temperature 0,
256 generated tokens, 3 prompts: two code edits + one fresh story), served at
`-c 32768 -t 4 -fa on`, one server restart per config
(`scripts/spec_ab_35b.py`; raw rows in
`benchmarks/spec_ab_35b_2026-11-16.jsonl`):

| Mode | code-edit t/s | fresh t/s | mean | acceptance (edits) |
|------|--------------:|----------:|-----:|--------------------|
| none (baseline) | 28.2 / 28.3 | 28.6 | 28.4 | – |
| `ngram-mod` (default `n-match 24`) | 32.0 / 35.7 | 28.4 | **32.1 (+13 %)** | 0.48 / 0.78 |
| `n-match 12` | 35.0 / 29.6 | 28.6 | 31.1 (+10 %) | 0.49 / 0.32 |
| `n-min 8 -n-max 24` (short drafts) | 31.2 / 32.0 | 28.3 | 30.5 (+8 %) | 0.83 / 0.67 |

→ The current default stays: `ngram-mod` is the best mean and never slows
fresh text. Acceptance is **workload-dependent** — 0.22 in a long agentic
tool-call loop (huge prompts, little verbatim repetition), 0.48–0.78 on
code edits — so a single low sample in the log is not a reason to disable it.
Shorter lookups/drafts buy acceptance but lose throughput.

## NPU decision models for the mail judge (2026-11-16)

Snapdragon X2 Elite, Hexagon NPU, GenieX v0.11.0, Q4_0 GGUF via the llama.cpp
runtime (Q4_0 is the precision that lands on the Hexagon NPU). Sample: 120
already-judged emails, identical prompts (body capped at 2400 chars by d1-2B's
per-question NPU batch limit), three questions per email. Reference = **tev1-4b
re-run on the same prompts** — the stored verdicts are stale, tev1-4b only
reproduces 67 % of them today, so candidates are compared with the fresh run.

| Model | Params | needs_reply | due | urgency | all 3 | per email |
|-------|-------:|------------:|----:|--------:|------:|----------:|
| **Liquid d1-2B Q4_0** | 2B | **91.7 %** | **89.2 %** | 65.8 % | 57.5 % | **0.51 s** |
| Liquid d1-omni-600M Q4_0 | 0.6B | 52.5 % | 56.7 % | 25.8 % | 5.8 % | 0.27 s |
| Tev1-0.8B Q4_0 (Q8→Q4 requant) | 0.87B | 43.3 % | 74.2 % | 29.2 % | 7.5 % | 0.46 s |
| tev1-4b (GPU, reference) | 4B | – | – | – | – | 6.23 s |

d1-2B's confidence is a usable gate: needs_reply agreement is 75 % below 0.6,
82 % at 0.6–0.8 and **100 % at ≥ 0.8** (n=71). That is why the judge runs d1-2B
first and escalates sub-0.6 verdicts to tev1-4b (the 0.8B/omni siblings are
rejected: faster, but omni over-predicts today/medium and tev1-0.8B answers
"yes" to 79 % of emails where the 4B says 29 %).

d1-2B is decision-only (GenieX rejects chat for it) and its NPU path rejects a
single question longer than ~2.5 k chars (`SDKError -100016`), hence the body
cap.

## General-purpose models: Gemma 4 26B-A4B (MoE) vs Qwen3.8-27B (dense)

2026-09-17, both Q4_0 on Adreno, `-t 4 --spec-type ngram-mod`, ctx 16384.

| | Gemma 4 26B-A4B | Qwen3.8-27B |
|---|---:|---:|
| llama-bench tg128 | **25.7 t/s** | 6.7 t/s |
| Prefill, 6.4K-token document | **~225 t/s** | ~57–93 t/s |
| FR→EN translation (thinking off) | 5.5 s total, 24.6 t/s | – |
| EN→FR translation (thinking off) | 5.7 s total, 25.4 t/s | – |
| Same translations, thinking on (600-token cap) | cap hit, empty answer | cap hit, empty answer (6.8–8.1 t/s) |
| French summary of 6.4K tokens (thinking off) | **67 s**, 412 tokens | – |

- Both models **think by default**; for translation/summaries the reasoning
  eats the output budget. The panel and `serve_gpu.bat gemma` therefore start
  Gemma 4 with `--reasoning off` (per-request equivalent:
  `"chat_template_kwargs": {"enable_thinking": false}`).
- Gemma's decode drops from ~25 t/s to ~10.5 t/s once ~6K tokens are in
  context — budget time for long-document work.
- Gemma 4 26B-A4B Q4_0: `bartowski/google_gemma-4-26B-A4B-it-GGUF`, 14.76 GB.
  Not the same model as the NPU's Gemma-4-E4B (small ~4B-effective edge model).

## NPU (GenieX, Hexagon W4A16)

- NPU/Qwen3-8B:W4A16, NPU/Gemma-4-E4B-it:W4A16,
  NPU/Qwen3-0.6B:W4A16 — all chat-verified.
- Context hard-locked to **4096** by GenieX (fine for chat; unusable for
  coding agents — prompts exceed it, SDKError "Input prompt too long").
- **Qwen3 NPU models are reasoning models**: they emit 2000+ token `<think>`
  blocks before answering, which overflows the 4K ceiling mid-generation
  (same "Input prompt too long" error) — and `enable_thinking: false` is
  ignored. For NPU chat use **Gemma-4-E4B-it** (instruct, direct answers).
- NPU strength is power efficiency (long unplugged sessions), not speed vs GPU.
- First request after server start takes ~30 s (model load on demand).

## Memory footprint (48 GB machine)

| Model | llama-server working set |
|-------|--------------------------|
| Qwen3-Coder-30B Q4_0 @ ctx 16384 | ~19.4 GB |
| GPT-OSS-20B Q4_0 @ ctx 16384 | ~13 GB |
| Qwen3-8B Q5_0 @ ctx 16384 | ~6 GB |

Practical ceiling: 30B + 16K ctx needs a 32 GB machine with care (close big
apps), 48 GB comfortably.
## Muse-Glimmer-1.5-30B-Ora-GGUF on all three lanes (2026-12-27)

[oracomputing/Muse-Glimmer-1.5-30B-Ora-GGUF](https://huggingface.co/oracomputing/Muse-Glimmer-1.5-30B-Ora-GGUF) —
dense **27.85B** reasoning + tool-use model (Meta base, Apache-2.0), new `muse-glimmer`
architecture in llama.cpp. Downloaded all three files (size-verified):
`3.1bpw` 10.74 GB (card claims 100.1 % accuracy retention), `2.5bpw` 8.88 GB (98.9 %),
`dflash` DFlash-2 drafter 1.88 GB (`--spec-type draft-dflash --spec-draft-n-max 4`).

**Quant mix matters here**: the Ora quants are mostly **IQ-series** formats
(3.1bpw: IQ3_S×132, IQ2_S×61, IQ3_XXS×59, IQ4_XS×58, IQ2_XS×31, IQ2_XXS×15, plus
Q4_K/Q5_K/Q6_K and F32 norms — parsed with `scripts/gguf_types.py`). IQ quants have
poor Adreno OpenCL kernel support, which drives every result below.

**Driver note**: Adreno driver is now **32.0.187.1** (was 32.0.149.0). The OpenCL path
was re-verified before benchmarking and **works, faster than the old baseline**:
qwen3-8b-Q5_0 `llama-bench -p 512 -n 128 -r 2 -ngl 99 -fa on -t 4` → pp512 **285.6**
(was 261–273), tg128 **21.2** (was ~18). The 32.0.172.1 breakage did not recur.

### Speed — raw llama-bench (pp512 / tg128 / tg256, r=2)

| Config | Size | pp512 | tg128 | tg256 |
|--------|------|------:|------:|------:|
| GPU 3.1bpw (`-ngl 99 -fa on -t 4`) | 9.99 GiB | 79.2 | 3.69 | 3.69 |
| GPU 2.5bpw | 8.26 GiB | 84.1 | 4.22 | 4.25 |
| CPU 3.1bpw (Unsloth, `-t 18`) | 9.99 GiB | 7.84 | 5.50 | 5.56 |
| CPU 2.5bpw | 8.26 GiB | 9.10 | 6.26 | 6.42 |

### Speed — server matrix (4 prompts: code / math / story / JSON, 256 tokens, temp 0)

Generation t/s per prompt type (server-reported `predicted_per_second`):

| Config | code | math | story | json | prefill t/s |
|--------|-----:|-----:|------:|-----:|------------:|
| GPU 3.1bpw | 3.66 | 3.65 | 3.68 | 3.68 | ~57 |
| GPU 3.1bpw **+ drafter** | 5.53 | **8.73** | 4.48 | 6.59 | ~56 |
| GPU 2.5bpw | 4.21 | 4.21 | 4.19 | 4.21 | ~60 |
| GPU 2.5bpw **+ drafter** | 7.27 | **11.41** | 6.38 | 10.44 | ~59 |
| CPU 3.1bpw | 5.65 | 5.31 | 5.33 | 5.11 | ~7.7 |
| CPU 3.1bpw + drafter | 2.25 | 3.35 | 1.88 | 2.91 | ~7.7 |
| CPU 2.5bpw | **6.33** | 6.19 | 6.22 | 6.23 | ~8.8 |
| CPU 2.5bpw + drafter | 2.55 | 3.73 | 1.95 | 3.33 | ~8.6 |

Draft acceptance (temp 0, same on all lanes): math **93 %**, json 79 %, code 55 %,
story 40 % — the speedup follows predictability, matching the model card's NVIDIA numbers.

Reading the numbers honestly:

- **The DFlash drafter is the single biggest win on the GPU lane** (+50 % story to
  +170 % math on 2.5bpw) — the Adreno GPU has spare capacity while the CPU feeds it.
  On the **CPU lane the drafter actively hurts** (−40…−65 %): the 1.9 GB draft model
  steals cores and memory bandwidth from the main model. Same acceptance, opposite effect.
- **Plain decode: CPU beats GPU** for this model (6.3 vs 4.2 t/s on 2.5bpw) — the IQ
  quants run better on the Unsloth CPU build than on Adreno OpenCL. **Prefill: GPU wins
  big** (~57–61 vs ~8–9 t/s, ~7×). The GPU server also logs "Flash Attention over K/V
  rows not supported, set to disabled" for this architecture.
- Best overall decode: **GPU 2.5bpw + drafter** (6.4–11.4 t/s depending on content).
  Best plain decode: **CPU 2.5bpw** (6.2–6.3 t/s, no drafter complexity).

### NPU (GenieX v0.13.0, llama_cpp runtime)

Registered via `geniex pull qualcomm/muse-glimmer-30b --model-hub localfs --local-path <dir>`
(note: localfs **copies** the GGUF into the GenieX cache; `--data-dir` needs a
Windows-style path). 2.5bpw tested:

| Mode | Result |
|------|--------|
| `--compute hybrid` | loads (10.3 GB WS); first request 1 m 36 s (load + NPU init), then 97 tokens in 36.4 s ≈ **2.7 t/s**; reasoning **correct** (17×24=408) but chat-template artifacts leak (`<\|message\|>` tokens in output) |
| `--compute npu` (pinned) | **2.55 t/s** (256 tokens in 100 s), pp 8.6, output **degenerate** ("forforfor…" repetition loop) — unusable |

→ **No Hexagon acceleration for the Ora IQ quants** (unlike the Q4_0 GGUFs that land
on the NPU, e.g. d1-2B/Hy-MT2). NPU is not viable for this model as quantized; a Q4_0
re-quant would be the experiment to try if NPU matters.

### Quality (CPU lane; programmatic scoring, raw outputs in `benchmarks/muse_quality_2026-12-27.jsonl`)

Suites: 8 math word problems with verified answers (GSM8K/AIME-style, temp 1.0 seed 42,
default xhigh effort), 6 MBPP-style coding tasks (**generated Python executed against
test cases**), 6 verifiable instruction-following constraints, 5 tool-use JSON tasks
(function name + arguments validated), 3 math problems at low vs xhigh effort.

| Suite | 3.1bpw | 2.5bpw |
|-------|-------:|-------:|
| Math (8) | **8/8** | **8/8** |
| Coding, executed (6) | **6/6** | **6/6** |
| Instruction following (6) | **6/6** | – |
| Tool-use JSON (5) | **5/5** (args 1.00) | **5/5** (args 1.00) |
| Effort: low vs xhigh (3 math) | 3/3 vs 3/3 | – |

- Both quants are **indistinguishable on this suite** — consistent with the card's
  98.9 % retention claim for 2.5bpw (a 25-problem sample cannot resolve ~1 %).
- **Reasoning effort**: low solved the same 3 problems (incl. an AIME-style counting
  problem) with **728 tokens total vs 1855 at xhigh** (2.5× less, ~2× faster wall time),
  same accuracy. For chat/coding-style use, `--reasoning-effort low` is the better
  default; xhigh earns its tokens only on genuinely hard problems.
- Math answers come back LaTeX-formatted (`$\dfrac{420}{5} = 84$`, `\boxed{667}`) —
  answer extractors must be LaTeX-aware (see `scripts/muse_quality.py` `clean_latex`;
  a naive `$`-anchored regex scores this model 4/8 when it actually went 8/8).

### Practical recommendation

- **Everyday chat/coding**: CPU lane, 2.5bpw, no drafter, `--reasoning-effort low`
  (6.2 t/s decode, simplest config, quality identical to 3.1bpw here).
- **Long-prefill work** (big docs, agent loops): GPU lane — prefill is ~7× faster;
  add the DFlash drafter for decode (best numbers of the whole test).
- **NPU**: skip for this model.

Raw data: `benchmarks/muse_speed_2026-12-27.jsonl` (32 rows),
`benchmarks/muse_quality_2026-12-27.jsonl` (50 rows),
`benchmarks/muse_npu_2026-12-27.jsonl`; logs in `logs/muse_*.log`;
scripts `scripts/muse_{lib,speed,quality,npu}.py`, `scripts/gguf_types.py`.
