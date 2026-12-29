# Outlook IndexedDB cache — decode notes & extraction tools

Everything here works against a **snapshot copy** of the Outlook IndexedDB
cache. By default the scripts expect it at
`outlook-snapshot/https_outlook.office.com_0.indexeddb.leveldb/` relative to
the working directory (never use the live cache under
`/mnt/c/.../Olk/EBWebView/`); override it with the `OUTLOOK_SNAPSHOT`
environment variable.

## The value format (reverse-engineered, verified byte-exact)

Each IndexedDB record value is:

```
[varint: per-record prefix (id/hash — irrelevant)] +
  ff 15 fe 00*12 ff 10          -> "clean" record, payload follows
  ff 11 02 [varint ulen] [snappy ops] -> compressed record; the snappy
                                        stream decompresses to the clean form
  ff 11 01 [4B] 00              -> 10-byte tombstone (delete marker)
```

The decompressed record payload is a tagged, field-name-oriented serialization
(marker scan; no full container parse needed):

| tag | meaning |
|-----|---------|
| `0x22` len name | field name (len = 1-byte length) |
| `0x22` varint bytes | narrow string, **cp1252** (not UTF-8) |
| `0x00 0x63` varint bytes | wide string, UTF-16LE |
| `0x6f` `o` | object open |
| `0x41` varint | array |
| `0x46`/`0x54` | bool false/true |
| `0x49` varint | int |
| `0x5f` `_` | null |
| `0x7b` varint | object close (field count — ignorable for marker scan) |

Key fields: `Sender`→`Mailbox`→`Name`/`EmailAddress`; `Subject`;
`DateTimeSent`/`DateTimeReceived` (ISO-8601, **local offsets** — compare
timezone-aware!); `InternetMessageId`; `ItemId`→`Id`/`ChangeKey`;
`ParentFolderId`→`Id`; `NormalizedBody`→`BodyContent`→`Value` (the body);
`HasAttachments`; tail `MetaData` (cross-check).

`MailFolder` records give `id`→`displayName`/`distinguishedFolderType`/
`mailboxInfo.mailboxSmtpAddress` — the folder-id → name/mailbox map.

Keys are `[5B store prefix][UTF-16LE item id][date suffix]` and are never
compressed, so item ids are always readable even in compressed values.

## Scripts

- `leveldb_read.py` — pure-Python SSTable + raw-snappy reader (no deps).
- `record_parse.py` — field parsing (marker scan), body extraction,
  HTML→text.
- `extract_archive.py` — **the importer**: extracts the configured
  mailbox's `Archives`/`Archive` folders from the cache (set `MAILBOX`,
  default `you@example.com`; DB path via `MAILSTORE_DB`), dedupes against the app DB
  (internet-message-id, else subject+sender+±5min tz-aware + body
  similarity), writes a full JSONL backup (`archive_backup.jsonl`, complete
  HTML bodies), inserts genuinely-new mail as `LOCAL/Archives` rows
  (`status='archived'` → searchable, invisible in dashboard/judge). Backup
  replacement is atomic and refuses to replace a non-empty backup with an empty
  extraction by default. The backup is private and ignored by git.
- `cleanup_tz_dups.py` — one-off fix pass for import-time duplicates (naive
  datetime comparison bug). Deletes a LOCAL copy only when a surviving copy has
  an equal or longer body and matching evidence; missing dates fail closed.
  Kept for the record.
- `backfill_bodies.py` — fills empty `body_text` of existing INBOX/Sent rows
  (IMAP gave no text part) from cache copies of the same message. Idempotent.
- `backfill_to_cc.py` — fills `messages.to_cc` (display recipients) from the
  cache; makes sent mail findable by recipient name. Idempotent.
- `test_ask_retrieval.py` — offline check of the ask retrieval pipeline
  (no LLM call): shows what `_fts_rows` retrieves + reply states per row.
- `census*.py`, `twin_match.py`, `decompress_test.py`, `bruteforce_decode.py`,
  `hexdump_*.py` etc. — the investigation scripts that pinned the format.

## Recovering more archived mail

A snapshot only contains items Outlook happened to cache before the copy was
taken; the rest were never rendered or were evicted. To recover more:

1. Open the Archives folder in the new Outlook and scroll through the items
   you want (this re-materializes them into the cache).
2. Close Outlook.
3. Re-copy the IndexedDB dir to the snapshot (leveldb + blob, like the
   original copy — include the `.log` WAL).
4. Re-run `python3 outlook_extract/extract_archive.py` — it imports only
   what is new.

Attachments (phase 2): `https_outlook.office.com_0.indexeddb.blob/` holds
them (mostly images); `has_attachments` per message is recorded in
`archive_backup.jsonl`.
