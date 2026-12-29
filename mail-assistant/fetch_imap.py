#!/usr/bin/env python3
"""Fetch recent mail over IMAP into .eml files for the mail-digest pipeline.

Replaces the old Outlook-COM export (windows/export-mail.ps1), which needs
classic desktop Outlook. The mailbox is a classic IMAP provider with password
auth, so we fetch directly from WSL with the stdlib.

The pipeline (pipeline.py) remains unchanged: it reads .eml files from the
export dir, filters by the Date header against --hours-back, and skips
messages already processed (tracked in state.json by Message-ID).

Usage:
  python3 fetch_imap.py [--config CONFIG] [--out DIR] [--hours-back N]
                        [--limit N] [--folders INBOX,Junk] [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime as dt
import imaplib
import json
import logging
import os
import re
import ssl
import sys
import tomllib
import uuid
from pathlib import Path

LOG = logging.getLogger("mail-digest.imap")

DEFAULT_CONFIG = {
    "imap": {
        "host": "",
        "port": 993,
        "ssl": True,
        # Verify both the certificate chain and hostname. Set false only for
        # an old server that cannot provide a valid certificate.
        "tls_verify": True,
        "username": "",
        "password_file": str(Path(__file__).resolve().parent / "imap.secret"),
        "folders": ["INBOX"],
    },
}


def load_config(path: Path) -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    if path.exists():
        with open(path, "rb") as fh:
            user_cfg = tomllib.load(fh)
        for section, values in user_cfg.items():
            cfg.setdefault(section, {}).update(values)
    else:
        LOG.warning("Config %s not found, using defaults", path)
    # Relative password_file entries are resolved against the config file.
    pw = cfg.get("imap", {}).get("password_file")
    if pw:
        pp = Path(pw).expanduser()
        if not pp.is_absolute():
            pp = (path.parent / pp).resolve()
        cfg["imap"]["password_file"] = str(pp)
    return cfg


def read_password(path: Path) -> str:
    if not path.exists():
        raise SystemExit(f"ERROR: password file {path} not found.")
    pwd = path.read_text(encoding="utf-8").strip()
    if not pwd or pwd.startswith("PUT-YOUR"):
        raise SystemExit(f"ERROR: password file {path} has not been filled in.")
    return pwd


def _ssl_context(imap_cfg: dict) -> ssl.SSLContext:
    """Build a TLS context; verification is opt-out for legacy servers."""
    if imap_cfg.get("tls_verify", True):
        return ssl.create_default_context()
    LOG.warning("IMAP TLS certificate verification is DISABLED by configuration")
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def connect(cfg: dict, password: str) -> imaplib.IMAP4 | imaplib.IMAP4_SSL:
    host = cfg["imap"]["host"]
    if not host:
        raise SystemExit("ERROR: [imap] host is not set in the config.")
    port = int(cfg["imap"]["port"])
    context = _ssl_context(cfg["imap"])
    if cfg["imap"].get("ssl", True):
        conn = imaplib.IMAP4_SSL(host, port, ssl_context=context)
    else:
        conn = imaplib.IMAP4(host, port)
        try:
            conn.starttls(ssl_context=context)
        except imaplib.IMAP4.error as exc:
            raise SystemExit(f"ERROR: STARTTLS not available on {host}: {exc}")
    conn.login(cfg["imap"]["username"], password)
    return conn


def since_date(now: dt.datetime, hours_back: int) -> str:
    """IMAP SEARCH SINCE uses internal dates with day granularity; go one day
    earlier than the cutoff so nothing at the boundary is missed. The pipeline
    drops anything older than --hours-back by its Date header anyway."""
    cutoff = now - dt.timedelta(hours=hours_back)
    since = cutoff.date() - dt.timedelta(days=1)
    return since.strftime("%d-%b-%Y")


def safe_filename(msg_id: str) -> str:
    """Turn a Message-ID into a filesystem-safe filename."""
    name = (msg_id or "").strip().strip("<>")
    if not name:
        name = "no-id-%s@local" % uuid.uuid4().hex[:12]
    name = re.sub(r"[^A-Za-z0-9@._-]+", "_", name)
    return name[:120] + ".eml"


def cleanup_old(out_dir: Path, keep_days: int = 3) -> int:
    """Delete .eml files older than keep_days. Returns count removed."""
    cutoff = dt.datetime.now().timestamp() - keep_days * 86400
    removed = 0
    for p in out_dir.glob("*.eml"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def fetch_folder(conn: imaplib.IMAP4, folder: str, since: str,
                  out_dir: Path, limit: int, dry_run: bool) -> tuple[int, int]:
    """Fetch all messages in one folder since a date. Returns (exported, skipped)."""
    status, _ = conn.select(folder, readonly=True)
    if status != "OK":
        LOG.warning("Cannot select folder '%s' (status %s), skipping", folder, status)
        return (0, 0)
    status, data = conn.search(None, "SINCE", since)
    if status != "OK":
        LOG.warning("SEARCH failed in folder '%s': %s", folder, status)
        return (0, 0)
    uids = data[0].split()
    if limit:
        uids = uids[-limit:]
    LOG.info("Folder %s: %d message(s) since %s", folder, len(uids), since)

    exported, skipped = 0, 0
    for uid in uids:
        status, msg_data = conn.fetch(uid, "(RFC822)")
        if status != "OK" or not msg_data or msg_data[0] is None:
            LOG.warning("FETCH failed for uid %s in %s", uid.decode(), folder)
            skipped += 1
            continue
        raw = msg_data[0][1]
        if not isinstance(raw, bytes) or not raw.strip():
            LOG.warning("Empty message for uid %s in %s", uid.decode(), folder)
            skipped += 1
            continue
        if dry_run:
            LOG.info("dry-run: would export %s bytes from uid %s", len(raw), uid.decode())
            exported += 1
            continue
        msg_id = _extract_message_id(raw)
        path = out_dir / safe_filename(msg_id)
        if path.exists():
            skipped += 1  # same message already exported this cycle
            continue
        # Mail exports are private: create with 0600 rather than the umask.
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            skipped += 1
            continue
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        exported += 1
    return (exported, skipped)


def _extract_message_id(raw: bytes) -> str:
    m = re.search(rb"(?im)^Message-ID:\s*(<[^>]+>)", raw)
    if not m:
        m = re.search(rb"(?im)^Message-Id:\s*(<[^>]+>)", raw)
    if m:
        return m.group(1).decode("ascii", errors="replace")
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(description="Fetch recent mail over IMAP as .eml files")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.toml"))
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "export"))
    ap.add_argument("--hours-back", type=int, default=26)
    ap.add_argument("--limit", type=int, default=0, help="max messages per folder (0 = all)")
    ap.add_argument("--folders", default=None, help="comma-separated folder list (overrides config)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )

    cfg = load_config(Path(args.config))
    imap_cfg = cfg["imap"]
    folders = args.folders.split(",") if args.folders else list(imap_cfg.get("folders", ["INBOX"]))
    out_dir = Path(args.out)
    if not args.dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)
        removed = cleanup_old(out_dir)
        if removed:
            LOG.info("Housekeeping: removed %d .eml file(s) older than 3 days", removed)

    password = read_password(Path(imap_cfg["password_file"]))
    since = since_date(dt.datetime.now(dt.timezone.utc), args.hours_back)
    totals = {"exported": 0, "skipped": 0}
    try:
        conn = connect(cfg, password)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        LOG.error("IMAP connection/login failed: %s", exc)
        return 1
    try:
        for folder in folders:
            exported, skipped = fetch_folder(
                conn, folder, since, out_dir, args.limit, args.dry_run)
            totals["exported"] += exported
            totals["skipped"] += skipped
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass

    LOG.info("Done: %d exported, %d skipped. Output dir: %s",
             totals["exported"], totals["skipped"], out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
