from __future__ import annotations

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    MONGODB_URL: str = Field("mongodb://root:root@localhost:27017/?authSource=admin", repr=False)
    MONGODB_DB_NAME: str = "lensvocab"
    MONGODB_MAX_POOL_SIZE: int = Field(10, ge=1, le=100)

    REDIS_URL: str = Field("redis://localhost:6379/0", repr=False)
    REDIS_MAX_CONNECTIONS: int = Field(10, ge=1, le=100)
    REDIS_CACHE_TTL: int = 86400 * 7
    REDIS_QUOTA_TTL: int = 86400

    # Fail fast on boot if unset rather than running with a known default secret.
    SECRET_KEY: str = Field(repr=False)
    # Public OAuth audience; deployments may override it or set it empty to disable Google.
    GOOGLE_WEB_CLIENT_ID: str = (
        "501763924557-7urbitjif7lbs63evnutcqbcilo98qhr.apps.googleusercontent.com"
    )
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24

    # Empty SMTP_HOST disables real email delivery of password reset codes.
    SMTP_HOST: str = ""
    SMTP_PORT: int = Field(587, ge=1, le=65535)
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = Field("", repr=False)
    SMTP_FROM_EMAIL: str = ""
    PASSWORD_RESET_OTP_TTL_SECONDS: int = Field(600, ge=60, le=3600)
    # Demo only: return the OTP in the response when SMTP is not configured. Set false in production.
    PASSWORD_RESET_DEMO_OTP: bool = True

    AWS_ACCESS_KEY_ID: str = Field("", repr=False)
    AWS_SECRET_ACCESS_KEY: str = Field("", repr=False)
    AWS_REGION: str = "ap-southeast-1"
    # Legacy env var name preserved for deployed Bedrock Nova Lite region overrides.
    AWS_EMBEDDING_REGION: str = ""

    BEDROCK_MODEL_ID: str = "amazon.nova-lite-v1:0"
    BEDROCK_EMBEDDING_MODEL_ID: str = "amazon.titan-embed-text-v2:0"

    REKOGNITION_MAX_LABELS: int = 5
    REKOGNITION_MIN_CONFIDENCE: float = Field(25.0, ge=0, le=100)
    REKOGNITION_CANDIDATE_LIMIT: int = Field(30, ge=20, le=1000)

    POLLY_VOICE_ID: str = "Joanna"
    POLLY_OUTPUT_FORMAT: str = "mp3"
    POLLY_ENGINE: Literal["standard", "neural"] = "standard"
    AWS_MAX_WORKERS: int = Field(4, ge=1, le=32)

    STICKER_ENABLED: bool = True
    IMAGE_SEGMENTATION_MODEL_PATH: str = "models/u2netp.onnx"

    # Empty bucket disables personal card image uploads; optional B2 endpoint uses dedicated keys.
    S3_IMAGE_BUCKET: str = ""
    S3_IMAGE_REGION: str = ""
    S3_IMAGE_ENDPOINT_URL: str = Field("", pattern=r"^(https://s3\.[a-z0-9-]+\.backblazeb2\.com)?$")
    S3_IMAGE_ACCESS_KEY_ID: str = Field("", repr=False)
    S3_IMAGE_SECRET_ACCESS_KEY: str = Field("", repr=False)
    S3_IMAGE_URL_TTL_SECONDS: int = Field(3600, ge=60, le=86400)

    FREE_DAILY_QUOTA: int = 10
    GUEST_DAILY_QUOTA: int = 3
    GUEST_GLOBAL_DAILY_QUOTA: int = 100
    GUEST_SCAN_INTERVAL_SECONDS: int = 10
    REVIEW_DAILY_CAP: int = 15
    VISION_CONFIDENCE_THRESHOLD: float = 0.50
    SEMANTIC_SIMILARITY_THRESHOLD: float = 0.85
    VECTOR_INDEX_NAME: str = "vocab_embedding_index"

    TRUST_PROXY_HEADERS: bool = False
    TRUSTED_PROXIES: str = "127.0.0.1,::1"
    PROXY_CLIENT_IP_HEADER: Literal["x-forwarded-for", "x-real-ip", "cf-connecting-ip"] = (
        "x-forwarded-for"
    )


settings = Settings()
