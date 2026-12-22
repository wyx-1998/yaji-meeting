import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)\}")


@dataclass
class APIConfig:
    base_url: str
    api_key: str
    model: str


@dataclass
class OllamaConfig:
    base_url: str
    model: str
    api_key: str
    # 思考型模型（Qwen3 等）是否开启思考。关闭快但整理质量差（8b 实测只会照抄原文），
    # 开启更准但更慢；runaway reasoning 产空响应由 EmptyLLMResponse 兜底。
    think: bool = False


@dataclass
class LLMConfig:
    mode: str
    api: APIConfig
    ollama: OllamaConfig
    polish_chunk_minutes: int
    temperature: float
    max_retries: int
    minutes_input_chars: int = 0  # 0 根据连接选择，正数为显式上限
    minutes_context_tokens: int = 0  # 代理有更小的上下文限制时填实际值


@dataclass
class ASRConfig:
    cache_dir: str
    hub: str
    batch_size_s: int
    batch_size_threshold_s: int
    hotword: str
    idle_unload_minutes: int = 30
    stream_engine: str = "funasr"
    stream_language: str = "中文"
    sidecar_url: str = "ws://localhost:10095"


@dataclass
class SSLConfig:
    enabled: bool = False
    cert: str = "certs/cert.pem"
    key: str = "certs/key.pem"
    auto_generate: bool = True


@dataclass
class ServerConfig:
    host: str
    port: int
    ssl: SSLConfig = None
    # S2: 可选轻鉴权。开启后，非本机（非 loopback）的 /api/* 与 /ws/* 请求必须带访问令牌，
    # 防止局域网内他人随意浏览目录 / 迁移（rmtree）你的数据。默认关闭，本地单用户无感。
    lan_token: bool = False

    def __post_init__(self):
        if self.ssl is None:
            self.ssl = SSLConfig()
        elif isinstance(self.ssl, dict):
            self.ssl = SSLConfig(**self.ssl)


@dataclass
class StorageConfig:
    data_dir: str = "./data"
    onboarded: bool = False


@dataclass
class MCPConfig:
    # 默认不向外部 AI 暴露个人私密笔记；用户可在设置页「AI 接入」按需开启
    expose_notes: bool = False
    # 允许外部 AI 轻度写回（打标签、重命名说话人、追加个人笔记）
    allow_write: bool = True


@dataclass
class Config:
    asr: ASRConfig
    llm: LLMConfig
    server: ServerConfig
    storage: StorageConfig
    mcp: MCPConfig = field(default_factory=MCPConfig)


def _expand_env(value):
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


def load_config(path: str) -> Config:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"config not found: {path}")
    raw = yaml.safe_load(p.read_text())
    raw = _expand_env(raw)
    return Config(
        asr=ASRConfig(**raw["asr"]),
        llm=LLMConfig(
            mode=raw["llm"]["mode"],
            api=APIConfig(**raw["llm"]["api"]),
            ollama=OllamaConfig(**raw["llm"]["ollama"]),
            polish_chunk_minutes=raw["llm"]["polish_chunk_minutes"],
            temperature=raw["llm"]["temperature"],
            max_retries=raw["llm"]["max_retries"],
            minutes_input_chars=int(raw["llm"].get("minutes_input_chars", 0)),
            minutes_context_tokens=int(raw["llm"].get("minutes_context_tokens", 0)),
        ),
        server=ServerConfig(**raw["server"]),
        storage=StorageConfig(**(raw.get("storage") or {})),
        mcp=MCPConfig(**(raw.get("mcp") or {})),
    )
