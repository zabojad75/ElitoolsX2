# mail-assistant (Rust)

This is the production Rust implementation of the Mail Assistant runtime. The
Python implementation in the parent `mail-assistant/` directory is kept as a
rollback backup, controlled by `../mailctl-python.sh`.

It exposes the same services, ports, SQLite schema, config file and dashboard
API as the Python version.

## Build

Run from the `mail-assistant/` directory so the relative defaults
(`config.toml`, `mailstore.db`, `static/`, `imap.secret`) resolve there:

```bash
cd mail-assistant/rust
cargo build --release
```

`../mailctl.sh` also builds the release binary automatically if it is missing
(requires Cargo/Rust in WSL).

## Commands

The binary is `rust/target/release/mail-assistant`:

```bash
mail-assistant gateway            # :8080 OpenAI-compatible router + job ledger
mail-assistant server             # :8090 dashboard API + static/index.html
mail-assistant ingest             # incremental IMAP ingest
mail-assistant judge [limit]      # NPU decision lane + GPU fallback
mail-assistant todos [--limit N]
mail-assistant summaries [--limit N]
mail-assistant backfill-threads
mail-assistant backfill-attachments
mail-assistant backfill-my-role
```

`../mailctl.sh` starts and stops the release binary (`gateway` and `server`) on
the usual ports. `static/index.html`, `config.toml`, `mailstore.db`, and the
local LLM backends are shared unchanged with the backup implementation.

## Rollback

Before switching implementations, make your own backup of `mailstore.db`
(local backups under `backup/` and `rust/target/` are gitignored). The Python
control script is `../mailctl-python.sh`:

```bash
./mailctl.sh stop
./mailctl-python.sh start
```

Only run one implementation at a time against `mailstore.db`.
