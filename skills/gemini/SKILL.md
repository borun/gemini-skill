---
name: gemini
description: Consult Google Gemini for a second opinion, code review or analysis, through the Antigravity CLI (agy) on the user's Google AI plan or through the Gemini API, or generate and edit images with Nano Banana via the Gemini API. Use when asked to ask or consult Gemini.
license: MIT
compatibility: Needs python3 (3.9+). Questions go through the Antigravity CLI (agy, signed in) or the Gemini API (an API key and outbound HTTPS to generativelanguage.googleapis.com). Images need the API.
---

# Gemini via agy or the Gemini API

Engine: `python3 ${CLAUDE_SKILL_DIR}/scripts/gemini.py`. It uses only the Python standard library.

`${CLAUDE_SKILL_DIR}` is the folder that contains this SKILL.md. Claude Code fills it in for you; in other tools, use that folder's path. On Windows, use `python` instead of `python3`.

## Two routes

- **agy**: the official Antigravity CLI, run headless on the quota of the user's Google AI plan. There's no API charge, but the quota is limited (5-hour and weekly windows). `ask` uses this route whenever `agy` is installed. Each run is read-only. Gemini can read only the files you pass with `-f`, plus, with `--repo DIR`, one folder with its secret-looking files, dependencies and `.git` blocked. File writes, shell commands, the web and MCP tools are blocked.
- **API**: the Gemini API, billed per token to the user's API key. It's used for images, when agy isn't installed, for follow-ups to an API conversation, and with `--via api`.

**Never switch to the paid API on your own.** If agy fails (quota used up, not signed in), tell the user and add `--via api` only with their OK.

The script keeps itself current, so nothing here needs editing when Google ships or retires models:
- **Model names** are resolved against the live model list: agy's (`agy models`) or Google's API list for the user's key, cached for a day. An alias such as `neon` always means the newest stable Neon.
- **Effort levels**: agy lists every level it offers per model. On the API, what's accepted or rejected is remembered and reported next time.
- **Prices** (API only) aren't published by the API, so they live in a dated `catalog.json`. Scheduled price changes apply on their date.

## Standard procedure for every Gemini request

1. **Turn the request into a model spec and a route.** "Consult Gemini Neon High" becomes `-m neon-high`; "ask Carbon" becomes `-m carbon`. If the user names a route, honour it: "via the API", "use my API key" or "the paid API" becomes `--via api`; "through agy", "Antigravity" or "my subscription/plan" becomes `--via agy`. Saying so is their OK for that request. With no route named, leave out `--via` so the configured default applies. With no model named, leave out `-m` to use the configured default. On agy, a family without a level runs at `high` (or the highest level below it). For images, the default is `nb`; use `pro` for text-heavy images. If the user names something you don't recognise, run `models` and pick from it, or ask. agy offers fewer families than the API; `models` lists both.
2. **Write a self-contained prompt.** Gemini sees none of this conversation. Give the goal, the constraints, the relevant files through `-f`, and the shape of answer you want (for example "list concrete bugs with file and line; say NONE if there are none").
   - On agy, if the question needs surrounding code (callers, related modules), add `--repo <project folder>` so Gemini can open what it needs, read-only. Don't use `--repo` on a folder that holds data the user called sensitive.
   - Send only what the question needs. Never send `.env` files, keys, credentials, or anything the user called sensitive: the data leaves the machine.
3. **Estimate, tell the user, then run.** Every time, first run the exact command with `--estimate` added. It sends nothing and costs nothing. It prints an `estimate:` line and a verdict on stdout.
   - **Tell the user the estimate in one line before sending**, in your own words. On the API: "about $0.03 on Gemini 4 Neon, billed to your API key ($1.20 spent this month)". On agy: "about 2% of your 5-hour quota (61% left), no API charge". If agy's share isn't learned yet, give its token guess and say the share is learned after a few runs.
   - `within the limits: OK to send`: send the request (the same command without `--estimate`) right after telling them.
   - `needs the user's OK first: <reasons>`: stop. Tell the user the estimate and the reasons, and ask. Rerun with `--yes` only after they agree. The reasons can be: over the per-request cost guard ($0.50 by default), over the monthly API budget, over agy's per-request limit (5% of a quota window by default), a request that may use up what's left of a quota window, or the user's setting that every request waits for their OK.
   - Pass on every `warning:` line, with its reset time or budget: quota running low (under 20% left by default), API budget nearly used (80%), or a large input at high effort that may use up the output cap on thinking (suggest splitting the input or `-t medium`).
   - The preflight checks: on **agy**, the model, the quota left, this request's estimated share, and what Gemini may read; a used-up quota stops the run with its reset time. On the **API**, the model must be in Google's live list for this key (otherwise it stops and suggests close matches); it states whether the effort level was accepted before, is in Google's docs, or is not yet verified; and it shows the price, the estimate (input counted exactly for large inputs, plus the likely thinking and answer) and this month's spend. Large or high-effort API requests run in the background (created, then polled), so a dropped connection loses nothing.
