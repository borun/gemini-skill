# gemini-skill

[![tests](https://github.com/borun/gemini-skill/actions/workflows/test.yml/badge.svg)](https://github.com/borun/gemini-skill/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

An [Agent Skill](https://agentskills.io) that lets your coding agent **consult Google Gemini** for second opinions, code reviews and offloaded analysis, and **generate or edit images** with Nano Banana.

Questions go one of two ways:
- **Through the Antigravity CLI (`agy`)**, on the quota of your Google AI plan (Pro or Ultra), with no API charge. It runs read-only.
- **Through the official Gemini API**, with your own API key, billed per token. Images always go this way.

It works in Claude Code, OpenAI Codex, Cursor, GitHub Copilot, Gemini CLI, OpenCode, Goose, Amp, Devin Desktop (Windsurf), and any agent that can run a shell command.

```
You:    Consult Gemini Neon High about this migration plan.
Agent:  [gemini] agy · neon-high → gemini-4-neon-high · quota left: weekly 96%, 5-hour 88% · reads 1 file(s) · read-only
        [gemini] agy gemini-4-neon-high · tokens in=24,310 out=640 thought=1,210 · 41s · on your Google AI plan's quota, no API charge
        Gemini 4 Neon says the backfill should run before the constraint is added. I agree: …
```

## Why this skill

- **It uses the plan you already pay for.** With `agy` installed and signed in, questions run on your Google AI plan's quota. Without it, or with `--via api`, they go to the Gemini API. The skill never switches to the paid API on its own when agy fails.
- **agy runs read-only.** Headless agy edits files and runs commands by default. This skill passes a per-run settings override that blocks file writes, shell commands, the web and MCP tools, and lets Gemini read only the files you name. `--repo DIR` opens one folder too, with secret-looking files, dependencies and `.git` still blocked.
- **It doesn't go stale.** Model names come from the live model list (agy's, or Google's for your key), so `neon` always means the newest stable Neon. You get a one-line notice when Google ships a new version. Effort levels are judged by the API itself, and what it accepts or rejects is remembered.
- **It tells you before it spends.** Every request is estimated first (dollars on the API, share of your plan's quota on agy), and the agent tells you before sending. Requests over your limits wait for your OK, and low quota or a nearly used budget gets a warning. See [Usage safeguards](#usage-safeguards). On agy, the model and its effort level are checked against agy's list, and a used-up quota stops the run with its reset time. On the API, every request is checked first: does the model exist for your key, is the effort level known to work, and what will it cost? The estimate covers the input (counted exactly by the API for large inputs) and the likely thinking and answer. A cost guard ($0.50 by default) stops oversized requests until you agree, and a large input at high effort gets a warning that thinking may use up the output cap.
- **Long requests don't get lost.** Large or high-effort requests run in the background: the interaction is created, then polled, so a dropped connection costs nothing. An answer cut off at the output cap can be resumed instead of paid for twice.
- **It tells you the cost.** Every API call ends with the token count and an estimated cost, and scheduled price changes apply automatically on their date. Every agy call ends with the token count and the plan quota left.
- **It keeps your key safe.** The key comes from an environment variable or your system keychain, and is never pasted into the chat or printed.
- **It needs nothing extra.** It's one Python file using only the standard library, and runs on Python 3.9+ on macOS, Linux and Windows.

## Requirements

- Python 3.9 or later (`python3`; on Windows, `python`).
- For questions, either or both of these:
  - The [Antigravity CLI](https://antigravity.google/docs/cli/) (`agy`), signed in with a Google account on a Google AI plan.
  - A Gemini API key (below).
- For images, a Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey), and outbound HTTPS to `generativelanguage.googleapis.com`.
  - Free-tier keys can use Hydrogen and Flash.
  - Neon, Carbon, Argon and all the image models need a key with billing enabled.

## 1. Install

### Claude Code: as a plugin (recommended)

In a Claude Code session:

```
/plugin marketplace add borun/gemini-skill
/plugin install gemini@gemini-skill
```

Or from a shell:

```bash
claude plugin marketplace add borun/gemini-skill
```

```bash
claude plugin install gemini@gemini-skill
```

To update later, run `claude plugin marketplace update gemini-skill`, then `claude plugin update gemini@gemini-skill`.

### Claude Code: as a plain skill

```bash
git clone https://github.com/borun/gemini-skill.git ~/src/gemini-skill
```

```bash
ln -s ~/src/gemini-skill/skills/gemini ~/.claude/skills/gemini
```

To update later, run `git -C ~/src/gemini-skill pull`.

### Other agents

With the [`skills` CLI](https://github.com/vercel-labs/skills), which needs Node.js 22.20+, this detects your installed agents and asks which ones to install into:

```bash
npx skills add borun/gemini-skill -g
```

With the [GitHub CLI](https://cli.github.com/manual/gh_skill_install) (replace `codex` with your agent):

```bash
gh skill install borun/gemini-skill gemini --agent codex --scope user
```

Or by hand: clone the repo and link (or, on Windows, copy) `skills/gemini` into your agent's skills folder.

```bash
git clone https://github.com/borun/gemini-skill.git ~/src/gemini-skill
```

```bash
mkdir -p ~/.agents/skills && ln -s ~/src/gemini-skill/skills/gemini ~/.agents/skills/gemini
```

`~/.agents/skills/` is the shared folder most agents read. These are the user-level folders as documented by each vendor on 2026-11-26:

| Agent | User-level skills folder | Docs |
|---|---|---|
| Claude Code | `~/.claude/skills/` | [docs](https://code.claude.com/docs/en/skills) |
| OpenAI Codex | `~/.agents/skills/` | [docs](https://developers.openai.com/codex/skills) |
| Gemini CLI | `~/.gemini/skills/` or `~/.agents/skills/` | [docs](https://geminicli.com/docs/cli/skills/) |
| GitHub Copilot CLI | `~/.copilot/skills/` or `~/.agents/skills/` | [docs](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-skills) |
| GitHub Copilot in VS Code | `~/.copilot/skills/` (project: `.github/skills/`) | [docs](https://code.visualstudio.com/docs/agent-customization/agent-skills) |
| Cursor | `~/.cursor/skills/` or `~/.agents/skills/` | [docs](https://cursor.com/docs/context/skills) |
| OpenCode | `~/.config/opencode/skills/` or `~/.agents/skills/` | [docs](https://opencode.ai/docs/skills) |
| Goose | `~/.agents/skills/` | [docs](https://goose-docs.ai/docs/guides/context-engineering/using-skills) |
| Amp | `~/.config/agents/skills/` or `~/.agents/skills/` | [docs](https://ampcode.com/docs/customize/skills) |
| Devin Desktop (Windsurf) | `~/.config/devin/skills/` or `~/.agents/skills/` | [docs](https://docs.devin.ai/desktop/cascade/skills) |

For a single project, use the project-level folder instead: `.claude/skills/`, `.agents/skills/` or `.github/skills/`.

Claude Code fills in `${CLAUDE_SKILL_DIR}` in SKILL.md automatically. Other agents are told in SKILL.md to use the skill's own folder instead.

**An agent without skill support** can still use the command-line tool. Add a line like this to your `AGENTS.md`:

```
To consult Gemini or make images with it, follow ~/src/gemini-skill/skills/gemini/SKILL.md (the script is in its scripts/ folder).
```

**Not supported: claude.ai chat skill uploads.** Their sandbox has no safe place for your API key, and by default it can't reach the Gemini API host.

## 2. Connect Gemini

### The Antigravity CLI (agy)

Install the [Antigravity CLI](https://antigravity.google/docs/cli/) and sign in once, in your own terminal:

```bash
agy login
```

That's all. If `agy` is on your PATH, `ask` uses it. The skill runs agy as-is and never reads its sign-in or tokens. If agy is installed somewhere else, set `GEMINI_AGY` to its path.

### An API key (for images and the API route)

Store the key once, in your own terminal. Don't paste it into an agent's chat.

**macOS (Keychain).** This prompts for the key; nothing is shown as you type:

```bash
security add-generic-password -a "$USER" -s gemini-api-key -w
```

**Linux (Secret Service)**, which needs `secret-tool`, part of `libsecret-tools`:

```bash
secret-tool store --label="Gemini API key" service gemini-api-key
```

**Any platform (environment variable):** set `GEMINI_API_KEY` in your shell profile. `GOOGLE_API_KEY` also works. On Windows: `setx GEMINI_API_KEY "your-key"`.

Then check the setup. The skill's folder is wherever you installed it; with the plain install above it's `~/src/gemini-skill/skills/gemini`:

```bash
python3 ~/src/gemini-skill/skills/gemini/scripts/gemini.py doctor
```

`doctor` shows the route questions take, agy's version and quota, where the key was found (never the key itself), your defaults, the catalog in use, and whether the API is reachable.

## 3. Use it

Just ask your agent:

- "Consult Gemini Neon High: is this caching strategy safe under concurrent writes?"
- "Ask Gemini Carbon to review this diff for bugs."
- "Ask Gemini Argon via the API about this query plan." (`--via api`: billed to your key, and the only way to reach Argon, Flash and Flash-Lite.)
- "Get a quick sanity check from Gemini Flash on this regex."
- "Generate a 16:9 hero image for the landing page with Nano Banana Pro."

The skill gives the agent a standard procedure:
1. It turns your words into a model and effort.
2. It writes a self-contained prompt with only the files the question needs, never secrets.
3. It runs the preflight checks.
4. It tells you, rather than silently substituting, if a model is missing or an effort level is rejected. For example, Carbon has no `xhigh`, so the agent offers `high`. If agy's quota is used up, it tells you when the quota resets and asks before using the paid API.
5. It reports Gemini's answer, its own assessment of that answer, and the cost or the quota left.

### Models and effort

| Alias | Family | Routes | Good for |
|---|---|---|---|
| `carbon` | Gemini Carbon | agy, API | Strongest reasoning: the hardest reviews and design questions. Slowest. |
| `neon` | Gemini Neon | agy, API | Fast frontier model: a strong all-round second opinion. |
| `argon` | Gemini Argon | API | Efficient reasoning: fewer tokens than Carbon. |
| `helium` | Gemini Helium | agy | Offered through agy; `models` shows its levels. |
| `hydrogen` | Gemini Hydrogen | agy, API | Everyday work at a lower price. The built-in default; works with free-tier keys. |
| `flash` | Gemini Flash | API | Quick, cheap checks. Works with free-tier keys. |
| `lite` | Gemini Flash-Lite | API | The cheapest option, for trivial tasks. |
| `nb` | Nano Banana | API | The default image model. |
| `pro` | Nano Banana Pro | API | Text-heavy or professional images (with `image`). |

The routes column reflects agy 1.6 in December 2026; `models` shows what you have now. Add an effort level after a hyphen: `neon-high`, `carbon-medium`, `hydrogen-xhigh`. Run `gemini.py models` to see the current versions, the effort levels each supports (`*` marks the default) and prices. On agy, a family without a level runs at `high`, or the highest level below it. A full model ID such as `gemini-4-neon-high` pins an exact version.

## Usage safeguards

Every request is estimated before anything is sent, and SKILL.md has the agent tell you the estimate first:

```
Agent:  This should use about 2% of your 5-hour Gemini quota (61% left), no API charge. Sending it now.
```

- **Within your limits**, the agent tells you the estimate and sends the request.
- **Over a limit**, the script won't send until you agree. The limits are: the per-request cost guard ($0.50), your monthly API budget, agy's per-request limit (5% of a quota window), and a request that may use up what's left of a window. Set `confirm` to `always` to approve every request yourself.
- **Running low:** a warning is passed on with its reset time when a quota window has under 20% left, before and after each run, and when API spend reaches 80% of your monthly budget.
- **After each run** you see what it used: the cost and this month's API spend, or the quota before → after on agy.

How the numbers are worked out:
- **API:** the price from the catalog times the input (counted exactly for large inputs) plus the likely thinking and answer. The monthly tally adds up this script's estimated costs; it can't see other use of your key or Google's billing.
- **agy:** Google only reports the percent left in each window. So the skill compares the quota before and after each run, learns how many points a token costs on your plan, and estimates from that. Until it has measured a few runs (and 200,000 tokens) it gives a token guess instead. The percents are whole numbers, Google can report a run's use a little late (a further drop seen within 10 minutes is credited to that run), and your own Antigravity use in between blurs the measurement. So the estimate is rough, errs high rather than low, and improves over time. With `--repo`, it can't know in advance how much Gemini will open.

## Command-line reference

The same commands work without an agent. `gemini.py` stands for `python3 <skill folder>/scripts/gemini.py`.

```
gemini.py ask "QUESTION" [-f FILE ...] [-m MODEL[-EFFORT]] [-t LEVEL] [-s SYSTEM] [-c ID] [--via auto|agy|api] [--repo DIR] [--estimate] [--yes] [--raw]
gemini.py image "PROMPT" [-o OUT] [-i IMAGE ...] [-m MODEL] [--aspect 16:9] [--size 2K] [--estimate] [--yes]
gemini.py fetch ID
gemini.py resume ID [--max-output N] [--yes]
gemini.py check [MODEL[-EFFORT]] [--via ...] [--image] [--probe] [--refresh]
gemini.py models [--via ...] [--all] [--refresh]
gemini.py doctor
gemini.py catalog
```

| Command | What it does |
|---|---|
| `ask` | Sends a question. Use `-f` for context files (`-f -` reads stdin, e.g. `git diff \| gemini.py ask "Review" -f -`; images are attached as images). Use `-c ID` to follow up in the same conversation; the ID (`conversation_id` on agy, `interaction_id` on the API) is printed on stderr. |
| `ask` route options | `--via agy` or `--via api` picks the route; `auto`, the default, uses agy when it's installed. `--repo DIR` (agy only) lets Gemini open other files under DIR, read-only; secret-looking files, `.ssh`-style folders, dependencies, `.git` and symlinks stay blocked, and the home folder and anything above it are refused. |
| `--estimate` (`ask`, `image`) | Sends nothing. Prints what the request would cost (API) or use of your plan's quota (agy), and whether it needs your OK. `--yes` records that you approved a request that does. |
| `ask` options for long requests | `--max-output N` sets the output cap, thinking included (default 65,536; 32,768 for Carbon and Argon; up to about 1M in the background). `--background` / `--no-background` override the automatic choice (background from 8,000 input tokens or at high or xhigh effort). `--continue-incomplete` resumes an answer cut off at the cap once, within the cost guard. |
| `fetch` | Gets an interaction's result by id, waiting while it still runs. Use it after a dropped connection or an interrupted wait, instead of sending the request again. |
| `resume` | Continues an answer that was cut off at the output cap, with more room. It bills the input and what was generated so far again (mostly at the cached rate), plus the new output. |
| `image` | Generates an image, or edits one with `-i` (up to 14 reference images). Images are saved as JPEG and existing files are never overwritten. |
| `check` | Previews a request without sending a prompt. On the API, `--probe` confirms an effort level live; it costs a fraction of a cent, and a rejection is free. |
| `models` | Lists each alias's current model and effort levels: agy's with your quota, then the API's with price and role. `--all` lists every model ID. |
| `doctor` | Checks the route, agy and its quota, the key, config, catalog and API access. |
| `catalog` | Prints the path of your editable price catalog, creating it if needed. |

The answer goes to stdout. Status lines (`[gemini] …`) and errors go to stderr. The exit code is non-zero on failure.

## Configuration

| Setting | `~/.config/gemini-skill/config.json` key | Environment variable | Built-in default |
|---|---|---|---|
| Default text model | `default_model` | `GEMINI_DEFAULT_MODEL` | `hydrogen` |
| Default image model | `default_image_model` | `GEMINI_DEFAULT_IMAGE_MODEL` | `nb` |
| Cost guard for API requests (USD: estimated input plus likely thinking and answer) | `max_cost` (1.0: `max_input_cost`) | `GEMINI_MAX_COST` (1.0: `GEMINI_MAX_INPUT_COST`) | `0.50` |
| Monthly API budget (USD, as this script tallies it) | `monthly_budget` | `GEMINI_MONTHLY_BUDGET` | none |
| agy: most of a quota window one request may use (percent) | `max_quota` | `GEMINI_MAX_QUOTA` | `5` |
| agy: warn when a quota window has less left than this (percent) | `quota_warn` | `GEMINI_QUOTA_WARN` | `20` |
| Which requests wait for your OK: `over-limit` or `always` | `confirm` | `GEMINI_CONFIRM` | `over-limit` |
| Route for questions: `auto` (agy if installed), `agy` or `api` | `via` | `GEMINI_VIA` | `auto` |
| Path to agy, if it isn't on PATH; `none` turns the agy route off | `agy_path` | `GEMINI_AGY` | found on PATH |

For example, with a billing-enabled key:

```json
{ "default_model": "neon-high" }
```

Environment variables override the config file. `$XDG_CONFIG_HOME` and `$XDG_CACHE_HOME` are respected.

## How it stays current

- **Model list.** On agy, the list comes from `agy models`, and its Gemini models are grouped by family and effort level. On the API, the list is fetched from `GET /v1beta/models`. Both are cached for a day in `~/.cache/gemini-skill/state.json`. An alias picks the highest version that exactly matches its family pattern, e.g. `gemini-<version>-neon`, so previews and TTS, live and image variants are never picked by mistake. If the API can't be reached, the cached list is used, then built-in names.
- **Effort levels.** The API is the source of truth. An accepted or rejected level is recorded and shown by `check` and `models`, and a rejection comes with the nearest level known to work.
- **Prices.** Prices aren't available from the API, so they live in [`skills/gemini/catalog.json`](skills/gemini/catalog.json) with a `verified_on` date and any scheduled `changes`.
  - When the prices are over 30 days old, or a new model has no price, the script says so. The agent then refreshes the catalog from Google's pricing page into your editable copy at `~/.config/gemini-skill/catalog.json`.
  - Whichever catalog was checked more recently wins, so pulling a newer version of this repo updates your prices too.

Pull requests that refresh `catalog.json` are welcome. Update `verified_on` and cite the pricing page.

## Costs, privacy and terms

- On agy, questions use your Google AI plan's quota (5-hour and weekly windows; `agy usage` shows them) and cost nothing extra.
- On the API, you pay Google for what you use, at the rates in your Google AI Studio account. Thinking tokens bill as output and count toward the output cap. Cost estimates here are approximate: the thinking spend is a guess from the input size and effort, and cached tokens and long-context tiers aren't modelled. A resumed answer bills the input and earlier output again.
- Everything you send goes to Google. SKILL.md tells the agent to send only what the question needs, and never `.env` files, keys or credentials. Review what your agent sends. On agy, Gemini can read only the files named in the request, plus a `--repo` folder minus secret-looking files. Antigravity's terms let Google use your interactions to improve its products, and its staff may review them; you can turn data collection off in Antigravity's settings.
- On agy, the skill runs Google's own, unmodified `agy` CLI in headless mode. [Antigravity's FAQ](https://antigravity.google/docs/faq/) and [terms](https://antigravity.google/terms) permit that, including calling it as a tool or subagent from another agent. The terms don't permit using Antigravity's login or OAuth tokens inside other software, using agy as a raw model proxy for another agent's loop, or sharing an account. The skill never reads agy's login. SKILL.md tells the agent to consult Gemini only when you ask, one request at a time, never in a loop. Google can suspend Antigravity access for violations; the terms say this doesn't affect the rest of your Google account. Check the current terms yourself: they changed in December 2026.
- On the API, the skill uses your own API key. It never reuses a Gemini app or Antigravity login.
- In Claude Code, each call asks for permission to run the script, because it sends data off your machine. You can add an allow rule in your settings if you prefer.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `not sent: ...` or `needs the user's OK first` | The request is over a limit (cost guard, monthly budget, agy's per-request limit, what's left of the quota) or `confirm` is `always`. The agent asks you; it adds `--yes` only after you agree. Raise the limit in the config if it stops too often. |
| `agy isn't signed in` | Run `agy login` in your own terminal, then `doctor`. |
| `quota in Antigravity is used up` or `usage limit` | Wait for the reset time shown (`agy usage` lists it), or use the paid API with `--via api`. |
| `Gemini tried to open something it wasn't given` | Headless agy stops when Gemini reaches for a file it can't read. Pass that file with `-f`, or a folder with `--repo DIR`. |
| `Gemini tried a blocked action` | Gemini tried to edit, run a command or browse; those are blocked on purpose. The answer still stands. |
| `isn't a Gemini model agy offers you` | agy offers fewer families than the API. Run `models` to see both lists, or use `--via api`. |
| `no API key found` | Store the key as in step 2, then run `doctor`. Only images and the API route need it. |
| `API error 403` or `429` | The model may need a billing-enabled key (Neon, Carbon, Argon, images), or you hit a rate limit. Try `-m hydrogen`, or enable billing. |
| `not a known alias or a model in Google's live list` | Run `models --all` to see what your key can use. |
| `refresh the catalog` | Ask your agent to refresh it (the steps are in SKILL.md), or pull the latest version of this repo. |
| `incomplete: the model used its whole output budget thinking` | Thinking counts toward the output cap (65,536 tokens by default). The cost line shows what the call cost. Lower the effort (`-t medium`), split the input, or resume with `gemini.py resume ID` (more room, billed again). |
| `the connection to the Gemini API was lost` | Large and high-effort requests run in the background, so this shouldn't lose an answer; if the script printed an interaction id, run `gemini.py fetch ID` instead of sending the request again. Otherwise retry with `--background`. |
| `warning: ... may use all of it before any answer` | The input is large for the effort level. Split it, lower the effort, or allow more output with `--max-output`. |
| The answer looks cut off | Carbon and Argon cap synchronous answers at 32,768 tokens and the others at 65,536. Raise it with `--max-output` (runs in the background) or use `resume`. |

## Development

```
skills/gemini/
├── SKILL.md            # instructions and the standard procedure the agent follows
├── catalog.json        # prices and documented effort levels, with verified_on
└── scripts/gemini.py   # the client (standard library only)
tests/test_gemini.py    # offline tests against a fake Gemini API and a fake agy
tests/fake_agy.py       # the fake agy
.claude-plugin/         # Claude Code plugin and marketplace manifests
```

Run the tests. They need no key or network, and cost nothing:

```bash
python3 -m unittest discover -s tests -v
```

CI runs them on Linux, macOS and Windows.

## Disclaimer

This is an independent project, not affiliated with or endorsed by Google or Anthropic. Gemini and Nano Banana are trademarks of Google LLC. Model names, effort levels and prices reflect Google's documentation as of the catalog's `verified_on` date. Check [Google's pricing page](https://aistudio.google.com/docs/pricing) for current rates.

## License

[MIT](LICENSE)
