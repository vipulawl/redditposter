"""
Reddit Comment Bot - Core logic for finding and posting contextual comments.
"""

import os
import re
import time
import json
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional

import praw
from praw.models import Submission

from config_loader import load_config, Config
from comment_generator import generate_comment
from answer_generator import generate_answer


# State file to track which posts we've already commented on
STATE_FILE = Path(__file__).parent / "commented_posts.json"


def load_commented_posts() -> set[str]:
    """Load set of post IDs we've already commented on."""
    if not STATE_FILE.exists():
        return set()
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
            return set(data.get("post_ids", []))
    except (json.JSONDecodeError, IOError):
        return set()


def save_commented_post(post_id: str, config: Config):
    """Record that we commented on this post."""
    commented = load_commented_posts()
    commented.add(post_id)

    # Keep only recent entries to avoid unbounded growth (last 1000)
    commented_list = list(commented)
    if len(commented_list) > 1000:
        commented_list = commented_list[-1000:]

    with open(STATE_FILE, "w") as f:
        json.dump(
            {"post_ids": commented_list, "last_updated": datetime.now().isoformat()},
            f,
            indent=2,
        )


def create_reddit_client() -> praw.Reddit:
    """Create authenticated Reddit client. Supports web app (refresh token) or script app (username/password)."""
    client_id = os.environ["REDDIT_CLIENT_ID"]
    client_secret = os.environ["REDDIT_CLIENT_SECRET"]
    refresh_token = os.environ.get("REDDIT_REFRESH_TOKEN")

    if refresh_token:
        # Web app: use refresh token (no username/password needed)
        return praw.Reddit(
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            user_agent="redditcommentor:1.0",
        )
    else:
        # Script app: use username/password
        return praw.Reddit(
            client_id=client_id,
            client_secret=client_secret,
            user_agent=f"redditcommentor:1.0 (by /u/{os.environ['REDDIT_USERNAME']})",
            username=os.environ["REDDIT_USERNAME"],
            password=os.environ["REDDIT_PASSWORD"],
        )


def _phrase_matches_post(phrase: str, text_lower: str, exact_phrase: bool) -> bool:
    """If exact_phrase: whole phrase must appear with word boundaries (not inside a longer token)."""
    phrase = phrase.strip()
    if not phrase:
        return False
    if not exact_phrase:
        return phrase.lower() in text_lower

    words = phrase.lower().split()
    if not words:
        return False
    pat = r"(?<![a-z0-9])" + r"\s+".join(re.escape(w) for w in words) + r"(?![a-z0-9])"
    return re.search(pat, text_lower) is not None


def post_is_relevant(submission: Submission, config: Config) -> Optional[dict]:
    """
    Check if a post matches configured topic phrases.
    Returns a copy of the topic dict with _matched_phrase set, or None.
    """
    text = f"{submission.title} {submission.selftext or ''}"
    text_lower = text.lower()
    exact = config.settings.get("exact_phrase_match", True)

    for topic in config.topics:
        for kw in topic.get("keywords", []):
            if not isinstance(kw, str):
                continue
            if _phrase_matches_post(kw, text_lower, exact):
                out = dict(topic)
                out["_matched_phrase"] = kw.strip()
                return out
    return None


def already_commented_on_reddit(submission: Submission, reddit: praw.Reddit) -> bool:
    """
    Check Reddit directly if we've already commented on this post.
    Used when state file isn't available (e.g. GitHub Actions) to avoid double-posting.
    """
    try:
        submission.comment_sort = "new"
        submission.comments.replace_more(limit=0)
        my_name = reddit.user.me().name
        for comment in submission.comments.list():
            if comment.author and comment.author.name == my_name:
                return True
    except Exception:
        pass
    return False


def post_passes_filters(submission: Submission, config: Config) -> bool:
    """Check if post passes quality/recency filters."""
    settings = config.settings

    if submission.score < settings.get("min_post_score", 0):
        return False

    post_time = datetime.fromtimestamp(submission.created_utc)
    max_age = timedelta(hours=settings.get("max_post_age_hours", 24))
    if datetime.now() - post_time > max_age:
        return False

    if submission.num_comments > settings.get("max_existing_comments", 100):
        return False

    min_karma = settings.get("min_author_karma", 0)
    if min_karma > 0 and submission.author:
        try:
            if submission.author.link_karma + submission.author.comment_karma < min_karma:
                return False
        except Exception:
            pass  # If we can't get karma, allow the post

    return True


ACTIVITY_FILE = Path(__file__).parent / "state" / "sellonllm-activity.json"


SKIP_MEMORY_SECONDS = 48 * 3600  # longer than the 24 h post window, so a rejected post is never judged twice


