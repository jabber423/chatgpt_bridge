import os
import re
import json
import time
import asyncio
import sys
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import discord
from openai import OpenAI, RateLimitError


# ============================================================
# Configuration
# ============================================================

DISCORD_TOKEN = os.environ["MUSK_GPT"]
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5.4")
PLANNER_MODEL = os.getenv("MUSK_GPT_PLANNER_MODEL", OPENAI_MODEL)


def parse_bot_modes(raw_value: str) -> set[str]:
    value = (raw_value or "mentioned").strip().lower()
    if not value:
        return {"mentioned"}

    mode_aliases = {
        "mentioned": "mentioned",
        "planner": "mentioned",
        "qa": "qa",
        "answer": "qa",
        "troll": "troll",
    }

    if value == "both":
        return {"mentioned", "qa"}

    if "|" in value or "," in value:
        mask_tokens = [
            part.strip()
            for part in re.split(r"[|,\s]+", value)
            if part.strip()
        ]
        if mask_tokens and all(
            re.fullmatch(r"[0-9]+", token)
            for token in mask_tokens
        ):
            mask = 0
            for token in mask_tokens:
                mask |= int(token, 0)
            modes = set()
            if mask & 1:
                modes.add("mentioned")
            if mask & 2:
                modes.add("qa")
            if mask & 4:
                modes.add("troll")
            if modes:
                return modes

    try:
        mask = int(value, 0)
    except ValueError:
        mask = None

    if mask is not None:
        modes = set()
        if mask & 1:
            modes.add("mentioned")
        if mask & 2:
            modes.add("qa")
        if mask & 4:
            modes.add("troll")
        if modes:
            return modes

    tokens = {
        token.strip()
        for token in re.split(r"[,|\s]+", value)
        if token.strip()
    }
    modes = {
        mode_aliases[token]
        for token in tokens
        if token in mode_aliases
    }
    if modes:
        return modes

    raise ValueError(
        "MUSK_GPT_MODE must be 'mentioned', 'qa', 'troll', 'both', "
        "or a bitmask (1|2|4)"
    )


BOT_MODES = parse_bot_modes(os.getenv("MUSK_GPT_MODE", "mentioned"))
BOT_MODE = "both" if BOT_MODES == {"mentioned", "qa"} else next(iter(BOT_MODES))
MODE_ADMIN_USER_ID = int(
    os.getenv("MUSK_GPT_MODE_ADMIN_USER_ID", "604330313602170960")
)
MODE_ADMIN_ROLE_NAME = os.getenv(
    "MUSK_GPT_MODE_ADMIN_ROLE",
    "Arbiter",
).strip().casefold()
TROLL_TARGET_USER_ID = None
TROLL_TARGET_GUILD_ID = None
TROLL_TARGET_NAME = None
TROLL_TARGET_CHANGE_COOLDOWN_SECONDS = 10 * 60
TROLL_LOCKED_TARGET_USER_ID = None
TROLL_TARGET_SET_AT = None
TROLL_SESSION_GENERATION = 0
TROLL_AUTO_OFF_TASK = None


def is_mode_admin(message) -> bool:
    if message.author.id == MODE_ADMIN_USER_ID:
        return True

    return any(
        str(getattr(role, "name", "")).casefold() == MODE_ADMIN_ROLE_NAME
        for role in getattr(message.author, "roles", ())
    )


