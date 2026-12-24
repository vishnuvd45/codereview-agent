"""All settings come from environment variables (or a .env file). See .env.example."""
import os
from dataclasses import dataclass
from functools import lru_cache

from dotenv import load_dotenv

from core.providers.presets import PRESETS

load_dotenv()


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


@dataclass(frozen=True)
class Settings:
    # LLM
    llm_provider: str          # ollama (default, local) | openai (any OpenAI-compatible API) | anthropic | gemini | auto (resolved)
    llm_fallback_provider: str # provider used when the primary one fails (empty = none)
    allow_hosted_code: bool    # opt-in: LLM_PROVIDER names a hosted provider or auto; ALLOW_HOSTED_CODE=false forbids it
    llm_retries: int           # bounded retries per call for hosted providers (timeouts, 429, 5xx, bad JSON)
    llm_retry_max_wait: float  # longest wait honoured from a Retry-After header, seconds
    ollama_base_url: str
    openai_base_url: str
    openai_api_key: str
    anthropic_base_url: str
    anthropic_api_key: str
    gemini_base_url: str
    gemini_api_key: str
    model_default: str
    model_planner: str
    model_specialist: str
    model_tests: str
    model_critic: str
    embed_model: str
    llm_timeout: float
    llm_num_ctx: int           # largest context for small/medium models
    llm_num_ctx_large: int     # largest context for the large model (memory heavy on a 4 GB GPU)
    llm_ctx_start: int         # every call starts here and grows only when needed
    review_part_lines: int     # a longer file is reviewed in parts even when the context would hold it (core/windows.py)
    llm_max_concurrency: int   # simultaneous model calls: MAX_CONCURRENT_MODELS, or from the GPU's VRAM (4 GB: 1)
    model_memory_wait: int     # seconds a security or critical fix call may wait for memory before it uses a smaller model
    keep_alive: str            # how long Ollama keeps small/medium models loaded
    keep_alive_large: str      # ... and the large model
    unload_on_switch: bool     # unload the previous model before loading another one
    llm_cache: bool            # reuse answers for identical prompts
    fallback_enabled: bool     # fall back to smaller models on memory errors / low RAM
    min_free_ram_gb_large: float | None   # None = auto: estimated from the model size and free VRAM
    min_free_ram_margin_gb: float          # safety margin on top of the estimate (auto mode)
    min_free_vram_mb: int
    review_cache: bool         # reuse a whole review when the same file is reviewed again unchanged
    cache_dir: str
    sandbox_memory: str
    sandbox_cpus: str
    sandbox_tmpfs: str         # size of the only writable folder (/tmp) in the container
    sandbox_max_file_mb: int   # largest single file a test run may write
    sandbox_seccomp: str       # "default" (Docker's profile) or a path to a stricter profile; "unconfined" is refused
    # Sandbox
    sandbox_mode: str          # docker (default) | local (explicit opt-in, trusted code only) | off
    review_mode: str           # fast | standard | deep (default for new reviews)
    sandbox_image: str
    sandbox_timeout: int
    # Fixes (Phase 2)
    fix_max_findings: int      # verified findings that get a patch per review (each may cost a large-model call)
    fix_max_iterations: int    # attempts per fix, failed checks fed back to the fix agent
    # RAG
    rag_enabled: bool
    rag_top_k: int
    repo_context_chars: int    # budget for cross-file context in agent prompts (~4 chars per token)
    # GitHub App (optional: only needed for the PR bot)
    github_app_id: str
    github_private_key: str
    github_webhook_secret: str
    max_pr_files: int          # files of one change that get the AI agents; the rest get static and cross-file checks
    max_pr_reviews: int        # pull requests reviewed at the same time; more wait in a queue
    pr_queue_max: int          # pull requests that may wait
    allow_auto_fix: bool           # the GitHub App may push verified fixes to pull requests of repositories that switch auto_fix on
    pr_tests_without_docker: bool  # run generated tests for pull requests even without container isolation (SANDBOX_MODE=local)
    webhook_only: bool         # serve only /webhook and the health checks (for an address the internet can reach)
    # Storage
    db_path: str
    # Backend (Phase 6)
    database_url: str          # SQLAlchemy URL; default sqlite file at db_path, Postgres optional
    db_auto_migrate: bool      # run Alembic migrations on first use
    job_backend: str           # inprocess (default) | redis
    redis_url: str
    review_workers: int        # reviews processed at the same time (1: the GPU serves one model call at a time)
    job_max_queue: int         # queued reviews accepted before new ones get HTTP 503
    api_keys: tuple[str, ...]  # empty = authentication off
    auth_localhost_bypass: bool  # requests from 127.0.0.1 / ::1 need no key even when keys are set
    rate_limit_per_minute: int   # per client, all /api requests (0 = off)
    rate_limit_reviews_per_minute: int  # per client, POST /api/reviews and re-runs (0 = off)
    retention_days: int        # reviews older than this are deleted at startup (0 = keep forever)
    # Quality gate (Phase 7)
    gate_severity: str         # block when a VERIFIED finding has at least this severity (none = never block)
    github_check_runs: bool    # create a check run / commit status when the App has permission
    semantic_diff: bool        # compare syntax trees and keep files that did not change in their logic away from the agents (core/semantic_diff.py)
    code_index: bool           # callers, tests and endpoints of the whole repository for reviews of a change (core/indexer.py)
    pr_review_scope: str       # changed (default: findings on added/changed lines only) | file
    pr_review_timeout: int     # seconds to wait for the queued reviews of one pull request

    @property
    def github_enabled(self) -> bool:
        return bool(self.github_app_id and self.github_private_key and self.github_webhook_secret)


