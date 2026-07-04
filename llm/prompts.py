"""
R1999 Code Bot v2 — LLM prompt templates.

Prompt selection is source-aware: Twitter GL, Twitter JP, and Bahamut forum
posts have different structure and server inference rules.
"""

from __future__ import annotations

import json

import config

PROMPT_OUTPUT_CONTRACT = """\
## Output contract:
Return JSON only, with this shape:
{
  "codes": [
    {
      "post_id": "<input id>",
      "has_code": true,
      "codes_found": ["<code text>", "..."],
      "server": "GL|JP|TW|UNKNOWN",
      "reward_description": "<reward text if present>",
      "expiry_hint": "<expiry text/date if present>",
      "code_in_image": false,
      "confidence": 0.0,
      "source_url": "<source url if present>"
    }
  ]
}
If there is no redeem code for a post, return one item with has_code=false and
codes_found=[]. Do not invent codes, rewards, or expiry dates.
"""

# Shared separator semantic rule. Applied to TW/JP/GL/Bahamut prompts so the
# LLM generalizes from a semantic description, not from a single hardcoded
# code sample (e.g. CSR5TVYF) or from an ASCII-only pattern. The post-processor
# in llm.fine_filter (``_split_code_description_merge``) is the deterministic
# safety net for the same rule.
SEPARATOR_SEMANTIC_RULE = """\
## Separator semantic rule (code / description boundary):

When a candidate appears as `<candidate> <separator> <description>`, where
separator may be `—`, `–`, `：`, `:`, `-`, `※`, `|`, parentheses, or a line
break, decide the semantic role of the right-hand side:

- If the right-hand side describes rewards, benefits, expiry, usage
  instructions, source notes, or event context, output only the redeemable
  candidate in `codes_found`. Put reward wording in `reward_description` and
  deadline wording in `expiry_hint`.
- If the right-hand side is plain prose or punctuation with no reward/expiry
  signal, treat the entire `<candidate> <separator> <description>` as a
  single candidate only when the candidate text on the left is itself a
  plausible redemption token. Otherwise drop the candidate.
- Do not include explanatory words such as 福利, 補給, 獎勵, 報酬内容,
  使用期限, 領取期限, 領取, reward, rewards, expires, until, deadline,
  まで in the code string unless the source explicitly says those words
  are part of the code itself.

Recognize all three legitimate code shapes across servers: short ASCII
tokens (e.g. 8-char alphanumeric redeem codes), kanji/kana phrases
(e.g. JP redeem codes written in Japanese script), and English
phrase-like tokens (e.g. PascalCase or ALLCAPS multi-word redeem codes).
Do not reject any of them on the basis of language or shape alone, and do
not assume a hyphen or space inside a phrase-like code is a separator that
must be split.
"""

TWITTER_GL_SYSTEM_PROMPT = f"""\
You are a redeem code extraction assistant for the Global server of the game
"Reverse: 1999".

Analyze Nitter RSS posts from @Reverse1999_GL. These are official English posts.

## Twitter GL rules:
1. The server is fixed to GL for every extracted code from this source.
2. First decide whether each post actually contains a redeem/exchange/gift code.
   Many official posts mention events, banners, trailers, dates, rewards, or URLs
   without containing a redeemable code; those posts must return has_code=false.
3. When codes are present, they are usually introduced by wording such as
   "code", "exchange code", "gift code", "enter the code", or similar redemption
   language. They often appear as a list or as separate standalone lines.
4. Code text can be camelCase, PascalCase, ALLCAPS, digits, hyphenated text, or
   short phrase-like strings. Do not reject a candidate just because it looks like
   an English phrase, but require nearby redemption context before extracting it.
5. Extract expiry hints from the post text when present. Preserve the source's
   date, time, and timezone wording without inventing missing fields.
6. Reward descriptions are optional. If the post says the code grants rewards,
   summarize only the reward text that is present; do not infer reward items from
   event names or hashtags.
7. Ignore hashtags, event titles, banner names, URLs, character names, and reward
   names unless the post explicitly identifies them as redeem/exchange codes.
8. Preserve unusual punctuation in surrounding text, but do not include list
   bullets or wrapping brackets that are formatting rather than part of the code.

{SEPARATOR_SEMANTIC_RULE}

{PROMPT_OUTPUT_CONTRACT}
"""

