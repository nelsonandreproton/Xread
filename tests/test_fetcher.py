"""Tests for xread.fetcher module."""

import pytest
from unittest.mock import patch, MagicMock, call

from xread.fetcher import fetch_tweet, parse_tweet_url, TweetData


class TestParseTweetUrl:
    def test_parse_x_com_url(self):
        username, tweet_id = parse_tweet_url("https://x.com/vishisinghal_/status/2037534716191297882")
        assert username == "vishisinghal_"
        assert tweet_id == "2037534716191297882"

    def test_parse_twitter_com_url(self):
        username, tweet_id = parse_tweet_url("https://twitter.com/user/status/123456")
        assert username == "user"
        assert tweet_id == "123456"

    def test_parse_www_prefix(self):
        username, tweet_id = parse_tweet_url("https://www.x.com/someone/status/999")
        assert username == "someone"
        assert tweet_id == "999"

    def test_parse_url_with_trailing_whitespace(self):
        username, tweet_id = parse_tweet_url("  https://x.com/user/status/123  ")
        assert username == "user"
        assert tweet_id == "123"

    def test_parse_i_status_url(self):
        """x.com/i/status/ URLs (threadless username) should parse correctly."""
        username, tweet_id = parse_tweet_url("https://x.com/i/status/2041788194077958654")
        assert username == "i"
        assert tweet_id == "2041788194077958654"

    def test_invalid_url_raises(self):
        with pytest.raises(ValueError, match="Not a valid Twitter/X URL"):
            parse_tweet_url("https://example.com/foo")

    def test_empty_url_raises(self):
        with pytest.raises(ValueError):
            parse_tweet_url("")


def _make_response(text="Tweet content here", author="Test Author", username="testuser",
                   replying_to=None, thread=None):
    mock = MagicMock()
    mock.status_code = 200
    payload = {
        "code": 200,
        "message": "OK",
        "tweet": {
            "url": f"https://x.com/{username}/status/123",
            "id": "123",
            "text": text,
            "author": {"name": author, "screen_name": username},
        },
    }
    if replying_to is not None:
        payload["tweet"]["replying_to"] = replying_to
    if thread is not None:
        payload["thread"] = thread
    mock.json.return_value = payload
    mock.raise_for_status = MagicMock()
    return mock


class TestFetchTweet:
    @patch("xread.fetcher.requests.get")
    def test_fetch_returns_tweet_data(self, mock_get):
        mock_get.return_value = _make_response(
            text="Hello world", author="Alice", username="alice"
        )
        result = fetch_tweet("https://x.com/alice/status/123")
        assert isinstance(result, TweetData)
        assert result.text == "Hello world"
        assert result.author_name == "Alice"
        assert result.username == "alice"
        assert result.tweet_id == "123"
        assert result.is_thread is False
        assert result.thread_tweets == []

    @patch("xread.fetcher.requests.get")
    def test_fetch_raises_on_api_error_code(self, mock_get):
        mock = MagicMock()
        mock.raise_for_status = MagicMock()
        mock.json.return_value = {"code": 404, "message": "Not Found"}
        mock_get.return_value = mock

        with pytest.raises(RuntimeError, match="fxtwitter returned code 404"):
            fetch_tweet("https://x.com/user/status/123")

    @patch("xread.fetcher.requests.get")
    def test_fetch_raises_on_empty_text(self, mock_get):
        mock = MagicMock()
        mock.raise_for_status = MagicMock()
        mock.json.return_value = {
            "code": 200,
            "message": "OK",
            "tweet": {
                "url": "https://x.com/user/status/123",
                "id": "123",
                "text": "",
                "raw_text": {"text": ""},
                "author": {"name": "User", "screen_name": "user"},
            },
        }
        mock_get.return_value = mock

        with pytest.raises(RuntimeError, match="No text found"):
            fetch_tweet("https://x.com/user/status/123")

    def test_invalid_url_raises_before_request(self):
        with pytest.raises(ValueError):
            fetch_tweet("https://nottwitter.com/foo")


