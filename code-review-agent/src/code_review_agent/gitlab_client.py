from __future__ import annotations

from .git_client import BaseGitClient
from .models import FileDiff, PRMeta, ReviewComment


class GitLabClient(BaseGitClient):
    """Phase 2 stub — not implemented in MVP."""

    def __init__(self, token: str = "", base_url: str = "https://gitlab.com"):
        self._token = token
        self._base_url = base_url

    def get_pr(self, pr_url: str) -> PRMeta:
        raise NotImplementedError("GitLab support is Phase 2")

    def get_file_diffs(self, pr_url: str) -> list[FileDiff]:
        raise NotImplementedError("GitLab support is Phase 2")

    def post_review_comments(self, pr_url: str, comments: list[ReviewComment]) -> None:
        raise NotImplementedError("GitLab support is Phase 2")
