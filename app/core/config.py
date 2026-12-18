from pydantic_settings import BaseSettings
from typing import List


class Settings(BaseSettings):
    # Database
    FT_DATABASE_URL: str = "sqlite:///./finance.db"

    # Security
    SECRET_KEY: str
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30

    # Password reset / outbound email (optional). With SMTP_HOST unset the reset
    # link is written to the backend log instead of being emailed.
    FRONTEND_URL: str = "http://localhost:3000"
    PASSWORD_RESET_EXPIRE_MINUTES: int = 30
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = ""
    SMTP_STARTTLS: bool = True
    SMTP_SSL: bool = False

    # CORS
    ALLOWED_ORIGINS: str = "http://localhost:3000,http://localhost:5173"

    # Application
    DEBUG: bool = False
    PROJECT_NAME: str = "Finance Tracker"
    VERSION: str = "1.0.0"

    # OpenTelemetry
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""
    OTEL_SERVICE_NAME: str = "finance-tracker-backend"
    OTEL_RESOURCE_ATTRIBUTES: str = ""
    LOG_LEVEL: str = "INFO"
    OTEL_ENABLED: bool = True

    @property
    def cors_origins(self) -> List[str]:
        return [origin.strip() for origin in self.ALLOWED_ORIGINS.split(",")]

    class Config:
        env_file = ".env"
        case_sensitive = True


settings = Settings()