4. **Act on what it reports. Never substitute silently.**
   - The model is missing, or the effort is rejected: tell the user and offer the suggestion it prints (for example, Carbon has no `xhigh`, so it suggests `high`). Rerun only with their OK, unless they already said to use the closest.
   - `"neon" now means X (was Y)`: Google released a newer version. Mention it in one line.
   - **agy isn't signed in:** ask the user to run `agy login` in their own terminal. Never sign in for them, and never read or copy agy's login or token files.
   - **agy quota used up, or a usage limit hit:** tell the user when it resets. Offer `--via api`, and say it is billed to their API key; run it only with their OK.
   - **"Gemini tried to open something it wasn't given":** headless agy stops when Gemini reaches for an unlisted file. Pass the file with `-f`, or use `--repo DIR`, then ask again.
   - **"Gemini tried a blocked action":** it tried to edit, run a command or browse. The answer still stands; mention it in one line.
   - API only: `refresh the catalog` (a price is missing, or prices are over 30 days old): do the refresh below, and tell the user what changed.
   - API only: 403 or 429 errors. The hint names the likely cause (a model that needs a billing-enabled key, or a rate limit); pass it on.
   - API only: **`incomplete`**. The answer hit the output cap (thinking counts toward it), often before any text was written. The `[gemini]` line shows what the call cost; tell the user that and the cause. Offer to resume (`resume ID`, which prints its own estimate and asks for `--yes` above the guard), to lower the effort, or to split the input. Resume only with their OK, unless they already asked for `--continue-incomplete`.
   - API only: **connection lost, or the wait was interrupted.** Never send the request again (it may already be paid for). Run the `fetch ID` command the script printed.
5. **Report back.** Give Gemini's answer, attributed ("Gemini 4 Neon says…"). Then give your own assessment: check its claims against the code, and say which points you agree or disagree with and why. Finish with what it used: on the API, the cost and this month's spend; on agy, the tokens and the quota before → after (the `quota after:` line). Repeat any `warning:` line from the run.

Every call spends the user's money (API) or their limited plan quota (agy). You may suggest a Gemini cross-check for a high-stakes change, but run it only after the user agrees, and never call it in a loop. Never add `--yes` on your own: it means the user approved this request. Google's terms allow agy as a tool or subagent, one consultation at a time. They don't allow it as a model backend for another agent's loop.

## Commands

```
python3 ${CLAUDE_SKILL_DIR}/scripts/gemini.py ask "QUESTION" [-f FILE ...] [-m MODEL[-EFFORT]] [-t LEVEL] [-s SYSTEM] [-c ID]
        [--via auto|agy|api] [--repo DIR] [--estimate] [--yes]
        [--max-output N] [--background | --no-background] [--continue-incomplete]
python3 ${CLAUDE_SKILL_DIR}/scripts/gemini.py fetch ID
python3 ${CLAUDE_SKILL_DIR}/scripts/gemini.py resume ID [--max-output N] [--yes]
python3 ${CLAUDE_SKILL_DIR}/scripts/gemini.py image "PROMPT" [-o OUT] [-i IMAGE ...] [-m MODEL] [--aspect 16:9] [--size 2K] [--estimate] [--yes]
python3 ${CLAUDE_SKILL_DIR}/scripts/gemini.py check [MODEL[-EFFORT]] [--via ...] [--image] [--probe]
python3 ${CLAUDE_SKILL_DIR}/scripts/gemini.py models [--via ...] [--all] [--refresh]
python3 ${CLAUDE_SKILL_DIR}/scripts/gemini.py doctor
python3 ${CLAUDE_SKILL_DIR}/scripts/gemini.py catalog
```

