import os


class Settings:
    database_url: str = os.environ.get(
        "DATABASE_URL", "postgresql://wallet:wallet@localhost:5432/wallet"
    )
    db_pool_size: int = int(os.environ.get("DB_POOL_SIZE", "20"))
    # Flat fee charged on every withdrawal, as a separate 'fee' transfer. 0 = no fee.
    withdrawal_fee_paise: int = int(os.environ.get("WITHDRAWAL_FEE_PAISE", "0"))
    # LLM provider: "mock" (offline, fixed JSON) or "openai" (any OpenAI-compatible API).
    llm_provider: str = os.environ.get("LLM_PROVIDER", "mock")
    llm_base_url: str = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")
    llm_api_key: str = os.environ.get("LLM_API_KEY", "")
    llm_model: str = os.environ.get("LLM_MODEL", "gpt-4o-mini")
    # Nightly job time (UTC, HH:MM) for the worker.
    nightly_at_utc: str = os.environ.get("NIGHTLY_AT_UTC", "20:30")


settings = Settings()