def _flag(name: str, default: bool) -> bool:
    return _env(name, "true" if default else "false").lower() in ("1", "true", "yes")


def _private_key() -> str:
    key = _env("GITHUB_PRIVATE_KEY")
    if key:
        return key.replace("\\n", "\n")
    path = _env("GITHUB_PRIVATE_KEY_PATH")
    if path and os.path.exists(path):
        with open(path) as f:
            return f.read()
    return ""


def _bounded(name: str, default: int, lo: int, hi: int) -> int:
    """Integer setting clamped to [lo, hi]: loop counts, limits and budgets can never be unbounded or negative."""
    return max(lo, min(hi, int(_env(name, str(default)))))


def _concurrency() -> int:
    """MAX_CONCURRENT_MODELS (older name: LLM_MAX_CONCURRENCY): a number, or "auto" = decided by the GPU's VRAM."""
    value = (_env("MAX_CONCURRENT_MODELS") or _env("LLM_MAX_CONCURRENCY") or "auto").strip().lower()
    if value == "auto":
        from core.resources import auto_concurrency  # local import: resources reads the settings
        return auto_concurrency()
    return max(1, min(8, int(value)))


def _ram_threshold(value: str) -> float | None:
    """MIN_FREE_RAM_GB_LARGE: a number of GB (fixed threshold, the old behaviour) or "auto" (default)."""
    if value.strip().lower() in ("", "auto"):
        return None
    return max(0.0, min(256.0, float(value)))


HOSTED = ("openai", "anthropic", "gemini")


def chosen_provider() -> str:
    """LLM_PROVIDER, with "auto" resolved: the first hosted provider that has a key, else Ollama. Without LLM_PROVIDER
    it is always Ollama, whatever keys the environment holds."""
    name = _env("LLM_PROVIDER", "ollama").lower() or "ollama"
    if name != "auto":
        return name
    keys = {"openai": _env("OPENAI_API_KEY"), "anthropic": _env("ANTHROPIC_API_KEY"),
            "gemini": _env("GEMINI_API_KEY") or _env("GOOGLE_API_KEY")}
    return next((p for p in HOSTED if keys[p]), "ollama")


