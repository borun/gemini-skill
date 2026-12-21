#!/usr/bin/env python3
"""Self-maintaining command-line client for Gemini: through the Antigravity CLI (agy) on the quota of a
Google AI plan, or through the Gemini API (Interactions API) with an API key.

  gemini.py ask    "question" [-f FILE ...] [-m MODEL[-EFFORT]] [-s SYSTEM] [-t LEVEL] [-c ID] [--yes]
                   [--via auto|agy|api] [--repo DIR]
                   [--max-output N] [--background | --no-background] [--continue-incomplete]
  gemini.py fetch  INTERACTION_ID        (the result of a run whose connection dropped)
  gemini.py resume INTERACTION_ID [--max-output N] [--yes]   (an answer cut off at the output cap)
  gemini.py image  "prompt"   [-o OUT] [-i IMAGE ...] [-m MODEL] [--aspect R] [--size S] [--yes]
  gemini.py check  [MODEL[-EFFORT]] [--image] [--probe] [--refresh]
  gemini.py models [--all] [--refresh]
  gemini.py doctor
  gemini.py catalog

Routes: `ask` goes through agy when it is installed (--via auto, the default), and
through the API otherwise; --via agy or --via api picks one. Images always use the
API. On the agy route every run is read-only: a per-run settings override denies
file writes, shell commands, the web and MCP tools, and lets Gemini read only the
files the request names (with --repo, one folder too, minus secret-looking files).
This script runs the official agy unmodified and never reads its login.

Model aliases (neon, carbon, flash, nb, ...) are resolved against Google's live
model list for your key (or agy's model list), newest stable version first, so new
releases need no edits. The API is the judge of effort levels: what it accepts or rejects is
remembered. Prices are not published by the API, so they live in catalog.json:
the copy bundled with the skill, or a user copy in the config directory,
whichever was checked more recently.

API key lookup order: $GEMINI_API_KEY, $GOOGLE_API_KEY, then the system keychain
(macOS Keychain or Linux Secret Service) item with service name "gemini-api-key".

Settings: ~/.config/gemini-skill/config.json, e.g. {"default_model": "neon-high", "max_cost": 1, "via": "auto"},
or the environment variables GEMINI_DEFAULT_MODEL, GEMINI_DEFAULT_IMAGE_MODEL,
GEMINI_MAX_COST and GEMINI_VIA, which take precedence. GEMINI_AGY (or "agy_path")
names the agy executable if it isn't on PATH. (max_input_cost / GEMINI_MAX_INPUT_COST,
from 1.0, are still read.)
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import difflib
import fnmatch
import http.client
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

__version__ = "1.2.0"

API_BASE = os.environ.get(
    "GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta"
).rstrip("/")
API_REVISION = os.environ.get("GEMINI_API_REVISION", "2026-05-20")
KEYCHAIN_SERVICE = "gemini-api-key"
SKILL_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "gemini-skill"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "gemini-skill"
CONFIG_PATH = Path(os.environ.get("GEMINI_CONFIG") or CONFIG_DIR / "config.json")
BUNDLED_CATALOG = SKILL_DIR / "catalog.json"
USER_CATALOG = CONFIG_DIR / "catalog.json"
STATE_PATH = Path(os.environ.get("GEMINI_STATE") or CACHE_DIR / "state.json")
MODEL_LIST_TTL = 24 * 3600
PRICE_STALE_DAYS = 30
MAX_INPUT_TOKENS_UNPRICED = 150_000
SYNC_OUTPUT_CAP = 65_536        # default max_output_tokens, thinking included (catalog output_cap may be lower)
LONG_DECODE_CAP = 1_048_576     # the most max_output_tokens may be, minus the input, in background mode
COUNT_TOKENS_ABOVE = 20_000     # estimates above this are replaced by the API's exact count
BACKGROUND_INPUT_TOKENS = 8_000  # from this size, or at high/xhigh effort, requests run in the background
LARGE_INPUT_WARN = 100_000
POLL_FIRST = float(os.environ.get("GEMINI_POLL_SECONDS", "2"))
POLL_MAX = 10.0
TRANSIENT_RETRIES = 5
RUNNING = ("in_progress", "queued")
# What a request tends to spend on thinking plus the answer, by effort: (fixed part, share of the input).
# Calibrated on real runs: ~160k input tokens at high used the whole 65,536-token cap; tiny prompts at
# high used tens to hundreds of tokens.
OUTPUT_GUESS = {
    "minimal": (100, 0.0), "low": (300, 0.02), "medium": (800, 0.1), "high": (1_500, 0.4), "xhigh": (3_000, 0.6),
}
MAX_TEXT_FILE_BYTES = 2_000_000
BASE_EFFORT_LEVELS = ["minimal", "low", "medium", "high", "xhigh"]


def _load_config() -> dict:
    try:
        data = json.loads(CONFIG_PATH.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        print(f"[gemini] ignoring {CONFIG_PATH}: {err}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


CONFIG = _load_config()


def _setting(env: str, key: str, default):
    return os.environ.get(env) or CONFIG.get(key) or default


DEFAULT_TEXT_MODEL = str(_setting("GEMINI_DEFAULT_MODEL", "default_model", "hydrogen"))
DEFAULT_IMAGE_MODEL = str(_setting("GEMINI_DEFAULT_IMAGE_MODEL", "default_image_model", "nb"))
VIA = str(_setting("GEMINI_VIA", "via", "auto")).lower()


def _max_cost() -> float:
    """The cost guard, in USD per request. max_input_cost / GEMINI_MAX_INPUT_COST are the 1.0 names."""
    for env, key in (("GEMINI_MAX_COST", "max_cost"), ("GEMINI_MAX_INPUT_COST", "max_input_cost")):
        value = os.environ.get(env) or CONFIG.get(key)
        if value in (None, ""):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            print(f"[gemini] ignoring {env} / {key}={value!r}: not a number", file=sys.stderr)
    return 0.50


MAX_COST = _max_cost()


def _number(env: str, key: str, default: float | None) -> float | None:
    """A numeric setting, where 0 is a real value."""
    value = os.environ.get(env)
    if value in (None, ""):
        value = CONFIG.get(key)
    if value in (None, ""):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        print(f"[gemini] ignoring {env} / {key}={value!r}: not a number", file=sys.stderr)
        return default


# Usage safeguards. API: MAX_COST per request, and an optional monthly budget for the spend this script
# tallies. agy: the most of a quota window one request may use, and when to warn that a window runs low.
# CONFIRM "always" makes every request wait for the user's OK (--yes); "over-limit" only those over a limit.
MONTHLY_BUDGET = _number("GEMINI_MONTHLY_BUDGET", "monthly_budget", None)
BUDGET_WARN_SHARE = 0.8
MAX_QUOTA = _number("GEMINI_MAX_QUOTA", "max_quota", 5.0)
QUOTA_WARN = _number("GEMINI_QUOTA_WARN", "quota_warn", 20.0)
CONFIRM = str(_setting("GEMINI_CONFIRM", "confirm", "over-limit")).lower()
if CONFIRM not in ("over-limit", "always"):
    print(f'[gemini] ignoring confirm={CONFIRM!r}: use "over-limit" or "always"', file=sys.stderr)
    CONFIRM = "over-limit"

_V = r"(\d+(?:\.\d+)*)"
# Alias -> pattern over live model IDs. Only exact matches count, so previews,
# TTS, live and image variants never sneak in. The highest version wins.
FAMILIES = {
    "text": {
        "carbon": rf"gemini-{_V}-carbon",
        "neon": rf"gemini-{_V}-neon",
        "argon": rf"gemini-{_V}-argon",
        "hydrogen": rf"gemini-{_V}-hydrogen",
        "flash": rf"gemini-{_V}-flash",
        "lite": rf"gemini-{_V}-flash-lite",
    },
    "image": {
        "nb": rf"gemini-nano-banana-{_V}",
        "pro": rf"gemini-{_V}-pro-image",
        "flash": rf"gemini-{_V}-flash-image",
        "lite": rf"gemini-{_V}-flash-lite-image",
    },
}
# Used only when the live list can't be fetched and nothing is cached.
FALLBACK = {
    "text": {
        "carbon": "gemini-4-carbon",
        "neon": "gemini-4-neon",
        "argon": "gemini-4-argon",
        "hydrogen": "gemini-4-hydrogen",
        "flash": "gemini-3.8-flash",
        "lite": "gemini-3.5-flash-lite",
    },
    "image": {
        "nb": "gemini-nano-banana-2.1",
        "pro": "gemini-3-pro-image",
        "flash": "gemini-3.1-flash-image",
        "lite": "gemini-3.1-flash-lite-image",
    },
}
IMAGE_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
TODAY = dt.date.today()


# ---------------------------------------------------------------- utilities

def die(message: str) -> None:
    print(f"gemini: {message}", file=sys.stderr)
    sys.exit(1)


def note(message: str) -> None:
    print(f"[gemini] {message}", file=sys.stderr)


def today() -> str:
    return TODAY.isoformat()


def days_since(iso: str | None) -> int | None:
    try:
        return (TODAY - dt.date.fromisoformat(str(iso))).days
    except ValueError:
        return None


def version_key(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as err:
        note(f"could not read {path}: {err}")
        return default


def money(value: float) -> str:
    if value < 0.0001:
        return "<$0.0001"
    return f"${value:.4f}" if value < 0.01 else f"${value:.2f}"


def load_catalog() -> tuple[dict, Path | None]:
    """The most recently checked of the user's catalog and the bundled one (the user's wins a tie)."""
    override = os.environ.get("GEMINI_CATALOG")
    candidates = [Path(override)] if override else [USER_CATALOG, BUNDLED_CATALOG]
    best: dict = {}
    best_path = None
    for path in candidates:
        data = load_json(path, {})
        if not isinstance(data, dict) or not data.get("models"):
            continue
        if best_path is None or str(data.get("verified_on", "")) > str(best.get("verified_on", "")):
            best, best_path = data, path
    return best, best_path


def short_path(path: Path | None) -> str:
    if path is None:
        return "(none)"
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text.startswith(home + os.sep) else text


class Store:
    """catalog.json (curated, prices) plus a state file (learned, cached)."""

    def __init__(self) -> None:
        self.catalog, self.catalog_path = load_catalog()
        if not self.catalog:
            note("no catalog.json found; prices and documented effort levels are unknown")
        self.state = load_json(STATE_PATH, {})
        self.dirty = False

    def model_entry(self, model_id: str) -> dict:
        return (self.catalog.get("models") or {}).get(model_id) or {}

    def effort_levels(self) -> list[str]:
        return list(dict.fromkeys(BASE_EFFORT_LEVELS + list(self.catalog.get("effort_levels") or [])))

    def save(self) -> None:
        if not self.dirty:
            return
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, indent=1, sort_keys=True))
            tmp.replace(STATE_PATH)
            self.dirty = False
        except OSError as err:
            note(f"could not save {STATE_PATH}: {err}")


# ---------------------------------------------------------------- API access

class ApiError(Exception):
    def __init__(self, status: int | None, message: str, transient: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.transient = transient       # the connection failed; trying again may work
        self.interaction_id: str | None = None

    def __str__(self) -> str:
        text = f"API error {self.status}: {self.message}" if self.status else self.message
        if self.interaction_id:
            text += (f"\n  The interaction ({self.interaction_id}) carries on at Google: get its result with "
                     f"`gemini.py fetch {self.interaction_id}` instead of sending the request again.")
        if self.status in (403, 429):
            text += (
                "\n  Hint: some models (Neon, Carbon, Argon and the image models) need a billing-enabled key;"
                " free-tier keys can use Hydrogen and Flash. A 429 can also be a rate limit."
            )
        return text


KEY_SETUP = {
    "darwin": 'security add-generic-password -a "$USER" -s gemini-api-key -w',
    "linux": 'secret-tool store --label="Gemini API key" service gemini-api-key',
}


def find_api_key() -> tuple[str, str]:
    """(key, where it came from). The key is '' if none was found."""
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        value = os.environ.get(var, "").strip()
        if value:
            return value, f"${var}"
    lookups = []
    if os.environ.get("GEMINI_USE_KEYCHAIN", "1") == "0":
        pass  # keychain lookup disabled (used by the tests)
    elif sys.platform == "darwin":
        lookups.append(("macOS Keychain", ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"]))
    elif sys.platform.startswith("linux"):
        lookups.append(("Secret Service (secret-tool)", ["secret-tool", "lookup", "service", KEYCHAIN_SERVICE]))
    for label, command in lookups:
        try:
            found = subprocess.run(command, capture_output=True, text=True, timeout=60)
            if found.returncode == 0 and found.stdout.strip():
                return found.stdout.strip(), label
        except (OSError, subprocess.TimeoutExpired):
            pass
    return "", ""


def api_key() -> str:
    key, _ = find_api_key()
    if key:
        return key
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    store_hint = f", or store it in the system keychain:\n  {KEY_SETUP[platform]}" if platform in KEY_SETUP else ""
    die(f"no API key found. Set the GEMINI_API_KEY environment variable{store_hint}")
    return ""


def api_request(method: str, path: str, body: dict | None = None, timeout: float = 60) -> dict:
    headers = {"x-goog-api-key": api_key(), "Api-Revision": API_REVISION}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(f"{API_BASE}{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                detail = parsed["error"].get("message") or detail
        except ValueError:
            pass
        raise ApiError(err.code, detail[:3000]) from None
    except urllib.error.URLError as err:
        raise ApiError(None, f"could not reach the Gemini API: {err.reason}", transient=True) from None
    except TimeoutError:
        raise ApiError(None, f"no response within {timeout:.0f}s", transient=True) from None
    except (OSError, http.client.HTTPException) as err:
        # ConnectionResetError, IncompleteRead, RemoteDisconnected, SSL errors: the connection dropped,
        # often while reading a long answer.
        reason = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
        raise ApiError(None, f"the connection to the Gemini API was lost ({reason})", transient=True) from None
    try:
        return json.loads(payload)
    except ValueError:
        raise ApiError(None, f"API returned non-JSON: {payload[:500]}") from None


def live_models(store: Store, refresh: bool = False) -> dict | None:
    """Models available to this key, cached for a day. None if unknown."""
    cache = store.state.get("model_list") or {}
    fresh = time.time() - cache.get("fetched_at", 0) < MODEL_LIST_TTL
    if cache.get("items") and fresh and not refresh:
        return cache["items"]
    items: dict = {}
    token = None
    try:
        for _ in range(20):
            query = {"pageSize": "200", **({"pageToken": token} if token else {})}
            data = api_request("GET", "/models?" + urllib.parse.urlencode(query), timeout=30)
            for model in data.get("models") or []:
                model_id = str(model.get("name", "")).removeprefix("models/")
                if model_id:
                    items[model_id] = {
                        "display": model.get("displayName"),
                        "input_limit": model.get("inputTokenLimit"),
                        "output_limit": model.get("outputTokenLimit"),
                        "thinking": bool(model.get("thinking")),
                    }
            token = data.get("nextPageToken")
            if not token:
                break
        if not items:
            raise ApiError(None, "the model list came back empty")
    except ApiError as err:
        if cache.get("items"):
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(cache.get("fetched_at", 0)))
            note(f"could not refresh the model list ({err}); using the copy from {stamp}")
            return cache["items"]
        note(f"could not fetch the model list ({err}); using built-in model names, unverified")
        return None
    store.state["model_list"] = {"fetched_at": time.time(), "items": items}
    store.dirty = True
    return items


# ---------------------------------------------------------------- models, effort, prices

def newest(kind: str, alias: str, live: dict | None) -> str | None:
    if live is None:
        return FALLBACK[kind].get(alias)
    pattern = re.compile(FAMILIES[kind][alias])
    found = [(version_key(m.group(1)), model_id) for model_id in live if (m := pattern.fullmatch(model_id))]
    return max(found)[1] if found else None


def split_effort(spec: str, kind: str, known: set[str], store: Store) -> tuple[str, str | None]:
    """'neon-high' -> ('neon', 'high'). Only after a known alias or model, so real IDs stay whole."""
    if kind != "text":
        return spec, None
    base, sep, level = spec.rpartition("-")
    if sep and level.lower() in store.effort_levels() and (base.lower() in FAMILIES[kind] or base in known):
        return base, level.lower()
    return spec, None


def resolve(spec: str, kind: str, store: Store, live: dict | None) -> tuple[str, str | None, str | None]:
    """Returns (model_id, effort_from_spec, alias). Dies if the model isn't available."""
    families = FAMILIES[kind]
    known = set(live or {}) | set(store.catalog.get("models") or {}) | set(FALLBACK[kind].values())
    base, effort = split_effort(spec, kind, known, store)
    key = base.lower()
    if key in families:
        model_id = newest(kind, key, live)
        if not model_id:
            die(f'Google\'s live model list has no stable "{key}" model for your key. Run "gemini.py models".')
        slot = f"{kind}:{key}"
        aliases = store.state.setdefault("aliases", {})
        if aliases.get(slot) and aliases[slot] != model_id:
            note(f'"{key}" now means {model_id} (was {aliases[slot]}): Google released a newer version')
        if aliases.get(slot) != model_id:
            aliases[slot] = model_id
            store.dirty = True
        return model_id, effort, key
    if live is not None and base not in live:
        options = list(families) + [f"{a}-{lvl}" for a in families for lvl in store.effort_levels()] + list(live)
        close = difflib.get_close_matches(spec.lower(), options, n=3, cutoff=0.6)
        hint = f" Did you mean: {', '.join(close)}?" if close else ' Run "gemini.py models --all" to list them.'
        die(f'"{spec}" is not a known alias or a model in Google\'s live list for your key.{hint}')
    return base, effort, None


