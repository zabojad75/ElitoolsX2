import json
import urllib.request
from pathlib import Path

GATEWAY = open("/proc/net/route").read()  # just to prove /proc readable


def pick(base):
    for b in (base,):
        try:
            with urllib.request.urlopen(b + "/v1/models", timeout=4):
                return b, True
        except Exception as e:
            print(f"  {base} -> {type(e).__name__}: {e}")
    return base, False


for label, url in [("judge tev1 :8082", "http://localhost:8082"),
                   ("translate gemma :8081", "http://localhost:8081")]:
    got = pick(url)
    print(label, "->", got[0], "reachable:", got[1])