def _fallback_provider() -> str:
    """LLM_FALLBACK_PROVIDER. With LLM_PROVIDER=auto the local model takes over when the hosted one fails."""
    auto = _env("LLM_PROVIDER").lower() == "auto" and chosen_provider() != "ollama"
    return _env("LLM_FALLBACK_PROVIDER").lower() or ("ollama" if auto else "")


def _hosted_allowed() -> bool:
    """Naming a hosted provider (or "auto") in LLM_PROVIDER or LLM_FALLBACK_PROVIDER is the opt-in to send code to it.
    ALLOW_HOSTED_CODE=false still forbids it, for machines where code must never leave."""
    explicit = _env("ALLOW_HOSTED_CODE").lower()
    if explicit:
        return explicit in ("1", "true", "yes")
    return bool({_env("LLM_PROVIDER").lower(), _env("LLM_FALLBACK_PROVIDER").lower()} & {*HOSTED, *PRESETS, "auto"})


def _openai_url() -> str:
    """OPENAI_BASE_URL; without it OpenAI, or Groq for a Groq key (they start with gsk_)."""
    default = "https://api.groq.com/openai/v1" if _env("OPENAI_API_KEY").startswith("gsk_") else "https://api.openai.com/v1"
    return (_env("OPENAI_BASE_URL") or default).rstrip("/")