async def resolve_troll_target(guild, target_name: str):
    if guild is None:
        return None

    mention_match = re.fullmatch(r"<@!?(\d+)>", target_name.strip())
    if mention_match:
        user_id = int(mention_match.group(1))
        member = guild.get_member(user_id)
        if member:
            return member
        try:
            return await guild.fetch_member(user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    target_key = target_name.strip().casefold()
    matches = {}
    for member in guild.members:
        names = {
            str(getattr(member, "display_name", "")).casefold(),
            str(getattr(member, "name", "")).casefold(),
            str(getattr(member, "global_name", "") or "").casefold(),
        }
        if target_key in names:
            matches[member.id] = member

    if len(matches) == 1:
        return next(iter(matches.values()))
    return None


def lock_troll_target(target_user_id: int, now=None) -> float:
    global TROLL_LOCKED_TARGET_USER_ID, TROLL_TARGET_SET_AT

    current_time = time.monotonic() if now is None else now
    if TROLL_LOCKED_TARGET_USER_ID is not None:
        elapsed = current_time - TROLL_TARGET_SET_AT
        remaining = TROLL_TARGET_CHANGE_COOLDOWN_SECONDS - elapsed
        target_is_active = TROLL_TARGET_USER_ID == TROLL_LOCKED_TARGET_USER_ID
        if remaining > 0:
            if (
                target_user_id != TROLL_LOCKED_TARGET_USER_ID
                or not target_is_active
            ):
                return remaining
        elif not target_is_active or target_user_id != TROLL_LOCKED_TARGET_USER_ID:
            TROLL_LOCKED_TARGET_USER_ID = target_user_id
            TROLL_TARGET_SET_AT = current_time
            return 0

    if target_user_id != TROLL_LOCKED_TARGET_USER_ID:
        TROLL_LOCKED_TARGET_USER_ID = target_user_id
        TROLL_TARGET_SET_AT = current_time

    return 0


def cancel_troll_auto_off():
    global TROLL_AUTO_OFF_TASK, TROLL_SESSION_GENERATION

    TROLL_SESSION_GENERATION += 1
    if TROLL_AUTO_OFF_TASK and not TROLL_AUTO_OFF_TASK.done():
        TROLL_AUTO_OFF_TASK.cancel()
    TROLL_AUTO_OFF_TASK = None

# Safety bounds. The planner can ask for less, but never more.
MAX_HISTORY_PER_CHANNEL = int(
    os.getenv("MUSK_GPT_MAX_HISTORY_PER_CHANNEL", "150")
)
ANSWER_HISTORY_LIMIT = min(
    max(1, int(os.getenv("MUSK_GPT_ANSWER_HISTORY_LIMIT", "50"))),
    MAX_HISTORY_PER_CHANNEL,
)

MAX_CHANNELS_PER_QUERY = int(
    os.getenv("MUSK_GPT_MAX_CHANNELS_PER_QUERY", "3")
)

RAID_SIGNUP_CHANNELS = {
    "monday-raid",
    "tuesday-raid",
    "friday-raid",
    "sunday-raid",
}

CHANNELS_TO_IGNORE = {
    "👋welcome-page",
    "🌀role-assignments",
    "📣guild-notices",
    "bt-trash-farm",
    "gruuls-tk",
    "kara",
    "🕐late-absences",
    "▫softres-tokens",
    "🌀class-assignments",
    "🌀vanguards",
    "🌌vanguards",
    "warlocks",
    "warriors",
    "priests",
    "rogues",
    "shamans",
    "druids",
    "hunter",
    "mages",
    "paladins",
    "⚔️raid-guides",
    "🔨📄crafting-requests",
    "🎵music",
    "🎥videos-and-clips",
    "🔍lfg-arena-help-requests",
    "💩shitlist",
    "🛑📜officer-threads",
    "anime",
    "🍖food",
    "crit-healers",
}

MAX_IMAGES = int(
    os.getenv("MUSK_GPT_MAX_IMAGES", "4")
)

LOG_FILE = Path(
    os.getenv("MUSK_GPT_LOG_FILE", "muskazze_gpt_log.jsonl")
)
EMBED_LOG_FILE = Path(
    os.getenv("MUSK_GPT_EMBED_LOG_FILE", "muskazze_gpt_embeds.jsonl")
)
ANSWER_PROMPT_FILE = Path(
    os.getenv(
        "MUSK_GPT_ANSWER_PROMPT_FILE",
        str(Path(__file__).with_name("answer_mode_prompt.txt")),
    )
)
def load_answer_instructions() -> str:
    return ANSWER_PROMPT_FILE.read_text(encoding="utf-8")


# ============================================================
# OpenAI / Discord setup
# ============================================================

client_ai = OpenAI(api_key=OPENAI_API_KEY)

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

discord_client = discord.Client(intents=intents)
request_lock = asyncio.Lock()


PLANNER_INSTRUCTIONS = """
You are the Discord retrieval planner for MuskazzeGPT.

Your ONLY job is to decide whether answering the user's current Discord message
requires retrieving Discord channel history.

You will receive:
- the user's exact question
- the current channel name
- a list of Discord text channels available to the bot

Return ONLY valid JSON. No Markdown. No explanation outside the JSON.

JSON format:
{
  "needs_discord": true or false,
  "channels": [
    {"name": "channel-name", "history": 10}
  ],
    "include_embeds": true or false,
  "include_images": true or false,
  "reason": "short reason"
}

Rules:
1. If the message can be answered normally without server-specific information,
   set needs_discord=false and channels=[].
   Examples:
   - "say hi"
   - "what is 2+2"
   - "write a funny raid message"
   - "what does this WoW ability do"

2. Retrieve Discord history only when the answer depends on information in the
   server, such as:
   - rosters
   - attendance
   - signups
   - absences
   - who said what
   - previous discussions
   - raid scheduling
   - comparing prior raid events
   - "check the history"

3. Select ONLY channels likely to contain the needed information.
   Do not query every channel by default.

4. history means the number of MOST RECENT messages to retrieve from that
   channel. Use the smallest amount likely to answer correctly.
   Typical values:
   - The history can be short for the raid sign up channels, we don't talk much there - 10
   - history could be longer if a really deep type search was needed. Like "generate a roster" you would need deep history from all channels - 50 or 100

5. Set include_embeds=true when embed contents are relevant. Always set it true
    when selecting monday-raid, tuesday-raid, sunday-raid, or friday-raid; Raid-Helper
    signups are commonly stored in embeds.

6. Set include_images=true only when screenshots/images are likely relevant.
    Discord embeds such as Raid-Helper rosters are parsed as text and do NOT
    require include_images=true.

7. Channel names MUST come from the provided available-channel list.

8. If the user's current channel alone is likely enough, select only that
   channel.

9. Never request more than 3 channels.
"""

# ============================================================
# Console / file logging
# ============================================================

def console_log(message: str):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {message}", flush=True)


def write_log(record: dict):
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        console_log(f"WARNING: Could not write log: {e}")


def write_embed_log(record: dict):
    try:
        with EMBED_LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        console_log(f"WARNING: Could not write embed capture: {e}")


def log_interaction(message, question: str, answer: str, plan: dict):
    write_log({
        "type": "interaction",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "guild": message.guild.name if message.guild else "DM",
        "guild_id": message.guild.id if message.guild else None,
        "channel": getattr(message.channel, "name", "DM"),
        "channel_id": message.channel.id,
        "user": message.author.display_name,
        "user_id": message.author.id,
        "question": question,
        "plan": plan,
        "answer": answer,
    })


def log_error(message, error):
    write_log({
        "type": "error",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "guild": message.guild.name if message.guild else "DM",
        "guild_id": message.guild.id if message.guild else None,
        "channel": getattr(message.channel, "name", "DM"),
        "channel_id": message.channel.id,
        "user": message.author.display_name,
        "user_id": message.author.id,
        "error_type": type(error).__name__,
        "error": repr(error),
    })


# ============================================================
# Discord ID decoding
# ============================================================

async def resolve_discord_user(guild, user_id: int) -> str:
    if not guild:
        return str(user_id)

    member = guild.get_member(user_id)
    if member:
        return member.display_name

    try:
        member = await guild.fetch_member(user_id)
        return member.display_name
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return str(user_id)


async def decode_discord_ids(text: str, guild) -> str:
    if not guild or not text:
        return text

    # <@123> / <@!123>
    mention_ids = set(re.findall(r"<@!?(\d{17,20})>", text))

    for raw_id in mention_ids:
        try:
            name = await resolve_discord_user(guild, int(raw_id))
            if name != raw_id:
                text = re.sub(
                    rf"<@!?{re.escape(raw_id)}>",
                    name,
                    text
                )
        except ValueError:
            pass

    # Bare user IDs
    bare_ids = set(re.findall(r"\b\d{17,20}\b", text))

    for raw_id in bare_ids:
        try:
            name = await resolve_discord_user(guild, int(raw_id))
            if name != raw_id:
                text = text.replace(raw_id, name)
        except ValueError:
            pass

    return text


# ============================================================
# Discord content extraction
# ============================================================

def is_image_attachment(attachment: discord.Attachment) -> bool:
    content_type = attachment.content_type or ""

    if content_type.startswith("image/"):
        return True

    return attachment.filename.lower().endswith(
        (".png", ".jpg", ".jpeg", ".webp", ".gif")
    )


async def collect_channel_history(
    channel,
    guild,
    limit: int,
    before=None,
    collect_embeds=False,
    collect_images=False,
):
    messages = []
    images = []
    raid_events = []

    try:
        async for msg in channel.history(limit=limit, before=before):
            parts = []

            decoded_content = await decode_discord_ids(
                msg.content,
                guild
            )

            if decoded_content:
                parts.append(decoded_content)

            # Parse Discord embeds, including Raid-Helper.
            for embed_index, embed in enumerate(msg.embeds):
                if collect_embeds:
                    embed_parts = []
                    embed_data = embed.to_dict()
                    raid_signups = parse_raid_signups({
                        "embed": embed_data,
                    })
                    raid_usernames = [
                        signup.name
                        for signup in raid_signups
                    ]
                    event_timestamp = get_raid_event_timestamp({
                        "embed": embed_data,
                    })

                    if embed.author and embed.author.name:
                        value = await decode_discord_ids(
                            embed.author.name,
                            guild
                        )
                        embed_parts.append(f"Embed author: {value}")

                    if embed.title:
                        value = await decode_discord_ids(
                            embed.title,
                            guild
                        )
                        embed_parts.append(f"Embed title: {value}")

                    if embed.description:
                        value = await decode_discord_ids(
                            embed.description,
                            guild
                        )
                        embed_parts.append(f"Embed description: {value}")

                    raw_fields = embed_data.get("fields", [])
                    for field_index, field in enumerate(embed.fields):
                        field_data = (
                            raw_fields[field_index]
                            if field_index < len(raw_fields)
                            else {}
                        )
                        field_signups = parse_raid_signups({
                            "embed": {"fields": [field_data]},
                        })
                        if raid_signups and field_signups:
                            continue

                        field_name = await decode_discord_ids(
                            field.name or "",
                            guild
                        )

                        field_value = await decode_discord_ids(
                            field.value or "",
                            guild
                        )

                        embed_parts.append(
                            f"{field_name}: {field_value}"
                        )

                    if raid_signups:
                        signup_lines = []
                        for signup in raid_signups:
                            role_parts = [
                                part
                                for part in (
                                    signup.class_name,
                                    signup.spec,
                                )
                                if part
                            ]
                            role_text = (
                                f" — {' / '.join(role_parts)}"
                                if role_parts
                                else ""
                            )
                            signup_lines.append(
                                f"- #{signup.signup_order} {signup.name} "
                                f"[{signup.status}]{role_text}"
                            )

                        embed_parts.append(
                            "Raid-Helper responses "
                            "(all statuses count as a response):\n"
                            + "\n".join(signup_lines)
                        )

                    if embed.footer and embed.footer.text:
                        value = await decode_discord_ids(
                            embed.footer.text,
                            guild
                        )
                        embed_parts.append(f"Footer: {value}")

                    write_embed_log({
                        "type": "discord_embed",
                        "captured_at": datetime.now(timezone.utc).isoformat(),
                        "guild": guild.name if guild else "DM",
                        "guild_id": guild.id if guild else None,
                        "channel": getattr(channel, "name", "DM"),
                        "channel_id": getattr(channel, "id", None),
                        "message_id": msg.id,
                        "message_timestamp": msg.created_at.isoformat(),
                        "message_author": msg.author.display_name,
                        "embed_index": embed_index,
                        "embed": embed.to_dict(),
                        "raid_usernames": raid_usernames,
                        "raid_signups": [
                            asdict(signup)
                            for signup in raid_signups
                        ],
                        "event_timestamp": (
                            event_timestamp.isoformat()
                            if event_timestamp
                            else None
                        ),
                        "flattened_text": "\n".join(embed_parts),
                    })

                    if raid_signups:
                        raid_events.append({
                            "channel": getattr(channel, "name", "DM"),
                            "message_timestamp": msg.created_at,
                            "event_timestamp": event_timestamp,
                            "usernames": raid_usernames,
                            "signups": [
                                asdict(signup)
                                for signup in raid_signups
                            ],
                        })

                    if embed_parts:
                        parts.append(
                            "[DISCORD EMBED]\n"
                            + "\n".join(embed_parts)
                            + "\n[/DISCORD EMBED]"
                        )

                if collect_images:
                    if embed.image and embed.image.url:
                        images.append({
                            "timestamp": msg.created_at,
                            "url": embed.image.url,
                            "channel": getattr(channel, "name", "DM"),
                            "filename": "embed-image",
                        })

                    if embed.thumbnail and embed.thumbnail.url:
                        images.append({
                            "timestamp": msg.created_at,
                            "url": embed.thumbnail.url,
                            "channel": getattr(channel, "name", "DM"),
                            "filename": "embed-thumbnail",
                        })

            # Normal attachments.
            if collect_images:
                attachment_names = []

                for attachment in msg.attachments:
                    if is_image_attachment(attachment):
                        attachment_names.append(
                            attachment.filename
                        )

                        images.append({
                            "timestamp": msg.created_at,
                            "url": attachment.url,
                            "channel": getattr(channel, "name", "DM"),
                            "filename": attachment.filename,
                        })

                if attachment_names:
                    parts.append(
                        f"[Attached images: {', '.join(attachment_names)}]"
                    )

            if not parts:
                continue

            messages.append({
                "timestamp": msg.created_at,
                "channel": getattr(channel, "name", "DM"),
                "author": msg.author.display_name,
                "text": "\n".join(parts),
            })

    except discord.Forbidden:
        console_log(
            f"RETRIEVAL: skipping #{getattr(channel, 'name', channel.id)} "
            f"(missing permission)"
        )

    except discord.HTTPException as e:
        console_log(
            f"RETRIEVAL: skipping #{getattr(channel, 'name', channel.id)} "
            f"({e})"
        )

    return messages, images, raid_events


# ============================================================
# AI planner
# ============================================================

def strip_json_fences(text: str) -> str:
    text = text.strip()

    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)

    return text.strip()


