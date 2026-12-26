from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    APP_NAME: str = "Tomato Live"
    ENV: str = "development"
    PORT: int = 8000

    DATABASE_URL: str = "sqlite+aiosqlite:///./tomato_live.db"
    REDIS_URL: str = "redis://localhost:6379/0"
    USE_MEMORY_REDIS: bool = False

    JWT_SECRET: str = "tomato_live_dev_jwt_secret_change_in_prod"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 1440

    PAYMENT_WEBHOOK_SECRET: str = "whsec_aiopen_r2_test"
    PAYMENT_WEBHOOK_TOLERANCE_SECONDS: int = 300

    ENABLE_EVAL_HOOKS: bool = True
    RUN_EMBEDDED_WORKER: bool = True

    OFFER_TTL_SECONDS: int = 30
    RIDER_OFFLINE_SECONDS: int = 60
    DISPATCH_RADIUS_KM: float = 10.0
    DISPATCH_SURGE_RADIUS_KM: float = 20.0

    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_RPM: int = 600

    GEMINI_API_KEY: str = ""
    OPENAI_API_KEY: str = ""


settings = Settings()