@lru_cache
def get_settings() -> Settings:
    default = _env("MODEL_DEFAULT", "qwen2.5-coder:7b")
    return Settings(
        llm_provider=chosen_provider(),
        llm_fallback_provider=_fallback_provider(),
        allow_hosted_code=_hosted_allowed(),
        llm_retries=max(0, min(5, int(_env("LLM_RETRIES", "2")))),
        llm_retry_max_wait=max(0.0, min(300.0, float(_env("LLM_RETRY_MAX_WAIT", "30")))),
        ollama_base_url=_env("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/"),
        openai_base_url=_openai_url(),
        openai_api_key=_env("OPENAI_API_KEY"),
        anthropic_base_url=_env("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/"),
        anthropic_api_key=_env("ANTHROPIC_API_KEY"),
        gemini_base_url=_env("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta").rstrip("/"),
        gemini_api_key=_env("GEMINI_API_KEY") or _env("GOOGLE_API_KEY"),
        model_default=default,
        model_planner=_env("MODEL_PLANNER") or default,
        model_specialist=_env("MODEL_SPECIALIST") or default,
        model_tests=_env("MODEL_TESTS") or default,
        model_critic=_env("MODEL_CRITIC") or default,
        embed_model=_env("EMBED_MODEL", "nomic-embed-text"),
        llm_timeout=max(10.0, min(1800.0, float(_env("LLM_TIMEOUT", "300")))),
        llm_num_ctx=_bounded("LLM_NUM_CTX", 8192, 1024, 32768),
        llm_num_ctx_large=_bounded("LLM_NUM_CTX_LARGE", 8192, 1024, 32768),
        llm_ctx_start=_bounded("LLM_CTX_START", 4096, 1024, 32768),
        review_part_lines=_bounded("REVIEW_PART_LINES", 400, 50, 5000),
        llm_max_concurrency=_concurrency(),
        model_memory_wait=_bounded("MODEL_MEMORY_WAIT", 15, 0, 120),
        keep_alive=_env("OLLAMA_KEEP_ALIVE", "5m"),
        keep_alive_large=_env("OLLAMA_KEEP_ALIVE_LARGE", "2m"),
        unload_on_switch=_env("UNLOAD_ON_SWITCH", "true").lower() in ("1", "true", "yes"),
        llm_cache=_env("LLM_CACHE", "true").lower() in ("1", "true", "yes"),
        fallback_enabled=_env("MODEL_FALLBACK", "true").lower() in ("1", "true", "yes"),
        min_free_ram_gb_large=_ram_threshold(_env("MIN_FREE_RAM_GB_LARGE", "auto")),
        min_free_ram_margin_gb=max(0.0, min(16.0, float(_env("MIN_FREE_RAM_MARGIN_GB", "0.75")))),
        min_free_vram_mb=_bounded("MIN_FREE_VRAM_MB", 300, 0, 100000),
        review_cache=_env("REVIEW_CACHE", "true").lower() in ("1", "true", "yes"),
        cache_dir=_env("CACHE_DIR", "data/cache"),
        sandbox_memory=_env("SANDBOX_MEMORY", "512m"),
        sandbox_cpus=_env("SANDBOX_CPUS", "1"),
        sandbox_tmpfs=_env("SANDBOX_TMPFS", "256m"),
        sandbox_max_file_mb=_bounded("SANDBOX_MAX_FILE_MB", 50, 1, 1024),
        sandbox_seccomp=_env("SANDBOX_SECCOMP", "default"),
        sandbox_mode=_env("SANDBOX_MODE", "docker").lower(),
        review_mode=_env("REVIEW_MODE", "standard").lower(),
        sandbox_image=_env("SANDBOX_IMAGE", "python:3.11-slim"),
        sandbox_timeout=_bounded("SANDBOX_TIMEOUT", 30, 5, 600),
        fix_max_findings=_bounded("FIX_MAX_FINDINGS", 3, 0, 10),
        fix_max_iterations=max(1, min(3, int(_env("FIX_MAX_ITERATIONS", "3")))),
        rag_enabled=_env("RAG_ENABLED", "true").lower() in ("1", "true", "yes"),
        rag_top_k=_bounded("RAG_TOP_K", 4, 1, 20),
        repo_context_chars=_bounded("REPO_CONTEXT_CHARS", 6000, 0, 50000),
        github_app_id=_env("GITHUB_APP_ID"),
        github_private_key=_private_key(),
        github_webhook_secret=_env("GITHUB_WEBHOOK_SECRET"),
        max_pr_files=_bounded("MAX_PR_FILES", 20, 1, 50),
        max_pr_reviews=_bounded("MAX_PR_REVIEWS", 5, 1, 20),
        pr_queue_max=_bounded("PR_QUEUE_MAX", 100, 1, 1000),
        allow_auto_fix=_flag("ALLOW_AUTO_FIX", False),
        pr_tests_without_docker=_flag("PR_TESTS_WITHOUT_DOCKER", False),
        webhook_only=_flag("WEBHOOK_ONLY", False),
        db_path=_env("DB_PATH", "data/reviews.db"),
        database_url=_env("DATABASE_URL") or "sqlite:///" + _env("DB_PATH", "data/reviews.db"),
        db_auto_migrate=_flag("DB_AUTO_MIGRATE", True),
        job_backend=_env("JOB_BACKEND", "inprocess").lower(),
        redis_url=_env("REDIS_URL", "redis://localhost:6379/0"),
        review_workers=max(1, min(8, int(_env("REVIEW_WORKERS", "1")))),
        job_max_queue=_bounded("JOB_MAX_QUEUE", 50, 1, 1000),
        api_keys=tuple(k.strip() for k in _env("API_KEYS").split(",") if k.strip()),
        auth_localhost_bypass=_flag("AUTH_LOCALHOST_BYPASS", True),
        rate_limit_per_minute=max(0, int(_env("RATE_LIMIT_PER_MINUTE", "300"))),
        rate_limit_reviews_per_minute=max(0, int(_env("RATE_LIMIT_REVIEWS_PER_MINUTE", "20"))),
        retention_days=max(0, int(_env("RETENTION_DAYS", "0"))),
        gate_severity=_env("GATE_SEVERITY", "high").lower(),
        github_check_runs=_flag("GITHUB_CHECK_RUNS", True),
        semantic_diff=_env("SEMANTIC_DIFF", "true").lower() not in ("false", "0", "no", "off"),
        code_index=_env("CODE_INDEX", "true").lower() not in ("false", "0", "no", "off"),
        pr_review_scope="file" if _env("PR_REVIEW_SCOPE", "changed").lower() == "file" else "changed",
        pr_review_timeout=max(60, int(_env("PR_REVIEW_TIMEOUT", "3600"))),
    )
