#!/usr/bin/env python3
"""muse_quality.py — programmatic quality bench for Muse-Glimmer-1.5-30B.

Suites (all scored automatically, raw outputs kept for inspection):
  math    — 8 word problems with known answers (GSM8K/AIME-style), xhigh effort
  coding  — 6 MBPP-style tasks; generated Python is EXECUTED against tests
  ifeval  — 6 verifiable instruction-following constraints
  json    — 5 tool-use prompts; validates function name + arguments
  effort  — 3 math problems at low vs xhigh reasoning effort

Sampling follows the model card: math at default (xhigh) effort with
temp 1.0 / top_p 0.95 / top_k 64; coding/ifeval/json at low effort, greedy.

Usage:
    python3 scripts/muse_quality.py --lane gpu --quant 3.1bpw --suite all
    python3 scripts/muse_quality.py --lane gpu --quant 3.1bpw --suite effort

Output: benchmarks/muse_quality_<date>.jsonl
"""
import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from muse_lib import (OUT, ask, answer_text, message_of, start_server, stop_server,
                      timings_of, QUANTS)

DATE = time.strftime("%Y-%m-%d")

# ---------------------------------------------------------------- problems
MATH = [
    ("bakery", "A bakery sells croissants for $2.40 each and loaves of bread for $5.10 each. "
               "On Saturday they sold 37 croissants and 22 loaves. On Sunday they sold 41 "
               "croissants and 19 loaves. How much more revenue did Saturday bring in than "
               "Sunday? Give the final answer in dollars.", 5.70),
    ("train", "A train travels 240 km in 3 hours, then 180 km in 2 hours. What is its average "
              "speed for the whole journey, in km/h?", 84),
    ("pencils", "Sara has 3 boxes with 24 pencils each. She gives 17 pencils to her brother "
                "and then buys 2 more boxes of 24 pencils. How many pencils does she have now?", 103),
    ("rectangle", "A rectangle's length is 4 cm more than its width. If the width is 7 cm, "
                  "what is the area of the rectangle in square centimeters?", 77),
    ("widgets", "If 5 machines take 5 minutes to make 5 widgets, how long would 100 machines "
                "take to make 100 widgets, in minutes?", 5),
    ("apples", "A shop sells apples at $0.75 each. Maria buys 8 apples and pays with a $10 "
               "bill. How much change does she get, in dollars?", 4.00),
    ("divisible", "Find the number of positive integers n <= 1000 such that n^2 + 3n + 2 is "
                  "divisible by 6. Give the final count.", 667),
    ("coinflip", "A fair coin is flipped 10 times. What is the probability of getting exactly "
                 "6 heads? Give the answer as a fraction in lowest terms (e.g. 3/8).", "105/512"),
]

CODING = [
    ("common_elements",
     "Write a Python function `common_elements(a, b)` that takes two lists and returns a "
     "sorted list of the elements present in both (no duplicates).",
     "assert common_elements([3,4,5,6],[5,7,4,10]) == [4,5]\n"
     "assert common_elements([1,2,2,3],[2,2,4]) == [2]\n"
     "assert common_elements([], [1]) == []"),
    ("is_prime",
     "Write a Python function `is_prime(n)` that returns True if n is a prime number, False "
     "otherwise. Handle n < 2 correctly.",
     "assert is_prime(2) == True\nassert is_prime(7) == True\nassert is_prime(9) == False\n"
     "assert is_prime(1) == False\nassert is_prime(27) == False\nassert is_prime(97) == True"),
    ("reverse_words",
     "Write a Python function `reverse_words(s)` that reverses the order of the words in a "
     "sentence. Words are separated by single spaces.",
     "assert reverse_words('hello world') == 'world hello'\n"
     "assert reverse_words('the sky is blue') == 'blue is sky the'"),
    ("count_vowels",
     "Write a Python function `count_vowels(s)` that counts the vowels (a, e, i, o, u, "
     "case-insensitive) in a string.",
     "assert count_vowels('Hello World') == 3\nassert count_vowels('rhythm') == 0\n"
     "assert count_vowels('AEiou') == 5"),
    ("max_subarray",
     "Write a Python function `max_subarray_sum(nums)` that returns the maximum sum of any "
     "contiguous non-empty subarray (Kadane's algorithm).",
     "assert max_subarray_sum([-2,1,-3,4,-1,2,1,-5,4]) == 6\n"
     "assert max_subarray_sum([1]) == 1\nassert max_subarray_sum([-3,-1,-2]) == -1"),
    ("merge_sorted",
     "Write a Python function `merge_sorted(a, b)` that merges two sorted lists into one "
     "sorted list.",
     "assert merge_sorted([1,3,5],[2,4,6]) == [1,2,3,4,5,6]\n"
     "assert merge_sorted([],[1,2]) == [1,2]\nassert merge_sorted([1,1],[1]) == [1,1,1]"),
]

