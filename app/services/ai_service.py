from __future__ import annotations

import asyncio
import base64
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache, partial
from threading import Lock
from typing import Annotated

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.config import settings
from app.memory import trim_botocore_session

logger = logging.getLogger(__name__)
_BOTO_CONFIG = Config(
    retries={"max_attempts": 2, "mode": "adaptive"},
    read_timeout=15,
    connect_timeout=5,
    max_pool_connections=6,
)
_client_lock = Lock()
_clients: dict[str, object] = {}
_aws_executor: ThreadPoolExecutor | None = None

_CONTEXT_LABELS = frozenset(
    {
        "indoors",
        "outdoors",
        "interior design",
        "room",
        "nature",
        "wood",
        "plastic",
        "metal",
        "electronics",
        "furniture",
        "object",
        "material",
        "texture",
        "pattern",
    }
)
VocabText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]

_SYSTEM_PROMPT = (
    "Role: English vocabulary content generator for Vietnamese beginners (A1-A2 level).\n"
    "Goal: Produce accurate, level-appropriate flashcard content for one keyword.\n"
    "Output: Valid JSON only. No markdown, no code fences, no extra text."
)
_USER_PROMPT_TEMPLATE = """\
Context: Vietnamese learner rebuilding English from scratch ("mất gốc"), needs simple A1-A2 vocabulary.
Word: "{keyword}"

Required fields:
- pronunciation: accurate IPA (e.g. "/tʃer/")
- meaning_vi: Vietnamese meaning, most common sense, max 8 words
- example_1: simple sentence, A1-A2 level, max 10 words
- example_2: second sentence, different context, max 10 words
- related_words: 3 related English words, same topic

Return this exact JSON shape:
{{
  "pronunciation": "/.../",
  "meaning_vi": "...",
  "example_1": "...",
  "example_2": "...",
  "related_words": ["word1", "word2", "word3"]
}}
"""
_FALLBACK_SYSTEM_PROMPT = (
    "Role: Vocabulary suggester for Vietnamese English beginners (A1-A2 level).\n"
    "Goal: Suggest exactly one suitable English word from a scene description, "
    "or null if nothing fits.\n"
    "Output: Valid JSON only. No markdown, no extra text."
)
_FALLBACK_PROMPT_TEMPLATE = """\
Context: Vietnamese learner rebuilding English from scratch, scanning objects in a photo.
Scene description: "{description}"

Return this exact JSON shape:
{{
  "keyword": "english_word_or_null",
  "reason": "ngắn gọn bằng tiếng Việt giải thích vì sao chọn từ này"
}}
"""


def _new_session(region: str) -> boto3.Session:
    return boto3.Session(
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID or None,
        aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY or None,
        region_name=region,
    )


@lru_cache(maxsize=1)
def _get_boto3_session() -> boto3.Session:
    return _new_session(settings.AWS_REGION)


@lru_cache(maxsize=1)
def _get_bedrock_session() -> boto3.Session:
    region = settings.AWS_EMBEDDING_REGION or settings.AWS_REGION
    return _get_boto3_session() if region == settings.AWS_REGION else _new_session(region)


def _get_aws_executor() -> ThreadPoolExecutor:
    global _aws_executor
    with _client_lock:
        if _aws_executor is None:
            _aws_executor = ThreadPoolExecutor(
                max_workers=settings.AWS_MAX_WORKERS, thread_name_prefix="aws-io"
            )
        return _aws_executor


async def _run_aws(func, *args, **kwargs):
    return await asyncio.get_running_loop().run_in_executor(
        _get_aws_executor(), partial(func, *args, **kwargs)
    )


def _get_aws_client(service: str, *, bedrock: bool = False):
    key = "bedrock" if bedrock else service
    with _client_lock:
        if key not in _clients:
            session = _get_bedrock_session() if bedrock else _get_boto3_session()
            _clients[key] = session.client(service, config=_BOTO_CONFIG)
            trim_botocore_session(session)
        return _clients[key]


def close_aws_clients() -> None:
    global _aws_executor
    with _client_lock:
        executor, _aws_executor = _aws_executor, None
        for client in _clients.values():
            client.close()
        _clients.clear()
    if executor is not None:
        executor.shutdown(wait=False)


def _get_rekognition_client():
    return _get_aws_client("rekognition")


def _get_bedrock_client():
    return _get_aws_client("bedrock-runtime", bedrock=True)


