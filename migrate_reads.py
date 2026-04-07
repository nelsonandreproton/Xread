"""One-off migration: reprocess notes from reads/ → raw/.

For each note in reads/:
  1. Extract source URL from frontmatter
  2. Re-fetch tweet via fxtwitter
  3. Re-analyse with Groq
  4. Write to raw/ (with tweet text added)
  5. Push raw/ note to GitHub
  6. Delete original from reads/ (locally + GitHub)

Usage:
    python migrate_reads.py

Requires env vars: GROQ_API_KEY, OBSIDIAN_VAULT_PATH, GITHUB_TOKEN
"""

import logging
import os
import re
import sys
import json
import base64
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# Add src/ to path so we can import xread directly without installing
sys.path.insert(0, str(Path(__file__).parent / "src"))

from xread.fetcher import fetch_tweet
from xread.analyser import analyse_tweet
from xread.vault_writer import write_to_vault, _git_root, _parse_github_repo


def _extract_source_url(note_path: Path) -> str | None:
    """Extract the source: field from YAML frontmatter."""
    text = note_path.read_text(encoding="utf-8")
    m = re.search(r"^source:\s*(.+)$", text, re.MULTILINE)
    return m.group(1).strip() if m else None


def _github_delete_file(token: str, repo_slug: str, file_path: str, commit_message: str) -> None:
    """Delete a file from a GitHub repo via the Contents API."""
    url = f"https://api.github.com/repos/{repo_slug}/contents/{file_path}"

    req = Request(url, headers={"Authorization": f"token {token}", "User-Agent": "GarminBot"})
    try:
        with urlopen(req) as resp:
            sha = json.loads(resp.read())["sha"]
    except HTTPError as e:
        if e.code == 404:
            logger.info("File not on GitHub (404), skipping remote delete: %s", file_path)
            return
        raise

    payload = {
        "message": commit_message,
        "sha": sha,
        "committer": {"name": "GarminBot", "email": "garminbot@localhost"},
    }
    del_req = Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"token {token}",
            "Content-Type": "application/json",
            "User-Agent": "GarminBot",
        },
        method="DELETE",
    )
    with urlopen(del_req):
        pass
    logger.info("Deleted from GitHub: %s", file_path)


def main() -> None:
    vault_path = os.environ.get("OBSIDIAN_VAULT_PATH", "")
    if not vault_path:
        logger.error("OBSIDIAN_VAULT_PATH not set")
        sys.exit(1)

    github_token = os.environ.get("GITHUB_TOKEN", "")
    vault = Path(vault_path)
    reads_dir = vault / "reads"

    if not reads_dir.exists():
        logger.info("reads/ folder not found — nothing to migrate")
        return

    notes = sorted(reads_dir.glob("*.md"))
    if not notes:
        logger.info("No notes found in reads/ — nothing to migrate")
        return

    # Resolve GitHub repo slug once
    git_root = _git_root(vault_path)
    repo_slug: str | None = None
    if github_token:
        import subprocess
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=git_root, capture_output=True, text=True,
        )
        repo_slug = _parse_github_repo(result.stdout.strip())
        if not repo_slug:
            logger.warning("Could not parse GitHub repo slug — skipping all remote operations")

    logger.info("Migrating %d notes from reads/ → raw/", len(notes))

    for note_path in notes:
        logger.info("Processing: %s", note_path.name)

        url = _extract_source_url(note_path)
        if not url:
            logger.warning("  No source URL found — skipping %s", note_path.name)
            continue

        try:
            tweet = fetch_tweet(url)
        except Exception as e:
            logger.error("  fetch_tweet failed for %s: %s — skipping", url, e)
            continue

        try:
            insight = analyse_tweet(tweet, vault_path)
        except Exception as e:
            logger.error("  analyse_tweet failed for %s: %s — skipping", url, e)
            continue

        try:
            new_filename = write_to_vault(tweet, insight, vault_path)
            logger.info("  Written to raw/%s", new_filename)
        except Exception as e:
            logger.error("  write_to_vault failed: %s — skipping delete", e)
            continue

        # Delete original from GitHub
        if github_token and repo_slug:
            relative_old = str(note_path.relative_to(Path(git_root))).replace("\\", "/")
            try:
                _github_delete_file(
                    token=github_token,
                    repo_slug=repo_slug,
                    file_path=relative_old,
                    commit_message=f"migrate: remove reads/{note_path.name}",
                )
            except Exception as e:
                logger.error("  GitHub delete failed for %s: %s", relative_old, e)

        # Delete original locally
        note_path.unlink()
        logger.info("  Deleted local: %s", note_path.name)

    # Remove reads/ dir if now empty
    if reads_dir.exists() and not any(reads_dir.iterdir()):
        reads_dir.rmdir()
        logger.info("Removed empty reads/ directory")

    logger.info("Migration complete.")


if __name__ == "__main__":
    main()