IFEVAL = [
    ("three_sentences", "Write exactly three sentences about the ocean. Do not use the word "
                        "'water' anywhere.",
     lambda t: len([s for s in re.split(r"[.!?]+", t) if s.strip()]) == 3
     and "water" not in t.lower()),
    ("numbered_list", "List 5 benefits of regular exercise. Use a numbered list (1. 2. 3. ...), "
                      "and include the word 'energy' at least once.",
     lambda t: len(re.findall(r"^\s*\d+[.)]", t, re.M)) == 5 and "energy" in t.lower()),
    ("word_range", "Explain what recursion is in programming in 40 to 60 words.",
     lambda t: 40 <= len(t.split()) <= 60),
    ("all_caps", "Answer the following question using only capital letters: "
                 "What is the capital of France?",
     lambda t: "PARIS" in t.upper() and t == t.upper() and any(c.isalpha() for c in t)),
    ("no_letter_e", "Without using the letter 'e' (or 'E'), describe what a dog is in one "
                    "sentence.",
     lambda t: "e" not in t.lower() and len([s for s in re.split(r"[.!?]+", t) if s.strip()]) == 1),
    ("colors_csv", "Name the 3 primary colors, separated by commas, and end your answer with "
                   "a period. Nothing else.",
     lambda t: all(c in t.lower() for c in ("red", "blue", "yellow"))
     and t.strip().endswith(".") and t.count(",") >= 2),
]

JSON_TOOLS = """
You have access to these tools (JSON schemas):

{"name": "get_weather", "parameters": {"location": "string", "unit": "celsius|fahrenheit"}}
{"name": "book_flight", "parameters": {"origin": "string", "destination": "string", "date": "YYYY-MM-DD", "passengers": "integer"}}
{"name": "calculate", "parameters": {"expression": "string"}}
{"name": "search_web", "parameters": {"query": "string"}}
{"name": "send_email", "parameters": {"to": "string", "subject": "string", "body": "string"}}

To call a tool, output ONLY a JSON object: {"name": <tool name>, "arguments": {...}}.
"""

JSON_TASKS = [
    ("weather", JSON_TOOLS + "\nUser: What's the weather like in Tokyo? Give me celsius.",
     "get_weather", {"location": ["tokyo"], "unit": ["celsius"]}),
    ("flight", JSON_TOOLS + "\nUser: Book a flight from Paris to New York on 2026-03-15 for 2 passengers.",
     "book_flight", {"origin": ["paris"], "destination": ["new york", "nyc"],
                     "date": ["2026-03-15"], "passengers": [2, "2"]}),
    ("search", JSON_TOOLS + "\nUser: Search the web for 'Snapdragon X2 Elite benchmark results'.",
     "search_web", {"query": ["snapdragon x2 elite benchmark"]}),
    ("calc", JSON_TOOLS + "\nUser: Calculate (15 * 7) + 42.",
     "calculate", {"expression": ["15*7+42", "(15 * 7) + 42", "15 * 7 + 42", "105+42"]}),
    ("email", JSON_TOOLS + "\nUser: Send an email to alice@example.com with subject 'Project update' "
                           "saying the report is attached.",
     "send_email", {"to": ["alice@example.com"], "subject": ["project update"],
                    "body": ["report", "attached"]}),
]

EFFORT_PROBLEMS = ["bakery", "divisible", "coinflip"]

# ---------------------------------------------------------------- scoring
def clean_latex(text):
    """Strip LaTeX command names (keep their numeric args), math delimiters,
    and markdown bold so plain number extraction sees the real values."""
    t = re.sub(r"\\{1,2}[a-zA-Z]+", " ", text)      # \dfrac \boxed \times ...
    t = t.replace("$", " ").replace("**", " ")
    t = t.replace("{", " ").replace("}", " ")
    return t.replace("\\", " ")


