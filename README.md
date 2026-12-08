# MuskazzeGPT Discord Bot

A Discord bot that answers direct mentions, optionally answers detected questions, and can run targeted troll-style banter. Requests use an AI planner to decide whether Discord history is needed, then retrieve the selected channels before answering.

## Setup

Requirements: Python 3.9 or newer, a Discord bot token with the required message-content access, and an OpenAI API key.

Install dependencies from the project root:

```powershell
python -m pip install -r requirements.txt openai
```

Set the required environment variables and start the bot:

```powershell
$env:MUSK_GPT = "<Discord bot token>"
$env:OPENAI_API_KEY = "<OpenAI API key>"
$env:MUSK_GPT_MODE = "mentioned"
python .\discord_gpt_bot_planner.py
```

Do not commit tokens or API keys. The bot reads environment variables from its process environment; it does not load a `.env` file itself.

## Environment Variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `MUSK_GPT` | Yes | None | Discord bot token. |
| `OPENAI_API_KEY` | Yes | None | OpenAI API key. |
| `OPENAI_MODEL` | No | `gpt-5.4` | Model used for answers, Q&A confidence checks, and troll replies. |
| `MUSK_GPT_PLANNER_MODEL` | No | Value of `OPENAI_MODEL` | Model used to choose Discord channels and retrieval settings. |
| `MUSK_GPT_MODE` | No | `mentioned` | Initial runtime mode flags. Values can be names or bitmasks; see [Modes](#modes). |
| `MUSK_GPT_MODE_ADMIN_USER_ID` | No | `604330313602170960` | Discord user ID allowed to change modes. |
| `MUSK_GPT_MODE_ADMIN_ROLE` | No | `Arbiter` | Discord role name allowed to change modes. Matching is case-insensitive. |
| `MUSK_GPT_MAX_HISTORY_PER_CHANNEL` | No | `150` | Upper bound on messages retrieved per channel. |
| `MUSK_GPT_ANSWER_HISTORY_LIMIT` | No | `50` | Q&A history limit; clamped to the maximum history setting. |
| `MUSK_GPT_MAX_CHANNELS_PER_QUERY` | No | `3` | Maximum number of channels the planner can select. |
| `MUSK_GPT_MAX_IMAGES` | No | `4` | Maximum number of retrieved images included in an answer request. |
| `MUSK_GPT_LOG_FILE` | No | `muskazze_gpt_log.jsonl` | Path to the JSON Lines interaction/error log. Relative paths are resolved from the process working directory. |
| `MUSK_GPT_EMBED_LOG_FILE` | No | `muskazze_gpt_embeds.jsonl` | Path to JSON Lines captures of retrieved Discord embeds, including raw embed fields and decoded flattened text. |
| `MUSK_GPT_ANSWER_PROMPT_FILE` | No | `answer_mode_prompt.txt` beside the script | Path to the shared answer instructions. The file is read for each answer request, so prompt edits take effect without restarting. |

## Modes

The startup mode defaults to `mentioned`. Mode names are case-insensitive. Legacy aliases `planner` and `answer` map to `mentioned` and `qa` respectively.

| Mode | Behavior |
| --- | --- |
| `mentioned` | Handle direct bot mentions and DMs. These replies are not confidence-gated. |
| `qa` | Detect question-like messages, ask the planner what history is needed, and reply only when the confidence check returns a confident answer. |
| `troll` | Generate short, playful banter only when the configured target member posts in the configured server. |

`both` enables `mentioned` and `qa`. Modes can also be combined with commas or pipes:

```text
MUSK_GPT_MODE=qa,mentioned
MUSK_GPT_MODE=mentioned|qa
```

Bitmask values are `1` for `mentioned`, `2` for `qa`, and `4` for `troll`; combine bits by adding them, such as `3` for `mentioned` plus `qa`. Troll mode needs a target, so configure it with the runtime command rather than only with a startup bitmask.

## Runtime Mode Commands

Only the configured admin user ID or a member with the configured Arbiter role can change runtime modes. A command can be sent with or without mentioning the bot; a role mention prefix is also accepted.

```text
enable qa mode
enable mentioned mode
enable qa,mentioned mode
enable qa,mentioned,troll mode muskazze
```

When `troll` is included with a target, the bot must find one unique member by exact case-insensitive display name, username, or global name. A Discord user mention can be used as an unambiguous target. The bot replies to that member's own messages, not every message that mentions their name.

After a target is selected, troll mode automatically turns off after 10 minutes and posts a short OpenAI-generated joke in the channel where it was enabled. Changing to a different target is blocked for 10 minutes. Repeating the same target is allowed while that troll session remains active, but disabling troll mode and re-enabling it during the cooldown is blocked, even for that same target. Changing other modes does not bypass the target lock. The timer and lock are held in memory and reset when the bot restarts.

If `troll` is enabled without a target, the bot clears any previous troll target, enables `qa` and `mentioned`, and reports that no name was provided. A target name without `troll` is rejected. To disable troll mode, enable the modes you want without `troll`, for example:

```text
enable qa,mentioned mode
```

Runtime changes are held in memory and reset to `MUSK_GPT_MODE` when the bot restarts. The target is also cleared on restart.

## Retrieval Notes

The planner receives the current question and the channels the bot can view, excluding the hardcoded `CHANNELS_TO_IGNORE` list in the Python file. It selects up to `MUSK_GPT_MAX_CHANNELS_PER_QUERY` channels. The Monday, Tuesday, Friday, and Sunday raid channels always have embed collection enabled when selected. The answer prompt is in `answer_mode_prompt.txt` by default and is loaded at request time.

For questions asking who has not responded to a raid signup, the bot parses the Raid-Helper names and deterministically compares them with the roster in the answer prompt. Confirmed, bench, tentative, late, and absence entries all count as responses; the reply contains only roster members absent from every response status.

## Logs

The console reports incoming messages, the selected route, the planner result, retrieved channels, and whether a reply was sent. Interactions and errors are appended as JSON Lines to `MUSK_GPT_LOG_FILE`. Each retrieved embed is captured as a JSON Lines record in `MUSK_GPT_EMBED_LOG_FILE` for inspection.


## Auction House upload security

Discord uploads are disabled by default. Before enabling them, back up the local
auction_house.db with the bot stopped, populate the item catalog, and configure
a trusted channel and contributor role (Discord numeric IDs).

Windows CMD example:

```cmd
python auction_house.py --refresh-catalog
set MUSK_GPT_AH_UPLOAD_ENABLED=1
set MUSK_GPT_AH_UPLOAD_CHANNEL_ID=YOUR_CHANNEL_ID
set MUSK_GPT_AH_UPLOAD_ROLE_ID=YOUR_ROLE_ID
python discord_gpt_bot_planner.py
```

Channel and role restrictions are optional but strongly recommended. Uploads
are server-only, require a bot mention, and accept one Auctionator.lua
attachment up to 8 MiB. Limits: one upload per user per five minutes,
one accepted upload globally per 30 seconds, three pending uploads, 30-second
worker timeout, 250,000 observations, 512 MiB SQLite main database page cap.
Worker environment omits bot/API credentials; Lua is never executed. The worker
is NOT an OS sandbox and runs as the same account as the bot. Use a dedicated
low-privilege account or isolated VM for untrusted contributors.

The default allowed remote realm is PvE Horde (override with
AUCTIONATOR_ALLOWED_REALMS, comma separated). Remote records outside the
last 30 days (plus two days of clock skew), allowed realm, or known item
catalog are skipped. Bounds violations reject the transaction. Prices are
unverified user observations, not authenticated market data.

Successful and duplicate remote uploads are recorded in upload_audit; the
console logs rejected attempts. To reverse a successful post-upgrade upload,
stop the bot, back up the database, and run:

```cmd
python auction_house.py --rollback-upload SHA256_HASH
```

This preserves other tracked uploads and local observations, and prevents
re-import of the rolled-back hash. Pre-upgrade imported aggregates cannot
be attributed or reversed individually. Database backups remain essential.
No database or raw uploaded file is committed to Git.

## Writ and crate checks

Mention the bot with `writ check` (top 20) or `crate check` (top 10). Commands are case-insensitive and bypass OpenAI. Costs include the writ/crate plus the required quantity of the purchased item. Each crate bundle is a separate option. Default realm is PvE Horde; override with `MUSK_GPT_AH_SCAN_REALM`. Prices are latest daily lows within three days, not live executable quotes. Missing prices, insufficient known daily quantity and faction-ineligible writs are excluded. Unknown turn-in locations are explicitly labeled. Data snapshot: [WoW Forever Market Tools](https://github.com/aidvir/wow-forever-favor), client build 1.60.1.71139; Journeyman Textiles uses 40 Wool Cloth per the source's spell-data check.

Local CLI: `python auction_scanners.py writ` or `python auction_scanners.py crate`. Run tests with `python -m unittest test_auction_scanners`. No additional dependencies or database schema changes.
