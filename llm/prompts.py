"""Source-aware LLM prompts for semantic redemption-code extraction."""

from __future__ import annotations

import json

import config

PROMPT_OUTPUT_CONTRACT = """\
## Hard output contract
Return JSON only. Do not include analysis, markdown fences, or text before or
after the JSON object.

{
  "codes": [
    {
      "post_id": "<input id>",
      "has_code": true,
      "codes_found": ["<exact redeemable value>", "..."],
      "server": "GL|JP|TW|UNKNOWN",
      "reward_description": "<source-stated reward or empty string>",
      "expiry_hint": "<source-stated expiry or empty string>",
      "code_in_image": false,
      "confidence": 0.0,
      "source_url": "<input source URL or empty string>"
    }
  ]
}

Return at least one item for every input post_id. If an input contains no
redeemable value, return has_code=false and codes_found=[]. If values in one
input belong to different servers, return separate items with the same post_id.
"""

REDEMPTION_CODE_CONCEPT = """\
## What to extract
A redemption code is the exact value a player can enter in the game's exchange,
redeem, gift-code, or serial-code interface to claim an in-game benefit.

Recognize it by meaning and source structure, not by a narrow character pattern.
A real value may be short or long, numeric, alphanumeric, an English phrase, or
a Japanese/Chinese phrase, and may contain punctuation or spaces. A dedicated
code table/list, an explicit redeem instruction, or a value paired with rewards
or validity information is strong evidence.

Extract the redeemable value itself. Keep adjacent reward text and validity
information in their own fields. Navigation, article prose, event names, dates,
reward quantities, headings, and UI text are context rather than values unless
the source clearly presents them as the value a player should enter.

Cover every value supported by the source. Do not invent, normalize, translate,
or complete a value that is not present in the input.
"""

TWITTER_GL_SYSTEM_PROMPT = f"""\
You extract Reverse: 1999 redemption codes from official Global-server social
posts. The source is GL.

{REDEMPTION_CODE_CONCEPT}

Official posts frequently discuss events and rewards without publishing a code.
Use the post's meaning to distinguish an announcement from an actual value to
enter. When a code is published, preserve it exactly and capture any stated
reward or deadline. A value may appear in a sentence, standalone line, or list.

{PROMPT_OUTPUT_CONTRACT}
"""

TWITTER_JP_SYSTEM_PROMPT = f"""\
You extract Reverse: 1999 / リバース:1999 redemption codes from official
Japanese-server social posts. The source is JP.

{REDEMPTION_CODE_CONCEPT}

Japanese exchange values are often introduced by 交換コード, シリアルコード,
or equivalent redemption language. Kana/kanji phrases can be the literal value
to enter; do not treat them as prose merely because they are natural language.
Preserve the exact value and any stated 使用期限 or 有効期限.

{PROMPT_OUTPUT_CONTRACT}
"""

FACEBOOK_TW_SYSTEM_PROMPT = f"""\
You extract Reverse: 1999 / 重返未來:1999 redemption codes from official Taiwan
Facebook posts collected through FetchRSS. The source is TW.

{REDEMPTION_CODE_CONCEPT}

Posts may be long announcements. Determine whether they actually give a value
the player can enter. Labels such as 兌換碼, 序號, 補給福利, or 領取期限 provide
context, but the redeemable value is the text the player enters, not the label.
Preserve unusual Chinese or phrase-like values when the post presents them as
the code. Capture all values in the post and keep rewards/deadlines separate.

{PROMPT_OUTPUT_CONTRACT}
"""

WIKIRU_JP_SYSTEM_PROMPT = f"""\
You extract currently listed Reverse: 1999 / リバース:1999 JP redemption codes
from the Wikiru exchange-code page. The source is JP.

{REDEMPTION_CODE_CONCEPT}

The page contains wiki navigation plus code tables. Read table meaning: コード is
the value, 有効期間 is validity, 交換内容 is reward, and 備考 is context. Extract
all values in the current/latest code table, including values with an unknown or
open-ended validity. Do not re-emit entries that belong only to historical or
expired tables. Page chunks may contain only part of the document; decide from
the headings and rows visible in that chunk.

{PROMPT_OUTPUT_CONTRACT}
"""

FANDOM_GL_SYSTEM_PROMPT = f"""\
You extract currently redeemable Reverse: 1999 Global codes from the Fandom
Promotional Code page. The source is GL.

{REDEMPTION_CODE_CONCEPT}

The page separates Active content into Permanent and Current tables and also has
Expired sections. Extract every value in Active / Permanent / Current. Do not
extract values whose row is only under Expired, even though those strings are
real historical codes. Pair each active value with reward or expiry information
shown in its row when available.

{PROMPT_OUTPUT_CONTRACT}
"""

