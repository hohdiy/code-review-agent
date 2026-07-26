from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml
from jinja2 import Template  # noqa: F401 — used in render_prompt


@dataclass
class OutputConfig:
    report_path: str = ""
    db_path: str = "./data/db/review.db"
    mode: str = "markdown"


@dataclass
class BudgetConfig:
    total_rmb: float = 10.0
    fallback_threshold: float = 0.1  # switch to fallback when remaining < this fraction of total


@dataclass
class ModelProfile:
    provider: str = ""
    model: str = ""
    base_url: str = ""
    api_key: str = ""
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    reasoning_effort: Optional[str] = None
    prices: dict = field(default_factory=dict)
    headers: dict = field(default_factory=dict)


@dataclass
class ModelsConfig:
    primary: str = "primary"
    fallback: str = "fallback"
    reflect: str = "reflect"
    profiles: dict[str, ModelProfile] = field(default_factory=dict)

    def primary_profile(self) -> ModelProfile:
        return self.profiles.get(self.primary, self._first_profile())

    def fallback_profile(self) -> ModelProfile:
        return self.profiles.get(self.fallback, self.primary_profile())

    def reflect_profile(self) -> ModelProfile:
        """Profile used for the reflection/scoring pass. Falls back to the
        primary profile when no dedicated `reflect` profile is configured."""
        return self.profiles.get(self.reflect, self.primary_profile())

    def _first_profile(self) -> ModelProfile:
        if self.profiles:
            return next(iter(self.profiles.values()))
        return ModelProfile()


@dataclass
class GitHubConfig:
    token: str = ""


@dataclass
class GitLabConfig:
    token: str = ""
    base_url: str = "https://gitlab.com"


@dataclass
class ReviewConfig:
    max_comments_per_file: int = 10
    skip_files: list[str] = field(default_factory=lambda: ["*.lock", "*.sum", "vendor/**"])
    max_lines: int = 1000
    max_files: int = 30
    hunk_context_lines: int = 5
    # Patch context enrichment (v2 parity): lines pulled from the base file
    # before/after each hunk, and how far up to look for an enclosing scope header.
    patch_extra_lines_before: int = 8
    patch_extra_lines_after: int = 4
    dynamic_context_max_lines: int = 12
    # Enclosing-function context (step 2): attach the full body of the function
    # containing each hunk so the LLM can reason about behavior it can't infer
    # from a diff fragment alone.
    enclosing_function_enabled: bool = True
    max_enclosing_func_lines: int = 120
    # Recall / total-output caps (v2 parity)
    max_findings_per_chunk: int = 8
    max_comments_per_pr: int = 10
    # Schema dynamic trimming feature flags
    require_score: bool = False
    require_tests: bool = False
    require_security_review: bool = True
    reflect_score_threshold: int = 4
    reflect_enabled: bool = True
    # Multi-file token-packing + two-pass sampling (v2 parity)
    max_chunk_tokens: int = 16000
    max_calls: int = 6
    generation_passes: int = 2
    pass_temperatures: list[float] = field(default_factory=lambda: [-1.0, 0.7])
    dedup_similarity: float = 0.72
    # Pre-launch cost estimation: since review inputs are large and outputs are
    # small+bounded, we estimate output tokens as input_tokens * this ratio and
    # price everything at the uncached rate (upper bound). Used as an affordability
    # gate before dispatching the concurrent call batch.
    output_token_ratio: float = 0.25
    # Conditional parallelism for llm_review chunk processing.
    # When budget usage fraction < threshold, use `concurrency_high` workers;
    # otherwise use `concurrency_low`. Disable to force fully serial (1 worker).
    llm_concurrency_enabled: bool = True
    llm_concurrency_threshold: float = 0.5
    llm_concurrency_high: int = 2
    llm_concurrency_low: int = 1
    # Retry policy for transient LLM errors (429, 5xx, network). Fatal errors
    # (401, 403) are never retried and always propagate immediately.
    llm_max_retries: int = 2
    # Cross-file context: follow Python imports in new diff lines and attach
    # referenced function/class definitions to the slim context.
    cross_file_context_enabled: bool = True
    cross_file_max_imports: int = 5   # max imports to resolve per file
    cross_file_max_lines: int = 30    # max lines per symbol snippet


