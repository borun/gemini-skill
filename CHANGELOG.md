# Changelog

## 1.1.0 (2026-12-06)

Fixes for large and long requests, found on a 520 KB review at `neon-high`.

- **An incomplete answer is explained, costed and resumable.** When thinking used up the output cap (65,536 tokens by default, thinking included), the script printed the raw response and hid what the call cost. It now prints the usage and cost line and the interaction id, names the cause, and exits non-zero. `resume ID` continues the answer with more room, and `ask --continue-incomplete` does that once by itself; both are cost-guarded. A resume bills the input and everything generated so far again, mostly at the cached rate.
- **Long requests run in the background.** From 8,000 input tokens, or at high or xhigh effort, the interaction is created and then polled. A dropped connection no longer loses a paid answer: polls are retried, and `fetch ID` gets the result later. `--background` and `--no-background` override the choice.
- **A dropped connection is one clear error,** not a Python traceback. Connection resets, incomplete reads and SSL errors become an error that says what happened and how to recover.
- **The cost guard counts the likely thinking,** not only the input: it estimates thinking and answer from the input size and effort, capped at the output limit. Large inputs are counted exactly with the API's countTokens endpoint. The fallback estimate is code-aware (about 3.3 characters per token for code, 3.8 for prose); the old 4 was 15–22% low on code.
- **A warning before spending** when a large input meets high effort, so thinking might use up the cap before any answer.
- **`--max-output N`** sets `generation_config.max_output_tokens`. Above 65,536 the request runs in the background, up to about 1M tokens minus the input. The catalog records 32,768 for Carbon and Argon.
- The cost guard setting is now `max_cost` / `GEMINI_MAX_COST`; `max_input_cost` / `GEMINI_MAX_INPUT_COST` still work. `--timeout` defaults to 1800 s.
- 31 tests (from 18). New ones cover background polling, a connection reset mid-read and mid-poll, an incomplete answer with a continuation token, resume and fetch, the cost guard and the code-aware estimate.

## 1.0.0 (2026-11-26)

First release.