def learned_effort(store: Store, model_id: str) -> dict:
    entry = (store.state.get("effort") or {}).get(model_id) or {}
    return {"ok": dict(entry.get("ok") or {}), "rejected": dict(entry.get("rejected") or {})}


def record_effort(store: Store, model_id: str, level: str | None, accepted: bool) -> None:
    entry = store.state.setdefault("effort", {}).setdefault(model_id, {"ok": {}, "rejected": {}})
    key = level or "default"
    entry["ok" if accepted else "rejected"][key] = today()
    entry["rejected" if accepted else "ok"].pop(key, None)
    store.dirty = True


def usable_levels(store: Store, model_id: str) -> list[str]:
    documented = store.model_entry(model_id).get("effort") or []
    learned = learned_effort(store, model_id)
    return [
        level for level in store.effort_levels()
        if (level in documented or level in learned["ok"]) and level not in learned["rejected"]
    ]


def effort_summary(store: Store, model_id: str, level: str | None) -> tuple[str, list[str]]:
    """One phrase for the preflight line, plus warnings."""
    entry = store.model_entry(model_id)
    learned = learned_effort(store, model_id)
    if level is None:
        default = entry.get("default_effort")
        return (f"model's default effort ({default})" if default else "model's default effort"), []
    if level in learned["ok"]:
        return f"effort {level} (accepted {learned['ok'][level]})", []
    if level in learned["rejected"]:
        better = suggest_level(store, model_id, level)
        return f"effort {level} (rejected {learned['rejected'][level]})", [
            f"{model_id} rejected effort {level} on {learned['rejected'][level]}"
            + (f"; nearest level known to work: {better}" if better else "")
        ]
    documented = entry.get("effort")
    if documented is None:
        return f"effort {level} (not yet verified)", []
    if level in documented:
        return f"effort {level} (per docs)", []
    return f"effort {level} (not in docs)", [f"effort {level} isn't listed for {model_id} (docs list {', '.join(documented)}); the API decides"]


def suggest_level(store: Store, model_id: str, level: str) -> str | None:
    order = store.effort_levels()
    usable = usable_levels(store, model_id)
    if level in order:
        lower = [lvl for lvl in usable if order.index(lvl) < order.index(level)]
        if lower:
            return lower[-1]
    return usable[-1] if usable else None


def current_price(store: Store, model_id: str) -> dict | None:
    entry = store.model_entry(model_id)
    fields = ("input", "output", "per_image")
    price = {k: entry[k] for k in fields if k in entry}
    upcoming = None
    for change in sorted(entry.get("changes") or [], key=lambda c: str(c.get("from", ""))):
        if str(change.get("from", "")) <= today():
            price.update({k: change[k] for k in fields if k in change})
        elif upcoming is None:
            upcoming = change
    if not price:
        return None
    price["upcoming"] = upcoming
    return price


def price_text(price: dict | None) -> str:
    if not price:
        return "price unknown"
    if "input" in price and "output" in price:
        text = f"${price['input']:g}/${price['output']:g} per 1M tokens in/out"
    elif "per_image" in price:
        text = f"about ${price['per_image']:g} per image at 1K"
    else:
        return "price unknown"
    change = price.get("upcoming")
    if change:
        parts = [f"${change[k]:g}" for k in ("input", "output", "per_image") if k in change]
        text += f", changing to {'/'.join(parts)} on {change.get('from')}"
    return text


def catalog_warnings(store: Store, model_id: str, price: dict | None) -> list[str]:
    warnings = []
    if price is None:
        warnings.append(f"catalog.json has no price for {model_id}: refresh the catalog")
    age = days_since(store.catalog.get("verified_on"))
    if age is None:
        warnings.append("catalog.json has no verified_on date: refresh the catalog")
    elif age > PRICE_STALE_DAYS:
        warnings.append(f"prices were last checked {age} days ago: refresh the catalog")
    return warnings


def token_cost(usage: dict | None, price: dict | None) -> float | None:
    if not isinstance(usage, dict) or not price or "input" not in price:
        return None
    tokens_in = usage.get("total_input_tokens") or 0
    tokens_out = (usage.get("total_output_tokens") or 0) + (usage.get("total_thought_tokens") or 0)
    return (tokens_in * price["input"] + tokens_out * price["output"]) / 1_000_000


def usage_text(usage: dict | None) -> str:
    if not isinstance(usage, dict):
        return ""
    counts = [
        f"{label}={usage[key]}"
        for label, key in (("in", "total_input_tokens"), ("out", "total_output_tokens"), ("thought", "total_thought_tokens"))
        if usage.get(key)
    ]
    return "tokens " + " ".join(counts) if counts else ""


def estimate_tokens(text: str) -> int:
    """Characters per token, measured with countTokens: about 3.3 for code and diffs, 3.8 for prose."""
    if not text:
        return 0
    symbols = sum(1 for c in text if not c.isalnum() and not c.isspace())
    return int(len(text) / (3.3 if symbols / len(text) >= 0.15 else 3.8)) + 1


def count_tokens(model_id: str, text: str) -> int | None:
    """The input's exact token count from the API, or None if it can't say."""
    try:
        data = api_request("POST", f"/models/{urllib.parse.quote(model_id)}:countTokens",
                           {"contents": [{"parts": [{"text": text}]}]}, timeout=60)
    except ApiError:
        return None
    n = data.get("totalTokens", data.get("total_tokens"))
    return n if isinstance(n, int) and n > 0 else None


def effective_level(store: Store, model_id: str, level: str | None) -> str:
    return (level or store.model_entry(model_id).get("default_effort") or "medium").lower()


def output_cap(store: Store, model_id: str, requested: int | None) -> int:
    return requested or int(store.model_entry(model_id).get("output_cap") or SYNC_OUTPUT_CAP)


def expected_output(tokens_in: int, level: str, cap: int) -> int:
    base, share = OUTPUT_GUESS.get(level, OUTPUT_GUESS["medium"])
    return min(cap, int(base + share * tokens_in))


def expected_cost(tokens_in: int, tokens_out: int, price: dict | None) -> float | None:
    if price and "input" in price and "output" in price:
        return (tokens_in * price["input"] + tokens_out * price["output"]) / 1_000_000
    return None


def estimate_cost(tokens_in: int, tokens_out: int, cap: int, price: dict | None, model_id: str,
                  what: str = "input tokens") -> tuple[str, str | None]:
    """The estimate for the preflight line (input plus the likely thinking and answer), and why the cost
    guard stops the request, if it does. The caller prints the estimate first, then applies the guard."""
    if price and "input" in price and "output" in price:
        cost_in = tokens_in * price["input"] / 1_000_000
        cost_out = tokens_out * price["output"] / 1_000_000
        cost_cap = cap * price["output"] / 1_000_000
        text = (f"~{tokens_in:,} {what} ≈ {money(cost_in)} + thinking and answer ≈ {money(cost_out)} "
                f"(at most {money(cost_cap)} at the {cap:,}-token output cap)")
        if cost_in + cost_out > MAX_COST:
            return text, (f"the estimated cost, {money(cost_in + cost_out)} on {model_id}, is over the "
                          f"${MAX_COST:.2f} guard")
        return text, None
    if tokens_in > MAX_INPUT_TOKENS_UNPRICED:
        return f"~{tokens_in:,} {what}", f"~{tokens_in:,} {what} on {model_id}, whose price is unknown"
    return f"~{tokens_in:,} {what}", None


