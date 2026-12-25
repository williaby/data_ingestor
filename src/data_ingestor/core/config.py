"""Configuration settings for the data ingestion pipeline."""

from pathlib import Path
from typing import Any

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings with environment variable support."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="DATA_INGESTOR_",
        case_sensitive=False,
        extra="ignore",
    )

    # Loading settings must have no side effects (no directory is created): commands run from
    # read-only directories. Names removed from here are ignored if an old .env still sets them.

    # Largest file a local parser accepts, in MB
    max_file_size_mb: int = 500

    # Conversion service (docling-serve). The base URL always comes from configuration.
    # Build a client with DoclingServeClient.from_settings, which unwraps the secret key.
    docling_serve_url: str = "http://localhost:5001"
    docling_serve_api_key: SecretStr | None = None
    docling_serve_timeout: float = Field(default=300.0, gt=0)  # seconds

    # Document store HTTP API (llc-manager's read-only documents API), read by
    # ``chunk --from-llc-manager``. The base URL always comes from configuration; there is no
    # default. Give the key directly (LLC_MANAGER_API_KEY) or as the path of a file that holds
    # it (LLC_MANAGER_API_KEY_FILE, for example a mounted secret); setting both is an error.
    llc_manager_url: str | None = None
    llc_manager_api_key: SecretStr | None = None
    llc_manager_api_key_file: Path | None = None
    llc_manager_timeout: float = Field(default=60.0, gt=0)  # seconds

    # Chunking (HybridChunker). Chunks are sized with a Hugging Face tokenizer; set it to the
    # tokenizer of the embedding model the consuming application will use. This stage does not
    # embed. Build a chunker with HybridDocumentChunker.from_settings.
    chunk_tokenizer: str = "Qwen/Qwen3-Embedding-0.6B"
    # Tokenizer revision (commit hash or tag). Unset follows the hub's default branch, which can
    # change; pin a revision wherever chunk boundaries must be reproducible.
    chunk_tokenizer_revision: str | None = None
    # Maximum tokens per chunk, enforced by HybridDocumentChunker (over-cap chunks are re-split;
    # ChunkingError if one cannot be brought under it). Keep it below the embedder's input limit.
    chunk_max_tokens: int = Field(default=512, ge=32)

    # Chunk-set output: one chunk-set JSON file per document ({document_id}.json), read by the
    # consuming application. Set it with DATA_INGESTOR_CHUNKS_DIR. The files hold document text,
    # so restrict the directory to the reader and this stage.
    chunks_dir: str = "/data/chunks"
    # Permission bits of each chunk-set file, as octal digits. The default lets a reader running
    # as another user (for example in another container) read it; use 640 with a shared group
    # when the reader's group is known. Set it with DATA_INGESTOR_CHUNKS_FILE_MODE.
    chunks_file_mode: str = Field(default="644", pattern=r"^[0-7]{3,4}$")

    # OpenRouter API rate limiting
    openrouter_tier: str = "paid"  # "free" (< $10 credits) or "paid" ($10+ credits)
    openrouter_rpm_limit: int = 20  # Requests per minute (OpenRouter limit for :free models)
    openrouter_daily_limit_free: int = 50  # Daily limit for free tier
    openrouter_daily_limit_paid: int = 1000  # Daily limit for paid tier (with $10+ credits)
    openrouter_enable_rate_limiting: bool = True  # Enable rate limiting (recommended)
    openrouter_rate_limit_timeout: float = 300.0  # Max wait time in seconds (5 min default)

    # #CRITICAL: API Rate Limiting: OpenRouter enforces 20 RPM for :free models
    # #VERIFY: Must implement rate limiting to avoid 429 errors and API blocks

    def get_parser_config(self, parser_name: str) -> dict[str, Any]:
        """Get configuration for a specific parser.

        Args:
            parser_name: Name of the parser

        Returns:
            Configuration dictionary for the parser
        """
        return {"max_file_size_mb": self.max_file_size_mb}