QUESTION_PREFIX_PATTERN = re.compile(
    r"^(?:how|what|why|when|where|who|whom|whose|which|"
    r"can|could|did|do|does|is|are|was|were|will|would|should|"
    r"have|has|had|bot)\b",
    re.IGNORECASE,
)


def looks_like_question(text: str) -> bool:
    text = text.strip()
    return bool(text) and ("?" in text or QUESTION_PREFIX_PATTERN.search(text))

# Used to Ask AI what Discord data is needed to answer the user's question.
def ask_planner_sync(
    question: str,
    current_channel: str,
    available_channels: list[str],
) -> dict:
    planner_input = {
        "question": question,
        "current_channel": current_channel,
        "available_channels": available_channels,
    }

    response = client_ai.responses.create(
        model=PLANNER_MODEL,
        instructions=PLANNER_INSTRUCTIONS,
        input=[
            {
                "role": "user",
                "content": json.dumps(
                    planner_input,
                    ensure_ascii=False
                ),
            }
        ],
    )

    raw = strip_json_fences(response.output_text)
    return json.loads(raw)


def normalize_plan(
    plan: dict,
    current_channel: str,
    available_channels: list[str],
) -> dict:
    available_map = {
        name.lower(): name
        for name in available_channels
    }

    normalized = {
        "needs_discord": bool(plan.get("needs_discord", False)),
        "channels": [],
        "include_embeds": bool(plan.get("include_embeds", False)),
        "include_images": bool(plan.get("include_images", False)),
        "reason": str(plan.get("reason", ""))[:500],
    }

    if not normalized["needs_discord"]:
        return normalized

    seen = set()

    for requested in plan.get("channels", []):
        if not isinstance(requested, dict):
            continue

        raw_name = str(requested.get("name", "")).strip()
        matched_name = available_map.get(raw_name.lower())

        if not matched_name:
            continue

        if matched_name.lower() in seen:
            continue

        try:
            history = int(requested.get("history", 50))
        except (TypeError, ValueError):
            history = 50

        history = max(
            1,
            min(history, MAX_HISTORY_PER_CHANNEL)
        )

        normalized["channels"].append({
            "name": matched_name,
            "history": history,
        })

        seen.add(matched_name.lower())

        if len(normalized["channels"]) >= MAX_CHANNELS_PER_QUERY:
            break

    # If planner says Discord is required but gives no valid channel,
    # fall back to the current channel.
    if (
        normalized["needs_discord"]
        and not normalized["channels"]
        and current_channel.lower() in available_map
    ):
        normalized["channels"].append({
            "name": available_map[current_channel.lower()],
            "history": 50,
        })

    if any(
        item["name"].lower() in RAID_SIGNUP_CHANNELS
        for item in normalized["channels"]
    ):
        normalized["include_embeds"] = True

    return normalized

