from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    # SQLite is the zero-setup local option. Set DATABASE_URL to PostgreSQL in deployments.
    database_url: str = "sqlite:///./manufacturing.db"
    jwt_secret: str = ""
    access_token_minutes: int = 30
    cors_origins: str = "http://localhost:5173"
    storage_root: str = "./uploads"
    static_root: str = "frontend/dist"

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_postgres_driver(cls, value: str) -> str:
        if isinstance(value, str) and value.startswith("postgres://"):
            return "postgresql+psycopg://" + value[len("postgres://"):]
        if isinstance(value, str) and value.startswith("postgresql://"):
            return "postgresql+psycopg://" + value[len("postgresql://"):]
        return value


settings = Settings()
