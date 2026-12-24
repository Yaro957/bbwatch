# bbwatch

Monitors public bug bounty programs from [arkadiyt/bounty-targets-data](https://github.com/arkadiyt/bounty-targets-data) (HackerOne, Bugcrowd, Intigriti, YesWeHack), scores them with a gated quality + opportunity model, tracks history in SQLite, and sends alerts to Telegram.

Runtime requires Python 3.11+ standard library only (zero pip installs).

## Key Features

- **SQLite state persisted on an orphan branch (`bbwatch-state`)**: stores `programs`, `assets`, `runs`, `feedback`, HTTP `ETag`/`Last-Modified` cache, and FX cache — survives mid-run failures and avoids `actions/cache` eviction cliffs.
- **Stable platform IDs**: uses `handle` (HackerOne), engagement slug (Bugcrowd), UUID (Intigriti), and `id` (YesWeHack) so program renames never trigger false `NEW` alerts.
- **Schema-safe parsing + FX conversion**: reads Bugcrowd's `targets.in_scope` (with `target_groups` fallback), handles scalar or dict `max_bounty` across platforms, converts currencies to USD using cached live FX rates (with fallback rates in `config.toml`), and flags malformed feeds loudly instead of dropping platforms silently.
- **Gated quality + opportunity scoring**:
  - Hard gates (`bounty_eligible`, `open`, `public`, `not_muted`, `min_assets`, `min_bounty`, `severity_ok`) zero out poor/ineligible programs.
  - Quality combines response speed/efficiency, weighted eligible attack surface (wildcards, API, source code, mobile, smart contracts, density, max severity), USD payout sweet spot, and scope size.
  - Opportunity tracks freshness (`first_seen`), asset additions, and meaningful payout raises (filtered against tiny FX fluctuations).
  - Alerts fire on opportunity changes (`NEW`, `SCOPE +N`, `PAYOUT UP`, `SCOPE SHRUNK`) with a 7-day per-program cooldown; digests rank deduplicated organizations by effective score.
- **Transport & observability**: conditional GET (`If-None-Match` / `If-Modified-Since`), distinct 404/410 vs 5xx handling, source count-drop checks, Telegram HTML formatting with `\n\n` chunking and `429 retry_after` backoff, and a one-line heartbeat per run.
- **Feedback loop**: `mark` records `worked`/`found`/`ignored` labels (plus `mute`/`unmute`); `train` compares a pure-stdlib logistic model against the heuristic once 50+ binary labels exist.

## Layout

```text
bbwatch/
  cli.py         # run | digest | mark | explain | stats | train | notify-error
  config.py      # tomllib loader & environment secrets
  config.toml    # weights, thresholds, FX fallback, mute/allow regexes
  models.py      # Asset, Program, ScoreBreakdown, ProgramHistory, AlertEvent
  sources/       # H1, Bugcrowd, Intigriti, YesWeHack parsers + conditional fetch
  normalize.py   # FX conversion, org normalization, cross-platform dedupe
  score.py       # pure gated scorer + opportunity multiplier
  store.py       # SQLite store (diffing, cooldown, mute, prune, cache, runs)
  notify.py      # Telegram HTML formatting, chunking, 429 retry, heartbeat
  learn.py       # pure-stdlib logistic regression comparison
bbwatch.py       # backwards-compatible CLI shim (`bbwatch.py --digest`)
tests/           # unittest/pytest suite + recorded upstream fixtures
```

## Usage

```bash
# Dry-run without touching state or sending Telegram messages
python3 -m bbwatch run --dry-run
python3 -m bbwatch digest --dry-run --top 10

# Inspect why a program scored the way it did
python3 -m bbwatch explain hackerone:example_handle

# Record outcomes or mute noisy programs
python3 -m bbwatch mark bugcrowd:example-slug found
python3 -m bbwatch mark bugcrowd:example-slug ignored
python3 -m bbwatch mark bugcrowd:example-slug mute

# View database counts and evaluate feedback model
python3 -m bbwatch stats
python3 -m bbwatch train
```

Legacy invocations (`python3 bbwatch.py` and `python3 bbwatch.py --digest`) still work.

## Configuration & Secrets

In CI, `bbwatch` reads directly from environment variables (`CI=true` skips `~/.bbwatch.env`):

- `BOT_TOKEN` — Telegram bot token
- `CHAT_ID` — main Telegram chat for alerts and digests
- `HEARTBEAT_CHAT_ID` — optional separate chat for the one-line run heartbeat (falls back to `CHAT_ID` if unset)
- `BBWATCH_DB` — optional path to `state.db` (defaults to `~/.bbwatch_state.db`)

For local runs outside CI, those variables can also live in `~/.bbwatch.env`.
Tuning weights, floors, cooldowns, FX URL/fallbacks, and `mute_patterns`/`allow_patterns` live in [`bbwatch/config.toml`](bbwatch/config.toml) (override with `--config path/to/config.toml`).

## GitHub Actions

- [`.github/workflows/bbwatch.yml`](.github/workflows/bbwatch.yml): runs daily (`30 2 * * *`) for opportunity alerts and Sundays (`30 3 * * 0`) for the digest, persists `state.db` to the orphan `bbwatch-state` branch with `if: always()`, enforces `concurrency`, `timeout-minutes: 15`, pinned action SHAs, and sends a Telegram alert on job failure.
- [`.github/workflows/ci.yml`](.github/workflows/ci.yml): runs `pytest`, `ruff check`, `ruff format --check`, and `mypy`.

> Note: GitHub disables scheduled workflows after 60 days without repository activity. Watch the daily heartbeat so a silent disable does not go unnoticed.

## Development

```bash
python3 -m unittest discover -s tests -v
# Or with dev extras installed:
pip install -e ".[dev]"
pytest -v
ruff check .
ruff format --check .
mypy
```

## License

[MIT](LICENSE)
