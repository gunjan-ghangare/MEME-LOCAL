"""
Meme Caption Generator -- AWS Lambda backend.

Receives a base64-encoded image via API Gateway (POST /generate-caption),
sends it to Amazon Bedrock (Nova Lite) using the Converse API, and returns
three short meme captions.

Success response:
    {"captions": ["...", "...", "..."]}

Failure response:
    {"error": "<machine readable code>", "message": "<human readable>"}

Environment variables (all optional, defaults shown):
    BEDROCK_MODEL_ID   Model or inference-profile ID. Default amazon.nova-lite-v1:0
    BEDROCK_REGION     Region for the bedrock-runtime client. Defaults to the
                       Lambda's own region.
    ALLOWED_ORIGIN     CORS origin. Default "*". Set to your site URL to lock down.
    MAX_IMAGE_BYTES    Cap on the decoded image. Default 5242880 (5 MiB).
    MAX_TOKENS         Bedrock maxTokens. Default 300.
    TEMPERATURE        Bedrock temperature. Default 0.9 (higher = more playful).
    LOG_LEVEL          Default INFO.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Set

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

LOG = logging.getLogger()
LOG.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())

MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "amazon.nova-lite-v1:0")
BEDROCK_REGION = (
    os.environ.get("BEDROCK_REGION") or os.environ.get("AWS_REGION") or "us-east-1"
)
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
MAX_IMAGE_BYTES = int(os.environ.get("MAX_IMAGE_BYTES", str(5 * 1024 * 1024)))

# maxTokens is set explicitly on purpose. Left unset, Bedrock reserves the
# model's full output budget against your tokens-per-minute quota, which is a
# common cause of surprise ThrottlingException even on low-volume apps.
MAX_TOKENS = int(os.environ.get("MAX_TOKENS", "300"))
TEMPERATURE = float(os.environ.get("TEMPERATURE", "0.9"))

CAPTION_COUNT = 3

# Converse expects "jpeg"/"png", not "jpg". Detected via magic bytes.
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"

SYSTEM_PROMPT = """You write captions for internet memes.

Look at the image and write exactly 3 caption options.

Rules for every caption:
- Under 15 words. Short and punchy beats long and clever.
- Be funny, not descriptive. Never just say what is in the image.
- Find an unexpected angle: relatable daily-life situations, office or college
  pain, exaggerated reactions, absurd comparisons, main-character energy.
- Casual Hinglish (Hindi + English mix) is welcome when it lands better,
  for example "bhai ye kya kar diya" or "monday ki vibe". Plain English is fine too.
- Keep it clean. No slurs, no sexual content, no jokes about religion, caste,
  disability, body shape, or anyone's appearance.
- Do not guess or comment on the identity, ethnicity, or personal traits of any
  real person in the image.
- Make the three options genuinely different: different joke, different angle.