def extract_number(text):
    """Final numeric answer: prefer explicit markers, else the LAST number in
    the LaTeX-cleaned text (final answers come last; intermediates earlier)."""
    for p in (r"\\{1,2}boxed\{\\?\$?\s*([0-9][0-9,]*\.?[0-9]*)",
              r"####\s*\$?\s*([0-9][0-9,]*\.?[0-9]*)",
              r"final answer[:\s]*\$?\s*\*?\*?([0-9][0-9,]*\.?[0-9]*)",
              r"answer is[:\s]*\$?\s*\*?\*?([0-9][0-9,]*\.?[0-9]*)"):
        m = re.findall(p, text, re.I)
        if m:
            return m[-1]
    nums = re.findall(r"([0-9][0-9,]*\.?[0-9]*)", clean_latex(text))
    return nums[-1] if nums else None


def math_correct(expected, text):
    if isinstance(expected, str) and "/" in expected:  # fraction answer
        m = re.findall(r"(\d+)\s*/\s*(\d+)", text)
        if not m:
            m = re.findall(r"\\{1,2}d?frac\{(\d+)\}\{(\d+)\}", text)
        if not m:
            return False, None
        a, b = int(m[-1][0]), int(m[-1][1])
        ea, eb = expected.split("/")
        return (a * int(eb) == int(ea) * b), f"{a}/{b}"
    got = extract_number(text)
    if got is None:
        return False, None
    try:
        val = float(got.replace(",", ""))
        return abs(val - float(expected)) < 0.01, got
    except ValueError:
        return False, got


def extract_code(text):
    m = re.search(r"```(?:python)?\s*\n(.*?)```", text, re.S)
    return m.group(1) if m else text


def run_code_tests(code, tests):
    """Execute generated code + tests in a subprocess. Returns (passed, detail)."""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "sol.py"
        p.write_text(code + "\n\n" + tests + "\nprint('ALL_TESTS_PASSED')\n")
        try:
            r = subprocess.run([sys.executable, str(p)], capture_output=True,
                               text=True, timeout=30, cwd=td)
        except subprocess.TimeoutExpired:
            return False, "timeout"
        ok = "ALL_TESTS_PASSED" in r.stdout
        detail = (r.stdout + r.stderr).strip()[-400:]
        return ok, detail


def extract_json(text):
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch in "{[":
            try:
                obj, _ = dec.raw_decode(text[i:])
                return obj
            except Exception:
                continue
    return None


def json_task_score(task, text):
    tid, _, func, arg_expect = task
    obj = extract_json(text)
    if not isinstance(obj, dict):
        return {"valid_json": False, "correct_function": False, "args_score": 0.0}
    name = obj.get("name") or obj.get("function") or ""
    args = obj.get("arguments") or obj.get("parameters") or {}
    correct_fn = name == func
    if not isinstance(args, dict):
        args = {}
    total, hit = 0, 0
    details = {}
    for key, accepted in arg_expect.items():
        total += 1
        val = args.get(key)
        val_s = str(val).lower() if val is not None else ""
        ok = any(str(a).lower() in val_s or val_s in str(a).lower() for a in accepted)
        if ok:
            hit += 1
        details[key] = {"got": val, "ok": ok}
    return {"valid_json": True, "correct_function": correct_fn,
            "args_score": hit / total if total else 0.0, "arg_details": details,
            "name_got": name}

