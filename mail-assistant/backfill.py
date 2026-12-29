#!/usr/bin/env python3
"""Deprecated compatibility entry point for the old body backfill.

The original script fetched by sequence number from INBOX while selecting rows
from every folder, which could overwrite a body with a different email. It is
now an alias for the corrected per-folder UID backfill in backfill2.py.
"""
import sys

from backfill2 import main

if __name__ == "__main__":
    sys.exit(main())