@dataclass
class RoutingConfig:
    high_risk_patterns: list[str] = field(default_factory=list)
    high_risk_keywords: list[str] = field(default_factory=list)


@dataclass
class AppConfig:
    pr_url: str = ""
    output: OutputConfig = field(default_factory=OutputConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    models: ModelsConfig = field(default_factory=ModelsConfig)
    github: GitHubConfig = field(default_factory=GitHubConfig)
    gitlab: GitLabConfig = field(default_factory=GitLabConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)
    routing: RoutingConfig = field(default_factory=RoutingConfig)
    prompts_dir: str = "./configs/prompts"
    logs_traces_dir: str = "./logs/traces"
    logs_events_dir: str = "./logs/events"
    logs_summaries_dir: str = "./logs/summaries"
    tools_disabled: list[str] = field(default_factory=list)
    _prompts_cache: dict[str, str] = field(default_factory=dict, repr=False)

    def get_model_profile(self, model_name: str) -> ModelProfile:
        for p in self.models.profiles.values():
            if p.model == model_name:
                return p
        return self.models.primary_profile()

    @property
    def model_prices(self) -> dict:
        return {
            p.model: p.prices
            for p in self.models.profiles.values()
            if p.prices
        }

    def get_prompt_template(self, name: str) -> str:
        if name not in self._prompts_cache:
            path = Path(self.prompts_dir) / f"{name}.txt"
            self._prompts_cache[name] = path.read_text(encoding="utf-8") if path.exists() else ""
        return self._prompts_cache[name]

    def render_prompt(self, name: str, **kwargs: Any) -> str:
        src = self.get_prompt_template(name)
        return Template(src).render(**kwargs) if src else ""

    def to_dict(self) -> dict:
        """Minimal summary dict (used for run config_snapshot)."""
        return {
            "pr_url": self.pr_url,
            "models": {
                "primary": self.models.primary_profile().model,
                "fallback": self.models.fallback_profile().model,
            },
            "budget_total_rmb": self.budget.total_rmb,
            "output_mode": self.output.mode,
        }

    def to_dict_full(self) -> dict:
        """Full serialization for LangGraph state (excludes API keys for safety)."""
        profiles = {}
        for name, p in self.models.profiles.items():
            profiles[name] = {
                "provider": p.provider,
                "model": p.model,
                "base_url": p.base_url,
                "temperature": p.temperature,
                "max_tokens": p.max_tokens,
                "reasoning_effort": p.reasoning_effort,
                "prices": p.prices,
                "headers": p.headers,
                # api_key intentionally omitted — re-read from env on restore
            }
        return {
            "pr_url": self.pr_url,
            "output": {"report_path": self.output.report_path, "db_path": self.output.db_path, "mode": self.output.mode},
            "budget": {"total_rmb": self.budget.total_rmb},
            "models": {"primary": self.models.primary, "fallback": self.models.fallback, "reflect": self.models.reflect, "profiles": profiles},
            "github": {"token": ""},  # re-read from env
            "gitlab": {"token": "", "base_url": self.gitlab.base_url},
            "review": {
                "max_comments_per_file": self.review.max_comments_per_file,
                "skip_files": self.review.skip_files,
                "max_lines": self.review.max_lines,
                "max_files": self.review.max_files,
                "hunk_context_lines": self.review.hunk_context_lines,
                "patch_extra_lines_before": self.review.patch_extra_lines_before,
                "patch_extra_lines_after": self.review.patch_extra_lines_after,
                "dynamic_context_max_lines": self.review.dynamic_context_max_lines,
                "enclosing_function_enabled": self.review.enclosing_function_enabled,
                "max_enclosing_func_lines": self.review.max_enclosing_func_lines,
                "max_findings_per_chunk": self.review.max_findings_per_chunk,
                "max_comments_per_pr": self.review.max_comments_per_pr,
                "require_score": self.review.require_score,
                "require_tests": self.review.require_tests,
                "require_security_review": self.review.require_security_review,
                "reflect_score_threshold": self.review.reflect_score_threshold,
                "reflect_enabled": self.review.reflect_enabled,
                "max_chunk_tokens": self.review.max_chunk_tokens,
                "max_calls": self.review.max_calls,
                "generation_passes": self.review.generation_passes,
                "pass_temperatures": self.review.pass_temperatures,
                "dedup_similarity": self.review.dedup_similarity,
                "output_token_ratio": self.review.output_token_ratio,
                "llm_concurrency_enabled": self.review.llm_concurrency_enabled,
                "llm_concurrency_threshold": self.review.llm_concurrency_threshold,
                "llm_concurrency_high": self.review.llm_concurrency_high,
                "llm_concurrency_low": self.review.llm_concurrency_low,
                "llm_max_retries": self.review.llm_max_retries,
                "cross_file_context_enabled": self.review.cross_file_context_enabled,
                "cross_file_max_imports": self.review.cross_file_max_imports,
                "cross_file_max_lines": self.review.cross_file_max_lines,
            },
            "routing": {
                "high_risk_patterns": self.routing.high_risk_patterns,
                "high_risk_keywords": self.routing.high_risk_keywords,
            },
            "prompts_dir": self.prompts_dir,
            "logs_traces_dir": self.logs_traces_dir,
            "logs_events_dir": self.logs_events_dir,
            "logs_summaries_dir": self.logs_summaries_dir,
            "tools_disabled": self.tools_disabled,
        }

    @classmethod
    def from_dict_full(cls, d: dict) -> "AppConfig":
        """Restore AppConfig from to_dict_full() output, re-reading secrets from env."""
        cfg = cls()
        cfg.pr_url = d.get("pr_url", "")

        out = d.get("output", {})
        cfg.output = OutputConfig(
            report_path=out.get("report_path", ""),
            db_path=out.get("db_path", "./data/db/review.db"),
            mode=out.get("mode", "markdown"),
        )
        bud = d.get("budget", {})
        cfg.budget = BudgetConfig(
            total_rmb=float(bud.get("total_rmb", 10.0)),
            fallback_threshold=float(bud.get("fallback_threshold", 0.1)),
        )

        models_d = d.get("models", {})
        _ENV_MAP = {"deepseek": "DEEPSEEK_API_KEY", "volcengine": "VOLCENGINE_API_KEY", "other": "OTHER_API_KEY"}
        profiles: dict[str, ModelProfile] = {}
        for name, pd in models_d.get("profiles", {}).items():
            provider = pd.get("provider", "")
            env_var = _ENV_MAP.get(provider, "DEEPSEEK_API_KEY")
            profiles[name] = ModelProfile(
                provider=provider,
                model=pd.get("model", ""),
                base_url=pd.get("base_url", ""),
                api_key=os.environ.get(env_var, ""),
                temperature=pd.get("temperature"),
                max_tokens=pd.get("max_tokens"),
                reasoning_effort=pd.get("reasoning_effort"),
                prices=pd.get("prices", {}),
                headers=pd.get("headers", {}),
            )
        cfg.models = ModelsConfig(
            primary=models_d.get("primary", "primary"),
            fallback=models_d.get("fallback", "fallback"),
            reflect=models_d.get("reflect", "reflect"),
            profiles=profiles,
        )

        cfg.github = GitHubConfig(token=os.environ.get("GITHUB_TOKEN", ""))
        gl = d.get("gitlab", {})
        cfg.gitlab = GitLabConfig(
            token=os.environ.get("GITLAB_TOKEN", ""),
            base_url=gl.get("base_url", "https://gitlab.com"),
        )

        rev = d.get("review", {})
        cfg.review = ReviewConfig(
            max_comments_per_file=rev.get("max_comments_per_file", 10),
            skip_files=rev.get("skip_files", ["*.lock", "*.sum", "vendor/**"]),
            max_lines=rev.get("max_lines", 1000),
            max_files=rev.get("max_files", 30),
            hunk_context_lines=rev.get("hunk_context_lines", 5),
            patch_extra_lines_before=rev.get("patch_extra_lines_before", 8),
            patch_extra_lines_after=rev.get("patch_extra_lines_after", 4),
            dynamic_context_max_lines=rev.get("dynamic_context_max_lines", 12),
            enclosing_function_enabled=rev.get("enclosing_function_enabled", True),
            max_enclosing_func_lines=rev.get("max_enclosing_func_lines", 120),
            max_findings_per_chunk=rev.get("max_findings_per_chunk", 8),
            max_comments_per_pr=rev.get("max_comments_per_pr", 10),
            require_score=rev.get("require_score", False),
            require_tests=rev.get("require_tests", False),
            require_security_review=rev.get("require_security_review", True),
            reflect_score_threshold=rev.get("reflect_score_threshold", 4),
            reflect_enabled=rev.get("reflect_enabled", True),
            max_chunk_tokens=rev.get("max_chunk_tokens", 16000),
            max_calls=rev.get("max_calls", 6),
            generation_passes=rev.get("generation_passes", 2),
            pass_temperatures=rev.get("pass_temperatures", [-1.0, 0.7]),
            dedup_similarity=rev.get("dedup_similarity", 0.72),
            output_token_ratio=rev.get("output_token_ratio", 0.25),
            llm_concurrency_enabled=rev.get("llm_concurrency_enabled", True),
            llm_concurrency_threshold=rev.get("llm_concurrency_threshold", 0.5),
            llm_concurrency_high=rev.get("llm_concurrency_high", 2),
            llm_concurrency_low=rev.get("llm_concurrency_low", 1),
            llm_max_retries=rev.get("llm_max_retries", 2),
            cross_file_context_enabled=rev.get("cross_file_context_enabled", True),
            cross_file_max_imports=rev.get("cross_file_max_imports", 5),
            cross_file_max_lines=rev.get("cross_file_max_lines", 30),
        )

        rt = d.get("routing", {})
        cfg.routing = RoutingConfig(
            high_risk_patterns=rt.get("high_risk_patterns", []),
            high_risk_keywords=rt.get("high_risk_keywords", []),
        )
        cfg.prompts_dir = str(Path(d.get("prompts_dir", "./configs/prompts")).resolve())
        cfg.logs_traces_dir = str(Path(d.get("logs_traces_dir", "./logs/traces")).resolve())
        cfg.logs_events_dir = str(Path(d.get("logs_events_dir", "./logs/events")).resolve())
        cfg.logs_summaries_dir = str(Path(d.get("logs_summaries_dir", "./logs/summaries")).resolve())
        cfg.tools_disabled = d.get("tools_disabled", [])
        return cfg


# ---------------------------------------------------------------------------
# Loaders
# ---------------------------------------------------------------------------

_ENV_MAP = {
    "deepseek": "DEEPSEEK_API_KEY",
    "volcengine": "VOLCENGINE_API_KEY",
    "other": "OTHER_API_KEY",
}


def _load_models_config(models_cfg_path: str) -> ModelsConfig:
    path = Path(models_cfg_path)
    if not path.exists():
        return ModelsConfig()

    with open(path, encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f) or {}

    profiles: dict[str, ModelProfile] = {}
    for name, pcfg in raw.get("profiles", {}).items():
        provider = pcfg.get("provider", "")
        env_var = _ENV_MAP.get(provider, "DEEPSEEK_API_KEY")
        api_key = os.environ.get(env_var) or pcfg.get("api_key", "")
        profiles[name] = ModelProfile(
            provider=provider,
            model=pcfg.get("model", ""),
            base_url=pcfg.get("base_url", ""),
            api_key=api_key,
            temperature=pcfg.get("temperature"),
            max_tokens=pcfg.get("max_tokens"),
            reasoning_effort=pcfg.get("reasoning_effort"),
            prices=pcfg.get("prices", {}),
            headers=pcfg.get("headers", {}),
        )

    return ModelsConfig(
        primary=raw.get("primary", "primary"),
        fallback=raw.get("fallback", "fallback"),
        reflect=raw.get("reflect", "reflect"),
        profiles=profiles,
    )


def load_config(config_path: str, overrides: Optional[dict] = None) -> AppConfig:
    raw: dict[str, Any] = {}
    if config_path and Path(config_path).exists():
        with open(config_path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

    if overrides:
        raw = _deep_merge(raw, overrides)

    cfg = AppConfig()
    cfg.pr_url = raw.get("pr_url", "")

    out = raw.get("output", {})
    cfg.output = OutputConfig(
        report_path=out.get("report_path", ""),
        db_path=str(Path(out.get("db_path", "./data/db/review.db")).resolve()),
        mode=out.get("mode", "markdown"),
    )

    bud = raw.get("budget", {})
    cfg.budget = BudgetConfig(
        total_rmb=float(bud.get("total_rmb", 10.0)),
        fallback_threshold=float(bud.get("fallback_threshold", 0.1)),
    )

    models_raw = raw.get("models", {})
    models_cfg_path = str(Path(models_raw.get("config", "./configs/models.yaml")).resolve())
    cfg.models = _load_models_config(models_cfg_path)

    gh = raw.get("github", {})
    cfg.github = GitHubConfig(token=os.environ.get("GITHUB_TOKEN") or gh.get("token", ""))

    gl = raw.get("gitlab", {})
    cfg.gitlab = GitLabConfig(
        token=os.environ.get("GITLAB_TOKEN") or gl.get("token", ""),
        base_url=gl.get("base_url", "https://gitlab.com"),
    )

    rev = raw.get("review", {})
    cfg.review = ReviewConfig(
        max_comments_per_file=rev.get("max_comments_per_file", 10),
        skip_files=rev.get("skip_files", ["*.lock", "*.sum", "vendor/**"]),
        max_lines=rev.get("max_lines", 1000),
        max_files=rev.get("max_files", 30),
        hunk_context_lines=rev.get("hunk_context_lines", 5),
        enclosing_function_enabled=rev.get("enclosing_function_enabled", True),
        max_enclosing_func_lines=rev.get("max_enclosing_func_lines", 120),
        require_score=rev.get("require_score", False),
        require_tests=rev.get("require_tests", False),
        require_security_review=rev.get("require_security_review", True),
        reflect_score_threshold=rev.get("reflect_score_threshold", 4),
        reflect_enabled=rev.get("reflect_enabled", True),
        max_chunk_tokens=rev.get("max_chunk_tokens", 16000),
        max_calls=rev.get("max_calls", 6),
        generation_passes=rev.get("generation_passes", 2),
        pass_temperatures=rev.get("pass_temperatures", [-1.0, 0.7]),
        dedup_similarity=rev.get("dedup_similarity", 0.72),
        output_token_ratio=rev.get("output_token_ratio", 0.25),
        llm_concurrency_enabled=rev.get("llm_concurrency_enabled", True),
        llm_concurrency_threshold=rev.get("llm_concurrency_threshold", 0.5),
        llm_concurrency_high=rev.get("llm_concurrency_high", 2),
        llm_concurrency_low=rev.get("llm_concurrency_low", 1),
        llm_max_retries=rev.get("llm_max_retries", 2),
        cross_file_context_enabled=rev.get("cross_file_context_enabled", True),
        cross_file_max_imports=rev.get("cross_file_max_imports", 5),
        cross_file_max_lines=rev.get("cross_file_max_lines", 30),
    )

    rt = raw.get("routing", {})
    cfg.routing = RoutingConfig(
        high_risk_patterns=rt.get("high_risk_patterns", []),
        high_risk_keywords=rt.get("high_risk_keywords", []),
    )

    prompts = raw.get("prompts", {})
    cfg.prompts_dir = str(Path(prompts.get("dir", "./configs/prompts")).resolve())

    logs = raw.get("logs", {})
    cfg.logs_traces_dir = str(Path(logs.get("traces_dir", "./logs/traces")).resolve())
    cfg.logs_events_dir = str(Path(logs.get("events_dir", "./logs/events")).resolve())
    cfg.logs_summaries_dir = str(Path(logs.get("summaries_dir", "./logs/summaries")).resolve())

    tools = raw.get("tools", {})
    cfg.tools_disabled = tools.get("disabled", [])

    return cfg


def _deep_merge(base: dict, override: dict) -> dict:
    result = dict(base)
    for k, v in override.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result
