from __future__ import annotations

import base64
import json
import re
from typing import Optional
from urllib.parse import urlparse

import httpx

from .git_client import BaseGitClient
from .models import FileDiff, PRMeta, ReviewComment


def _parse_github_pr_url(pr_url: str) -> tuple[str, str, int]:
    """Return (owner, repo, pr_number)."""
    parsed = urlparse(pr_url)
    parts = [p for p in parsed.path.split("/") if p]
    # Expected path: /owner/repo/pull/123
    if len(parts) < 4 or parts[2] != "pull":
        raise ValueError(f"Invalid GitHub PR URL: {pr_url}")
    owner, repo, pr_number = parts[0], parts[1], int(parts[3])
    return owner, repo, pr_number


class GitHubClient(BaseGitClient):
    BASE = "https://api.github.com"

    def __init__(self, token: str = ""):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(headers=headers, timeout=30, follow_redirects=True)

    def get_pr(self, pr_url: str) -> PRMeta:
        owner, repo, number = _parse_github_pr_url(pr_url)
        resp = self._client.get(f"{self.BASE}/repos/{owner}/{repo}/pulls/{number}")
        resp.raise_for_status()
        data = resp.json()
        return PRMeta(
            run_id="",
            pr_url=pr_url,
            title=data.get("title", ""),
            author=data.get("user", {}).get("login", ""),
            base_branch=data.get("base", {}).get("ref", ""),
            head_branch=data.get("head", {}).get("ref", ""),
            files_changed=data.get("changed_files", 0),
            additions=data.get("additions", 0),
            deletions=data.get("deletions", 0),
            raw_json=json.dumps(data),
        )

    def get_file_diffs(self, pr_url: str) -> list[FileDiff]:
        owner, repo, number = _parse_github_pr_url(pr_url)
        files: list[dict] = []
        page = 1
        while True:
            resp = self._client.get(
                f"{self.BASE}/repos/{owner}/{repo}/pulls/{number}/files",
                params={"per_page": 100, "page": page},
            )
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break
            files.extend(batch)
            page += 1

        result = []
        for f in files:
            result.append(FileDiff(
                id=None,
                run_id="",
                filename=f.get("filename", ""),
                status=f.get("status", ""),
                additions=f.get("additions", 0),
                deletions=f.get("deletions", 0),
                patch=f.get("patch", ""),
            ))
        return result

    def post_review_comments(self, pr_url: str, comments: list[ReviewComment]) -> None:
        raise NotImplementedError("post_review_comments is Phase 2")

    def get_file_content(self, owner: str, repo: str, path: str, ref: str) -> str:
        resp = self._client.get(
            f"{self.BASE}/repos/{owner}/{repo}/contents/{path}",
            params={"ref": ref},
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("encoding") == "base64":
            return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
        raise ValueError(f"Unexpected response format for {path}@{ref}")

    def get_file_tree(self, owner: str, repo: str, ref: str) -> list[str]:
        """Return Python file paths in the repo tree at `ref`.

        Uses the recursive Git Trees API.  For large repos the full-tree
        response is truncated; in that case we return the (partial) result
        and set a sentinel so callers can fall back to targeted sub-tree
        fetches via get_subtree_files().
        """
        resp = self._client.get(
            f"{self.BASE}/repos/{owner}/{repo}/git/trees/{ref}",
            params={"recursive": "1"},
        )
        resp.raise_for_status()
        data = resp.json()
        paths = [
            item["path"]
            for item in data.get("tree", [])
            if item.get("type") == "blob" and item.get("path", "").endswith(".py")
        ]
        # Store truncation flag so agent.py can choose targeted fallback
        self._last_tree_truncated = data.get("truncated", False)
        return paths

    def get_subtree_files(self, owner: str, repo: str, ref: str, prefix: str) -> list[str]:
        """Return Python file paths under `prefix` directory in the repo.

        Fetches only the subtree rooted at the SHA of `prefix`, which avoids
        the 100k-object truncation that affects full-repo recursive fetches.
        Falls back to an empty list on any error.
        """
        # Step 1: resolve the tree SHA for the prefix directory
        try:
            resp = self._client.get(
                f"{self.BASE}/repos/{owner}/{repo}/contents/{prefix}",
                params={"ref": ref},
            )
            resp.raise_for_status()
            entries = resp.json()
        except Exception:
            return []

        # contents/{dir} returns a list of directory entries
        if not isinstance(entries, list):
            return []

        paths: list[str] = []
        for entry in entries:
            if entry.get("type") == "file" and entry.get("name", "").endswith(".py"):
                paths.append(entry["path"])
            elif entry.get("type") == "dir":
                # Recurse one level (enough for most module structures)
                sub = self.get_subtree_files(owner, repo, ref, entry["path"])
                paths.extend(sub)
        return paths