def _get_polly_client():
    return _get_aws_client("polly")


class BedrockOutputError(Exception):
    """Raised on malformed Bedrock JSON so tenacity retries schema errors without duplicating SDK retries."""


_BEDROCK_RETRY = retry(
    reraise=True,
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=8),
    retry=retry_if_exception_type(BedrockOutputError),
)


def rekognition_error_detail(exc: ClientError) -> str:
    code = exc.response.get("Error", {}).get("Code", "")
    return (
        "INVALID_IMAGE_DATA"
        if code in {"InvalidImageFormatException", "ImageTooLargeException"}
        else "AWS_VISION_UNAVAILABLE"
    )


@dataclass
class BoundingBox:
    width: float
    height: float
    left: float
    top: float
    confidence: float | None = None


@dataclass
class RekognitionLabel:
    name: str
    confidence: float
    categories: list[str]
    aliases: list[str]
    parents: list[str]
    bounding_box: BoundingBox | None = None
    has_instance: bool = False
    instances: list[BoundingBox] = field(default_factory=list)


@dataclass
class VisionResult:
    labels: list[RekognitionLabel]
    top_label: str | None
    top_confidence: float
    top_bounding_box: BoundingBox | None
    top_categories: list[str]
    top_aliases: list[str]
    top_parents: list[str]
    raw_description: str
    candidates: list[RekognitionLabel] = field(default_factory=list)


class GeneratedFlashcard(BaseModel):
    model_config = ConfigDict(strict=True)
    keyword: VocabText
    pronunciation: VocabText
    meaning_vi: VocabText
    example_1: VocabText
    example_2: VocabText
    related_words: list[VocabText] = Field(min_length=1, max_length=10)


def _sync_detect_labels(
    image_bytes: bytes,
    max_labels: int = settings.REKOGNITION_MAX_LABELS,
    *,
    min_confidence: float | None = None,
) -> VisionResult:
    safe_max = max(1, min(max_labels, 50))
    effective_min = (
        settings.REKOGNITION_MIN_CONFIDENCE
        if min_confidence is None
        else max(0.0, min(100.0, min_confidence))
    )
    try:
        response = _get_rekognition_client().detect_labels(
            Image={"Bytes": image_bytes},
            MaxLabels=max(safe_max, settings.REKOGNITION_CANDIDATE_LIMIT),
            MinConfidence=effective_min,
        )
    except ClientError as exc:
        logger.error("rekognition_failed: %s", exc)
        raise

    raw_labels = response.get("Labels", [])
    if not raw_labels:
        return VisionResult([], None, 0.0, None, [], [], [], "")

    parsed: list[RekognitionLabel] = []
    for lbl in raw_labels:
        boxes: list[BoundingBox] = []
        for inst in lbl.get("Instances", []):
            inst_conf = float(inst.get("Confidence", lbl["Confidence"]))
            if inst_conf < effective_min:
                continue
            raw_box = inst.get("BoundingBox", {})
            w, h = round(raw_box.get("Width", 0.0), 4), round(raw_box.get("Height", 0.0), 4)
            left, top = round(raw_box.get("Left", 0.0), 4), round(raw_box.get("Top", 0.0), 4)
            if (
                0 < w <= 1
                and 0 < h <= 1
                and 0 <= left < 1
                and 0 <= top < 1
                and left + w <= 1.0001
                and top + h <= 1.0001
            ):
                boxes.append(BoundingBox(w, h, left, top, inst_conf))
        parsed.append(
            RekognitionLabel(
                name=lbl["Name"],
                confidence=lbl["Confidence"],
                categories=[c["Name"] for c in lbl.get("Categories", [])],
                aliases=[a["Name"] for a in lbl.get("Aliases", [])],
                parents=[p["Name"] for p in lbl.get("Parents", [])],
                bounding_box=boxes[0] if boxes else None,
                has_instance=bool(boxes),
                instances=boxes,
            )
        )

    # Prefer learnable concrete nouns over ambient context labels.
    parsed.sort(
        key=lambda item: (
            item.name.casefold() not in _CONTEXT_LABELS,
            item.has_instance,
            item.confidence,
        ),
        reverse=True,
    )
    raw_desc = ", ".join(item.name for item in parsed)
    visible = parsed[:safe_max]
    top = visible[0]
    context_only = top.name.casefold() in _CONTEXT_LABELS
    logger.info(
        "rekognition_parsed top=%s (confidence=%.1f%%, has_box=%s, total=%d)",
        top.name,
        top.confidence,
        bool(top.bounding_box),
        len(visible),
    )
    return VisionResult(
        labels=visible,
        top_label=None if context_only else top.name,
        top_confidence=top.confidence,
        top_bounding_box=None if context_only else top.bounding_box,
        top_categories=top.categories,
        top_aliases=top.aliases,
        top_parents=top.parents,
        raw_description=raw_desc,
        candidates=parsed,
    )


