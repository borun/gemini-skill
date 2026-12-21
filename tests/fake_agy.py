#!/usr/bin/env python3
"""A stand-in for the Antigravity CLI (agy), for the offline tests. It answers like `agy --version`,
`agy models`, `agy usage` and `agy --print=... --output-format json`, and logs every call (arguments,
working folder and the parsed --settings) as one JSON line to $FAKE_AGY_LOG.

Markers in the prompt trigger the cases under test: AGY_QUOTA_HIT (the usage limit is hit mid-run),
AGY_OUTSIDE_READ (Gemini reached for a file it wasn't given, so headless agy stopped without an answer)
and AGY_SHELL (a blocked shell command, soft-denied; the answer still comes back).
Environment: FAKE_AGY_QUOTA sets the percent of quota left; FAKE_AGY_STATE and FAKE_AGY_DROP make each run
lower it; FAKE_AGY_INPUT sets a run's input tokens; FAKE_AGY_SIGNED_OUT makes `usage` fail.
"""

import json
import os
import re
import sys
import uuid

MODELS = """Fetching available models...
gemini-4-neon-high\tGemini Neon (High)
gemini-4-neon-xhigh\tGemini Neon (XHigh)
gemini-4-neon-medium\tGemini Neon (Medium)
gemini-4-neon-low\tGemini Neon (Low)
gemini-4-carbon-medium\tGemini Carbon (Medium)
gemini-4-carbon-high\tGemini Carbon (High)
gemini-4-carbon-low\tGemini Carbon (Low)
gemini-helium-high\tGemini Helium (High)
gemini-4-hydrogen-high\tGemini Hydrogen (High)
gemini-4-hydrogen-medium\tGemini Hydrogen (Medium)
gemini-4-hydrogen-low\tGemini Hydrogen (Low)
gemini-pro-orchestrator\tOrchestrator (Carbon)
claude-opus-5-5-high\tClaude Opus 5.5 (High)
"""


def value(args, flag):
    return args[args.index(flag) + 1] if flag in args else None


def quota():
    """(5-hour, weekly) percent left. With FAKE_AGY_STATE, kept in that file and lowered by each run:
    FAKE_AGY_DROP points from the 5-hour window, half that from the weekly one."""
    start = float(os.environ.get("FAKE_AGY_QUOTA", "100"))
    path = os.environ.get("FAKE_AGY_STATE")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return tuple(json.load(f))
    return start, start


def save_quota(five_hour, weekly):
    with open(os.environ["FAKE_AGY_STATE"], "w", encoding="utf-8") as f:
        json.dump([max(0.0, five_hour), max(0.0, weekly)], f)


def spend_quota():
    """Lower the quota by FAKE_AGY_DROP. With FAKE_AGY_LAG, the drop shows only from the second
    `usage` call after the run, as when Google reports use a little late."""
    path = os.environ.get("FAKE_AGY_STATE")
    if not path:
        return
    drop = float(os.environ.get("FAKE_AGY_DROP", "0"))
    if os.environ.get("FAKE_AGY_LAG"):
        with open(path + ".pending", "w", encoding="utf-8") as f:
            json.dump([drop, drop / 2, 1], f)
        if not os.path.exists(path):
            save_quota(*quota())
        return
    five_hour, weekly = quota()
    save_quota(five_hour - drop, weekly - drop / 2)


def settle_pending():
    path = os.environ.get("FAKE_AGY_STATE")
    if not path or not os.path.exists(path + ".pending"):
        return
    with open(path + ".pending", encoding="utf-8") as f:
        drop_five, drop_week, reads_left = json.load(f)
    if reads_left > 0:
        with open(path + ".pending", "w", encoding="utf-8") as f:
            json.dump([drop_five, drop_week, reads_left - 1], f)
        return
    os.remove(path + ".pending")
    five_hour, weekly = quota()
    save_quota(five_hour - drop_five, weekly - drop_week)


def main():
    args = sys.argv[1:]
    entry = {"args": args, "cwd": os.getcwd()}
    raw = value(args, "--settings")
    if raw is not None:
        entry["settings"] = json.loads(raw if raw.lstrip().startswith("{") else open(raw, encoding="utf-8").read())
    if os.environ.get("FAKE_AGY_LOG"):
        with open(os.environ["FAKE_AGY_LOG"], "a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")

    if args == ["--version"]:
        print("1.5.30")
        return
    if args[:1] == ["models"]:
        sys.stdout.write(MODELS)
        return
    if args[:1] == ["usage"]:
        if os.environ.get("FAKE_AGY_SIGNED_OUT"):
            print("Error: not signed in. Run `agy login` first.", file=sys.stderr)
            sys.exit(1)
        settle_pending()
        five_hour, weekly = quota()
        print(f"Gemini Models\tWeekly Limit Remaining\t{weekly:g}%\t2026-12-28T07:29:14Z")
        print(f"Gemini Models\tFive Hour Limit Remaining\t{five_hour:g}%\t2026-12-21T12:29:14Z")
        print("Claude and GPT models\tWeekly Limit Remaining\t100%\t")
        return

    prompt = next((a.split("=", 1)[1] for a in args if a.startswith("--print=")), "")
    pointer = re.match(r"Your full instructions are in (.+?)\. Read that file", prompt)
    if pointer:   # the question was passed in a file (long questions; every question on Windows)
        with open(pointer.group(1), encoding="utf-8") as request:
            prompt = request.read()
    model = value(args, "--model") or "default"
    spend_quota()
    cid = value(args, "--conversation") or str(uuid.uuid4())
    if "AGY_QUOTA_HIT" in prompt:
        print("Error: RESOURCE_EXHAUSTED: Gemini usage limit reached for this period.", file=sys.stderr)
        sys.exit(1)
    answer = f"agy answer from {model}"
    if "AGY_OUTSIDE_READ" in prompt:
        print('jetski: no output produced — a tool required the "read_file" permission that headless mode '
              "cannot prompt for, so it was auto-denied.", file=sys.stderr)
        answer = ""
    if "AGY_SHELL" in prompt:
        print("Permission denied for unsandboxed(ls -la). Matches user-configured deny rule.", file=sys.stderr)
    if "AGY_NOTICE" in prompt:
        print("A new version of agy is available: 1.6.2. Run `agy update`.")
    print(json.dumps({
        "conversation_id": cid, "status": "SUCCESS", "response": answer, "duration_seconds": 2.5, "num_turns": 1,
        "usage": {"input_tokens": int(os.environ.get("FAKE_AGY_INPUT", "1200")), "output_tokens": 80,
                  "thinking_tokens": 40, "cache_read_tokens": 0},
    }))


if __name__ == "__main__":
    main()
