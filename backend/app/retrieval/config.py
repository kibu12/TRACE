from pathlib import Path
from typing import Literal

from pydantic import Field, PositiveFloat, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class RetrievalSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", frozen=True,
        allow_inf_nan=False, hide_input_in_errors=True,
    )
    embedding_provider: Literal["ollama"] = "ollama"
    embedding_base_url: str = "http://localhost:11434"
    embedding_model: Literal["embeddinggemma"] = "embeddinggemma"
    embedding_dim: int = Field(default=768, ge=768, le=768)
    embedding_timeout_seconds: PositiveFloat = 60
    literature_provider: Literal["semantic_scholar"] = "semantic_scholar"
    semantic_scholar_api_key: SecretStr | None = Field(default=None, repr=False)
    literature_request_timeout_seconds: PositiveFloat = 30
    literature_max_requests_per_second: float = Field(default=1, gt=0, le=1)
    document_storage_root: Path = Path("data/private-pdfs")
    pdf_max_bytes: int = Field(default=20_000_000, gt=0)
    pdf_timeout_seconds: PositiveFloat = 30
