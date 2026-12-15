"""
Answer-first replies with an honest brand mention (used when config.product.style == "disclosed_answer").

Two steps:
  1. fit check (gpt-4o-mini): only posts where a person asks for specific how-to help in the product's area
  2. answer (gpt-4o): concrete steps for the OP's situation, the brand mentioned once with a disclosure,
     or not at all when the subreddit's rules forbid self-promotion
Checked in code: no links or URLs, disclosure present whenever the brand is named, length limits.
"""

import json
import os
import re
from config_loader import Config

URL = re.compile(r"(https?://|www\.|\b[a-z0-9-]+\.(com|io|ai|net|org|co|app)\b)", re.I)


def _client():
    from openai import OpenAI

    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise ValueError("OPENAI_API_KEY not set in environment")
    return OpenAI(api_key=key)


def _json(client, model: str, system: str, user: str, max_tokens: int, temperature: float) -> dict:
    res = client.chat.completions.create(
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        response_format={"type": "json_object"},
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
    )
    try:
        return json.loads(res.choices[0].message.content or "{}")
    except json.JSONDecodeError:
        return {}


def fit_check(title: str, body: str, config: Config) -> dict:
    p = config.product
    system = f"""You decide whether a Reddit post is a good place for a genuinely helpful expert answer about: {p.get('area')}.
Say yes ONLY when ALL are true:
- A person is asking for SPECIFIC help or instructions they can act on (how do I…, what should I change…, why isn't my site/brand showing up…, what's the right way to…).
- The question is about getting a brand, site, store or product named, cited or recommended by AI assistants (ChatGPT, Perplexity, Gemini, Claude, Google AI Overviews / AI Mode, Copilot), AEO/GEO, llms.txt, or AI crawlers.
- An expert could give a concrete, useful answer from the post alone.
Say no when the OP is SHARING (results, a case study, a tool, a workflow, an essay or "what we changed"), even if it ends with "thoughts?" or "what do you think?".
Say no to: news, opinion or debate posts, rants, memes, job or hiring posts, people promoting their own tool, link roundups, vague "is SEO dead" posts, and anything only loosely about AI.
Respond only with JSON: {{"fit": true | false, "question": "<the OP's actual question in one sentence>", "reason": "<short>"}}"""
    return _json(_client(), "gpt-4o-mini", system, f"TITLE: {title}\n\nBODY: {body[:2500]}", 200, 0)


def _rules_text(rules: list[str]) -> str:
    return "\n".join(f"- {r}" for r in rules[:15]) or "(no rules listed)"


def write_answer(title: str, body: str, question: str, subreddit: str, rules: list[str], config: Config, fix: list[str] | None = None) -> dict:
    p = config.product
    name = p["name"]
    system = f"""You are {p.get('persona')}. You answer Reddit questions about getting brands named and cited by AI assistants.
Write a reply to the OP that is genuinely the most useful answer in the thread.

What you know works (use ONLY what fits their kind of business, in your own words; never suggest something that doesn't apply to them):
{p.get('expertise')}

Answer rules:
- Answer THEIR question for THEIR situation (their platform, business type, what they tried). Name the specific thing to do next, not categories of advice.
- Skip generic SEO filler ("optimize your content", "use relevant keywords", "build authority", "create quality content").
- Sound like a person typing on Reddit: start with the answer, not by restating the question. No "Here are some steps", no closing summary sentence, no bold, no headings, no emojis, no hype.
- 80-200 words. Short paragraphs or a short plain numbered list.
- Never tell them to plug their product in communities.
- Only claims that are widely accepted or that you mark as your experience. Never invent statistics, studies or case results.
- NO links, NO URLs, NO domain names, no "DM me", no calls to action, no "check out".

Brand rule:
- Mention {name} exactly once, early, as the reason you know this (what you see in scans), WITH a disclosure in the same sentence, e.g. "(disclosure: I work on {name}, {p.get('one_liner')})" or "I work on {name}, and in our scans we keep seeing…".
- Facts you may use about {name}: {p.get('facts')}. Nothing else.
- Never say anything about competitors.
- If the SUBREDDIT RULES forbid self-promotion, product mentions, or affiliated posting, do NOT mention {name} at all: just answer.
- The answer must be fully useful even if the mention were deleted.

How to read the rules: brand_allowed_by_rules is false ONLY if a rule clearly forbids mentioning a company you work for or any self-promotion, including disclosed mentions without links. Rules that only ban links, spam, ads, unsolicited DMs or low-effort posts do NOT forbid a disclosed mention without a link.
Respond only with JSON: {{"brand_allowed_by_rules": true | false, "rule": "<the exact rule that forbids it, or empty>", "reply": "<the comment text>"}}"""
    user = f"SUBREDDIT: r/{subreddit}\nSUBREDDIT RULES:\n{_rules_text(rules)}\n\nOP QUESTION: {question}\n\nTITLE: {title}\n\nBODY: {body[:3000]}"
    if fix:
        user += "\n\nYOUR LAST DRAFT FAILED THESE CHECKS, fix them: " + "; ".join(fix)
    return _json(_client(), "gpt-4o", system, user, 600, 0.5)


def problems(reply: str, config: Config, brand_allowed: bool) -> list[str]:
    name = config.product["name"]
    out = []
    words = len(reply.split())
    if words < 50 or words > 260:
        out.append(f"length {words} words")
    if URL.search(reply.replace(name, "")):
        out.append("contains a link or domain")
    mentions = len(re.findall(re.escape(name), reply, re.I))
    if mentions > 1:
        out.append(f"{name} mentioned {mentions} times")
    if mentions and not brand_allowed:
        out.append("brand mentioned where rules forbid it")
    if not mentions and brand_allowed:
        out.append(f"mention {name} once, with a disclosure, as the reason you know this")
    if mentions and not re.search(r"\b(disclosure|i work on|i work at|i built|i'm building|i run|my team|we built|full disclosure)\b", reply, re.I):
        out.append("brand mentioned without disclosure")
    if re.search(r"\b(dm me|check out|sign up|free trial|link in|visit)\b", reply, re.I):
        out.append("call to action")
    m = STYLE.search(reply)
    if m:
        out.append(f'reads like a template ("{m.group(0)}"): no bold, no "here are some steps", no generic advice')
    return out


STYLE = re.compile(r"(\*\*|^#|here are (some|a few)|by focusing on|in summary|in conclusion|optimi[sz]e your content|quality content|great question)", re.I | re.M)


def generate_answer(title: str, body: str, subreddit: str, rules: list[str], config: Config) -> dict | None:
    """Returns {"reply", "question", "branded"} or None (not a fit / failed checks). Prints why."""
    fit = fit_check(title, body, config)
    if not fit.get("fit"):
        print(f"  [SKIP] not a how-to question: {fit.get('reason', '')}")
        return None
    question = fit.get("question", title)
    issues = None
    for _ in range(2):
        out = write_answer(title, body, question, subreddit, rules, config, issues)
        reply = str(out.get("reply", "")).strip()
        allowed = bool(out.get("brand_allowed_by_rules", False))
        issues = problems(reply, config, allowed)
        if not issues:
            break
    if not allowed:
        print(f"  [NO BRAND] r/{subreddit} rule: {str(out.get('rule', ''))[:160]}")
    if issues:
        print(f"  [SKIP] draft failed checks: {', '.join(issues)}")
        return None
    return {"reply": reply, "question": fit.get("question", ""), "branded": config.product["name"].lower() in reply.lower()}
