from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):

    # LLM provider: ollama or vllm
    llm_provider: str = "vllm"

    # AMD MI300X / vLLM
    vllm_base_url: str = "http://llm:8000/v1"
    vllm_model: str = "Qwen/Qwen2.5-3B-Instruct"

    # Windows development / Ollama
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5:7b"

    llm_timeout_seconds: int = 180

    # Agent execution
    agent_max_tool_rounds: int = 4

    # P1.3 authorization
    agent_approval_token: str = ""
    agent_approval_ttl_seconds: int = 600
    agent_controlled_tool_allowlist: str = ""
    agent_audit_log_path: str = "data/agent_audit.jsonl"

    # Vector database
    qdrant_url: str = "http://qdrant:6333"
    qdrant_collection: str = "voice_knowledge"
    embedding_dim: int = 384

    # Speech services
    asr_provider_url: str = "http://asr:9000"
    tts_provider_url: str = "http://tts:9001"

    # Application
    max_session_history: int = 20

    # P1.4 Hybrid Memory
    agent_memory_enabled: bool = True
    agent_memory_db_path: str = "data/agent_memory.sqlite3"
    agent_memory_max_context_items: int = 5
    agent_memory_max_history_turns: int = 10
    log_level: str = "INFO"

    model_config = SettingsConfigDict(extra="ignore")


settings = Settings()