# This flow asks OpenAI what Discord data is needed to answer the user's question, and returns a normalized plan.
async def create_retrieval_plan(message, question: str) -> dict:
    current_channel = getattr(message.channel, "name", "DM")

    if message.guild is None:
        available_channels = [current_channel]
    else:
        available_channels = [
            channel.name
            for channel in message.guild.text_channels
            if channel.permissions_for(message.guild.me).view_channel
            and channel.name.casefold() not in CHANNELS_TO_IGNORE
        ]

    console_log("PHASE 1: Asking OpenAI what Discord data is needed...")

    start = time.perf_counter()

    raw_plan = await asyncio.to_thread(
        ask_planner_sync,
        question,
        current_channel,
        available_channels,
    )

    elapsed = time.perf_counter() - start

    plan = normalize_plan(
        raw_plan,
        current_channel,
        available_channels,
    )

    console_log(
        f"PLANNER RESPONSE ({elapsed:.2f}s): "
        f"{json.dumps(plan, ensure_ascii=False)}"
    )

    return plan


# ============================================================
# Execute Discord retrieval plan
# ============================================================

async def execute_retrieval_plan(message, plan: dict):
    if not plan["needs_discord"]:
        console_log("PHASE 2: No Discord history required.")
        return "", [], []

    console_log("PHASE 2: Executing Discord retrieval plan...")

    all_messages = []
    all_images = []
    all_raid_events = []

    if message.guild is None:
        channel_lookup = {
            getattr(message.channel, "name", "DM").lower():
                message.channel
        }
    else:
        channel_lookup = {
            channel.name.lower(): channel
            for channel in message.guild.text_channels
        }

    for item in plan["channels"]:
        channel = channel_lookup.get(
            item["name"].lower()
        )

        if channel is None:
            console_log(
                f"RETRIEVAL: channel not found: #{item['name']}"
            )
            continue

        # Do not include the current user's new question itself when
        # fetching the current channel.
        before = (
            message
            if channel.id == message.channel.id
            else None
        )

        console_log(
            f"RETRIEVAL: #{channel.name} "
            f"history={item['history']} "
            f"embeds={plan['include_embeds']} "
            f"images={plan['include_images']}"
        )

        messages, images, raid_events = await collect_channel_history(
            channel,
            message.guild,
            item["history"],
            before=before,
            collect_embeds=plan["include_embeds"],
            collect_images=plan["include_images"],
        )

        console_log(
            f"RETRIEVAL RESULT: #{channel.name}: "
            f"{len(messages)} messages, "
            f"{len(images)} images discovered"
        )

        all_messages.extend(messages)
        all_images.extend(images)
        all_raid_events.extend(raid_events)

    all_messages.sort(
        key=lambda item: item["timestamp"]
    )

    history_lines = []

    for item in all_messages:
        stamp = item["timestamp"].astimezone(
            timezone.utc
        ).strftime("%Y-%m-%d %H:%M UTC")

        history_lines.append(
            f"[{stamp}] #{item['channel']} | "
            f"{item['author']}: {item['text']}"
        )

    # Only send the newest configured number of images.
    all_images.sort(
        key=lambda item: item["timestamp"],
        reverse=True
    )

    selected_images = []
    seen_urls = set()

    for image in all_images:
        if len(selected_images) >= MAX_IMAGES:
            break

        if image["url"] in seen_urls:
            continue

        selected_images.append(image)
        seen_urls.add(image["url"])

    console_log(
        f"RETRIEVAL COMPLETE: "
        f"{len(all_messages)} messages, "
        f"{len(selected_images)} images selected"
    )

    for image in selected_images:
        console_log(
            f"IMAGE SELECTED: "
            f"#{image['channel']} - {image['filename']}"
        )

    return "\n".join(history_lines), selected_images, all_raid_events


# ============================================================
# Final OpenAI answer
# ============================================================

def answer_direct_question_sync(
    question: str,
    current_channel: str,
    discord_history: str,
    image_urls: list[str],
) -> str:
    if discord_history:
        text = f"""
Current Discord channel: #{current_channel}

User message:
{question}

The Discord retrieval planner determined that the following server data is
relevant:

--- RETRIEVED DISCORD DATA ---
{discord_history}
--- END RETRIEVED DISCORD DATA ---

Answer the user's original message using the retrieved data when relevant.
"""
    else:
        text = question

    content = [
        {
            "type": "input_text",
            "text": text,
        }
    ]

    for url in image_urls:
        content.append({
            "type": "input_image",
            "image_url": url,
        })

    response = client_ai.responses.create(
        model=OPENAI_MODEL,
        instructions=load_answer_instructions(),
        tools=[
            {"type": "web_search"}
        ],
        input=[
            {
                "role": "user",
                "content": content,
            }
        ],
    )

    return response.output_text


def answer_troll_message_sync(
    target_name: str,
    message_text: str,
    current_channel: str,
    discord_history: str,
    image_urls: list[str],
) -> str:
    prompt_text = f"""
Write one short, playful, troll-ish reply to {target_name}'s Discord message.
Keep it light and non-hostile. Joke about the message or game context, not
protected traits, personal vulnerabilities, or real-world harm. Do not use
slurs, threats, or severe insults. Return only the reply text.

Current channel: #{current_channel}
Message:
{message_text}

Recent channel context:
{discord_history}
"""
    content = [{
        "type": "input_text",
        "text": prompt_text,
    }]
    for url in image_urls:
        content.append({
            "type": "input_image",
            "image_url": url,
        })

    response = client_ai.responses.create(
        model=OPENAI_MODEL,
        instructions=load_answer_instructions(),
        input=[{
            "role": "user",
            "content": content,
        }],
    )
    return response.output_text


def generate_troll_timeout_message_sync(target_name: str) -> str:
    response = client_ai.responses.create(
        model=OPENAI_MODEL,
        instructions=load_answer_instructions(),
        input=[{
            "role": "user",
            "content": (
                "Write one short, funny Discord announcement that the "
                f"10-minute troll mode targeting {target_name} has ended. "
                "Keep it playful and non-hostile. Return only the message."
            ),
        }],
    )
    return response.output_text.strip()