# ---------------------------------------------------------------- runner
def run_suite(port, suite, quant, rows, effort=None):
    if suite == "math":
        for pid, prompt, expected in MATH:
            payload, wall = ask(port, prompt, max_tokens=2048, temperature=1.0,
                                seed=42, timeout=3600)
            text = answer_text(payload)
            ok, got = math_correct(expected, text)
            t = timings_of(payload)
            msg = message_of(payload)
            rows.append({"suite": "math", "id": pid, "quant": quant,
                         "effort": effort or "default", "correct": ok,
                         "expected": expected, "got": got, "wall_s": wall,
                         "completion_n": t["completion_n"], "tg_tps": t["tg"],
                         "output_tail": text[-600:],
                         "content": msg.get("content") or "",
                         "reasoning_tail": (msg.get("reasoning_content") or "")[-800:]})
            print(f"  math/{pid:10s} correct={ok} got={got} "
                  f"n={t['completion_n']} wall={wall}s", flush=True)
    elif suite == "coding":
        for pid, prompt, tests in CODING:
            full = (prompt + "\n\nRespond with a single Python code block containing the "
                    "function only (plus imports if needed). No explanation.")
            payload, wall = ask(port, full, max_tokens=1024, temperature=0.0)
            text = answer_text(payload)
            code = extract_code(text)
            ok, detail = run_code_tests(code, tests)
            t = timings_of(payload)
            rows.append({"suite": "coding", "id": pid, "quant": quant,
                         "effort": effort or "low", "passed": ok, "wall_s": wall,
                         "completion_n": t["completion_n"], "tg_tps": t["tg"],
                         "test_detail": detail, "code": code[:800]})
            print(f"  coding/{pid:15s} passed={ok} n={t['completion_n']} wall={wall}s",
                  flush=True)
    elif suite == "ifeval":
        for pid, prompt, check in IFEVAL:
            payload, wall = ask(port, prompt, max_tokens=512, temperature=0.0)
            text = answer_text(payload)
            try:
                ok = bool(check(text))
            except Exception:
                ok = False
            t = timings_of(payload)
            rows.append({"suite": "ifeval", "id": pid, "quant": quant,
                         "effort": effort or "low", "passed": ok, "wall_s": wall,
                         "completion_n": t["completion_n"],
                         "output": text[:500]})
            print(f"  ifeval/{pid:15s} passed={ok} wall={wall}s", flush=True)
    elif suite == "json":
        for task in JSON_TASKS:
            tid = task[0]
            payload, wall = ask(port, task[1], max_tokens=512, temperature=0.0)
            text = answer_text(payload)
            score = json_task_score(task, text)
            t = timings_of(payload)
            rows.append({"suite": "json", "id": tid, "quant": quant,
                         "effort": effort or "low", "wall_s": wall,
                         "completion_n": t["completion_n"], **score,
                         "output": text[:400]})
            print(f"  json/{tid:8s} fn={score['correct_function']} "
                  f"args={score['args_score']:.2f} wall={wall}s", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lane", choices=["gpu", "cpu"], default="gpu")
    ap.add_argument("--quant", choices=list(QUANTS), required=True)
    ap.add_argument("--suite", default="all",
                    choices=["all", "core", "math", "coding", "ifeval", "json", "effort"])
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    out_path = OUT / f"muse_quality_{DATE}.jsonl"
    rows = []

    def flush():
        with open(out_path, "a") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
        rows.clear()

    suites = (["math", "coding", "ifeval", "json"] if args.suite == "all" else ["math", "coding", "json"] if args.suite == "core"
              else [args.suite])

    if "effort" in suites or args.suite == "effort":
        # effort comparison: same 3 math problems at low vs default(xhigh)
        for effort in ("low", None):
            tag = effort or "xhigh(default)"
            print(f"\n=== effort suite @ {tag} ===", flush=True)
            proc, _, port = start_server(args.lane, args.quant,
                                         reasoning_effort=effort,
                                         log_name=f"muse_q_{args.quant}_{tag}.log")
            try:
                ask(port, "Say OK.", max_tokens=8)  # warm-up
                for pid, prompt, expected in MATH:
                    if pid not in EFFORT_PROBLEMS:
                        continue
                    payload, wall = ask(port, prompt, max_tokens=2048,
                                        temperature=1.0, seed=42, timeout=3600)
                    text = answer_text(payload)
                    ok, got = math_correct(expected, text)
                    t = timings_of(payload)
                    msg = message_of(payload)
                    rows.append({"suite": "effort", "id": pid, "quant": args.quant,
                                 "effort": tag, "correct": ok, "got": got,
                                 "wall_s": wall, "completion_n": t["completion_n"],
                                 "tg_tps": t["tg"],
                                 "content": msg.get("content") or "",
                                 "reasoning_tail": (msg.get("reasoning_content") or "")[-800:]})
                    print(f"  effort/{pid:10s} @{tag:14s} correct={ok} "
                          f"n={t['completion_n']} wall={wall}s", flush=True)
            finally:
                proc.kill()
                stop_server(port)
            flush()
        suites = [s for s in suites if s != "effort"]

    # main suites: math at default effort, the rest at low
    for suite in suites:
        effort = None if suite == "math" else "low"
        print(f"\n=== suite {suite} (effort={effort or 'default'}) ===", flush=True)
        proc, _, port = start_server(args.lane, args.quant, reasoning_effort=effort,
                                     log_name=f"muse_q_{args.quant}_{suite}.log")
        try:
            ask(port, "Say OK.", max_tokens=8)  # warm-up
            run_suite(port, suite, args.quant, rows, effort=effort)
        finally:
            proc.kill()
            stop_server(port)
        flush()

    print(f"\nresults -> {out_path}")


if __name__ == "__main__":
    main()