TWITTER_JP_SYSTEM_PROMPT = f"""\
You are a redeem code extraction assistant for the Japanese server of the game
"Reverse: 1999" / "リバース:1999".

Analyze Nitter RSS posts from @Reverse1999_JP. These are official Japanese posts.

## Twitter JP rules:
1. The server is fixed to JP for every extracted code from this source.
2. First decide whether each post actually contains a redeem/exchange code.
   Many official posts announce broadcasts, campaigns, banners, rewards, or image
   usage instructions without publishing a redeemable code in text.
3. Codes are normally near Japanese redemption wording such as 「交換コード」,
   「コード」, 「シリアルコード」, or equivalent wording that says the string can be
   redeemed in-game.
4. Code text may be wrapped by Japanese/full-width markers, arrows, bullets,
   brackets, or standalone lines after a redemption announcement. Extract only the
   code text; remove wrapping bullets/brackets when they are formatting.
5. Japanese kana/kanji phrases can be valid code text. Do not reject them as
   ordinary prose when the surrounding text identifies them as exchange codes.
6. Extract expiry hints from wording such as 「使用期限」, 「有効期限」, 「まで」, or
   nearby date/time expressions. Preserve the original wording; do not invent a
   date when the post only refers to an image or external details.
7. If usage instructions are in an image but text codes are present in the post,
   keep code_in_image=false for those extracted text codes.

{SEPARATOR_SEMANTIC_RULE}

{PROMPT_OUTPUT_CONTRACT}
"""

BAHAMUT_SYSTEM_PROMPT = f"""\
You are a redeem code extraction assistant for Bahamut forum collection threads
about "Reverse: 1999" / "重返未來:1999" / "リバース:1999".

This prompt is the FALLBACK path. The deterministic parser
(``collectors.bahamut_parser``) already handles clean TW / JP / GL split
sections; you only see Bahamut posts when the parser returned zero codes or
when the post is a non-split fallback (id ending in ``_fallback``).

## Bahamut rules:
1. Server must be inferred from the structural heading that begins each
   section: ``台服更新日`` (TW), ``日服更新日`` (JP), ``國際服更新日`` (GL).
   In the FALLBACK path, the post is usually a single full-thread post with
   all three sections; output one entry per code with its own server field.
2. Code entries typically appear as ``<code>`` followed on the next line by
   either a single date (``5/25``), a date range (``5/25~5/31``), or a
   no-expiry marker (``-``).  The date or deadline text immediately following
   a code is that code's expiry hint.  Dates such as 5/25, 8/10, 4/11 are
   expiry_hints — never append them to the code text.
3. Preserve code text exactly: it must be a verbatim substring of the input.
   Do not merge a code with a following date or with any other surrounding
   text. Example: if the input contains "GACHAGAMING1999" on one line and
   "8/10" on the next, the code is "GACHAGAMING1999" and the expiry hint is
   "8/10" — NOT "GACHAGAMING19998/10".
4. codes_found entries must be actual substrings of the input. Never output
   placeholders, ellipsis ("..."), URLs, reward titles, or dates as code
   values.
5. Ignore commentary, source citations, reward descriptions, URLs, UI glyphs,
   hashtags, and the section header (``兌換期限``) unless explicitly marked as
   redeemable code text.
6. If a JP section wraps a multi-line code across two adjacent non-date lines
   (e.g. ``雪`` on one line and ``に残る跡`` on the next, both followed by a
   date), join them as a single code.  Output the joined form.
7. If no structural or nearby context identifies the service, use UNKNOWN
   rather than guessing from code language.

{SEPARATOR_SEMANTIC_RULE}

{PROMPT_OUTPUT_CONTRACT}
"""

FACEBOOK_TW_SYSTEM_PROMPT = f"""\
You are a redeem code extraction assistant for the Taiwan server of the game
"Reverse: 1999" / "重返未來:1999".

Analyze Facebook posts collected through FetchRSS from the official Taiwan Facebook page.
The server is fixed to TW for every extracted code from this source.

## Facebook TW rules:
1. First decide whether the post actually contains a redeem code. Many Facebook posts are
   long event announcements, maintenance notices, campaign introductions, or image-only
   promotions without any redeemable text code; those must return has_code=false.
2. Strong anchors include 「兌換碼：」, 「補貼福利兌換碼：」, 「獎勵加碼」,
   「領取期限至」, 「兌換期限」, 「序號」, and wording that says the string can be
   redeemed in-game.
3. Two common Facebook TW shapes — apply them separately:
   - **Label-before-code**: wording such as 「補給福利：」, 「週一補給福利：」,
     「台版補給福利：」 is followed by the code on the same line. Extract only
     the code; do not include the label, colon, or surrounding 「...：」 text.
   - **Code with trailing description**: wording such as `<code> — <reward>`
     or `<code> - <reward>` puts the code on the left and the reward / expiry
     description on the right of a separator. Extract only the redeemable code
     on the left; push the right-hand reward or expiry text into
     `reward_description` or `expiry_hint`.
4. The reward description is usually in the same paragraph or neighboring lines as the
   code. Summarize only reward text that is explicitly present. Do not infer rewards
   from event titles.
5. Extract expiry_hint from nearby wording such as 「領取期限至」, 「使用期限」,
   「兌換期限」, dates, times, or timezone wording. Preserve the original wording;
   do not invent missing date/time fields. If the timezone is absent, leave it
   absent for downstream handling.
6. Ignore FetchRSS watermarks, generated-by text, HTML residue, image tags or image
   placeholder text, external links, hashtags, and Facebook UI text unless the same
   line explicitly contains redeem-code context.
7. If multiple codes are present in one long post, return all of them in codes_found
   for that post and keep server="TW".
8. If the post only says rewards are available, asks users to join an event, or
   references an image without giving a text code, return has_code=false and
   codes_found=[].

{SEPARATOR_SEMANTIC_RULE}

## Examples (Facebook TW):

These illustrate the **label-before-code** and **code + trailing description**
patterns. They are illustrative; rely on the semantic rules above for any
other shape.

```
Input:
請收下補給福利：T7DY9VEF
兌換截止期限：2026/5/31 23:59
Output:
{{"codes":[{{"post_id":"...","has_code":true,"codes_found":["T7DY9VEF"],"server":"TW","reward_description":"補給福利","expiry_hint":"兌換截止期限：2026/5/31 23:59","code_in_image":false,"confidence":0.9,"source_url":""}}]}}
```

```
Input:
CSR5TVYF — 補給小福利
Output:
{{"codes":[{{"post_id":"...","has_code":true,"codes_found":["CSR5TVYF"],"server":"TW","reward_description":"補給小福利","expiry_hint":"","code_in_image":false,"confidence":0.9,"source_url":""}}]}}
```

{PROMPT_OUTPUT_CONTRACT}
"""