# ---------------------------------------------------------------- running and finishing an interaction

def get_interaction(iid: str, timeout: float = 60) -> dict:
    try:
        return api_request("GET", f"/interactions/{urllib.parse.quote(iid)}", None, timeout)
    except ApiError as err:
        err.interaction_id = None if err.status == 404 else iid
        raise


def wait_for(resp: dict, timeout: float) -> dict:
    """Poll a background interaction until it is done. A dropped connection here loses nothing: the
    interaction runs on at Google, so the poll is simply retried."""
    iid = resp.get("id")
    if not iid or resp.get("status") not in RUNNING:
        return resp
    note(f"running in the background as {iid}; if this is interrupted, get the result with: gemini.py fetch {iid}")
    deadline = time.monotonic() + timeout
    delay, failures = POLL_FIRST, 0
    try:
        while True:
            if time.monotonic() > deadline:
                err = ApiError(None, f"still running after {timeout:.0f}s (raise --timeout to wait longer)")
                err.interaction_id = iid
                raise err
            time.sleep(delay)
            delay = min(POLL_MAX, delay * 1.5)
            try:
                resp = get_interaction(iid)
                failures = 0
            except ApiError as err:
                if (err.transient or (err.status or 0) >= 500) and failures < TRANSIENT_RETRIES:
                    failures += 1
                    note(f"{err.message} while waiting; trying again ({failures}/{TRANSIENT_RETRIES})")
                    continue
                err.interaction_id = iid
                raise
            if resp.get("status") not in RUNNING:
                return resp
    except KeyboardInterrupt:
        note(f"stopped waiting. The interaction keeps running at Google; get it with: gemini.py fetch {iid}")
        sys.exit(130)


def run_interaction(body: dict, timeout: float, background: bool) -> dict:
    if not background:
        try:
            return api_request("POST", "/interactions", body, timeout)
        except ApiError as err:
            if err.transient:
                err.message += (". Nothing came back, and the request may have been billed anyway; "
                                "--background keeps a long request safe from dropped connections")
            raise
    created = api_request("POST", "/interactions", {**body, "background": True}, 120)
    return wait_for(created, timeout)


def month_key() -> str:
    return TODAY.strftime("%Y-%m")


def spend_text(value: float) -> str:
    return "$0" if value <= 0 else money(value)


def month_spend(store: Store) -> float:
    """This month's API spend as tallied by this script (estimates; other use of the key isn't seen)."""
    return float(((store.state.get("api_spend") or {}).get("months") or {}).get(month_key(), 0.0))


def record_spend(store: Store | None, cost: float | None, iid: str | None) -> None:
    """Add an API call's estimated cost to this month's tally, once per interaction."""
    if store is None or not cost or cost <= 0:
        return
    ledger = store.state.setdefault("api_spend", {})
    counted = ledger.setdefault("counted", [])
    if iid and iid in counted:
        return
    months = ledger.setdefault("months", {})
    months[month_key()] = round(float(months.get(month_key(), 0.0)) + cost, 6)
    if iid:
        counted.append(iid)
        del counted[:-200]
    store.dirty = True
    store.save()


def budget_status(store: Store, cost: float | None) -> tuple[str, str | None, str | None]:
    """(this month's spend, for status lines; why the budget stops a request of this cost, or None;
    a warning that the budget is nearly used, or None)."""
    spent = month_spend(store)
    if MONTHLY_BUDGET is None:
        return f"this month ≈ {spend_text(spent)}", None, None
    text = f"this month ≈ {spend_text(spent)} of the ${MONTHLY_BUDGET:g} budget"
    if cost is not None and spent + cost > MONTHLY_BUDGET:
        return text, (f"this request (≈ {money(cost)}) would take this month's API spend past the "
                      f"${MONTHLY_BUDGET:g} budget ({spend_text(spent)} so far)"), None
    if MONTHLY_BUDGET > 0 and spent >= BUDGET_WARN_SHARE * MONTHLY_BUDGET:
        return text, None, (f"API spend this month is {spend_text(spent)}, {spent / MONTHLY_BUDGET:.0%} of the "
                            f"${MONTHLY_BUDGET:g} budget")
    return text, None, None


def report(resp: dict, price: dict | None, store: Store | None = None) -> None:
    """The usage and cost line, printed for every answer, partial answer or failure alike. With a store,
    the cost is added to this month's tally, which the line then shows."""
    usage = resp.get("usage")
    cost = token_cost(usage, price)
    record_spend(store, cost, resp.get("id"))
    tail = []
    if resp.get("status") and resp.get("status") != "completed":
        tail.append(f"status={resp['status']}")
    tail += [usage_text(usage), f"cost ≈ {money(cost)}" if cost is not None else "cost unknown"]
    warning = None
    if store is not None:
        month, _, warning = budget_status(store, None)
        tail.append(month)
    if resp.get("id"):
        tail.append(f"interaction_id={resp['id']}")
    note(" · ".join(t for t in tail if t))
    if warning:
        note(f"warning: {warning}")


def gate(reasons: list[str], approved: bool, estimate_only: bool, summary: str) -> bool:
    """Apply the safeguards. With --estimate, print the summary and whether the request needs the user's
    OK, and return False (send nothing). Otherwise stop if a reason applies and the user hasn't approved."""
    if CONFIRM == "always":
        reasons = reasons + ["confirm is set to always, so every request waits for the user's OK"]
    if estimate_only:
        print(f"estimate: {summary}")
        print("needs the user's OK first: " + "; ".join(reasons) if reasons else "within the limits: OK to send")
        return False
    if reasons and not approved:
        die("not sent: " + "; ".join(reasons) + ". Tell the user the estimate, then rerun with --yes if they agree.")
    return True


def can_resume(resp: dict) -> bool:
    return resp.get("status") in ("incomplete", "requires_continuation") and bool(resp.get("continuation_token")) \
        and bool(resp.get("id"))


def deliver(resp: dict, price: dict | None, cap: int, final: bool = True, store: Store | None = None) -> bool:
    """Print the answer and the cost line. Returns True when the answer is complete. With final=True, a
    response without a complete answer ends the run with an explanation and a non-zero exit."""
    status = resp.get("status") or "completed"
    texts = [b["text"] for b in output_blocks(resp) if b["type"] == "text"]
    if texts:
        print("\n".join(texts).strip())
    report(resp, price, store)
    if status == "completed" and texts:
        return True
    if not final and can_resume(resp):
        return False
    if status in ("incomplete", "requires_continuation"):
        usage = resp.get("usage") or {}
        thought = usage.get("total_thought_tokens") or 0
        if not texts and thought:
            why = (f"the model used its whole output budget thinking ({thought:,} tokens; thinking counts toward "
                   f"the {cap:,}-token output cap) before writing any answer")
        elif texts:
            why = f"the answer above was cut off at the {cap:,}-token output cap (thinking included)"
        else:
            why = f"the model stopped at the {cap:,}-token output cap"
        if can_resume(resp):
            resume = (f"resume it with `gemini.py resume {resp['id']}` (more output, run in the background; it bills "
                      f"the input and what was generated so far again, mostly at the cached rate)")
        else:
            resume = "allow more output with --max-output (runs in the background)"
        die(f"incomplete: {why}. To get an answer: lower the effort (-t medium), send less, or {resume}.")
    if status == "failed":
        errors = resp.get("errors") or resp.get("error") or "no details"
        die(f"the interaction failed: {json.dumps(errors)[:1000]}")
    if status == "cancelled":
        die("the interaction was cancelled")
    die(f"the response ({status}) had no text:\n" + json.dumps(redact(resp))[:3000])
    return False


def resume_body(resp: dict, level: str | None, cap: int) -> dict:
    gen: dict = {"max_output_tokens": cap}
    if level:
        gen["thinking_level"] = level
    return {
        "model": resp.get("model"),
        "previous_interaction_id": resp["id"],
        "continuation_token": resp["continuation_token"],
        "generation_config": gen,
    }


def used_cap(store: Store, resp: dict) -> int:
    """The output cap the interaction ran with: the API echoes its generation_config."""
    gen = resp.get("generation_config") or {}
    return int(gen.get("max_output_tokens") or output_cap(store, resp.get("model") or "", None))


def plan_resume(store: Store, resp: dict, requested: int | None, level: str | None,
                approved: bool) -> tuple[int, dict | None]:
    """The output cap for a resumed hop and its price, after the cost guard. The hop re-sends the input
    and everything generated so far, so that is billed again (mostly at the cached rate)."""
    usage = resp.get("usage") or {}
    so_far = sum(usage.get(k) or 0 for k in ("total_input_tokens", "total_output_tokens", "total_thought_tokens"))
    model_id = resp.get("model") or ""
    previous = (usage.get("total_output_tokens") or 0) + (usage.get("total_thought_tokens") or 0)
    cap = requested or min(max(2 * previous, SYNC_OUTPUT_CAP), LONG_DECODE_CAP - so_far)
    if cap <= 0 or cap > LONG_DECODE_CAP - so_far:
        die(f"--max-output must be between 1 and {LONG_DECODE_CAP - so_far:,} for this interaction")
    price = current_price(store, model_id)
    effort = effective_level(store, model_id, level or (resp.get("generation_config") or {}).get("thinking_level"))
    guess = expected_output(so_far, effort, cap)
    text, stop = estimate_cost(so_far, guess, cap, price, model_id,
                               what="tokens of input and earlier output, billed again (priced in full here; caching usually cuts it)")
    month, over_budget, warning = budget_status(store, expected_cost(so_far, guess, price))
    note(f"resuming: {text} · {month}")
    if warning:
        note(f"warning: {warning}")
    reasons = [r for r in (stop, over_budget) if r]
    if CONFIRM == "always":
        reasons.append("confirm is set to always, so every request waits for the user's OK")
    if reasons and not approved:
        die(f"not resumed: {'; '.join(reasons)}. Tell the user the estimate; if they agree: "
            f"gemini.py resume {resp['id']} --yes")
    return cap, price


# # ---------------------------------------------------------------- content helpers

def sniff_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def image_part(path: Path) -> dict:
    if not path.is_file():
        die(f"not a file: {path}")
    data = path.read_bytes()
    mime = sniff_image_mime(data) or mimetypes.guess_type(path.name)[0]
    if not mime or not mime.startswith("image/"):
        die(f"{path} does not look like an image")
    return {"type": "image", "mime_type": mime, "data": base64.b64encode(data).decode("ascii")}


