"""Fetch tweet content via fxtwitter public API (no auth required)."""

import logging
import re
from dataclasses import dataclass, field

import requests
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception

logger = logging.getLogger(__name__)

FXTWITTER_API = "https://api.fxtwitter.com/{username}/status/{tweet_id}"
URL_PATTERN = re.compile(
    r"https?://(?:www\.)?(?:twitter\.com|x\.com)/([^/]+)/status/(\d+)"
)
MAX_THREAD_DEPTH = 30


@dataclass
class TweetData:
    url: str
    tweet_id: str
    username: str
    author_name: str
    text: str
    is_thread: bool = False
    thread_tweets: list[str] = field(default_factory=list)


def parse_tweet_url(url: str) -> tuple[str, str]:
    """Return (username, tweet_id) from a Twitter/X URL. Raises ValueError if invalid."""
    match = URL_PATTERN.match(url.strip())
    if not match:
        raise ValueError(f"Not a valid Twitter/X URL: {url}")
    return match.group(1), match.group(2)


def _is_rate_limit(exc: Exception) -> bool:
    return "429" in str(exc)


def _get_text(tweet_json: dict) -> str:
    """Extract tweet text from a tweet JSON object."""
    return tweet_json.get("text") or tweet_json.get("raw_text", {}).get("text", "") or ""


def _is_self_reply(tweet_json: dict) -> bool:
    """Return True if this tweet is a self-reply (thread continuation)."""
    replying_to = tweet_json.get("replying_to")
    if not replying_to or not isinstance(replying_to, dict):
        return False
    author_screen = tweet_json.get("author", {}).get("screen_name", "").lower()
    return replying_to.get("screen_name", "").lower() == author_screen


def _fetch_response(username: str, tweet_id: str) -> dict:
    """Fetch full fxtwitter response dict. Raises on failure."""
    api_url = FXTWITTER_API.format(username=username, tweet_id=tweet_id)
    resp = requests.get(api_url, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 200:
        raise RuntimeError(f"fxtwitter returned code {data.get('code')}: {data.get('message')}")
    return data


def _find_thread_root(tweet_json: dict, thread: list[dict], username: str) -> tuple[dict, list[dict]]:
    """
    Walk backwards through self-replies to find the thread root.
    Returns (root_tweet_json, thread_continuation_from_root).
    The root's thread continuation contains all subsequent tweets in the thread.
    """
    current_tweet = tweet_json
    current_thread = thread

    for _ in range(MAX_THREAD_DEPTH):
        if not _is_self_reply(current_tweet):
            return current_tweet, current_thread

        parent_id = current_tweet["replying_to"]["status"]
        try:
            parent_data = _fetch_response(username, parent_id)
            current_tweet = parent_data["tweet"]
            current_thread = parent_data.get("thread") or []
        except Exception:
            logger.warning("Could not fetch parent tweet %s — stopping backwards walk", parent_id)
            return current_tweet, current_thread

    return current_tweet, current_thread


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception(lambda exc: not _is_rate_limit(exc)),
    reraise=True,
)
def fetch_tweet(url: str) -> TweetData:
    """Fetch tweet data from fxtwitter API. Detects threads and fetches all tweets. Raises on failure."""
    username, tweet_id = parse_tweet_url(url)
    data = _fetch_response(username, tweet_id)

    tweet = data["tweet"]
    thread_from_response = data.get("thread") or []

    actual_username = tweet.get("author", {}).get("screen_name", username)
    author_name = tweet.get("author", {}).get("name", "")

    # Detect thread: either there are continuation tweets, or we're mid-thread (self-reply)
    if _is_self_reply(tweet) or thread_from_response:
        root_tweet, root_thread = _find_thread_root(tweet, thread_from_response, actual_username)
        root_text = _get_text(root_tweet)
        thread_tweets = [root_text] + [_get_text(t) for t in root_thread if _get_text(t)]
        is_thread = len(thread_tweets) > 1
    else:
        thread_tweets = []
        is_thread = False

    primary_text = thread_tweets[0] if thread_tweets else _get_text(tweet)
    if not primary_text:
        raise RuntimeError(f"No text found in tweet {tweet_id}")

    return TweetData(
        url=url,
        tweet_id=tweet_id,
        username=actual_username,
        author_name=author_name,
        text=primary_text,
        is_thread=is_thread,
        thread_tweets=thread_tweets if is_thread else [],
    )