- `-m` takes an alias, optionally with an effort suffix (`neon-high`, `carbon-medium`). Text aliases: `carbon`, `neon`, `hydrogen` on both routes; `helium` on agy; `argon`, `flash` and `lite` on the API. Image aliases: `nb`, `pro`, `flash`, `lite`. A full model ID pins an exact version, e.g. `gemini-4-neon-high`. `-t` sets the effort and overrides a suffix.
- Rough roles, which stay stable across versions: Carbon is the strongest reasoner (hardest reviews), Neon is fast frontier, Argon is efficient reasoning, Hydrogen is cheaper everyday work and works on free-tier keys, Flash is quick and cheap. Run `models` for the current versions, effort levels and prices.
- `--via agy` or `--via api` picks a route. `auto`, the default, uses agy when it's installed.
- `--repo DIR` (agy only) lets Gemini open other files under DIR, read-only. Secret-looking files (`.env`, keys, credentials), `.ssh`-style folders, dependencies (`node_modules`, virtualenvs), `.git` and symlinks stay blocked. The home folder and anything above it are refused, as is a folder inside `.ssh` or `.git`. If it refuses a folder because a path has `* ? [ ] ( )` in it, pass the needed files with `-f` instead.
- `-f -` reads stdin, e.g. `git diff | python3 ${CLAUDE_SKILL_DIR}/scripts/gemini.py ask "Review this diff" -f -`. On agy, piped text is saved to a file Gemini may read. Image files passed with `-f` are attached as images.
- The id for a follow-up is printed on stderr: `conversation_id=` (agy) or `interaction_id=` (API). Pass it to `-c` to ask in the same conversation; the follow-up goes to the route the conversation is on.
- `check SPEC` previews a request without sending a prompt. `--probe` (API only) confirms an effort level live with a tiny prompt, which costs a fraction of a cent; a rejection is free.
- `doctor` checks the setup: the route, agy and its quota, where the API key was found (never its value), the config, the catalog and API access. Run it first when something fails.
- `--estimate` (`ask`, `image`) sends nothing: it prints the estimate and whether the request needs the user's OK. `--yes` means the user approved this request; use it only after they did.
- `--timeout` (default 1800 s) is how long the script waits.
- API only:
  - `--max-output N` sets the output cap, thinking included (default 65,536; 32,768 for Carbon and Argon). Above 65,536 the request runs in the background, up to about 1M tokens minus the input. More room costs more.
  - `fetch ID` gets a result by interaction id, waiting while it still runs.
  - `resume ID` continues an answer cut off at the output cap, with more room. It bills the input and everything generated so far again (mostly at the cached rate) plus the new output.
  - A background run carries on at Google after `--timeout`; `fetch` gets it later.
- Images come back as JPEG, so give `-o` a `.jpg` name or no extension. The script never overwrites a file. Choose `-o` on purpose: where the image belongs in the project, or a scratch folder for drafts. Look at the image before showing it to the user, and pass it back with `-i` to refine it.

## Refreshing the catalog (only when the script asks)

1. Run `catalog`. It prints the path of the user's editable copy, creating it from the bundled one if needed. Edit that file, never the bundled copy.
2. Read https://aistudio.google.com/docs/pricing, https://aistudio.google.com/docs/thinking and https://aistudio.google.com/docs/models.
3. For each model `models --via api` lists, update `input` and `output` (USD per 1M tokens, paid tier), any scheduled `changes`, `effort`, `default_effort` and `use_for`; for image models, `per_image`. Add new model IDs, remove retired ones, and set `verified_on` to today.
4. Run `models --via api` and confirm it shows no warnings. Tell the user what changed.

## Setup problems

- agy not found: the agy route needs the Antigravity CLI installed and signed in (`agy login`, run by the user). If it's installed outside PATH, set `GEMINI_AGY` (or `agy_path` in the config) to its path. Without agy, questions use the API.
- No API key (needed for images and the API route): ask the user to set `GEMINI_API_KEY`, or to store the key in the system keychain themselves. On macOS that's `security add-generic-password -a "$USER" -s gemini-api-key -w`; on Linux, `secret-tool store --label="Gemini API key" service gemini-api-key`. Never ask them to paste the key into the chat.
- Defaults live in `~/.config/gemini-skill/config.json`, e.g. `{"default_model": "neon-high", "default_image_model": "nb", "max_cost": 0.5, "via": "auto"}`. The environment variables `GEMINI_DEFAULT_MODEL`, `GEMINI_DEFAULT_IMAGE_MODEL`, `GEMINI_MAX_COST` and `GEMINI_VIA` take precedence. `max_cost` is the cost guard for one API request: input plus the likely thinking and answer.
- Usage safeguards, set the same way: `monthly_budget` / `GEMINI_MONTHLY_BUDGET` (USD of API spend a month, as this script tallies it; none by default), `max_quota` / `GEMINI_MAX_QUOTA` (the most of an agy quota window one request may use, default 5 percent), `quota_warn` / `GEMINI_QUOTA_WARN` (warn when a window has less left, default 20 percent), and `confirm` / `GEMINI_CONFIRM` (`over-limit`, the default, or `always`, which makes every request wait for the user's OK). `doctor` shows them, this month's API spend, and how far agy's quota estimate has been learned. The 1.0 names `max_input_cost` and `GEMINI_MAX_INPUT_COST` still work. `GEMINI_AGY=none` turns the agy route off.
- Learned state (cached model lists, accepted and rejected effort levels, alias history, agy conversations, agy quota measurements, the monthly API tally) is in `~/.cache/gemini-skill/state.json`. agy's files are in `~/.cache/gemini-skill/agy/`: an empty working folder, and a folder per run (piped-in text, long questions, the settings) that is deleted after 14 days. Deleting either is safe.
- `--raw` also prints the full JSON response to stderr (base64 data shortened on the API).