async def detect_image_labels(
    image_bytes: bytes,
    max_labels: int = settings.REKOGNITION_MAX_LABELS,
    *,
    min_confidence: float | None = None,
) -> VisionResult:
    return await _run_aws(
        _sync_detect_labels, image_bytes, max_labels, min_confidence=min_confidence
    )


def _extract_json(text: str) -> dict:
    body = text.strip()
    if body.startswith("```"):
        parts = body.split("```")
        if len(parts) < 2:
            raise BedrockOutputError(f"unterminated code fence: {body!r}")
        body = parts[1][4:].strip() if parts[1].startswith("json") else parts[1].strip()
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise BedrockOutputError(f"invalid JSON from Bedrock: {body!r}") from exc
    if not isinstance(data, dict):
        raise BedrockOutputError("Expected a JSON object from Bedrock")
    return data


def _converse_json(system_prompt: str, user_prompt: str, max_tokens: int) -> dict:
    response = _get_bedrock_client().converse(
        modelId=settings.BEDROCK_MODEL_ID,
        system=[{"text": system_prompt}],
        messages=[{"role": "user", "content": [{"text": user_prompt}]}],
        inferenceConfig={"temperature": 0.2, "maxTokens": max_tokens},
    )
    return _extract_json(response["output"]["message"]["content"][0]["text"])


@_BEDROCK_RETRY
def _sync_generate_content(keyword: str) -> GeneratedFlashcard:
    data = _converse_json(_SYSTEM_PROMPT, _USER_PROMPT_TEMPLATE.format(keyword=keyword), 200)
    try:
        return GeneratedFlashcard.model_validate({**data, "keyword": keyword.lower().strip()})
    except ValidationError as exc:
        raise BedrockOutputError("Invalid flashcard content from Bedrock") from exc


async def generate_flashcard_content(keyword: str) -> GeneratedFlashcard:
    return await _run_aws(_sync_generate_content, keyword)


# Polly offers these voices only with the neural engine.
_NEURAL_ONLY_VOICES = {"Olivia"}


def _sync_synthesize_speech(
    text: str, voice_id: str | None = None, engine: str | None = None
) -> str:
    client = _get_polly_client()
    voice_id = voice_id or settings.POLLY_VOICE_ID
    if voice_id in _NEURAL_ONLY_VOICES:
        engine = "neural"
    params = {
        "Text": text,
        "OutputFormat": settings.POLLY_OUTPUT_FORMAT,
        "VoiceId": voice_id,
    }
    try:
        response = client.synthesize_speech(**params, Engine=engine or settings.POLLY_ENGINE)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "EngineNotSupportedException":
            logger.error("polly_synthesize_failed: %s", exc)
            raise
        logger.warning("polly_neural_unsupported_fallback_standard: %s", exc)
        response = client.synthesize_speech(**params, Engine="standard")
    with response["AudioStream"] as stream:
        return base64.b64encode(stream.read()).decode("utf-8")


async def synthesize_speech(
    text: str, voice_id: str | None = None, engine: str | None = None
) -> str:
    return await _run_aws(_sync_synthesize_speech, text, voice_id, engine)


@_BEDROCK_RETRY
def _sync_fallback_keyword(description: str) -> str | None:
    data = _converse_json(
        _FALLBACK_SYSTEM_PROMPT, _FALLBACK_PROMPT_TEMPLATE.format(description=description), 100
    )
    keyword = data.get("keyword")
    if keyword is None:
        return None
    if (
        not isinstance(keyword, str)
        or not (cleaned := keyword.strip().lower())
        or len(cleaned) > 100
    ):
        raise BedrockOutputError("Invalid fallback keyword")
    return None if cleaned == "null" else cleaned


async def fallback_keyword_from_context(description: str) -> str | None:
    return await _run_aws(_sync_fallback_keyword, description)
