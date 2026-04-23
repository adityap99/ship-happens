from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Database
    database_url: str = "postgresql+psycopg://ship:ship@localhost:5432/shiphappens"

    # LLM — OpenRouter
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    # LangSmith (optional — set LANGCHAIN_TRACING_V2=true to enable)
    langchain_api_key: str = ""
    langchain_tracing_v2: bool = False
    langchain_project: str = "ship-happens/supervisor"

    # Demo app
    demo_app_url: str = "http://localhost:3000"
    demo_src_path: str = "./demo-app/src"

    # Repair verification
    max_repair_attempts: int = 3
    reproduction_timeout_seconds: int = 30

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()
