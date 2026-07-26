from __future__ import annotations

from abc import ABC, abstractmethod

from .models import PRMeta, FileDiff, ReviewComment


class BaseGitClient(ABC):
    @abstractmethod
    def get_pr(self, pr_url: str) -> PRMeta: ...

    @abstractmethod
    def get_file_diffs(self, pr_url: str) -> list[FileDiff]: ...

    @abstractmethod
    def get_file_content(self, owner: str, repo: str, path: str, ref: str) -> str:
        """Return decoded file content at the given ref. Raise on error."""
        ...

    def get_file_tree(self, owner: str, repo: str, ref: str) -> list[str]:
        """Return Python file paths in the repo tree at `ref`. Optional — returns [] by default."""
        return []

    @abstractmethod
    def post_review_comments(self, pr_url: str, comments: list[ReviewComment]) -> None:
        # Phase 2: not implemented in MVP
        ...


def make_git_client(pr_url: str, github_token: str = "", gitlab_token: str = "", gitlab_base_url: str = "") -> BaseGitClient:
    if "github.com" in pr_url:
        from .github_client import GitHubClient
        return GitHubClient(token=github_token)
    else:
        from .gitlab_client import GitLabClient
        return GitLabClient(token=gitlab_token, base_url=gitlab_base_url)
