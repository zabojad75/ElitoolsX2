#!/usr/bin/env python3
"""Manual smoke test for the dashboard translation pipeline.

Calls server.translate_message directly so it exercises the same path as the
UI: cache lookup, heuristic source detection, gateway/NPU call, marker parsing.
This is intentionally not an automated test: it needs a real message and model
backend. Run it explicitly:

    python3 test_translate.py [msg_id] [lang ...]
    python3 test_translate.py 750 en pl
"""
import sys


def main(argv=None):
    from server import translate_message

    argv = sys.argv[1:] if argv is None else list(argv)
    msg_id = int(argv[0]) if argv else 750
    targets = argv[1:] or ["en", "pl"]
    failures = 0
    for lang in targets:
        print(f"--- {msg_id} -> {lang} ---")
        try:
            result = translate_message(msg_id, lang)
        except Exception as exc:  # noqa: BLE001
            print("ERROR:", exc)
            failures += 1
            continue
        if result is None:
            print("message not found")
            failures += 1
            continue
        if "error" in result:
            print("ERROR:", result["error"])
            failures += 1
            continue
        print("source:", result.get("source_lang", "?"),
              "| cached:", result.get("cached"),
              "| already:", result.get("already", False))
        print("subject:", result["subject"])
        body = (result["body"] or "").strip()
        print("body:", body[:500], "…" if len(body) > 500 else "")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
