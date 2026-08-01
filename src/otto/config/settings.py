"""Application settings, loaded from the environment / ``.env``.

Nested groups use ``__`` as the env delimiter, e.g.::

    OTTO_OPENAI__API_KEY=sk-...
    OTTO_COMPOSIO__API_KEY=...
    OTTO_APPROVAL__POLICY=always_ask

Secrets are ``SecretStr`` so they never leak into logs or reprs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from otto.core.approval import ApprovalPolicy

#: Agents that orchestrate others and therefore default to ``manager_model``.
_ORCHESTRATORS = frozenset({"manager", "outreach_manager", "video_manager"})


class OpenAISettings(BaseModel):
    api_key: SecretStr | None = Field(default=None, description="Falls back to OPENAI_API_KEY")
    organization: str | None = None
    project: str | None = None
    default_model: str = "gpt-5.2"
    manager_model: str | None = Field(
        default=None, description="Optional stronger model for orchestrating agents"
    )
    agent_models: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Per-agent model overrides, e.g. '{\"lead_finder\": \"gpt-5.2-mini\"}'. "
            "Takes precedence over manager_model and default_model."
        ),
    )
    tracing_enabled: bool = True
    price_input_per_mtok: float | None = Field(
        default=None,
        description="USD per million input tokens; unset means costs are not estimated",
    )
    price_output_per_mtok: float | None = Field(
        default=None, description="USD per million output tokens"
    )

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float | None:
        """USD estimate for a run, or None when prices are not configured.

        Deliberately returns None rather than 0.0 when unpriced: a missing
        price must not be reported as a free run.
        """
        if self.price_input_per_mtok is None and self.price_output_per_mtok is None:
            return None
        cost = input_tokens / 1_000_000 * (self.price_input_per_mtok or 0.0)
        cost += output_tokens / 1_000_000 * (self.price_output_per_mtok or 0.0)
        return round(cost, 6)

    def model_for(self, agent_name: str) -> str:
        """Resolve the model an agent should run on (most specific wins)."""
        override = self.agent_models.get(agent_name)
        if override:
            return override
        if agent_name in _ORCHESTRATORS and self.manager_model:
            return self.manager_model
        return self.default_model


class ComposioSettings(BaseModel):
    api_key: SecretStr | None = None
    # Fully-qualified MCP server URLs, generated in the Composio dashboard or
    # via its API, one per toolkit. Leave unset to disable that channel.
    gmail_mcp_url: str | None = None
    linkedin_mcp_url: str | None = None
    twitter_mcp_url: str | None = None
    youtube_mcp_url: str | None = None
    search_mcp_url: str | None = None
    user_id: str | None = Field(
        default=None, description="Composio user/entity id owning the connected accounts"
    )


class ClaySettings(BaseModel):
    webhook_url: str | None = Field(
        default=None, description="Clay table webhook-source URL to push leads into"
    )
    webhook_auth_token: SecretStr | None = Field(
        default=None, description="Sent as x-clay-webhook-auth"
    )
    callback_host: str = "127.0.0.1"
    callback_port: int = 8710
    #: The URL Clay's cloud should POST back to. Clay cannot reach 127.0.0.1,
    #: so this must be a tunnel/public origin (e.g. https://x.ngrok.app) for
    #: enrichment to complete; Otto warns at startup when it is unset.
    public_callback_url: str | None = None
    enrichment_timeout_seconds: float = 300.0

    @property
    def callback_url(self) -> str:
        if self.public_callback_url:
            return self.public_callback_url.rstrip("/") + "/webhooks/clay"
        return f"http://{self.callback_host}:{self.callback_port}/webhooks/clay"


class HeyGenSettings(BaseModel):
    api_key: SecretStr | None = None
    base_url: str = "https://api.heygen.com"
    default_avatar_id: str | None = None
    default_voice_id: str | None = None
    poll_interval_seconds: float = 10.0
    poll_timeout_seconds: float = 1200.0


class ElevenLabsSettings(BaseModel):
    api_key: SecretStr | None = None
    default_voice_id: str = "21m00Tcm4TlvDq8ikWAM"  # "Rachel"
    model_id: str = "eleven_multilingual_v2"
    output_format: str = "mp3_44100_128"


class RemotionSettings(BaseModel):
    projects_dir: Path = Path("~/.otto/remotion").expanduser()
    npx_binary: str = "npx"
    render_timeout_seconds: float = 1800.0
    concurrency: int | None = None


class BudgetSettings(BaseModel):
    """Hard ceilings on what one run, or one day, may spend.

    Ceilings abort the run rather than warning: an agent that has burned its
    budget is usually looping, and the next turn costs the same as the last.
    """

    max_tokens_per_run: int | None = Field(
        default=None, description="Abort a run once it exceeds this many total tokens"
    )
    max_cost_per_run_usd: float | None = Field(
        default=None, description="Abort a run past this estimated cost (needs token prices)"
    )
    max_cost_per_day_usd: float | None = Field(
        default=None, description="Refuse to start a run once today's spend exceeds this"
    )
    max_turns: int = Field(
        default=30, description="Agents-SDK turn ceiling for a single manager run"
    )


class SendingSettings(BaseModel):
    """Throttles and compliance rules for outbound messages.

    Defaults are deliberately conservative: cold outreach that ignores pacing
    burns the sending domain, and that damage is not recoverable by config.
    """

    max_per_hour: dict[str, int] = Field(
        default_factory=lambda: {"email": 20, "linkedin": 10, "twitter": 10},
        description="Per-channel sends allowed in any rolling hour",
    )
    max_per_day: dict[str, int] = Field(
        default_factory=lambda: {"email": 100, "linkedin": 30, "twitter": 50},
        description="Per-channel sends allowed in any rolling 24h",
    )
    min_seconds_between_sends: float = Field(
        default=20.0, description="Minimum spacing between two sends on the same channel"
    )
    max_per_domain_per_day: int = Field(
        default=5, description="Cap emails to any one recipient domain per day (0 disables)"
    )
    require_unsubscribe: bool = Field(
        default=True,
        description="Append an opt-out line to every cold email; required by CAN-SPAM/PECR",
    )
    unsubscribe_text: str = Field(
        default=(
            "If you'd rather not hear from me, reply with 'unsubscribe' and "
            "I'll remove you immediately."
        ),
        description="Opt-out line appended when require_unsubscribe is set",
    )
    physical_address: str | None = Field(
        default=None,
        description=(
            "Postal address appended to cold emails. CAN-SPAM requires a valid "
            "physical address; leave unset only if you are certain it does not apply."
        ),
    )


class RetentionSettings(BaseModel):
    """How long Otto keeps personal data it collected.

    Leads are scraped from public sources; keeping them forever is both a
    GDPR problem and a data-quality one.
    """

    lead_days: int | None = Field(
        default=None, description="Delete uncontacted leads older than this many days"
    )
    message_days: int | None = Field(default=None, description="Delete messages older than this")
    research_days: int | None = Field(default=None, description="Delete findings older than this")
    run_days: int | None = Field(default=365, description="Trim the run ledger after this long")
    #: Approval audit rows are never auto-deleted: they are the record of what
    #: a human authorised, and are the last thing you want thinned out.
    purge_on_startup: bool = Field(
        default=False, description="Apply the retention policy automatically at startup"
    )


class AuthSettings(BaseModel):
    """How Otto authenticates to OpenAI.

    ``auto`` prefers an API key when one is resolvable and falls back to a
    stored ChatGPT (Codex) session; the explicit values pin one method.
    """

    method: Literal["auto", "api_key", "codex_oauth"] = "auto"
    #: Codex's public OAuth client. Public clients hold no secret; PKCE binds
    #: the callback to the process that started it.
    codex_client_id: str = "app_EMoamEEZ73f0CkXaXp7hrann"
    codex_issuer: str = "https://auth.openai.com"
    #: OAuth tokens authenticate against the ChatGPT/Codex backend, not
    #: api.openai.com — see otto/auth/codex_auth.py.
    codex_base_url: str = "https://chatgpt.com/backend-api/codex"
    #: Fixed by the redirect URI registered for the client; not free to change.
    callback_host: str = "localhost"
    callback_port: int = 1455
    callback_path: str = "/auth/callback"
    callback_timeout_seconds: float = 300.0
    reuse_codex_cli_login: bool = Field(
        default=True, description="Adopt an existing `codex login` session if one exists"
    )
    codex_cli_auth_path: Path = Path("~/.codex/auth.json")


class ApprovalSettings(BaseModel):
    policy: ApprovalPolicy = ApprovalPolicy.ALWAYS_ASK
    timeout_seconds: float | None = Field(
        default=1800.0,
        description=(
            "Seconds to wait for a human decision before failing closed. "
            "Explicitly set to null to wait forever (a reviewer who walks away "
            "will then wedge the run)."
        ),
    )
    auto_approve_actions: list[str] = Field(
        default_factory=list,
        description=(
            "fnmatch patterns of action ids approved without asking under the "
            "always_ask policy, e.g. ['elevenlabs.*', 'email.draft']"
        ),
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="OTTO_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    data_dir: Path = Path("~/.otto").expanduser()
    db_filename: str = "otto.db"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_max_bytes: int = Field(
        default=10 * 1024 * 1024, description="Rotate the JSONL log at this size (0 disables)"
    )
    log_backup_count: int = Field(default=5, description="Rotated log files to keep")

    openai: OpenAISettings = Field(default_factory=OpenAISettings)
    composio: ComposioSettings = Field(default_factory=ComposioSettings)
    clay: ClaySettings = Field(default_factory=ClaySettings)
    heygen: HeyGenSettings = Field(default_factory=HeyGenSettings)
    elevenlabs: ElevenLabsSettings = Field(default_factory=ElevenLabsSettings)
    remotion: RemotionSettings = Field(default_factory=RemotionSettings)
    approval: ApprovalSettings = Field(default_factory=ApprovalSettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    sending: SendingSettings = Field(default_factory=SendingSettings)
    retention: RetentionSettings = Field(default_factory=RetentionSettings)

    @property
    def db_path(self) -> Path:
        return self.data_dir / self.db_filename

    @property
    def log_file(self) -> Path:
        return self.data_dir / "otto.log.jsonl"


def load_settings(env_file: Path | str | None = None) -> Settings:
    """Load settings, optionally from an explicit env file path."""
    if env_file is not None:
        return Settings(_env_file=env_file)  # type: ignore[call-arg]
    return Settings()