async def auto_disable_troll_mode(
    target_user_id: int,
    target_guild_id: int,
    channel_id: int,
    target_name: str,
    session_generation: int,
):
    global BOT_MODES, BOT_MODE
    global TROLL_TARGET_USER_ID, TROLL_TARGET_GUILD_ID, TROLL_TARGET_NAME
    global TROLL_AUTO_OFF_TASK, TROLL_SESSION_GENERATION

    try:
        await asyncio.sleep(TROLL_TARGET_CHANGE_COOLDOWN_SECONDS)
    except asyncio.CancelledError:
        return

    if (
        session_generation != TROLL_SESSION_GENERATION
        or "troll" not in BOT_MODES
        or TROLL_TARGET_USER_ID != target_user_id
        or TROLL_TARGET_GUILD_ID != target_guild_id
    ):
        return

    BOT_MODES.discard("troll")
    BOT_MODE = (
        "all"
        if BOT_MODES == {"mentioned", "qa", "troll"}
        else "both"
        if BOT_MODES == {"mentioned", "qa"}
        else ",".join(sorted(BOT_MODES)) or "none"
    )
    TROLL_TARGET_USER_ID = None
    TROLL_TARGET_GUILD_ID = None
    TROLL_TARGET_NAME = None
    TROLL_SESSION_GENERATION += 1
    TROLL_AUTO_OFF_TASK = None

    console_log(
        f"TROLL MODE AUTO-DISABLED after 10 minutes; previous target={target_name}"
    )

    try:
        announcement = await asyncio.to_thread(
            generate_troll_timeout_message_sync,
            target_name,
        )
        if not announcement:
            raise ValueError("OpenAI returned an empty troll timeout announcement")
    except Exception as error:
        console_log(
            f"Could not generate troll timeout announcement: {repr(error)}"
        )
        announcement = (
            f"Troll mode for {target_name} has expired. The cooldown boss wins this round."
        )

    channel = discord_client.get_channel(channel_id)
    if channel is None:
        try:
            channel = await discord_client.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
            console_log(
                f"Could not find troll timeout announcement channel: {error}"
            )
            return

    try:
        await channel.send(announcement)
    except (discord.Forbidden, discord.HTTPException) as error:
        console_log(f"Could not send troll timeout announcement: {error}")


def answer_indirect_question_sync(
    question: str,
    current_channel: str,
    discord_history: str,
    image_urls: list[str],
) -> Optional[str]:
    prompt_text = f"""
Current Discord channel: #{current_channel}

User question:
{question}

Recent channel history:
--- BEGIN HISTORY ---
{discord_history}
--- END HISTORY ---

This is a confidence check. Return only valid JSON with exactly these fields:
{{"confident": true, "answer": "Your concise answer"}}

Decide whether you can provide a confident, useful answer under the answer
instructions. If history does not establish a raid outcome, the configured
Warcraft Logs link is an allowed fallback; do not claim an unverified outcome.
Return confident=false and an empty answer only when neither the available
context nor an allowed fallback supports a useful answer.
"""

    content = [{
        "type": "input_text",
        "text": prompt_text,
    }]

    for url in image_urls:
        content.append({
            "type": "input_image",
            "image_url": url,
        })

    response = client_ai.responses.create(
        model=OPENAI_MODEL,
        instructions=load_answer_instructions(),
        tools=[
            {"type": "web_search"}
        ],
        input=[
            {
                "role": "user",
                "content": content,
            }
        ],
    )

    try:
        result = json.loads(strip_json_fences(response.output_text))
    except (json.JSONDecodeError, TypeError):
        return None

    if not isinstance(result, dict):
        return None

    if result.get("confident") is not True:
        return None

    answer = result.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        return None

    return answer.strip()


# ============================================================
# Discord output
# ============================================================

async def send_long_message(message, text):
    while text:
        if len(text) <= 2000:
            await message.reply(text, mention_author=False)
            break

        split_at = text.rfind("\n", 0, 1900)

        if split_at == -1:
            split_at = text.rfind(" ", 0, 1900)

        if split_at == -1:
            split_at = 1900

        chunk = text[:split_at]
        text = text[split_at:].lstrip()

        await message.reply(chunk, mention_author=False)


async def send_openai_error(message, error):
    error_text = str(error)

    if (
        "credit_balance_exhausted" in error_text
        or "insufficient_quota" in error_text
        or "no credits remaining" in error_text.lower()
    ):
        console_log("OPENAI API CREDIT BALANCE EXHAUSTED")

        await message.reply(
            "I can't answer right now because the OpenAI API account "
            "is out of credits. An admin needs to add API credits "
            "before I can continue."
        )
    else:
        console_log(
            f"OPENAI RATE LIMIT ERROR: {repr(error)}"
        )

        await message.reply(
            "OpenAI is temporarily rate-limiting requests. "
            "Please try again in a little bit."
        )


# ============================================================
# Discord events
# ============================================================

@dataclass(frozen=True)
class RaidSignup:
    name: str
    signup_order: int
    status: str = "confirmed"
    class_name: Optional[str] = None
    spec: Optional[str] = None


def parse_raid_signups(data: dict) -> list[RaidSignup]:
    """Parse Raid-Helper embed fields into structured signup records."""
    signups = []
    seen = set()

    for field in data.get("embed", {}).get("fields", []):
        # Raid-Helper markdown may arrive either escaped or unescaped.
        value = str(field.get("value", "")).replace("\\", "")

        status = "confirmed"
        if re.search(r"\bBench\s*\(\d+\)", value, re.IGNORECASE):
            status = "bench"
        elif re.search(r"\bAbsence\s*\(\d+\)", value, re.IGNORECASE):
            status = "absence"

        class_match = re.search(
            r"\*\*__([^_]+)__\s*\(\d+\)\*\*",
            value,
        )
        class_name = (
            class_match.group(1).strip()
            if class_match
            else None
        )

        # Examples:
        # <:Elemental:637...> `1` **Muskazze**
        # `20` **Roufas/Duckstock**
        signup_pattern = re.compile(
            r"(?:<:([A-Za-z0-9_]+):\d+>\s*)?"
            r"`(\d+)`\s+\*\*(.+?)\*\*"
        )

        for match in signup_pattern.finditer(value):
            spec, signup_order, name = match.groups()
            name = name.strip()
            key = (int(signup_order), name.casefold())

            if key in seen:
                continue

            signups.append(
                RaidSignup(
                    name=name,
                    signup_order=int(signup_order),
                    status=status,
                    class_name=class_name,
                    spec=spec,
                )
            )
            seen.add(key)

    return signups


def get_raid_usernames(data: dict) -> list[str]:
    """Compatibility helper for callers that only need response names."""
    return [
        signup.name
        for signup in parse_raid_signups(data)
    ]


