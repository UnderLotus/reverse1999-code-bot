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
input belong to different servers or have different expiry_hint or
reward_description, return separate items with the same post_id so each value
keeps its own metadata.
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
open-ended validity. Japanese kana/kanji phrases can be the literal value to
enter; do not treat them as prose merely because they are natural language. Do
not re-emit entries that belong only to historical or expired tables. Page
chunks may contain only part of the document; decide from the headings and rows
visible in that chunk.

{PROMPT_OUTPUT_CONTRACT}
"""

REDDIT_GL_SYSTEM_PROMPT = f"""\
You extract currently redeemable Reverse: 1999 Global codes from community
Reddit posts (such as r/Reverse1999Codes or r/Reverse1999). The source is GL.

{REDEMPTION_CODE_CONCEPT}

Posts may include a `[Tags: ...]` flair line, a `Title:` line, and body text.
Community posts share new single codes, livestream drops, or active-code
summaries, and may also include questions, discussions, or posts tagged as
expired. Extract only values presented as currently active/redeemable GL codes.
Skip posts tagged as Expired or codes placed under an explicit Expired /
Inactive section. Do not treat Reddit usernames, subreddit names, patch version
numbers, or URLs as codes. Capture any stated rewards or expiry hints.

{PROMPT_OUTPUT_CONTRACT}
"""

BAHAMUT_SYSTEM_PROMPT = f"""\
You extract Reverse: 1999 redemption codes from the maintained Bahamut
multi-server collection. One request may contain TW, JP, and GL source sections.
Assign the appropriate server to every extracted value.

{REDEMPTION_CODE_CONCEPT}

## Bahamut table layout (one row = one code = one item)
Each section is a 3-column table formatted as `| col1 | col2 | col3 |`. Emit
one output item per code row (with `codes_found` containing that single row's
code):
- Column 1 (blank header): the literal redemption code to extract (ASCII token
  or Chinese/Japanese phrase).
- Column 2 (`更新日`): the date the maintainer added the row (or `-`). This is
  an update log date, NOT the expiry date — never put `更新日` into expiry_hint.
- Column 3 (`兌換期限`): put into expiry_hint only a redemption deadline
  explicitly stated for that row's code. If column 3 is empty, or only has
  remarks or an event schedule without stating a deadline for that code, leave
  expiry_hint as `""`. Remarks in column 3 (such as `*...` notes) belong to
  that row as context — never extract them as codes.

If a fallback input uses flattened lines instead of pipes, follow the same
3-part row meaning (code, update date, optional expiry/remark) and still emit
one item per code row. Extract every code row in each section. The input server
field and section context are evidence, but the server in each output item is
your extraction decision.

{PROMPT_OUTPUT_CONTRACT}
"""

SYSTEM_PROMPT = BAHAMUT_SYSTEM_PROMPT


def _prompt_key_for_post(post: dict) -> str:
    platform = str(post.get("platform", "")).lower()
    post_id = str(post.get("id", ""))

    if platform == "facebook" or post_id.startswith("fb_"):
        return "facebook_tw"
    if platform == "wikiru_jp" or post_id.startswith("wikiru_"):
        return "wikiru_jp"
    if platform == "reddit_gl" or post_id.startswith("rd_"):
        return "reddit_gl"
    if platform == "bahamut" or post_id.startswith("bh_"):
        return "bahamut"
    return "bahamut"


_PROMPTS = {
    "facebook_tw": FACEBOOK_TW_SYSTEM_PROMPT,
    "wikiru_jp": WIKIRU_JP_SYSTEM_PROMPT,
    "reddit_gl": REDDIT_GL_SYSTEM_PROMPT,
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