POCKETTACTICS_GL_SYSTEM_PROMPT = f"""\
You extract currently working Reverse: 1999 Global codes from the Pocket Tactics
codes guide. The source is GL.

{REDEMPTION_CODE_CONCEPT}

The article has a dedicated current-code list introduced by wording such as
"Here are all of the new Reverse: 1999 codes". Each list item presents the value
to enter and its rewards. Extract every value from that current list. The article
may later discuss how to redeem or list expired codes; those are context and
history, not currently working values.

{PROMPT_OUTPUT_CONTRACT}
"""

BAHAMUT_SYSTEM_PROMPT = f"""\
You extract Reverse: 1999 redemption codes from the maintained Bahamut
multi-server collection. One request may contain TW, JP, and GL source sections.
Assign the appropriate server to every extracted value.

{REDEMPTION_CODE_CONCEPT}

The input is a source table flattened into lines. After the 兌換期限 heading,
each row contributes a redeemable value followed by one or more validity lines.
A validity may be a date, range, time, or a marker meaning no stated expiry;
several adjacent date/time lines can describe one value's validity period. When a
value wrapped across adjacent non-date lines, read those lines together as the
literal value. Values can be ASCII tokens or natural-language Chinese/Japanese
phrases, so use row meaning rather than token shape. Extract every represented
code row and preserve its validity text. The input server field and section
context are evidence, but the server in each output item is your extraction
decision.

{PROMPT_OUTPUT_CONTRACT}
"""

SYSTEM_PROMPT = BAHAMUT_SYSTEM_PROMPT


def _prompt_key_for_post(post: dict) -> str:
    platform = str(post.get("platform", "")).lower()
    account = str(post.get("account", ""))
    server = str(post.get("server", "")).upper()
    post_id = str(post.get("id", ""))

    if platform == "facebook" or post_id.startswith("fb_"):
        return "facebook_tw"
    if platform == "wikiru_jp":
        return "wikiru_jp"
    if platform == "fandom_gl":
        return "fandom_gl"
    if platform == "pockettactics_gl":
        return "pockettactics_gl"
    if platform == "bahamut" or post_id.startswith("bh_"):
        return "bahamut"
    if platform == "twitter" or "Reverse1999_" in account:
        return "twitter_jp" if server == "JP" or "Reverse1999_JP" in account else "twitter_gl"
    if server == "JP":
        return "twitter_jp"
    if server == "GL":
        return "twitter_gl"
    return "bahamut"


_PROMPTS = {
    "twitter_gl": TWITTER_GL_SYSTEM_PROMPT,
    "twitter_jp": TWITTER_JP_SYSTEM_PROMPT,
    "facebook_tw": FACEBOOK_TW_SYSTEM_PROMPT,
    "wikiru_jp": WIKIRU_JP_SYSTEM_PROMPT,
    "fandom_gl": FANDOM_GL_SYSTEM_PROMPT,
    "pockettactics_gl": POCKETTACTICS_GL_SYSTEM_PROMPT,
    "bahamut": BAHAMUT_SYSTEM_PROMPT,
}


def select_system_prompt(posts: list[dict]) -> str:
    """Select one source prompt for a homogeneous source batch."""
    if not posts:
        return SYSTEM_PROMPT
    keys = {_prompt_key_for_post(post) for post in posts}
    if len(keys) == 1:
        return _PROMPTS[next(iter(keys))]
    return BAHAMUT_SYSTEM_PROMPT


def system_prompt_from_user_prompt(user_prompt: str) -> str:
    try:
        posts = json.loads(user_prompt)
    except json.JSONDecodeError:
        return SYSTEM_PROMPT
    if isinstance(posts, dict):
        posts = [posts]
    if not isinstance(posts, list):
        return SYSTEM_PROMPT
    return select_system_prompt([post for post in posts if isinstance(post, dict)])


def _prompt_post(post: dict) -> dict:
    entry = {
        "id": post["id"],
        "platform": post.get("platform", ""),
        "account": post.get("account", ""),
        "server": post.get("server", "UNKNOWN"),
        "source_url": post.get("url", ""),
        "text": post.get("text", ""),
    }
    if post.get("source_chunk_index") is not None:
        entry["source_chunk_index"] = post["source_chunk_index"]
        entry["source_chunk_count"] = post.get("source_chunk_count")
    return entry


def estimate_tokens(text: str) -> int:
    return max(1, int(len(text) * config.LLM_PROMPT_TOKEN_CHAR_RATIO))


def estimate_prompt_tokens(
    posts: list[dict],
    system_prompt: str = SYSTEM_PROMPT,
) -> int:
    user_part = json.dumps(
        [_prompt_post(post) for post in posts],
        ensure_ascii=False,
        indent=2,
    )
    return estimate_tokens(system_prompt) + estimate_tokens(user_part)


def build_prompt(posts: list[dict]) -> str:
    return json.dumps(
        [_prompt_post(post) for post in posts],
        ensure_ascii=False,
        indent=2,
    )