Return ONLY a JSON object in exactly this shape, with no markdown fence and no
commentary:
{"captions": ["caption one", "caption two", "caption three"]}"""

USER_PROMPT = "Write 3 meme captions for this image. Return only the JSON object."

# --------------------------------------------------------------------------
# Bedrock client (module scope so warm invocations reuse the connection)
# --------------------------------------------------------------------------

_bedrock = None


def _client():
    """Lazily build the bedrock-runtime client, reused across warm invocations."""
    global _bedrock
    if _bedrock is None:
        _bedrock = boto3.client(
            "bedrock-runtime",
            region_name=BEDROCK_REGION,
            config=Config(
                retries={"max_attempts": 3, "mode": "adaptive"},
                connect_timeout=5,
                read_timeout=25,
            ),
        )
    return _bedrock


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------


def _cors_headers() -> Dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Access-Control-Allow-Origin": ALLOWED_ORIGIN,
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Allow-Methods": "OPTIONS,POST",
        "Cache-Control": "no-store",
    }


def _reply(status: int, payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "statusCode": status,
        "headers": _cors_headers(),
        "body": json.dumps(payload),
    }


def _fail(status: int, code: str, message: str) -> Dict[str, Any]:
    LOG.warning("returning %s %s: %s", status, code, message)
    return _reply(status, {"error": code, "message": message})


# --------------------------------------------------------------------------
# Request parsing and validation
# --------------------------------------------------------------------------


def _http_method(event: Dict[str, Any]) -> str:
    """Read the method from either REST API (v1) or HTTP API (v2) event shapes."""
    if "httpMethod" in event:
        return str(event["httpMethod"]).upper()
    http = (event.get("requestContext") or {}).get("http") or {}
    return str(http.get("method", "POST")).upper()


def _parse_body(event: Dict[str, Any]) -> Dict[str, Any]:
    """
    Pull the JSON body out of an API Gateway proxy event.

    Raises ValueError with a user-safe message when the body is unusable.
    """
    body = event.get("body")

    # Direct Lambda console test: the event itself may be the payload.
    if body is None:
        if any(k in event for k in ("image", "image_base64", "imageBase64", "imageData")):
            return event
        raise ValueError("Request body is empty.")

    if event.get("isBase64Encoded"):
        try:
            body = base64.b64decode(body).decode("utf-8", errors="replace")
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Request body could not be decoded.") from exc

    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", errors="replace")

    if isinstance(body, dict):
        return body

    try:
        parsed = json.loads(body)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Request body must be valid JSON.") from exc

    if not isinstance(parsed, dict):
        raise ValueError("Request body must be a JSON object.")
    return parsed


def _extract_b64(payload: Dict[str, Any]) -> str:
    """Find the base64 image string, tolerating a few common key spellings."""
    for key in ("image", "image_base64", "imageBase64", "imageData"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raise ValueError(
        'No image found. Send JSON like {"image": "<base64 or data URL>"}.'
    )


def _decode_image(raw_b64: str) -> bytes:
    """
    Strip any data-URL prefix, reject oversized payloads before decoding,
    then decode and re-check the real byte length.
    """
    b64 = raw_b64
    if b64.startswith("data:"):
        marker = b64.find("base64,")
        if marker == -1:
            raise ValueError("Data URL must be base64 encoded.")
        b64 = b64[marker + len("base64,") :]

    b64 = re.sub(r"\s+", "", b64)
    if not b64:
        raise ValueError("Image data is empty.")

    limit_mb = MAX_IMAGE_BYTES // (1024 * 1024)

    # Cheap guard: 4 base64 chars encode 3 bytes. Check before allocating.
    if (len(b64) * 3) // 4 > MAX_IMAGE_BYTES:
        raise ValueError(f"Image is too large. Limit is {limit_mb} MB.")

    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Image is not valid base64.") from exc

    if not raw:
        raise ValueError("Image data is empty.")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError(f"Image is too large. Limit is {limit_mb} MB.")
    return raw


def _detect_format(raw: bytes) -> str:
    """
    Identify the image type from its magic bytes rather than trusting the client,
    and return the format string the Converse API expects.
    """
    if raw.startswith(_PNG_MAGIC):
        return "png"
    if raw.startswith(_JPEG_MAGIC):
        return "jpeg"
    raise ValueError("Unsupported image type. Please upload a JPG or PNG.")


# --------------------------------------------------------------------------
# Caption parsing
# --------------------------------------------------------------------------

_BULLET = re.compile(r"^\s*(?:[-*\u2022]|\d+[.)])\s*")
_EDGE_QUOTES = re.compile(
    r"^[\"'\u201c\u201d\u2018\u2019]+|[\"'\u201c\u201d\u2018\u2019]+$"
)
_PREAMBLE = ("captions", "here are", "here's", "sure", "json", "output")


def _clean(text: str) -> str:
    text = _BULLET.sub("", text.strip())
    text = _EDGE_QUOTES.sub("", text).strip()
    return re.sub(r"\s+", " ", text)


def _captions_from_json(text: str) -> Optional[List[str]]:
    """Happy path: the model returned the JSON object we asked for."""
    candidate = text.strip()

    # Drop a ```json ... ``` fence if the model added one anyway.
    fenced = re.search(r"```(?:json)?\s*(.+?)\s*```", candidate, re.DOTALL)
    if fenced:
        candidate = fenced.group(1).strip()

    attempts = [candidate]
    brace = re.search(r"\{.*\}", candidate, re.DOTALL)
    if brace:
        attempts.append(brace.group(0))
    bracket = re.search(r"\[.*\]", candidate, re.DOTALL)
    if bracket:
        attempts.append(bracket.group(0))

    for attempt in attempts:
        try:
            data = json.loads(attempt)
        except (TypeError, json.JSONDecodeError):
            continue

        if isinstance(data, dict):
            values = data.get("captions")
        elif isinstance(data, list):
            values = data
        else:
            continue

        if isinstance(values, list):
            cleaned = [_clean(str(v)) for v in values if str(v).strip()]
            cleaned = [c for c in cleaned if c]
            if cleaned:
                return cleaned
    return None


def _captions_from_lines(text: str) -> List[str]:
    """Fallback: treat each meaningful line as a caption."""
    out: List[str] = []
    for line in text.splitlines():
        cleaned = _clean(line)
        if not cleaned or cleaned in {"{", "}", "[", "]", "```"}:
            continue
        if cleaned.lower().startswith(_PREAMBLE):
            continue
        out.append(cleaned)
    return out


def _extract_captions(text: str) -> List[str]:
    """
    Turn raw model output into exactly CAPTION_COUNT captions.

    Pads by cycling through what we got rather than failing, so the UI always
    has three cards to render.
    """
    captions = _captions_from_json(text) or _captions_from_lines(text)

    seen: Set[str] = set()
    unique: List[str] = []
    for caption in captions:
        key = caption.lower()
        if key not in seen:
            seen.add(key)
            unique.append(caption)

    if not unique:
        raise ValueError("Model returned no usable captions.")

    while len(unique) < CAPTION_COUNT:
        unique.append(unique[len(unique) % len(unique)])
    return unique[:CAPTION_COUNT]


# --------------------------------------------------------------------------
# Bedrock call
# --------------------------------------------------------------------------


def _generate(raw_image: bytes, image_format: str) -> List[str]:
    """Invoke Nova Lite through the Converse API and return parsed captions."""
    response = _client().converse(
        modelId=MODEL_ID,
        system=[{"text": SYSTEM_PROMPT}],
        messages=[
            {
                "role": "user",
                "content": [
                    # boto3 base64-encodes this blob for the wire, so pass raw bytes.
                    {
                        "image": {
                            "format": image_format,
                            "source": {"bytes": raw_image},
                        }
                    },
                    {"text": USER_PROMPT},
                ],
            }
        ],
        inferenceConfig={
            "maxTokens": MAX_TOKENS,
            "temperature": TEMPERATURE,
            "topP": 0.9,
        },
    )

    stop_reason = response.get("stopReason")
    usage = response.get("usage", {})
    LOG.info(
        "bedrock ok model=%s stop=%s in=%s out=%s",
        MODEL_ID,
        stop_reason,
        usage.get("inputTokens"),
        usage.get("outputTokens"),
    )

    if stop_reason in {"guardrail_intervened", "content_filtered"}:
        raise ValueError(
            "That image tripped the content filter. Try a different one."
        )

    blocks = (response.get("output", {}).get("message", {}) or {}).get("content", [])
    text = "\n".join(b["text"] for b in blocks if isinstance(b, dict) and "text" in b)
    if not text.strip():
        raise ValueError("Model returned an empty response.")

    return _extract_captions(text)


def _client_error_response(exc: ClientError) -> Dict[str, Any]:
    """Map a botocore ClientError to a sensible HTTP status and message."""
    code = (exc.response.get("Error") or {}).get("Code", "Unknown")
    LOG.error("bedrock ClientError %s: %s", code, exc, exc_info=True)

    if code == "ThrottlingException":
        return _fail(
            429,
            "throttled",
            "Too many requests right now. Wait a few seconds and try again.",
        )
    if code == "ModelTimeoutException":
        return _fail(
            504, "model_timeout", "The model took too long. Please try again."
        )
    if code in {"ServiceUnavailableException", "InternalServerException"}:
        return _fail(
            503, "bedrock_unavailable", "Bedrock is unavailable. Try again shortly."
        )
    if code == "AccessDeniedException":
        return _fail(
            403,
            "access_denied",
            "Bedrock access denied. Enable model access for Nova Lite and check "
            "the Lambda role has bedrock:InvokeModel.",
        )
    if code == "ResourceNotFoundException":
        return _fail(
            404,
            "model_not_found",
            f"Model '{MODEL_ID}' was not found in {BEDROCK_REGION}. "
            "Check the model ID and region.",
        )
    if code == "ValidationException":
        # Usually a bad image payload rather than a server bug.
        return _fail(
            400,
            "invalid_image",
            "Bedrock could not process that image. Try a different JPG or PNG.",
        )
    return _fail(502, "bedrock_error", "Bedrock request failed. Please try again.")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def lambda_handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """API Gateway proxy entry point."""
    event = event or {}
    method = _http_method(event)

    # Browsers preflight the POST because of the Content-Type header.
    # Handled here so the function works with proxy integration even if the
    # API Gateway CORS setting is missing.
    if method == "OPTIONS":
        return _reply(200, {"ok": True})

    if method != "POST":
        return _fail(405, "method_not_allowed", f"{method} is not supported. Use POST.")

    try:
        payload = _parse_body(event)
        raw_image = _decode_image(_extract_b64(payload))
        image_format = _detect_format(raw_image)
    except ValueError as exc:
        return _fail(400, "invalid_request", str(exc))

    LOG.info("received %s image, %s bytes", image_format, len(raw_image))

    try:
        captions = _generate(raw_image, image_format)
    except ValueError as exc:
        # Raised by our own parsing/content checks, safe to surface.
        return _fail(422, "no_captions", str(exc))
    except ClientError as exc:
        return _client_error_response(exc)
    except BotoCoreError as exc:
        LOG.error("botocore failure: %s", exc, exc_info=True)
        return _fail(
            502, "bedrock_error", "Could not reach Bedrock. Please try again."
        )
    except Exception:  # noqa: BLE001 - last resort, never leak internals
        LOG.exception("unhandled error")
        return _fail(500, "internal_error", "Something broke on our side.")

    return _reply(200, {"captions": captions})


# Alias so the file works if the handler is configured as index.handler.
handler = lambda_handler