def _read_activity() -> dict:
    try:
        return json.loads(ACTIVITY_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_activity(data: dict):
    ACTIVITY_FILE.parent.mkdir(exist_ok=True)
    ACTIVITY_FILE.write_text(json.dumps(data, indent=2))


def load_activity_log() -> list[dict]:
    return _read_activity().get("comments", [])


def log_comment(post_id: str, subreddit: str, permalink: str):
    """Kept in the repo (the workflow commits it), so limits hold even when Reddit won't share the comment history."""
    data = _read_activity()
    now = datetime.utcnow().timestamp()
    rows = [r for r in data.get("comments", []) if now - r["at"] < 30 * 86400]
    rows.append({"post": post_id, "sub": subreddit.lower(), "at": now, "url": f"https://reddit.com{permalink}"})
    data["comments"] = rows
    _write_activity(data)


def recently_rejected() -> set[str]:
    now = datetime.utcnow().timestamp()
    return {r["post"] for r in _read_activity().get("rejected", []) if now - r["at"] < SKIP_MEMORY_SECONDS}


def log_rejected(post_id: str):
    """Posts the fit check turned down, so later runs don't pay OpenAI to judge them again."""
    data = _read_activity()
    now = datetime.utcnow().timestamp()
    rows = [r for r in data.get("rejected", []) if now - r["at"] < SKIP_MEMORY_SECONDS and r["post"] != post_id]
    rows.append({"post": post_id, "at": now})
    data["rejected"] = rows
    _write_activity(data)


def recent_activity(reddit: praw.Reddit, config: Config) -> dict:
    """The account's own comments in the configured subreddits: how many in 24 h, the latest time, and where.
    Read from Reddit (needs the 'history' scope) and from the activity log; the higher count wins."""
    subs = {s.lower() for s in config.subreddits}
    now = datetime.utcnow().timestamp()
    out = {"last_24h": 0, "latest": 0.0, "by_sub": {}, "posted": set()}
    seen = set()

    def add(cid, sub, at, post=None):
        if cid in seen or sub not in subs:
            return
        seen.add(cid)
        if post:
            out["posted"].add(post)
        if now - at < 86400:
            out["last_24h"] += 1
        out["latest"] = max(out["latest"], at)
        out["by_sub"][sub] = max(out["by_sub"].get(sub, 0), at)

    try:
        for c in reddit.user.me().comments.new(limit=100):
            add(c.link_id.split("_")[-1], c.subreddit.display_name.lower(), c.created_utc, c.link_id.split("_")[-1])
    except Exception as e:
        print(f"[INFO] Reddit comment history unavailable ({e}); using the activity log")
    for r in load_activity_log():
        add(r["post"], r["sub"], r["at"], r["post"])
    return out


def subreddit_rules(subreddit) -> list[str]:
    try:
        return [f"{r.short_name}: {(r.description or '')[:300]}" for r in subreddit.rules]
    except Exception:
        return []


def write_summary(lines: list[str]):
    """GitHub Actions run summary: what was posted, without an email."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path and lines:
        with open(path, "a") as f:
            f.write("\n".join(lines) + "\n")


def run_bot(dry_run: bool = False, config_path: str = "config.yaml"):
    """
    Main bot loop: find relevant posts and post contextual comments.
    Set dry_run=True to only print what would be done without posting.
    """
    config = load_config(Path(__file__).parent / config_path)
    reddit = create_reddit_client()
    disclosed = config.product.get("style") == "disclosed_answer"
    rejected_ids = recently_rejected() if disclosed else set()
    summary = [f"## {config.product.get('name', 'Reddit bot')} run ({'dry run' if dry_run else 'live'})"]

    # Daily cap and spacing, read from the account itself so they hold across stateless runs
    activity = recent_activity(reddit, config) if disclosed else {"last_24h": 0, "latest": 0, "by_sub": {}}
    daily_cap = config.settings.get("daily_cap")
    gap = config.settings.get("min_gap_minutes", 0) * 60
    sub_days = config.settings.get("one_per_subreddit_per_days", 0)
    if disclosed and not dry_run:
        if daily_cap is not None and activity["last_24h"] >= daily_cap:
            print(f"Daily cap reached ({activity['last_24h']}/{daily_cap} in 24 h).")
            write_summary(summary + [f"Daily cap reached ({activity['last_24h']}/{daily_cap})."])
            return
        if gap and datetime.utcnow().timestamp() - activity["latest"] < gap:
            print("Last comment was too recent; waiting for the next run.")
            return

    commented_ids = load_commented_posts() if config.settings.get("skip_already_commented", True) else set()
    comments_posted = 0
    max_comments = config.settings.get("max_comments_per_run", 5)
    delay = config.settings.get("delay_between_comments", 300)
    max_age = timedelta(hours=config.settings.get("max_post_age_hours", 2))

    print(f"Starting bot run (dry_run={dry_run})")
    print(f"Subreddits: {config.subreddits}")
    print(f"Post window: last {config.settings.get('max_post_age_hours', 2)}h | Max comments: {max_comments}")
    print("-" * 50)

    posts_checked = 0
    posts_passed_filters = 0
    posts_matched_keywords = 0

    for subreddit_name in config.subreddits:
        if comments_posted >= max_comments:
            break

        try:
            subreddit = reddit.subreddit(subreddit_name)
            last_here = activity["by_sub"].get(subreddit_name.lower(), 0)
            if disclosed and sub_days and datetime.utcnow().timestamp() - last_here < sub_days * 86400:
                print(f"[SKIP] r/{subreddit_name}: replied there in the last {sub_days} days")
                continue
            rules = None
            sort = config.settings.get("post_sort", "new")
            limit = config.settings.get("posts_per_subreddit", 25)

            # Get posts based on sort order
            if sort == "hot":
                posts = subreddit.hot(limit=limit)
            elif sort == "new":
                posts = subreddit.new(limit=limit)
            elif sort == "rising":
                posts = subreddit.rising(limit=limit)
            else:
                posts = subreddit.hot(limit=limit)

            for submission in posts:
                if comments_posted >= max_comments:
                    break

                post_time = datetime.fromtimestamp(submission.created_utc)
                if datetime.now() - post_time > max_age:
                    break

                posts_checked += 1

                # Skip if already commented
                if submission.id in commented_ids or submission.id in activity.get("posted", set()):
                    continue

                # Check filters
                if not post_passes_filters(submission, config):
                    continue
                posts_passed_filters += 1

                # Check topic relevance (exact phrase match)
                topic = post_is_relevant(submission, config)
                if not topic:
                    continue
                posts_matched_keywords += 1
                matched = topic.get("_matched_phrase", "")
                if disclosed and submission.id in rejected_ids:
                    print(f"  [SKIP] judged not a fit in an earlier run: {submission.title[:50]}...")
                    continue
                print(f"  [EVAL] phrase={matched!r} | {submission.title[:55]}...")

                # Generate comment
                try:
                    if disclosed:
                        if rules is None:
                            rules = subreddit_rules(subreddit)
                        answer = generate_answer(submission.title, submission.selftext or "", subreddit_name, rules, config)
                        comment_text = answer["reply"] if answer else None
                    else:
                        comment_text = generate_comment(
                            submission_title=submission.title,
                            submission_body=submission.selftext or "",
                            topic=topic,
                            config=config,
                            matched_phrase=topic.get("_matched_phrase"),
                        )
                except Exception as e:
                    print(f"  [ERROR] Failed to generate comment for {submission.id}: {e}")
                    continue

                if not comment_text or len(comment_text.strip()) < 10:
                    if comment_text is None:
                        print(f"  [SKIP] OpenAI assessed post as not relevant: {submission.title[:50]}...")
                        if disclosed and not dry_run:
                            log_rejected(submission.id)
                    continue

                # Post or simulate
                if dry_run:
                    print(f"\n[DRY RUN] Would comment on: {submission.title[:60]}...")
                    print(f"  URL: https://reddit.com{submission.permalink}")
                    print(f"  Topic: {topic['name']}")
                    print(f"  Comment: {comment_text if disclosed else comment_text[:200] + '...'}")
                    summary.append(f"- **Would reply** in r/{subreddit_name}: [{submission.title[:80]}](https://reddit.com{submission.permalink})\n\n  > " + comment_text.replace("\n", "\n  > "))
                else:
                    # Double-check we haven't already commented (important when state isn't persisted, e.g. GitHub Actions)
                    if already_commented_on_reddit(submission, reddit):
                        print(f"  [SKIP] Already commented on {submission.id}")
                        commented_ids.add(submission.id)
                        continue
                    try:
                        submission.reply(comment_text)
                        print(f"\n[POSTED] Commented on: {submission.title[:60]}...")
                        print(f"  URL: https://reddit.com{submission.permalink}")
                        save_commented_post(submission.id, config)
                        if disclosed:
                            log_comment(submission.id, subreddit_name, submission.permalink)
                        summary.append(f"- **Replied** in r/{subreddit_name}: [{submission.title[:80]}](https://reddit.com{submission.permalink})\n\n  > " + comment_text.replace("\n", "\n  > "))
                        comments_posted += 1
                        time.sleep(delay)
                    except praw.exceptions.RedditAPIException as e:
                        print(f"  [ERROR] Reddit API: {e}")
                    except Exception as e:
                        print(f"  [ERROR] {e}")

        except Exception as e:
            print(f"[ERROR] Processing r/{subreddit_name}: {e}")

    print("-" * 50)
    print(f"Run complete. Comments posted: {comments_posted}")
    print(f"Summary: {posts_checked} posts checked, {posts_passed_filters} passed filters, {posts_matched_keywords} matched keywords")
    summary.append(f"\n{posts_checked} posts checked, {posts_matched_keywords} matched keywords, {comments_posted} replies posted.")
    write_summary(summary)


if __name__ == "__main__":
    import sys
    dry_run = "--dry-run" in sys.argv
    run_bot(dry_run=dry_run)