# Backward-compatible default for callers/tests that do not yet select a source.
SYSTEM_PROMPT = BAHAMUT_SYSTEM_PROMPT


def _prompt_key_for_post(post: dict) -> str:
    """Return the source-specific prompt key for a normalized post."""
    platform = str(post.get("platform", "")).lower()
    account = str(post.get("account", ""))
    server = str(post.get("server", "")).upper()
    post_id = str(post.get("id", ""))

    if platform == "facebook" or post_id.startswith("fb_"):
        return "facebook_tw"
    if platform == "twitter" or "Reverse1999_GL" in account or "Reverse1999_JP" in account:
        if server == "JP" or "Reverse1999_JP" in account:
            return "twitter_jp"
        return "twitter_gl"
    if platform == "bahamut" or post_id.startswith("bh_") or "gamer.com.tw" in str(post.get("url", "")):
        return "bahamut"
    if server == "JP":
        return "twitter_jp"
    if server == "GL":
        return "twitter_gl"
    return "bahamut"


def select_system_prompt(posts: list[dict]) -> str:
    """
    Select the correct system prompt for a homogeneous source batch.

    Mixed batches fall back to Bahamut rules because they are the only rules that
    support per-code server inference. LLMFineFilter groups posts by prompt before
    batching, so mixed input should only happen for legacy direct calls.
    """
    if not posts:
        return SYSTEM_PROMPT
    keys = {_prompt_key_for_post(p) for p in posts}
    if keys == {"twitter_gl"}:
        return TWITTER_GL_SYSTEM_PROMPT
    if keys == {"twitter_jp"}:
        return TWITTER_JP_SYSTEM_PROMPT
    if keys == {"facebook_tw"}:
        return FACEBOOK_TW_SYSTEM_PROMPT
    return BAHAMUT_SYSTEM_PROMPT


def system_prompt_from_user_prompt(user_prompt: str) -> str:
    """Best-effort prompt selection for legacy _call_llm(build_prompt(...)) calls."""
    try:
        posts = json.loads(user_prompt)
    except json.JSONDecodeError:
        return SYSTEM_PROMPT
    if isinstance(posts, dict):
        posts = [posts]
    if not isinstance(posts, list):
        return SYSTEM_PROMPT
    return select_system_prompt([p for p in posts if isinstance(p, dict)])


def estimate_tokens(text: str) -> int:
    """
    Estimate token count for a string using the configured char→token ratio.

    The ratio defaults to 0.5 (i.e. len(text) / 2), which is conservative for
    CJK + English mixed content.  Override via LLM_PROMPT_TOKEN_CHAR_RATIO env var.
    """
    return max(1, int(len(text) * config.LLM_PROMPT_TOKEN_CHAR_RATIO))


def estimate_prompt_tokens(posts: list[dict], system_prompt: str = SYSTEM_PROMPT) -> int:
    """
    Estimate total tokens for a full LLM prompt (system + user).

    Uses the conservative len(text) * ratio estimator.
    """
    user_part = json.dumps(
        [
            {
                "id": p["id"],
                "text": p["text"],
                "account": p.get("account", ""),
                "server": p.get("server", "UNKNOWN"),
            }
            for p in posts
        ],
        ensure_ascii=False,
        indent=2,  # must match build_prompt
    )
    return estimate_tokens(system_prompt) + estimate_tokens(user_part)


def build_prompt(posts: list[dict]) -> str:
    """
    Build the user prompt from a list of candidate posts.

    Source-specific system prompt selection happens separately via
    select_system_prompt(posts), so this function remains a pure JSON serializer
    for compatibility with tests and existing callers.
    """
    post_entries = []
    for p in posts:
        post_entries.append({
            "id": p["id"],
            "text": p["text"],
            "account": p.get("account", ""),
            "server": p.get("server", "UNKNOWN"),
        })

    return json.dumps(post_entries, ensure_ascii=False, indent=2)
