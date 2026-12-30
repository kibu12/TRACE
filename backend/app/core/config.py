from functools import lru_cache

from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class ExecutionLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_subquestions: PositiveInt = 5
    max_search_queries: PositiveInt = 10
    max_processed_papers: PositiveInt = 20
    max_candidate_claims: PositiveInt = 30
    max_retrieval_retry_rounds: int = Field(default=2, ge=0)
    max_report_repair_passes: int = Field(default=2, ge=0)
    max_llm_calls: PositiveInt = 80
    call_timeout_seconds: PositiveInt = 60
    active_deadline_seconds: PositiveInt = 1200


class LLMSettings(BaseSettings):
    """Loaded only when constructing a live provider, independently of API startup."""

    model_config = SettingsConfigDict(
        env_prefix="LLM_", env_file=".env", env_file_encoding="utf-8",
        extra="ignore", hide_input_in_errors=True, allow_inf_nan=False, frozen=True,
    )

    provider: str
    base_url: str = Field(repr=False)
    model: str = Field(min_length=1, max_length=256, pattern=r"\S")
    api_key: SecretStr = Field(repr=False)
    timeout_seconds: PositiveFloat
    max_output_tokens: PositiveInt


class Settings(BaseSettings):
    app_name: str = "TRACE API"
    app_env: str = "production"
    api_v1_prefix: str = "/api/v1"
    database_url: str = Field(repr=False)
    limits: ExecutionLimits = ExecutionLimits()
    worker_max_attempts: int = Field(default=3, ge=1, le=100)
    worker_lease_seconds: int = Field(default=30, ge=3)
    worker_poll_seconds: PositiveFloat = 1.0
    frontend_origin: str = "http://localhost:5173"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        hide_input_in_errors=True,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