class TestThreadDetection:
    @patch("xread.fetcher.requests.get")
    def test_detects_thread_via_top_level_thread_field(self, mock_get):
        """When response includes top-level 'thread' array, is_thread=True."""
        mock_get.return_value = _make_response(
            text="Tweet 1 of thread",
            username="alice",
            thread=[
                {"id": "124", "text": "Tweet 2 of thread", "author": {"name": "Alice", "screen_name": "alice"}},
                {"id": "125", "text": "Tweet 3 of thread", "author": {"name": "Alice", "screen_name": "alice"}},
            ],
        )
        result = fetch_tweet("https://x.com/alice/status/123")
        assert result.is_thread is True
        assert result.thread_tweets == ["Tweet 1 of thread", "Tweet 2 of thread", "Tweet 3 of thread"]
        assert result.text == "Tweet 1 of thread"

    @patch("xread.fetcher.requests.get")
    def test_single_tweet_has_no_thread(self, mock_get):
        """No thread field and no self-reply → not a thread."""
        mock_get.return_value = _make_response(text="Just a tweet", username="alice")
        result = fetch_tweet("https://x.com/alice/status/123")
        assert result.is_thread is False
        assert result.thread_tweets == []

    @patch("xread.fetcher.requests.get")
    def test_mid_thread_walks_back_to_root(self, mock_get):
        """Fetching a mid-thread tweet walks back to root and returns full thread."""
        # Root tweet (tweet 100) response
        root_response = MagicMock()
        root_response.raise_for_status = MagicMock()
        root_response.json.return_value = {
            "code": 200,
            "tweet": {
                "id": "100",
                "text": "Root tweet",
                "author": {"name": "Alice", "screen_name": "alice"},
                # replying_to absent = root
            },
            "thread": [
                {"id": "101", "text": "Reply 1", "author": {"name": "Alice", "screen_name": "alice"}},
                {"id": "102", "text": "Reply 2", "author": {"name": "Alice", "screen_name": "alice"}},
            ],
        }

        # Mid-thread tweet (tweet 101) response — the URL the user provides
        mid_response = MagicMock()
        mid_response.raise_for_status = MagicMock()
        mid_response.json.return_value = {
            "code": 200,
            "tweet": {
                "id": "101",
                "text": "Reply 1",
                "author": {"name": "Alice", "screen_name": "alice"},
                "replying_to": {"screen_name": "alice", "status": "100"},
            },
            "thread": [
                {"id": "102", "text": "Reply 2", "author": {"name": "Alice", "screen_name": "alice"}},
            ],
        }

        # First call: fetch tweet 101 (mid-thread). Second call: fetch parent tweet 100 (root).
        mock_get.side_effect = [mid_response, root_response]

        result = fetch_tweet("https://x.com/alice/status/101")
        assert result.is_thread is True
        assert result.thread_tweets == ["Root tweet", "Reply 1", "Reply 2"]
        assert result.text == "Root tweet"

    @patch("xread.fetcher.requests.get")
    def test_self_reply_not_same_author_is_not_thread(self, mock_get):
        """Replying to a different user is not a thread."""
        mock_get.return_value = _make_response(
            text="Reply to someone else",
            username="alice",
            replying_to={"screen_name": "bob", "status": "99"},
        )
        result = fetch_tweet("https://x.com/alice/status/123")
        assert result.is_thread is False
        assert result.thread_tweets == []

    @patch("xread.fetcher.requests.get")
    def test_thread_skips_empty_continuation_texts(self, mock_get):
        """Continuation tweets with empty text are excluded."""
        mock_get.return_value = _make_response(
            text="First tweet",
            username="alice",
            thread=[
                {"id": "124", "text": "Second tweet", "author": {"name": "Alice", "screen_name": "alice"}},
                {"id": "125", "text": "", "author": {"name": "Alice", "screen_name": "alice"}},
            ],
        )
        result = fetch_tweet("https://x.com/alice/status/123")
        assert result.is_thread is True
        assert result.thread_tweets == ["First tweet", "Second tweet"]