def get_raid_event_timestamp(data: dict) -> Optional[datetime]:
    embed = data.get("embed", data)
    text_parts = [embed.get("description", "")]
    text_parts.extend(
        field.get("value", "")
        for field in embed.get("fields", [])
    )
    match = re.search(r"<t:(\d{9,12})(?::[tTdDfFR])?>", "\n".join(text_parts))
    if not match:
        return None

    try:
        return datetime.fromtimestamp(int(match.group(1)), timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def get_raid_roster_names() -> list[str]:
    try:
        instructions = load_answer_instructions()
    except OSError:
        return []

    try:
        roster_section = instructions.split("ROSTER:", 1)[1]
        roster_section = roster_section.split(
            "CONFIDENCE-CHECK OUTPUT:",
            1,
        )[0]
    except IndexError:
        return []

    return [
        line.strip()
        for line in roster_section.splitlines()
        if line.strip()
    ]


def normalize_raid_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def answer_no_response_roster_query(
    question: str,
    current_channel: str,
    raid_events: list[dict],
) -> Optional[str]:
    normalized_question = " ".join(question.casefold().split())
    asks_for_missing = any(
        phrase in normalized_question
        for phrase in (
            "hasn't signed up",
            "has not signed up",
            "signed up at all",
            "no response",
            "responded at all",
        )
    )
    if "roster" not in normalized_question or not asks_for_missing:
        return None

    day_match = re.search(
        r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
        normalized_question,
    )
    requested_channel = (
        f"{day_match.group(1)}-raid"
        if day_match
        else current_channel.casefold()
    )
    event_candidates = [
        event
        for event in raid_events
        if event["channel"].casefold() == requested_channel
    ]
    if not event_candidates:
        return None

    now = datetime.now(timezone.utc)
    upcoming_events = [
        event
        for event in event_candidates
        if event.get("event_timestamp")
        and event["event_timestamp"] >= now
    ]
    if upcoming_events:
        selected_event = min(
            upcoming_events,
            key=lambda event: event["event_timestamp"],
        )
    else:
        selected_event = max(
            event_candidates,
            key=lambda event: event["message_timestamp"],
        )

    roster = get_raid_roster_names()
    if not roster:
        return None

    responded_names = {
        normalize_raid_name(name)
        for name in selected_event["usernames"]
    }
    missing_names = []

    for roster_entry in roster:
        aliases = re.split(r"\s+aka\s+", roster_entry, flags=re.IGNORECASE)
        if not any(
            normalize_raid_name(alias) in responded_names
            for alias in aliases
        ):
            missing_names.append(roster_entry)

    if not missing_names:
        return "No roster members are missing a response."

    return "No response: " + ", ".join(missing_names) + "."

@discord_client.event
async def on_ready():
    print(f"Logged in as {discord_client.user}")
    print(f"Bot ID: {discord_client.user.id}")
    print(f"Bot modes: {', '.join(sorted(BOT_MODES))}")
    print(f"Answer model: {OPENAI_MODEL}")
    print(f"Planner model: {PLANNER_MODEL}")
    print(f"Max history/channel: {MAX_HISTORY_PER_CHANNEL}")
    print(f"Max channels/query: {MAX_CHANNELS_PER_QUERY}")
    print(f"Answer history limit: {ANSWER_HISTORY_LIMIT}")
    print(f"Answer prompt file: {ANSWER_PROMPT_FILE.resolve()}")
    print(f"Max images/query: {MAX_IMAGES}")
    print(f"Log file: {LOG_FILE.resolve()}")
    print(f"Embed capture file: {EMBED_LOG_FILE.resolve()}")
    print("Ready.")



# Auction House commands bypass the AI planner and run in a worker thread.
auction_house_lock = asyncio.Lock()
PRICE_CHECK_PATTERN = re.compile(
    r"^(?:price\s*check(?:\s*:\s*|\s+)|pc\s*:\s*)(.*)$",
    re.IGNORECASE | re.DOTALL,
)

def auction_price_answer(item_name):
    from auction_house import AuctionHouse, money
    ah = AuctionHouse()
    ah.check_local_folder()
    rows = ah.price_check(item_name=item_name)
    if not rows:
        return f"No recorded Auction House prices found for {item_name!r}."
    lines = ["**Auction House price check** — daily observations, not live quotes"]
    for row in rows[:10]:
        name = row["name"] or str(row["item_id"])
        name = discord.utils.escape_mentions(discord.utils.escape_markdown(name))
        realm = discord.utils.escape_mentions(discord.utils.escape_markdown(row["realm"]))
        line = (
            f"**{name}** [{row['item_key']}] — {realm}\n"
            f"Low: {money(row['low'])} | High: {money(row['high'])} "
            f"| Observed: {row['date']}"
        )
        lines.append(line)
    if len(rows) > 10:
        lines.append(f"Showing 10 of {len(rows)} results; try a more specific name.")
    return "\n".join(lines)

# Uploads are server-only; optional channel and role IDs further restrict access.
AH_UPLOAD_CHANNEL = os.getenv("MUSK_GPT_AH_UPLOAD_CHANNEL_ID", "").strip()
AH_UPLOAD_ROLE = os.getenv("MUSK_GPT_AH_UPLOAD_ROLE_ID", "").strip()
AH_UPLOAD_ENABLED = os.getenv("MUSK_GPT_AH_UPLOAD_ENABLED", "0") == "1"
ah_upload_pending = 0
ah_upload_last_global = None
ah_upload_last_user = {}

def run_auction_upload_worker(data, contributor_id):
    # Explicit environment allowlist: do not inherit Discord or OpenAI keys.
    allowed = {"systemroot", "windir", "path", "temp", "tmp", "comspec",
               "auctionator_allowed_realms"}
    env = {k:v for k,v in os.environ.items() if k.casefold() in allowed}
    env["PYTHONIOENCODING"] = "utf-8"
    script = Path(__file__).resolve().with_name("auction_house.py")
    result = subprocess.run(
        [sys.executable, "-I", str(script), "--db",
         str(Path("auction_house.db").resolve()), "--upload-worker", str(contributor_id)],
        input=data, capture_output=True, timeout=30, env=env, check=False,
    )
    if result.returncode:
        raise ValueError("Worker rejected upload")
    return json.loads(result.stdout)

async def handle_auction_upload(message, command_text):
    global ah_upload_pending, ah_upload_last_global
    from auction_house import UPLOAD_LIMIT
    files = [a for a in message.attachments if a.filename.casefold() == "auctionator.lua"]
    requested = re.fullmatch(r"(?:update\s*ah|ah\s*update|import\s*ah|ah\s*import)\s*:?",
                             command_text, re.IGNORECASE)
    if not files and not requested:
        return False
    async def reply(text):
        await message.reply(text, mention_author=False)
        return True
    if not AH_UPLOAD_ENABLED:
        return await reply("Auctionator uploads are disabled by the administrator.")
    if message.guild is None:
        return await reply("Auctionator uploads must be submitted in a server channel.")
    if AH_UPLOAD_CHANNEL and str(message.channel.id) != AH_UPLOAD_CHANNEL:
        return await reply("Use the configured Auctionator upload channel.")
    if AH_UPLOAD_ROLE and not any(str(r.id) == AH_UPLOAD_ROLE for r in getattr(message.author, "roles", ())):
        return await reply("You do not have the required Auctionator contributor role.")
    if not files:
        return await reply("Attach your account-level Auctionator.lua after an AH scan and /reload.")
    if len(files) != 1 or len(message.attachments) != 1:
        return await reply("Attach exactly one Auctionator.lua file.")
    attachment = files[0]
    if not 0 < attachment.size <= UPLOAD_LIMIT:
        return await reply("Invalid attachment size. Maximum is 8 MiB.")
    now = time.monotonic()
    for uid, timestamp in list(ah_upload_last_user.items()):
        if now - timestamp >= 300:
            del ah_upload_last_user[uid]
    if message.author.id in ah_upload_last_user:
        return await reply("Please wait five minutes between uploads.")
    if ah_upload_last_global is not None and now - ah_upload_last_global < 30:
        return await reply("Another upload was recently accepted. Try again in 30 seconds.")
    if ah_upload_pending >= 3:
        return await reply("Auctionator upload queue is full.")
    ah_upload_pending += 1
    ah_upload_last_global = now
    ah_upload_last_user[message.author.id] = now
    try:
        async with auction_house_lock:
            data = await asyncio.wait_for(attachment.read(), timeout=60)
            if len(data) != attachment.size or len(data) > UPLOAD_LIMIT:
                raise ValueError("Incomplete or oversized attachment")
            result = await asyncio.to_thread(run_auction_upload_worker, data, message.author.id)
        if result["status"] == "unchanged":
            answer = "That Auctionator file has already been imported. No changes needed."
        else:
            answer = (
                "**Auction House database updated!**\n"
                f"Daily observations processed: {result['observations']:,}\n"
                f"Observations outside catalog/realm/date policy skipped: {result.get('skipped',0):,}\n"
                "Thanks for contributing!"
            )
        console_log(f"AH IMPORT: contributor={message.author.id} status={result['status']} sha256={result['sha256']}")
    except (TimeoutError, subprocess.TimeoutExpired):
        console_log(f"AH IMPORT TIMEOUT: contributor={message.author.id}")
        answer = "Auction House import timed out. Ask an administrator to verify import status before retrying."
    except Exception as exc:
        console_log(f"AH IMPORT ERROR: contributor={message.author.id} type={type(exc).__name__}")
        answer = "Auction House import rejected or failed. Check the file or contact an administrator."
    finally:
        ah_upload_pending -= 1
    return await reply(answer)


def auction_scanner_answer(kind):
    from auction_house import AuctionHouse
    from auction_scanners import scan, report
    ah = AuctionHouse()
    ah.check_local_folder()
    return report(scan(ah, kind, os.getenv("MUSK_GPT_AH_SCAN_REALM", "PvE Horde")))


async def handle_auction_scanner(message, command_text):
    match = re.fullmatch(r"(writ|crate)\s*check\s*:?", command_text, re.IGNORECASE)
    if not match:
        return False
    try:
        async with auction_house_lock:
            answer = await asyncio.to_thread(auction_scanner_answer, match.group(1).lower())
    except Exception as exc:
        console_log(f"AH SCANNER ERROR: {type(exc).__name__}: {exc}")
        answer = "Auction House scanner failed. Please try again or contact an administrator."
    await send_long_message(message, discord.utils.escape_mentions(answer))
    return True


async def handle_price_check(message, command_text):
    match = PRICE_CHECK_PATTERN.fullmatch(command_text)
    if not match:
        return False
    item_name = " ".join(match.group(1).strip().split())
    if len(item_name) >= 2 and item_name[0] == item_name[-1] and item_name[0] in "\"'":
        item_name = item_name[1:-1].strip()
    if not item_name or len(item_name) > 200:
        answer = "Usage: @MuskazzeGPT Price Check: Bat Wing"
    else:
        try:
            async with auction_house_lock:
                answer = await asyncio.to_thread(auction_price_answer, item_name)
        except Exception as exc:
            console_log(f"AUCTION HOUSE ERROR: {exc!r}")
            answer = "Auction House price lookup failed. Please try again later."
    await send_long_message(message, discord.utils.escape_mentions(answer))
    return True


@discord_client.event
async def on_message(message):
    global BOT_MODES, BOT_MODE
    global TROLL_TARGET_USER_ID, TROLL_TARGET_GUILD_ID, TROLL_TARGET_NAME
    global TROLL_AUTO_OFF_TASK

    if message.author.bot:
        return

    channel_name = getattr(message.channel, "name", "DM")

    console_log(
        f"INCOMING from {message.author.display_name} "
        f"in #{channel_name}: {message.content!r}"
    )

    command_text = message.content.strip()
    if discord_client.user:
        command_text = re.sub(
            rf"<@!?{discord_client.user.id}>",
            "",
            command_text,
        ).strip()
    command_text = re.sub(r"<@&\d+>", "", command_text).strip()

    # Require a real bot mention, or an explicit DM, for price commands.
    # Run before keyword, troll, QA, and planner routing.
    if discord_client.user and (
        discord_client.user.id in message.raw_mentions
        or discord_client.user in message.mentions
        or isinstance(message.channel, discord.DMChannel)
    ):
        if await handle_auction_upload(message, command_text):
            return
        if await handle_auction_scanner(message, command_text):
            return
        if await handle_price_check(message, command_text):
            return

    mode_command = re.fullmatch(
        r"enable\s+(.+?)\s+mode(?:\s+(.+))?",
        command_text,
        re.IGNORECASE,
    )
    if mode_command:
        if not is_mode_admin(message):
            console_log(
                f"IGNORED: mode change requested by unauthorized user "
                f"{message.author.id}."
            )
            return

        try:
            requested_modes = parse_bot_modes(mode_command.group(1))
        except ValueError:
            await message.reply(
                "Use `enable qa,mentioned mode`, or include `troll` "
                "with a target name.",
                mention_author=False,
            )
            return

        target_name = (mode_command.group(2) or "").strip().rstrip(".! ")
        start_troll_timer = False
        troll_target = None
        if "troll" in requested_modes and target_name:
            if message.guild is None:
                await message.reply(
                    "Troll mode must be configured in a server channel.",
                    mention_author=False,
                )
                return

            target = await resolve_troll_target(message.guild, target_name)
            if target is None:
                await message.reply(
                    "I couldn't uniquely find that member. Try their exact "
                    "server name or mention them.",
                    mention_author=False,
                )
                return

            cooldown_remaining = lock_troll_target(target.id)
            if cooldown_remaining > 0:
                minutes = int(cooldown_remaining // 60)
                seconds = int(cooldown_remaining % 60)
                await message.reply(
                    "Troll target changes and re-enabling troll mode are "
                    "locked for 10 minutes after selection. Try again in "
                    f"{minutes}m {seconds}s.",
                    mention_author=False,
                )
                return

            troll_target = target
            same_active_target = (
                "troll" in BOT_MODES
                and TROLL_TARGET_USER_ID == target.id
                and TROLL_TARGET_GUILD_ID == message.guild.id
            )
            if not same_active_target:
                cancel_troll_auto_off()
                start_troll_timer = True

            TROLL_TARGET_USER_ID = target.id
            TROLL_TARGET_GUILD_ID = message.guild.id
            TROLL_TARGET_NAME = target.display_name
            confirmation = (
                f"Enabled {', '.join(sorted(requested_modes))} modes; "
                f"troll target is {target.display_name}."
            )
        elif "troll" in requested_modes:
            cancel_troll_auto_off()
            requested_modes = {"qa", "mentioned"}
            TROLL_TARGET_USER_ID = None
            TROLL_TARGET_GUILD_ID = None
            TROLL_TARGET_NAME = None
            confirmation = (
                "No troll target name was provided; enabled QA and "
                "mentioned modes instead."
            )
        else:
            if target_name:
                await message.reply(
                    "A target name is only accepted when `troll` is one "
                    "of the enabled modes.",
                    mention_author=False,
                )
                return
            cancel_troll_auto_off()
            TROLL_TARGET_USER_ID = None
            TROLL_TARGET_GUILD_ID = None
            TROLL_TARGET_NAME = None
            confirmation = (
                f"Runtime modes enabled: {', '.join(sorted(requested_modes))}."
            )

        BOT_MODES = requested_modes
        BOT_MODE = (
            "all"
            if BOT_MODES == {"mentioned", "qa", "troll"}
            else "both"
            if BOT_MODES == {"mentioned", "qa"}
            else next(iter(BOT_MODES))
        )
        if start_troll_timer and troll_target is not None:
            TROLL_AUTO_OFF_TASK = asyncio.create_task(
                auto_disable_troll_mode(
                    troll_target.id,
                    message.guild.id,
                    message.channel.id,
                    troll_target.display_name,
                    TROLL_SESSION_GENERATION,
                )
            )
        enabled_modes = ", ".join(sorted(BOT_MODES))
        console_log(
            f"RUNTIME MODE UPDATED by {message.author.id}: {enabled_modes}; "
            f"troll_target={TROLL_TARGET_NAME or 'none'}"
        )
        await message.reply(
            confirmation,
            mention_author=False,
        )
        return

    if re.search(r"\bryan\b", message.content, re.IGNORECASE):
        console_log("KEYWORD MATCH: Ryan; sending negative reply.")
        try:
            await message.reply("Fuck Ryan!", mention_author=False)
        except discord.Forbidden:
            console_log("Could not reply to Ryan keyword message.")
        return

    bot_id = (
        discord_client.user.id
        if discord_client.user
        else None
    )

    parsed_mention = (
        discord_client.user is not None
        and discord_client.user in message.mentions
    )

    raw_mention = (
        bot_id is not None
        and bot_id in message.raw_mentions
    )

    literal_mention = (
        bot_id is not None
        and (
            f"<@{bot_id}>" in message.content
            or f"<@!{bot_id}>" in message.content
        )
    )

    is_dm = isinstance(
        message.channel,
        discord.DMChannel
    )

    mentioned = (
        parsed_mention
        or raw_mention
        or literal_mention
    )

    console_log(
        f"ROUTING: mentioned={mentioned}, "
        f"parsed={parsed_mention}, "
        f"raw={raw_mention}, "
        f"literal={literal_mention}, "
        f"dm={is_dm}"
    )

    question = message.content

    if discord_client.user:
        question = question.replace(
            f"<@{discord_client.user.id}>",
            ""
        ).replace(
            f"<@!{discord_client.user.id}>",
            ""
        ).strip()

    troll_trigger = (
        "troll" in BOT_MODES
        and message.guild is not None
        and message.guild.id == TROLL_TARGET_GUILD_ID
        and message.author.id == TROLL_TARGET_USER_ID
    )

    if not question and not message.attachments and not troll_trigger:
        try:
            await message.reply("What's up?")
        except discord.Forbidden:
            console_log(
                "Could not reply in this channel."
            )
        return

    mention_trigger = "mentioned" in BOT_MODES and (mentioned or is_dm)
    qa_trigger = "qa" in BOT_MODES and looks_like_question(question)

    if not mention_trigger and not qa_trigger and not troll_trigger:
        console_log(
            "IGNORED: message matched neither enabled trigger "
            "(direct mention, question, nor troll target)."
        )
        return

    trigger_type = (
        "troll"
        if troll_trigger
        else "mentioned" if mention_trigger else "qa"
    )

    print()
    console_log("=" * 72)
    console_log(
        f"QUESTION from {message.author.display_name} "
        f"in #{channel_name}"
    )
    console_log(question)
    console_log("=" * 72)

    if request_lock.locked():
        console_log("REQUEST QUEUED: waiting for the active request to finish")

    await request_lock.acquire()

    try:
        start_time = time.perf_counter()
        console_log(
            f"ROUTE: {trigger_type.upper()} trigger; "
            "planner and retrieval run before the response decision."
        )
        plan = await create_retrieval_plan(
            message,
            question,
        )
        discord_history, selected_images, raid_events = (
            await execute_retrieval_plan(
                message,
                plan,
            )
        )

        image_urls = []
        seen_urls = set()

        for attachment in message.attachments:
            if (
                is_image_attachment(attachment)
                and attachment.url not in seen_urls
            ):
                image_urls.append(attachment.url)
                seen_urls.add(attachment.url)

        for image in selected_images:
            if len(image_urls) >= MAX_IMAGES:
                break

            if image["url"] not in seen_urls:
                image_urls.append(image["url"])
                seen_urls.add(image["url"])

        answer = answer_no_response_roster_query(
            question,
            channel_name,
            raid_events,
        )
        deterministic_signup_answer = answer is not None

        if deterministic_signup_answer:
            console_log(
                "PHASE 2: Built no-response answer from parsed "
                "Raid-Helper names and roster."
            )
        elif trigger_type == "qa":
            console_log(
                "PHASE 2: Evaluating whether the planner-selected context "
                "supports a confident answer..."
            )
            answer = await asyncio.to_thread(
                answer_indirect_question_sync,
                question,
                channel_name,
                discord_history,
                image_urls,
            )
            if answer is None:
                console_log(
                    "ROUTE RESULT: Q&A confidence was insufficient; "
                    "no reply sent."
                )
                return
        elif trigger_type == "troll":
            console_log(
                f"PHASE 2: Generating playful reply for troll target "
                f"{TROLL_TARGET_NAME}."
            )
            answer = await asyncio.to_thread(
                answer_troll_message_sync,
                TROLL_TARGET_NAME or message.author.display_name,
                question,
                channel_name,
                discord_history,
                image_urls,
            )
        else:
            console_log("PHASE 2: Answering direct mention regardless of confidence...")
            answer = await asyncio.to_thread(
                answer_direct_question_sync,
                question,
                channel_name,
                discord_history,
                image_urls,
            )

        elapsed = time.perf_counter() - start_time

        if deterministic_signup_answer:
            console_log(
                f"PHASE 4: Signup comparison completed in {elapsed:.2f}s"
            )
        else:
            console_log(
                f"PHASE 4: OpenAI response received in {elapsed:.2f}s"
            )

        log_interaction(
            message,
            question,
            answer,
            plan,
        )

        console_log(
            "PHASE 5: Sending response to Discord..."
        )

        await send_long_message(message, answer)

        console_log("DONE")
        print()

    except json.JSONDecodeError as e:
        log_error(message, e)

        console_log(
            f"PLANNER JSON ERROR: {repr(e)}"
        )

        try:
            await message.reply(
                "I had trouble deciding what Discord data to "
                "look up. Please try that question again."
            )
        except discord.Forbidden:
            console_log(
                "Could not reply in this channel."
            )

    except RateLimitError as e:
        log_error(message, e)

        try:
            await send_openai_error(
                message,
                e,
            )
        except discord.Forbidden:
            console_log(
                "Could not notify user in this channel."
            )

    except discord.Forbidden as e:
        log_error(message, e)

        console_log(
            f"DISCORD PERMISSION ERROR: {e}"
        )

    except Exception as e:
        log_error(message, e)

        console_log(
            f"ERROR: {repr(e)}"
        )

        try:
            await message.reply(
                f"Something went wrong: "
                f"`{type(e).__name__}`"
            )
        except discord.Forbidden:
            console_log(
                "Could not reply in this channel."
            )

    finally:
        request_lock.release()


discord_client.run(DISCORD_TOKEN)