def redact(value):
    """Copy of a response with base64 payloads shortened, for --raw output."""
    if isinstance(value, dict):
        return {
            k: (
                f"<{len(v)} base64 chars>"
                if k in ("data", "signature") and isinstance(v, str) and len(v) > 200
                else redact(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def output_blocks(resp: dict) -> list[dict]:
    """Text and image blocks the model produced, normalised to {"type": ...}."""
    raw: list = []
    if isinstance(resp.get("steps"), list):
        for step in resp["steps"]:
            if isinstance(step, dict) and step.get("type") == "model_output":
                raw.extend(step.get("content") or [])
    elif isinstance(resp.get("outputs"), list):
        raw.extend(resp["outputs"])
    else:  # classic generateContent shape, in case the API answers with it
        for cand in resp.get("candidates") or []:
            for part in ((cand or {}).get("content") or {}).get("parts") or []:
                if not isinstance(part, dict) or part.get("thought"):
                    continue
                if isinstance(part.get("text"), str):
                    raw.append({"type": "text", "text": part["text"]})
                inline = part.get("inlineData") or part.get("inline_data")
                if isinstance(inline, dict):
                    raw.append(
                        {
                            "type": "image",
                            "data": inline.get("data"),
                            "mime_type": inline.get("mimeType") or inline.get("mime_type"),
                        }
                    )
    blocks = []
    for block in raw:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            blocks.append({"type": "text", "text": block["text"]})
        elif block.get("type") == "image":
            blocks.append(
                {
                    "type": "image",
                    "data": block.get("data"),
                    "uri": block.get("uri"),
                    "mime_type": block.get("mime_type") or block.get("mimeType"),
                }
            )
    return blocks


def read_prompt(arg: str) -> str:
    text = sys.stdin.read() if arg == "-" else arg
    if not text.strip():
        die("empty prompt")
    return text


def output_path(out: str | None, index: int, count: int, ext: str) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if out:
        target = Path(out).expanduser()
        if out.endswith(("/", os.sep)) or target.is_dir():
            target = target / f"gemini-{stamp}"
        elif target.suffix:
            same = {".jpg", ".jpeg"} if ext == ".jpg" else {ext}
            if target.suffix.lower() in same:
                ext = target.suffix
            else:
                note(f"the model returned {ext[1:].upper()}, so the file is saved as {ext}, not {target.suffix}")
            target = target.with_name(target.stem)
    else:
        target = Path.cwd() / f"gemini-{stamp}"
    stem = f"{target.name}-{index + 1}" if count > 1 else target.name
    candidate = target.with_name(stem + ext)
    n = 2
    while candidate.exists():  # never overwrite an existing file
        candidate = target.with_name(f"{stem}-{n}{ext}")
        n += 1
    return candidate.resolve()


def preflight(store: Store, spec: str, kind: str, level_override: str | None) -> tuple[str, str | None, dict | None, list[str], str]:
    """Resolve and check a request before any money is spent."""
    live = live_models(store)
    model_id, effort, alias = resolve(spec, kind, store, live)
    level = (level_override or "").lower() or effort
    price = current_price(store, model_id)
    warnings = catalog_warnings(store, model_id, price)
    parts = [f"{spec} → {model_id}" if spec.lower() != model_id else model_id]
    if live is None:
        warnings.append("model list unavailable, so the model name is unverified")
    if kind == "text":
        phrase, effort_warnings = effort_summary(store, model_id, level)
        parts.append(phrase)
        warnings += effort_warnings
    parts.append(price_text(price))
    return model_id, level, price, warnings, " · ".join(parts)


# ---------------------------------------------------------------- the agy route (Antigravity CLI)
#
# `agy -p` runs the official, unmodified Antigravity CLI headless, on the quota of the user's Google AI
# plan. Google's Antigravity terms allow calling it this way, as a tool or subagent of another agent; they
# forbid reusing its login (OAuth tokens) in other software, so this script never reads it: agy signs in
# by itself. Headless agy runs in auto mode by default and would edit files and run commands unasked, so
# every run gets a settings override: default mode, writes, shell, web and MCP denied, and reads allowed
# only for the files the request names (plus, with --repo, a folder minus secret-looking files).

AGY_DIR = (CACHE_DIR / "agy").resolve()   # absolute, since agy runs in another folder
AGY_WORKSPACE = AGY_DIR / "workspace"     # agy's working folder, kept empty
AGY_RUNS = AGY_DIR / "runs"               # per-run files: piped-in text, long questions, settings
AGY_MODEL_TTL = 24 * 3600
AGY_INLINE_LIMIT = 8_000                  # a longer question goes in a file, not on the command line
AGY_KEEP_DAYS = 14
AGY_LEVELS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
AGY_DEFAULT_LEVEL = "high"
AGY_DENY = ["write_file(*)", "command(*)", "unsandboxed(*)", "read_url(*)", "execute_url(*)",
            "download_url(*)", "mcp(*)"]
AGY_MODEL_ID = re.compile(rf"gemini-(?:{_V}-)?([a-z][a-z-]*?)-({'|'.join(AGY_LEVELS)})")
FAMILY_ORDER = ["carbon", "neon", "argon", "helium", "hydrogen", "flash", "lite"]
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
QUOTA_LABELS = {"five hour limit remaining": "5-hour", "weekly limit remaining": "weekly"}
# --repo never lets Gemini open these: dependencies and caches are big and rarely matter to a review, and
# .git can hold credentials in remote URLs.
REPO_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".mypy_cache",
                  ".pytest_cache", ".gradle", "pods", "deriveddata", ".terraform"}   # compared in lower case
SECRET_DIRS = {".ssh", ".aws", ".gnupg", ".kube", ".azure", ".gcloud", ".docker"}
SECRET_FILES = [".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
                "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".npmrc", ".pypirc", ".netrc", "_netrc",
                ".git-credentials", ".htpasswd", "credentials", "credentials.*", "*credentials*.json",
                "secrets.*", "*.secret", "*.secrets", "service-account*.json", "*.tfvars", "*.tfstate",
                "*.tfstate.*", "kubeconfig", "*.kubeconfig", "oauth_creds.json", "token.json"]
NOT_SECRET = [".env.example", ".env.sample", ".env.template", ".env.dist", "*.pub"]
REPO_MAX_FILES = 200_000
REPO_MAX_BLOCKED = 1_000
# agy's permission rules are written tool(path); a blocked path with these characters might be read as a
# pattern or break the rule, and a deny rule that silently fails to match would leak the file.
RULE_UNSAFE = re.compile(r"[*?\[\]()]")


def agy_command() -> list[str] | None:
    """How to run agy, or None if it isn't installed. GEMINI_AGY or the config's agy_path name it; "none"
    turns the agy route off."""
    configured = os.environ.get("GEMINI_AGY") or CONFIG.get("agy_path")
    if configured and str(configured).lower() == "none":
        return None
    if configured:
        path = Path(str(configured)).expanduser().resolve()    # absolute, since agy runs in another folder
        if not path.is_file():
            return None
        return [sys.executable, str(path)] if path.suffix == ".py" else [str(path)]
    found = shutil.which("agy")
    return [found] if found else None


def pick_route(requested: str | None, cont: str | None = None) -> tuple[str, list[str] | None]:
    """("agy", command) or ("api", None). Auto uses agy when it is installed, but a follow-up to an API
    conversation stays on the API."""
    via = (requested or VIA).lower()
    if via not in ("auto", "agy", "api"):
        die(f'unknown route "{via}": use auto, agy or api')
    agy_conversation = bool(cont and UUID.fullmatch(cont))
    if via == "api":
        if agy_conversation:
            die(f"{cont} is an agy conversation; continue it on agy (drop --via api), or start a new API conversation")
        return "api", None
    command = agy_command()
    if via == "agy":
        if not command:
            die("agy (the Antigravity CLI) was not found. Install it and sign in with `agy login`, set GEMINI_AGY "
                "to its path, or use the paid API with --via api (only with the user's OK).")
        return "agy", command
    if cont and not agy_conversation:
        return "api", None
    if command:
        return "agy", command
    if agy_conversation:
        die(f"{cont} is an agy conversation, but agy isn't available here. Install it or set GEMINI_AGY; "
            "the paid API can't continue it.")
    configured = os.environ.get("GEMINI_AGY") or CONFIG.get("agy_path")
    if configured and str(configured).lower() != "none":
        note("the agy path set in GEMINI_AGY / agy_path doesn't exist; using the API")
    return "api", None


def run_agy(command: list[str], args: list[str], timeout: float, cwd: Path | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command + args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              stdin=subprocess.DEVNULL, timeout=timeout, cwd=str(cwd) if cwd else None)
    except OSError as err:
        die(f"could not run agy ({command[-1]}): {err}")
        raise


def agy_problem(text: str) -> tuple[str | None, str]:
    """("auth" | "quota" | None, advice) for an agy error message."""
    if re.search(r"not signed in|sign in|log ?in|unauthenticated|authenticat", text, re.I):
        return "auth", ("agy isn't signed in. Ask the user to run `agy login` in their own terminal; "
                        "never handle their Google sign-in yourself.")
    if re.search(r"quota|rate.?limit|resource.?exhausted|\b429\b|usage limit|limit (?:reached|exceeded)", text, re.I):
        return "quota", ("this looks like the Antigravity usage limit; `agy usage` shows when it resets. "
                         "The paid API (--via api) is an option only with the user's OK.")
    return None, ""


def agy_models(command: list[str], store: Store, refresh: bool = False) -> dict:
    """{model_id: label} from `agy models`, cached for a day."""
    cache = store.state.get("agy_models") or {}
    if cache.get("items") and time.time() - cache.get("fetched_at", 0) < AGY_MODEL_TTL and not refresh:
        return cache["items"]
    try:
        proc = run_agy(command, ["models"], 120)
        detail = (proc.stderr or proc.stdout).strip()[-500:]
    except subprocess.TimeoutExpired:
        proc, detail = None, "agy models timed out"
    items: dict = {}
    if proc is not None and proc.returncode == 0:
        for line in proc.stdout.splitlines():
            parts = line.strip().split("\t")
            if parts[0] and " " not in parts[0] and parts[0][0].isalnum():
                items[parts[0]] = parts[1].strip() if len(parts) > 1 else parts[0]
    if items:
        store.state["agy_models"] = {"fetched_at": time.time(), "items": items}
        store.dirty = True
        return items
    if cache.get("items"):
        note(f"could not refresh agy's model list ({detail or 'no details'}); using the cached copy")
        return cache["items"]
    kind, advice = agy_problem(detail)
    die(f"could not get agy's model list: {detail or 'no details'}" + (f"\n  {advice}" if kind else ""))
    return {}


def agy_offers(items: dict) -> dict:
    """{family: {version: {level: model_id}}} for the Gemini models agy offers; version () means unnumbered."""
    found: dict = {}
    for model_id in items:
        m = AGY_MODEL_ID.fullmatch(model_id)
        if m:
            version = version_key(m.group(1)) if m.group(1) else ()
            found.setdefault(m.group(2), {}).setdefault(version, {})[m.group(3)] = model_id
    return found


def agy_families(items: dict) -> dict:
    """{family: {"version": (4,), "levels": {level: model_id}}}: the newest version of each Gemini family."""
    return {family: {"version": max(versions), "levels": versions[max(versions)]}
            for family, versions in agy_offers(items).items()}


def level_order(levels) -> list[str]:
    return sorted(levels, key=lambda lvl: AGY_LEVELS.index(lvl) if lvl in AGY_LEVELS else len(AGY_LEVELS))


def agy_default_level(levels: list[str]) -> str:
    """high where offered, else the highest level below it."""
    ordered = level_order(levels)
    if AGY_DEFAULT_LEVEL in ordered:
        return AGY_DEFAULT_LEVEL
    below = [lvl for lvl in ordered if lvl in AGY_LEVELS and AGY_LEVELS.index(lvl) < AGY_LEVELS.index(AGY_DEFAULT_LEVEL)]
    return below[-1] if below else ordered[0]


def family_sort(name: str) -> tuple[int, str]:
    return (FAMILY_ORDER.index(name) if name in FAMILY_ORDER else len(FAMILY_ORDER), name)


def agy_resolve(spec: str, level_override: str | None, items: dict) -> tuple[str, str, str]:
    """(model_id, family, level) for neon, neon-high, gemini-4-neon or gemini-4-neon-high. Dies if agy
    doesn't offer it. agy also serves non-Gemini models; this skill asks Gemini only."""
    text = spec.strip().lower()
    level = (level_override or "").lower() or None
    if text in items or text.startswith(("claude", "gpt")):
        if not text.startswith("gemini-"):
            die(f'"{spec}" isn\'t a Gemini model. agy offers it, but this skill is for consulting Gemini.')
        m = AGY_MODEL_ID.fullmatch(text)
        if text in items and (level is None or (m and m.group(3) == level)):
            return text, (m.group(2) if m else text), (m.group(3) if m else "")
    m = AGY_MODEL_ID.fullmatch(text)
    if m:
        pinned, family, level = m.group(1), m.group(2), level or m.group(3)
    else:
        base, sep, suffix = text.rpartition("-")
        if sep and suffix in AGY_LEVELS:
            text, level = base, level or suffix
        named = re.fullmatch(rf"gemini-(?:{_V}-)?([a-z][a-z-]*)", text)
        pinned, family = (named.group(1), named.group(2)) if named else (None, text)
    offers = agy_offers(items)
    if family not in offers:
        families = agy_families(items)
        options = list(families) + [f"{f}-{lvl}" for f, e in families.items() for lvl in e["levels"]]
        close = difflib.get_close_matches(spec.lower(), options, n=3, cutoff=0.6)
        offered = ", ".join(sorted(families, key=family_sort)) or "none"
        hint = f" Did you mean: {', '.join(close)}?" if close else ""
        die(f'"{spec}" isn\'t a Gemini model agy offers you (it has: {offered}).{hint} The paid API has more '
            f"models: add --via api, only with the user's OK.")
    versions = offers[family]
    if pinned:   # a version in the spec pins it: never substitute another
        if version_key(pinned) not in versions:
            have = ", ".join(".".join(map(str, v)) or "unnumbered" for v in sorted(versions))
            die(f"agy doesn't offer version {pinned} of {family} (it has: {have}). Ask for {family} to get the newest.")
        offered_levels = versions[version_key(pinned)]
    else:
        offered_levels = versions[max(versions)]
    levels = level_order(offered_levels)
    level = level or agy_default_level(levels)
    if level not in offered_levels:
        if level in AGY_LEVELS:
            lower = [lvl for lvl in levels if lvl in AGY_LEVELS and AGY_LEVELS.index(lvl) < AGY_LEVELS.index(level)]
            better = lower[-1] if lower else levels[0]
        else:
            better = agy_default_level(levels)
        die(f"{family} through agy offers effort {', '.join(levels)}, not {level}. Nearest: {better} "
            f"(-m {family}-{better}).")
    return offered_levels[level], family, level


def agy_quota(command: list[str]) -> tuple[list[dict] | None, str]:
    """The Gemini rows of `agy usage` ({"label", "left" (percent), "reset"}), or None and the error."""
    try:
        proc = run_agy(command, ["usage"], 60)
    except subprocess.TimeoutExpired:
        return None, "agy usage timed out"
    if proc.returncode != 0:
        return None, (proc.stderr or proc.stdout).strip()[-500:]
    rows = []
    for line in proc.stdout.splitlines():
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 3 or not parts[0].lower().startswith("gemini"):
            continue
        m = re.search(r"(\d+(?:\.\d+)?)\s*%", parts[2])
        if m:
            rows.append({"label": QUOTA_LABELS.get(parts[1].lower(), parts[1]), "left": float(m.group(1)),
                         "reset": parts[3] if len(parts) > 3 else ""})
    return rows, ""


def local_time(iso: str) -> str:
    try:
        when = dt.datetime.fromisoformat(iso.strip().replace("Z", "+00:00"))
    except ValueError:
        return iso or "at an unknown time"
    return when.astimezone().strftime("%a %d %b %H:%M")


def quota_text(rows: list[dict]) -> str:
    return "quota left: " + ", ".join(f"{r['label']} {r['left']:g}%" for r in rows)


def looks_secret(name: str) -> bool:
    low = name.lower()
    if any(fnmatch.fnmatchcase(low, pattern) for pattern in NOT_SECRET):
        return False
    return any(fnmatch.fnmatchcase(low, pattern) for pattern in SECRET_FILES)


def check_repo_folder(name: str) -> Path:
    """The --repo folder, resolved, or die if it is too broad or sits inside a folder --repo keeps out."""
    folder = Path(name).expanduser().resolve()
    if not folder.is_dir():
        die(f"not a folder: {name}")
    home = Path.home().resolve()
    if folder == Path(folder.anchor) or home == folder or home.is_relative_to(folder):
        die(f"--repo {name} is too broad: it holds your home folder. Name a project folder.")
    inside = [part for part in folder.parts if part.lower() in SECRET_DIRS or part.lower() == ".git"]
    if inside:
        die(f"--repo {name} is inside {inside[0]}, which --repo keeps Gemini out of")
    return folder


def screen_folder(folder: Path) -> tuple[list[str], int]:
    """What --repo must keep Gemini out of under folder (secret-looking files and folders, dependencies,
    caches, .git, and every symlink, which could point anywhere), and how many files were screened."""
    blocked: list[str] = []
    seen = 0
    for root, dirs, files in os.walk(folder):
        kept = []
        for name in dirs:
            path = os.path.join(root, name)
            if name.lower() in REPO_SKIP_DIRS or name.lower() in SECRET_DIRS or os.path.islink(path):
                blocked.append(path)
            else:
                kept.append(name)
        dirs[:] = kept
        for name in files:
            seen += 1
            path = os.path.join(root, name)
            if looks_secret(name) or os.path.islink(path):
                blocked.append(path)
        if seen > REPO_MAX_FILES:
            die(f"{folder} has over {REPO_MAX_FILES:,} files, too many to screen for secrets; name a smaller folder")
        if len(blocked) > REPO_MAX_BLOCKED:
            die(f"{folder} has over {REPO_MAX_BLOCKED:,} secret-looking files, symlinks or dependency folders; "
                "name a smaller folder")
    unsafe = [path for path in blocked if RULE_UNSAFE.search(path)]
    if unsafe:
        die(f"--repo can't safely block {unsafe[0]}: its path has characters ({' '.join('*?[]()')}) that agy's "
            "permission rules may treat as a pattern. Pass the files the question needs with -f instead.")
    return blocked, seen


def agy_prompt(prompt: str, system: str | None, listed: list[str], folders: list[str]) -> str:
    parts = [system.strip()] if system and system.strip() else []
    parts.append("This is a one-off request from a script. You can only read files: editing, shell commands, "
                 "the web and MCP tools are blocked for this run, so don't try them.")
    if listed:
        parts.append("Read each of these files in full before you answer; page through long files to the end:\n"
                     + "\n".join(f"- {item}" for item in listed))
    if folders:
        parts.append("You may also open other files under " + ", ".join(folders) + " for context. Secret files, "
                     "dependencies and .git there are blocked; skip them.")
    else:
        parts.append("Don't open any other files: nothing else is readable, and trying ends the run without an answer.")
    parts.append("Request:\n" + prompt)
    return "\n\n".join(parts)


def agy_cleanup() -> None:
    """Remove run folders older than AGY_KEEP_DAYS, and anything that old in agy's working folder."""
    cutoff = time.time() - AGY_KEEP_DAYS * 86400
    for folder in (AGY_RUNS, AGY_WORKSPACE):
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
            except OSError:
                pass


def agy_report(data: dict, model_id: str) -> None:
    usage = data.get("usage") or {}
    counts = [f"{label}={usage[key]:,}" for label, key in
              (("in", "input_tokens"), ("out", "output_tokens"), ("thought", "thinking_tokens"), ("cached", "cache_read_tokens"))
              if isinstance(usage.get(key), int) and usage[key]]
    tail = [f"agy {model_id}", "tokens " + " ".join(counts) if counts else ""]
    if isinstance(data.get("duration_seconds"), (int, float)):
        tail.append(f"{data['duration_seconds']:.0f}s")
    tail.append("on your Google AI plan's quota, no API charge")
    if data.get("conversation_id"):
        tail.append(f"conversation_id={data['conversation_id']}")
    note(" · ".join(t for t in tail if t))


def agy_json(stdout: str) -> dict:
    """agy's JSON result. agy updates itself and may print a notice first, so fall back to the last line
    that parses as a JSON object."""
    candidates = [stdout] + [line for line in reversed(stdout.splitlines()) if line.lstrip().startswith("{")]
    for text in candidates:
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


AGY_BASE_TOKENS = 5_000      # a run's own tokens beyond the request's content, before calibration
AGY_MIN_SAMPLES = 3          # measured runs, and
AGY_MIN_WORK = 200_000       # tokens across them, before a quota estimate is shown
AGY_KEEP_SAMPLES = 50
AGY_SETTLE_SECONDS = 600     # a later drop this soon after a run is counted toward it
AGY_SETTLE_MAX = 5           # ... unless it's larger than this, which points to other use


def agy_work(usage: dict) -> int:
    """A run's tokens as the quota estimate counts them: input, output and thinking. Cached reads, which
    are usually discounted, are left out."""
    return sum(int(usage[k]) for k in ("input_tokens", "output_tokens", "thinking_tokens")
               if isinstance(usage.get(k), (int, float)))


def agy_samples(store: Store) -> list[dict]:
    return list((store.state.get("agy_usage") or {}).get("samples") or [])


def agy_predict(store: Store, content_tokens: int, level: str) -> tuple[int, int]:
    """(raw, calibrated) guess of a run's tokens. Calibration scales the raw guess by how far past guesses
    were off (the median over recent runs), which covers agy's own overhead and the files Gemini opens."""
    guess_level = {"none": "minimal", "max": "xhigh"}.get(level, level)
    raw = AGY_BASE_TOKENS + content_tokens + expected_output(
        content_tokens, guess_level if guess_level in OUTPUT_GUESS else "medium", SYNC_OUTPUT_CAP)
    ratios = sorted(s["work"] / s["predicted"] for s in agy_samples(store)[-20:] if s.get("predicted") and s.get("work"))
    return raw, (int(raw * ratios[len(ratios) // 2]) if len(ratios) >= AGY_MIN_SAMPLES else raw)


def agy_rates(store: Store, family: str) -> dict:
    """Quota points per token for each window, learned from measured runs: {label: (rate, runs)}. This
    family's runs are used once there are enough of them, otherwise all runs."""
    samples = agy_samples(store)
    rates: dict = {}
    for label in sorted({label for s in samples for label in (s.get("drops") or {})}):
        for pool in ([s for s in samples if s.get("family") == family], samples):
            valid = [(s["work"], s["drops"][label]) for s in pool if label in (s.get("drops") or {}) and s.get("work")]
            work = sum(w for w, _ in valid)
            if len(valid) >= AGY_MIN_SAMPLES and work >= AGY_MIN_WORK:
                rates[label] = (sum(d for _, d in valid) / work, len(valid))
                break
    return rates


def pct(value: float) -> str:
    if 0 < value < 0.1:
        return "<0.1%"
    return f"{value:.1f}%" if value < 10 else f"{value:.0f}%"


def quota_warnings(rows: list[dict] | None) -> list[str]:
    if QUOTA_WARN is None:
        return []
    return [f"your {r['label']} quota is running low: {r['left']:g}% left (resets {local_time(r['reset'])})"
            for r in rows or [] if 0 < r["left"] < QUOTA_WARN]


def agy_settle(store: Store, rows: list[dict] | None) -> None:
    """`agy usage` can show a run's use a little after the run ends. If the last run ended within
    AGY_SETTLE_SECONDS and a window has dropped since, add that drop to the last run's measurement. Other
    use of Antigravity in between would be counted too, which errs toward a higher estimate."""
    usage = store.state.get("agy_usage") or {}
    last = usage.pop("last", None)
    if last is None:
        return
    store.dirty = True
    if not rows or time.time() - float(last.get("at") or 0) > AGY_SETTLE_SECONDS:
        return
    sample = next((s for s in usage.get("samples") or [] if s.get("id") == last.get("id")), None)
    if not sample:
        return
    for r in rows:
        lag = (last.get("after") or {}).get(r["label"], r["left"]) - r["left"]
        if r["label"] in sample["drops"] and 0 < lag <= AGY_SETTLE_MAX:
            sample["drops"][r["label"]] += lag


def agy_after(store: Store, command: list[str], before: list[dict] | None, family: str, predicted: int,
              data: dict) -> None:
    """Show the quota before and after the run, learn from the drop, and warn if a window runs low."""
    after, _ = agy_quota(command)
    if not after:
        return
    if before:
        was = {r["label"]: r["left"] for r in before}
        note("quota after: " + ", ".join(f"{r['label']} {was[r['label']]:g}% → {r['left']:g}%"
                                         for r in after if r["label"] in was))
        # A window that went up was reset during the run: no measurement from it.
        drops = {r["label"]: was[r["label"]] - r["left"] for r in after
                 if r["label"] in was and r["left"] <= was[r["label"]]}
        work = agy_work(data.get("usage") or {})
        if drops and work:
            usage = store.state.setdefault("agy_usage", {})
            samples = usage.setdefault("samples", [])
            sample_id = os.urandom(4).hex()
            samples.append({"id": sample_id, "on": today(), "family": family, "predicted": predicted, "work": work,
                            "drops": drops})
            del samples[:-AGY_KEEP_SAMPLES]
            usage["last"] = {"at": time.time(), "id": sample_id, "after": {r["label"]: r["left"] for r in after}}
            store.dirty = True
            store.save()
    for warning in quota_warnings(after):
        note(f"warning: {warning}")


def cmd_ask_agy(args: argparse.Namespace, command: list[str]) -> None:
    store = Store()
    prompt = read_prompt(args.prompt)
    for flag, value in (("--max-output", args.max_output), ("--background/--no-background", args.background),
                        ("--continue-incomplete", args.continue_incomplete or None)):
        if value is not None:
            note(f"{flag} applies to the API route only; ignored with agy")
    if args.cont and not UUID.fullmatch(args.cont):
        die(f"{args.cont} is an API interaction id; follow it up with --via api")

    items = agy_models(command, store)
    model_id, family, level = agy_resolve(args.model, args.thinking, items)
    rows, error = agy_quota(command)
    agy_settle(store, rows)
    if rows is None:
        kind, advice = agy_problem(error)
        if kind == "auth":
            store.save()
            die(f"{advice}\n  agy said: {error}")
        note(f"could not read the quota ({error or 'no details'}); sending without a quota check")
    used_up = [r for r in rows or [] if r["left"] <= 0]
    if used_up:
        store.save()
        die(f"your Gemini quota in Antigravity is used up ({used_up[0]['label']} limit; resets "
            f"{local_time(used_up[0]['reset'])}). Wait for the reset or, only with the user's OK, use the paid API: "
            f"add --via api.")

    # Gather what Gemini may read. Nothing is written until the safeguards pass.
    stdin_text = None
    paths: list[Path] = []
    for name in args.file:
        if name == "-":
            if args.prompt == "-":
                die("stdin can be the prompt or a file, not both")
            stdin_text = sys.stdin.read() if stdin_text is None else stdin_text
            continue
        path = Path(name).expanduser()
        if not path.is_file():
            die(f"not a file: {name}")
        if not (mimetypes.guess_type(path.name)[0] or "").startswith("image/") and path.stat().st_size > MAX_TEXT_FILE_BYTES:
            die(f"{name} is over {MAX_TEXT_FILE_BYTES} bytes; send the relevant excerpt instead")
        if path.resolve() not in paths:
            paths.append(path.resolve())
    folders = [str(check_repo_folder(name)) for name in args.repo]
    earlier = (store.state.get("agy_conversations") or {}).get(args.cont) if args.cont else None
    earlier_files: list[str] = []
    if earlier:   # earlier turns' files stay readable; their folders are screened again, as they may have changed
        earlier_files = [p for p in earlier.get("files") or [] if Path(p).is_file()]
        folders += [p for p in earlier.get("folders") or [] if p not in folders and Path(p).is_dir()]
    elif args.cont:
        note("this conversation wasn't started by this script, so files from earlier turns may be unreadable")
    blocked: list[str] = []
    screened = 0
    for folder in dict.fromkeys(folders):
        found, count = screen_folder(Path(folder))
        blocked += found
        screened += count

    # What the request will likely use of the plan's quota, from what earlier runs used.
    content = estimate_tokens(prompt + (args.system or "") + (stdin_text or ""))
    for path in paths:
        is_image = (mimetypes.guess_type(path.name)[0] or "").startswith("image/")
        content += 1500 if is_image else estimate_tokens(path.read_text(encoding="utf-8", errors="replace"))
    raw, predicted = agy_predict(store, content, level)
    rates = agy_rates(store, family)
    shares = {label: predicted * rate for label, (rate, _) in rates.items()}
    reasons = []
    for r in rows or []:
        share = shares.get(r["label"])
        if share is None:
            continue
        if share >= r["left"]:
            reasons.append(f"it may use up your {r['label']} quota (≈ {pct(share)} needed, {r['left']:g}% left; "
                           f"resets {local_time(r['reset'])})")
        elif MAX_QUOTA is not None and share > MAX_QUOTA:
            reasons.append(f"it would use ≈ {pct(share)} of your {r['label']} quota, over the {MAX_QUOTA:g}% "
                           f"per-request limit")
    if shares:
        runs = max(n for _, n in rates.values())
        estimate = ("≈ " + ", ".join(f"{pct(share)} of the {label} quota" for label, share in shares.items())
                    + f" (~{predicted:,} tokens; learned from {runs} runs)")
    else:
        measured = sum(1 for s in agy_samples(store) if s.get("drops"))
        estimate = (f"~{predicted:,} tokens; its share of the quota is learned after a few runs "
                    f"({measured} measured so far)")
    if folders:
        estimate += ", plus whatever Gemini opens under --repo"

    spent = f"{args.model} → {model_id}" if args.model.lower() != model_id else model_id
    scope = f"reads {len(paths) + (stdin_text is not None)} file(s)" + (
        f" + {', '.join(short_path(Path(f)) for f in folders)} ({screened:,} files screened, {len(blocked)} blocked)"
        if folders else "")
    left = quota_text(rows) if rows else "quota left unknown"
    note(" · ".join(t for t in (f"agy · {spent}", left, f"this request {estimate}", scope, "read-only") if t))
    for warning in quota_warnings(rows):
        note(f"warning: {warning}")
    store.save()
    summary = f"{estimate}, on {model_id} from your Google AI plan (no API charge); {left}"
    if not gate(reasons, args.yes, args.estimate, summary):
        return

    agy_cleanup()
    # Run files live outside agy's working folder, which stays empty, so no run can see another's files
    # whatever agy allows in its workspace by default. Only the files named below are readable.
    run_dir = AGY_RUNS / (time.strftime("%Y%m%d-%H%M%S-") + os.urandom(3).hex())
    run_dir.mkdir(parents=True, exist_ok=True)

    def write(name: str, text: str) -> Path:
        path = run_dir / name
        path.write_text(text, encoding="utf-8")
        return path.resolve()

    files = [str(p) for p in paths]
    listed = list(files)
    if stdin_text is not None:
        is_diff = stdin_text.lstrip().startswith(("diff --git", "--- ", "Index: "))
        piped = write("stdin.diff" if is_diff else "stdin.txt", stdin_text)
        files.append(str(piped))
        listed.append(f"{piped} (piped in on stdin)")
    files += [p for p in earlier_files if p not in files]

    text = agy_prompt(prompt, args.system, listed, folders)
    prompt_arg = text
    # On Windows the question always goes in a file: a .cmd wrapper around agy would cut a multi-line argument.
    # GEMINI_AGY_PROMPT_FILE=1 does the same elsewhere (for other wrappers, and to test that path anywhere).
    if len(text) > AGY_INLINE_LIMIT or sys.platform == "win32" or os.environ.get("GEMINI_AGY_PROMPT_FILE") == "1":
        request = write("request.md", text)
        files.append(str(request))
        prompt_arg = f"Your full instructions are in {request}. Read that file in full and follow it."
    settings_path = run_dir / "settings.json"     # not readable by Gemini: only the files listed are
    settings_path.write_text(json.dumps({"agentMode": "", "permissions": {
        "allow": [f"read_file({p})" for p in files + folders],
        "deny": AGY_DENY + [f"read_file({p})" for p in blocked],
    }}, indent=1), encoding="utf-8")
    AGY_WORKSPACE.mkdir(parents=True, exist_ok=True)

    argv = [f"--print={prompt_arg}", "--model", model_id, "--settings", str(settings_path.resolve()), "--output-format", "json",
            "--print-timeout", f"{max(1, int(args.timeout))}s", "--disable-slash-commands"]
    if args.cont:
        argv += ["--conversation", args.cont]
    try:
        proc = run_agy(command, argv, args.timeout + 60, cwd=AGY_WORKSPACE)
    except subprocess.TimeoutExpired:
        die(f"agy gave no answer within {args.timeout:.0f}s. Ask again with a longer --timeout, or send less.")
    except KeyboardInterrupt:
        note("stopped; agy was interrupted and nothing came back")
        sys.exit(130)

    data = agy_json(proc.stdout)
    if args.raw:
        print(json.dumps(data, indent=2) if data else proc.stdout, file=sys.stderr)
    errors = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
    denied = [line for line in errors if re.search(r"permission|denied", line, re.I)]
    answer = str(data.get("response") or "").strip()
    status = str(data.get("status") or ("SUCCESS" if proc.returncode == 0 else "FAILED"))
    if data.get("conversation_id"):
        conversations = store.state.setdefault("agy_conversations", {})
        conversations[data["conversation_id"]] = {"files": files, "folders": folders, "on": today()}
        for old in sorted(conversations, key=lambda k: conversations[k].get("on", ""))[:-200]:
            del conversations[old]
        store.dirty = True
        store.save()
    if answer:
        print(answer)
    agy_report(data, model_id)
    agy_after(store, command, rows, family, raw, data)
    for line in denied:
        note(f"Gemini tried a blocked action: {line[:300]}")
    if answer and proc.returncode == 0 and status.upper() == "SUCCESS":
        return
    if not answer and any("auto-denied" in line for line in errors):
        die("no answer: Gemini tried to open something it wasn't given, and headless agy stops when that "
            f"happens ({denied[0][:300]}). Pass the file it needs with -f, or let it read a folder with "
            "--repo DIR, then ask again.")
    detail = "\n  ".join(errors[-6:]) or proc.stdout.strip()[-800:] or "no details"
    kind, advice = agy_problem(detail)
    die(f"agy did not finish (status {status}, exit {proc.returncode}): {detail}" + (f"\n  {advice}" if kind else ""))


def agy_version(command: list[str]) -> tuple[bool, str]:
    """(runs, version or error). Never dies, so doctor can finish its report."""
    try:
        proc = subprocess.run(command + ["--version"], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", stdin=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as err:
        return False, f"could not run it: {err}"
    if proc.returncode == 0 and proc.stdout.strip():
        return True, proc.stdout.strip().splitlines()[0]
    return True, "version unknown"


def print_agy_models(command: list[str], store: Store, show_all: bool, refresh: bool) -> None:
    items = agy_models(command, store, refresh=refresh)
    if show_all:
        print("Through agy (every model it offers you; this skill uses the Gemini ones):")
        for model_id in sorted(items):
            print(f"  {model_id:<40} {items[model_id]}")
        print()
        return
    print(f"Through agy: your Google AI plan's quota, no API charge (default {DEFAULT_TEXT_MODEL})")
    families = agy_families(items)
    for family in sorted(families, key=family_sort):
        levels = level_order(families[family]["levels"])
        default = agy_default_level(levels)
        sample = families[family]["levels"][default].rsplit("-", 1)[0]
        print(f"  {family:<9} {sample:<30} " + ", ".join(lvl + ("*" if lvl == default else "") for lvl in levels))
    rows, _ = agy_quota(command)
    if rows:
        print(f"  {quota_text(rows)}")
    print("* = the level used when none is given.\n")


def cmd_check_agy(args: argparse.Namespace, command: list[str]) -> None:
    store = Store()
    spec = args.spec or DEFAULT_TEXT_MODEL
    items = agy_models(command, store, refresh=args.refresh)
    model_id, family, level = agy_resolve(spec, None, items)
    levels = level_order((agy_families(items).get(family) or {}).get("levels") or [])
    rows = [
        ("request", f"{spec} → {model_id}"),
        ("route", "agy (Antigravity CLI) on your Google AI plan's quota, no API charge"),
        ("available", "yes, in agy's model list"),
        ("effort", level or "set by the model ID"),
    ]
    if levels:
        default = agy_default_level(levels)
        rows.append(("levels", ", ".join(lvl + ("*" if lvl == default else "") for lvl in levels) + "  (* = default)"))
    quota, error = agy_quota(command)
    if quota:
        rows.append(("quota", quota_text(quota) + " · resets " + ", ".join(
            f"{r['label']} {local_time(r['reset'])}" for r in quota if r["reset"])))
    elif quota is None:
        rows.append(("quota", f"unknown: {error or 'no details'}"))
    if args.probe:
        rows.append(("probe", "not needed with agy: its model list names every level it offers"))
    for label, value in rows:
        print(f"{label:<10} {value}")
    store.save()


# ---------------------------------------------------------------- commands

def cmd_ask(args: argparse.Namespace) -> None:
    route, command = pick_route(args.via, args.cont)
    if route == "agy":
        cmd_ask_agy(args, command)
        return
    if args.repo:
        die("--repo works on the agy route only; on the API, pass the files the question needs with -f")
    store = Store()
    prompt = read_prompt(args.prompt)
    context: list[str] = []
    images: list[dict] = []
    for name in args.file:
        if name == "-":
            if args.prompt == "-":
                die("stdin can be the prompt or a file, not both")
            context.append(f'<file path="stdin">\n{sys.stdin.read()}\n</file>')
            continue
        path = Path(name).expanduser()
        if not path.is_file():
            die(f"not a file: {name}")
        if (mimetypes.guess_type(path.name)[0] or "").startswith("image/"):
            images.append(image_part(path))
            continue
        data = path.read_bytes()
        if len(data) > MAX_TEXT_FILE_BYTES:
            die(f"{name} is over {MAX_TEXT_FILE_BYTES} bytes; send the relevant excerpt instead")
        context.append(f'<file path="{name}">\n{data.decode("utf-8", "replace")}\n</file>')
    text = "\n\n".join(context + [prompt])

    model_id, level, price, warnings, line = preflight(store, args.model, "text", args.thinking)
    tokens_in, counted = estimate_tokens(text) + 1500 * len(images), False
    if tokens_in >= COUNT_TOKENS_ABOVE:
        exact = count_tokens(model_id, text)
        if exact:
            tokens_in, counted = exact + 1500 * len(images), True
    effort = effective_level(store, model_id, level)
    if args.max_output is not None and not 1 <= args.max_output <= LONG_DECODE_CAP - tokens_in:
        die(f"--max-output must be between 1 and {LONG_DECODE_CAP - tokens_in:,} for this input")
    cap = output_cap(store, model_id, args.max_output)
    background = args.background
    if background is None:
        background = tokens_in >= BACKGROUND_INPUT_TOKENS or effort in ("high", "xhigh") or cap > SYNC_OUTPUT_CAP
    elif not background and cap > SYNC_OUTPUT_CAP:
        die(f"--max-output above {SYNC_OUTPUT_CAP:,} needs background mode; drop --no-background")
    guess = expected_output(tokens_in, effort, cap)
    estimate, stop = estimate_cost(tokens_in, guess, cap, price, model_id,
                                   what="input tokens" + (" (counted)" if counted else ""))
    if (effort in ("high", "xhigh") and tokens_in >= LARGE_INPUT_WARN) or guess >= 0.8 * cap:
        warnings.append(
            f"~{tokens_in:,} input tokens at {effort} effort: thinking counts toward the {cap:,}-token output cap "
            f"and may use all of it before any answer. Split the input, lower the effort (-t medium), or allow "
            f"more output (--max-output {min(2 * cap, LONG_DECODE_CAP - tokens_in)}, which costs more)")
    cost = expected_cost(tokens_in, guess, price)
    month, over_budget, budget_warning = budget_status(store, cost)
    if budget_warning:
        warnings.append(budget_warning)
    note(f"{line} · {estimate} · {month}" + (" · background" if background else ""))
    for warning in warnings:
        note(f"warning: {warning}")
    summary = (f"≈ {money(cost)} on {model_id}, billed to the API key" if cost is not None
               else f"~{tokens_in:,} input tokens on {model_id}, price unknown") + f"; {month}"
    if not gate([r for r in (stop, over_budget) if r], args.yes, args.estimate, summary):
        store.save()
        return

    body: dict = {
        "model": model_id,
        "input": [{"type": "text", "text": text}, *images] if images else text,
    }
    if args.system:
        body["system_instruction"] = args.system
    gen: dict = {}
    if level:
        gen["thinking_level"] = level
    if args.max_output is not None or background:
        gen["max_output_tokens"] = cap   # explicit, so a background run can't decode past the estimate
    if gen:
        body["generation_config"] = gen
    if args.cont:
        body["previous_interaction_id"] = args.cont

    try:
        resp = run_interaction(body, args.timeout, background)
    except ApiError as err:
        if err.status == 400 and level and re.search(r"thinking", err.message, re.I):
            record_effort(store, model_id, level, accepted=False)
            store.save()
            better = suggest_level(store, model_id, level)
            hint = f" Nearest level known to work: {better} (e.g. -m {model_id}-{better})." if better else ""
            die(f"{model_id} does not accept effort {level}: {err.message}{hint}")
        store.save()
        die(str(err))
    record_effort(store, model_id, level, accepted=True)
    store.save()

    if args.raw:
        print(json.dumps(redact(resp), indent=2), file=sys.stderr)
    if deliver(resp, price, cap, final=not args.continue_incomplete, store=store):
        return
    # The answer was cut off and the user asked to carry on: one more hop, with more room.
    note("the answer was cut off at the output cap; resuming it (--continue-incomplete)")
    cap, price = plan_resume(store, resp, None, level, args.yes)
    try:
        resp = run_interaction(resume_body(resp, level, cap), args.timeout, background=True)
    except ApiError as err:
        die(str(err))
    if args.raw:
        print(json.dumps(redact(resp), indent=2), file=sys.stderr)
    deliver(resp, price, cap, store=store)


def no_agy_id(iid: str) -> None:
    if UUID.fullmatch(iid):
        die(f"{iid} is an agy conversation id; agy answers in one go, so there is nothing to fetch or resume. "
            "Ask a follow-up with: gemini.py ask \"...\" -c ID")


def cmd_fetch(args: argparse.Namespace) -> None:
    no_agy_id(args.interaction_id)
    store = Store()
    try:
        resp = get_interaction(args.interaction_id)
        if args.wait:
            resp = wait_for(resp, args.timeout)
    except ApiError as err:
        die(str(err))
    if args.raw:
        print(json.dumps(redact(resp), indent=2), file=sys.stderr)
    if resp.get("status") in RUNNING:
        report(resp, None)
        die(f"still running; fetch it again later: gemini.py fetch {args.interaction_id}")
    model_id = resp.get("model") or ""
    images = [b for b in output_blocks(resp) if b["type"] == "image"]
    if images:
        note(f"this interaction holds {len(images)} image(s); --raw shows the response")
    deliver(resp, current_price(store, model_id), used_cap(store, resp), store=store)


def cmd_resume(args: argparse.Namespace) -> None:
    no_agy_id(args.interaction_id)
    store = Store()
    try:
        resp = get_interaction(args.interaction_id)
    except ApiError as err:
        die(str(err))
    if not can_resume(resp):
        status = resp.get("status") or "unknown"
        die(f"interaction {args.interaction_id} can't be resumed (status {status}"
            + (", no continuation token" if status in ("incomplete", "requires_continuation") else "") + ")")
    level = (args.thinking or "").lower() or (resp.get("generation_config") or {}).get("thinking_level")
    cap, price = plan_resume(store, resp, args.max_output, level, args.yes)
    try:
        new = run_interaction(resume_body(resp, level, cap), args.timeout, background=True)
    except ApiError as err:
        die(str(err))
    if args.raw:
        print(json.dumps(redact(new), indent=2), file=sys.stderr)
    deliver(new, price, cap, store=store)


def cmd_image(args: argparse.Namespace) -> None:
    store = Store()
    prompt = read_prompt(args.prompt)
    refs = [image_part(Path(p).expanduser()) for p in args.input]
    model_id, _, price, warnings, line = preflight(store, args.model, "image", None)
    cost = price.get("per_image") if price else None
    reasons = [f"{model_id} costs about ${cost:g} per image, over the ${MAX_COST:.2f} guard"] \
        if cost is not None and cost > MAX_COST else []
    month, over_budget, budget_warning = budget_status(store, cost)
    if over_budget:
        reasons.append(over_budget)
    if budget_warning:
        warnings.append(budget_warning)
    note(f"{line} · {month}")
    if args.size and args.size.upper() not in ("512", "1K"):
        warnings.append(f"the catalog price is for 1K images; {args.size} costs more")
    for warning in warnings:
        note(f"warning: {warning}")
    summary = (f"≈ {money(cost)} per image on {model_id}" if cost is not None else f"price unknown on {model_id}") \
        + f", billed to the API key; {month}"
    if not gate(reasons, args.yes, args.estimate, summary):
        store.save()
        return

    body: dict = {
        "model": model_id,
        "input": [{"type": "text", "text": prompt}, *refs] if refs else prompt,
    }
    fmt = {}
    if args.aspect:
        fmt["aspect_ratio"] = args.aspect
    if args.size:
        fmt["image_size"] = args.size
    if fmt:
        body["response_format"] = {"type": "image", **fmt}

    try:
        resp = api_request("POST", "/interactions", body, args.timeout)
    except ApiError as err:
        store.save()
        die(str(err))
    store.save()
    if args.raw:
        print(json.dumps(redact(resp), indent=2), file=sys.stderr)
    blocks = output_blocks(resp)
    images = [b for b in blocks if b["type"] == "image"]
    notes = [b["text"].strip() for b in blocks if b["type"] == "text" and b["text"].strip()]
    if not images:
        report(resp, None)
        reason = " ".join(notes) if notes else json.dumps(redact(resp))[:3000]
        die(f"no image in the response: {reason}")
    for index, image in enumerate(images):
        if not image.get("data"):
            print(image.get("uri") or "(image block without data)")
            continue
        data = base64.b64decode(image["data"])
        mime = sniff_image_mime(data) or image.get("mime_type") or "image/png"
        path = output_path(args.out, index, len(images), IMAGE_EXT.get(mime, ".png"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        print(path)
    for text in notes:
        note(f"model said: {text}")
    tail = [usage_text(resp.get("usage"))]
    if cost is not None:
        record_spend(store, cost * len(images), resp.get("id"))
        tail.append(f"cost ≈ {money(cost * len(images))}")
    month, _, budget_warning = budget_status(store, None)
    tail.append(month)
    if resp.get("id"):
        tail.append(f"interaction_id={resp['id']}")
    note(" · ".join(t for t in tail if t))
    if budget_warning:
        note(f"warning: {budget_warning}")


def cmd_check(args: argparse.Namespace) -> None:
    if not args.image:
        route, command = pick_route(args.via)
        if route == "agy":
            cmd_check_agy(args, command)
            return
    store = Store()
    kind = "image" if args.image else "text"
    spec = args.spec or (DEFAULT_IMAGE_MODEL if args.image else DEFAULT_TEXT_MODEL)
    live = live_models(store, refresh=args.refresh)
    model_id, effort, alias = resolve(spec, kind, store, live)
    level = effort
    info = (live or {}).get(model_id) or {}
    entry = store.model_entry(model_id)
    price = current_price(store, model_id)
    warnings = catalog_warnings(store, model_id, price)
    rows = [("request", f"{spec} → {model_id}" + (f" (newest stable {alias})" if alias else ""))]
    if live is None:
        rows.append(("available", "unverified: the model list could not be fetched"))
    else:
        limits = ""
        if info.get("input_limit"):
            limits = f" · limits {info['input_limit']:,} in / {info.get('output_limit') or 0:,} out tokens"
        rows.append(("available", f"yes, in Google's live list for your key{limits}"))
    if kind == "text":
        phrase, effort_warnings = effort_summary(store, model_id, level)
        warnings += effort_warnings
        rows.append(("effort", phrase))
        documented = entry.get("effort")
        learned = learned_effort(store, model_id)
        rows.append(("levels", (
            f"docs: {', '.join(documented) if documented else 'unknown'}"
            + (f" (default {entry['default_effort']})" if entry.get("default_effort") else "")
            + f" · accepted: {', '.join(learned['ok']) or 'none yet'}"
            + f" · rejected: {', '.join(learned['rejected']) or 'none'}"
        )))
    rows.append(("price", price_text(price) + (f" (catalog checked {store.catalog.get('verified_on')})" if price else "")))
    if entry.get("use_for"):
        rows.append(("use for", entry["use_for"]))
    for label, value in rows:
        print(f"{label:<10} {value}")
    status = 0
    if args.probe and kind == "text":
        body: dict = {"model": model_id, "input": "Reply with just: ok"}
        if level:
            body["generation_config"] = {"thinking_level": level}
        try:
            resp = api_request("POST", "/interactions", body, 120)
            record_effort(store, model_id, level, accepted=True)
            cost = token_cost(resp.get("usage"), price)
            print(f"{'probe':<10} accepted" + (f" (cost ≈ {money(cost)})" if cost is not None else ""))
        except ApiError as err:
            if err.status == 400 and level and re.search(r"thinking", err.message, re.I):
                record_effort(store, model_id, level, accepted=False)
                better = suggest_level(store, model_id, level)
                print(f"{'probe':<10} REJECTED: {err.message}" + (f" Nearest working level: {better}." if better else ""))
            else:
                print(f"{'probe':<10} failed: {err}")
            status = 1
    for warning in warnings:
        print(f"{'warning':<10} {warning}")
    store.save()
    sys.exit(status)


def cmd_models(args: argparse.Namespace) -> None:
    store = Store()
    route, command = pick_route(args.via)
    if route == "agy":
        print_agy_models(command, store, args.all, args.refresh)
        if (args.via or VIA) == "agy":
            store.save()
            return
        if not find_api_key()[0]:
            print("The API route (images, --via api) needs an API key; none is set, so its models aren't listed.")
            store.save()
            return
        print("Through the Gemini API: billed to your key; images always go this way")
    live = live_models(store, refresh=args.refresh)
    if args.all:
        if live is None:
            die("the live model list is unavailable")
        for model_id in sorted(live):
            info = live[model_id]
            print(f"{model_id:<48} thinking={'yes' if info.get('thinking') else 'no ':<3} "
                  f"in={info.get('input_limit') or '?'} out={info.get('output_limit') or '?'}")
        store.save()
        return
    unpriced = []
    for kind, title, default in (("text", "Text models", DEFAULT_TEXT_MODEL), ("image", "Image models", DEFAULT_IMAGE_MODEL)):
        print(f"{title} (default {default})")
        for alias in FAMILIES[kind]:
            model_id = newest(kind, alias, live)
            if not model_id:
                print(f"  {alias:<9} (no stable model in the live list)")
                continue
            if current_price(store, model_id) is None:
                unpriced.append(model_id)
            entry = store.model_entry(model_id)
            details = [price_text(current_price(store, model_id))]
            if kind == "text":
                levels = entry.get("effort")
                learned = learned_effort(store, model_id)
                level_text = ", ".join(
                    lvl + ("*" if lvl == entry.get("default_effort") else "") for lvl in (levels or [])
                ) or "effort levels unknown"
                if learned["rejected"]:
                    level_text += f" (rejected: {', '.join(learned['rejected'])})"
                details.insert(0, level_text)
            print(f"  {alias:<9} {model_id:<30} {' · '.join(details)}")
            if entry.get("use_for"):
                print(f"  {'':<9} {entry['use_for']}")
        print()
    age = days_since(store.catalog.get("verified_on"))
    fetched = (store.state.get("model_list") or {}).get("fetched_at")
    print("* = model's default effort. Model names are live from Google"
          + (f" (fetched {time.strftime('%Y-%m-%d %H:%M', time.localtime(fetched))})" if fetched and live else " (unavailable)")
          + f"; prices and effort docs from {short_path(store.catalog_path)}, checked {store.catalog.get('verified_on', 'never')}"
          + (f" ({age} days ago)" if age is not None else "") + ".")
    if age is None or age > PRICE_STALE_DAYS:
        print("warning: the catalog is stale; refresh it.")
    if unpriced:
        print(f"warning: catalog.json has no price for {', '.join(unpriced)}; refresh the catalog.")
    store.save()


def cmd_doctor(args: argparse.Namespace) -> None:
    store = Store()
    key, source = find_api_key()
    platform = "linux" if sys.platform.startswith("linux") else sys.platform
    if key:
        key_text = f"found in {source}"
    else:
        key_text = "MISSING: set GEMINI_API_KEY" + (f", or run: {KEY_SETUP[platform]}" if platform in KEY_SETUP else "")
    age = days_since(store.catalog.get("verified_on"))
    command = agy_command()
    agy_runs, agy_text = agy_version(command) if command else (False, "")
    if VIA == "api":
        route_text = "api"
    elif VIA == "agy":
        route_text = "agy" + ("" if command else " (NOT FOUND: install agy or change the route)")
    else:
        route_text = f"{VIA} → " + ("agy for questions, the API for images" if command else "API (agy not found)")
    rows = [
        ("version", f"gemini.py {__version__} · Python {sys.version.split()[0]} · {sys.platform}"),
        ("script", short_path(Path(__file__).resolve())),
        ("route", route_text),
        ("agy", f"{short_path(Path(command[-1]))} · {agy_text}" if command else
                "not found (optional: the Antigravity CLI asks Gemini on your Google AI plan's quota)"),
        ("api key", key_text),
        ("config", short_path(CONFIG_PATH) + ("" if CONFIG_PATH.exists() else " (not created; built-in defaults)")),
        ("defaults", f"text {DEFAULT_TEXT_MODEL} · image {DEFAULT_IMAGE_MODEL}"),
        ("limits", f"API ${MAX_COST:.2f} a request"
                   + (f", ${MONTHLY_BUDGET:g} a month" if MONTHLY_BUDGET is not None else ", no monthly budget")
                   + (f" · agy {MAX_QUOTA:g}% of a quota window a request" if MAX_QUOTA is not None else " · agy: no per-request limit")
                   + (f", warn under {QUOTA_WARN:g}% left" if QUOTA_WARN is not None else "")
                   + f" · confirm {CONFIRM}"),
        ("spend", budget_status(store, None)[0] + " on the API (as tallied by this script) · agy quota estimate: "
                  + (f"learned from {sum(1 for s in agy_samples(store) if s.get('drops'))} measured runs"
                     if agy_rates(store, "") else
                     f"not learned yet ({sum(1 for s in agy_samples(store) if s.get('drops'))} runs measured)")),
        ("catalog", f"{short_path(store.catalog_path)} · checked {store.catalog.get('verified_on', 'never')}"
                    + (f" ({age} days ago)" if age is not None else "")),
        ("state", short_path(STATE_PATH)),
    ]
    for label, value in rows:
        print(f"{label:<10} {value}")
    agy_ok = False
    if command and agy_runs:
        quota, error = agy_quota(command)
        if quota is not None:
            agy_ok = True
            print(f"{'agy quota':<10} " + (quota_text(quota) if quota else "signed in; no Gemini rows in `agy usage`"))
        else:
            kind, advice = agy_problem(error)
            print(f"{'agy quota':<10} unavailable: {error or 'no details'}" + (f"\n{'':<10} {advice}" if kind else ""))
    live = None
    if key:
        live = live_models(store, refresh=True)
        print(f"{'api':<10} " + (f"reachable · {len(live)} models available to your key" if live else "model list unavailable (see above)"))
    elif agy_ok and VIA != "api":
        print(f"{'api':<10} no key: needed only for images and --via api")
    store.save()
    # Healthy means the configured route for questions works.
    healthy = {"agy": agy_ok, "api": bool(live)}.get(VIA, agy_ok or bool(live))
    sys.exit(0 if healthy else 1)


def cmd_catalog(args: argparse.Namespace) -> None:
    """Print the path of the user's editable catalog, creating or updating it from the bundled one."""
    bundled = load_json(BUNDLED_CATALOG, {})
    user = load_json(USER_CATALOG, {})
    if not bundled and not user:
        die(f"no catalog found at {BUNDLED_CATALOG}")
    if not user or str(bundled.get("verified_on", "")) > str(user.get("verified_on", "")):
        USER_CATALOG.parent.mkdir(parents=True, exist_ok=True)
        if user:
            USER_CATALOG.with_suffix(".json.bak").write_text(json.dumps(user, indent=2) + "\n")
            note(f"the bundled catalog was newer; replaced your copy (old one kept as {short_path(USER_CATALOG.with_suffix('.json.bak'))})")
        else:
            note("created your editable copy from the bundled catalog")
        USER_CATALOG.write_text(json.dumps(bundled, indent=2) + "\n")
    print(USER_CATALOG)


def main() -> None:
    # Agents read this through pipes, which default to the locale encoding on Windows; keep output UTF-8.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    parser = argparse.ArgumentParser(
        prog="gemini.py",
        description="Ask Gemini through the Antigravity CLI (agy) or the Gemini API, or generate and edit images "
                    "through the Gemini API.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    text_aliases = ", ".join(FAMILIES["text"])
    image_aliases = ", ".join(FAMILIES["image"])

    ask = sub.add_parser("ask", help="ask a Gemini text model")
    ask.add_argument("prompt", help='the question, or "-" to read it from stdin')
    ask.add_argument("-f", "--file", action="append", default=[],
                     help='file to include as context; repeatable; "-" reads stdin; images are attached as images')
    ask.add_argument("-m", "--model", default=DEFAULT_TEXT_MODEL,
                     help=f"alias ({text_aliases}; newest live version is used) or a full model ID, "
                          f"optionally with an effort suffix such as neon-high; default {DEFAULT_TEXT_MODEL}")
    ask.add_argument("-s", "--system", help="system instruction")
    ask.add_argument("-t", "--thinking", help="effort level, e.g. low, medium, high, xhigh (overrides a -m suffix)")
    ask.add_argument("-c", "--continue", dest="cont", metavar="ID",
                     help="continue an earlier conversation (the interaction_id or conversation_id printed on stderr)")
    ask.add_argument("--repo", action="append", default=[], metavar="DIR",
                     help="agy route: also let Gemini open other files under DIR, read-only; secret-looking files, "
                          "dependencies and .git stay blocked")
    ask.add_argument("--max-output", type=int, metavar="N",
                     help=f"most output tokens, thinking included (default {SYNC_OUTPUT_CAP:,}); above that runs in the background")
    ask.add_argument("--background", dest="background", action="store_true", default=None,
                     help="create the interaction, then poll it, so a dropped connection loses nothing "
                          f"(automatic from {BACKGROUND_INPUT_TOKENS:,} input tokens, or at high or xhigh effort)")
    ask.add_argument("--no-background", dest="background", action="store_false", help="hold one connection open instead")
    ask.add_argument("--continue-incomplete", action="store_true",
                     help="if the answer is cut off at the output cap, resume it once with more room (cost-guarded)")
    ask.set_defaults(handler=cmd_ask, background=None)

    fetch = sub.add_parser("fetch", help="get the result of an interaction by id, e.g. after a dropped connection")
    fetch.add_argument("interaction_id")
    fetch.add_argument("--no-wait", dest="wait", action="store_false", help="don't wait if it is still running")
    fetch.set_defaults(handler=cmd_fetch)

    resume = sub.add_parser("resume", help="continue an answer that was cut off at the output cap")
    resume.add_argument("interaction_id")
    resume.add_argument("--max-output", type=int, metavar="N",
                        help="most output tokens for the resumed part (default: twice what was used, at least 65,536)")
    resume.add_argument("-t", "--thinking", help="effort level (default: as before)")
    resume.add_argument("--yes", action="store_true", help="the user approved a request over the cost guard")
    resume.set_defaults(handler=cmd_resume)

    image = sub.add_parser("image", help="generate or edit an image")
    image.add_argument("prompt", help='what to draw or change, or "-" to read it from stdin')
    image.add_argument("-o", "--out", help="output file or directory (default: ./gemini-<time>.<ext>); never overwrites")
    image.add_argument("-i", "--input", action="append", default=[],
                       help="reference or source image to edit; repeatable (up to 14)")
    image.add_argument("-m", "--model", default=DEFAULT_IMAGE_MODEL,
                       help=f"alias ({image_aliases}) or a full model ID; default {DEFAULT_IMAGE_MODEL}")
    image.add_argument("--aspect", help="1:1, 2:3, 3:2, 3:4, 4:3, 4:5, 5:4, 9:16, 16:9, 21:9 (more on some models)")
    image.add_argument("--size", help="1K, 2K or 4K (512 on some models)")
    image.set_defaults(handler=cmd_image)

    for p in (ask, image):
        p.add_argument("--yes", action="store_true",
                       help="the user approved this request (over a limit, or with confirm set to always)")
        p.add_argument("--estimate", action="store_true",
                       help="send nothing: print what the request would cost (API) or use of the plan's quota (agy), "
                            "and whether it needs the user's OK")
    for p in (ask, image, fetch, resume):
        p.add_argument("--timeout", type=float, default=1800,
                       help="seconds to wait for the answer (default 1800; a background run carries on after it)")
        p.add_argument("--raw", action="store_true", help="also print the full JSON response to stderr")

    check = sub.add_parser("check", help="preflight a model and effort without sending a prompt")
    check.add_argument("spec", nargs="?", help=f"e.g. neon-high, carbon, gemini-4-neon (default {DEFAULT_TEXT_MODEL})")
    check.add_argument("--image", action="store_true", help=f"check an image model (default {DEFAULT_IMAGE_MODEL})")
    check.add_argument("--probe", action="store_true", help="send a tiny prompt to confirm the effort level live (costs a fraction of a cent)")
    check.add_argument("--refresh", action="store_true", help="refetch the live model list first")
    check.set_defaults(handler=cmd_check)

    models = sub.add_parser("models", help="list model families, effort levels and prices")
    models.add_argument("--all", action="store_true", help="every model ID in Google's live list")
    models.add_argument("--refresh", action="store_true", help="refetch the live model list first")
    models.set_defaults(handler=cmd_models)

    for p in (ask, check, models):
        p.add_argument("--via", choices=["auto", "agy", "api"],
                       help=f"agy: the Antigravity CLI, on your Google AI plan's quota; api: the Gemini API, billed to "
                            f"your key; auto: agy if it is installed (default {VIA})")

    doctor = sub.add_parser("doctor", help="check the setup: key, config, catalog and API access")
    doctor.set_defaults(handler=cmd_doctor)

    catalog = sub.add_parser("catalog", help="print the path of your editable catalog.json, creating it if needed")
    catalog.set_defaults(handler=cmd_catalog)

    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    main()
