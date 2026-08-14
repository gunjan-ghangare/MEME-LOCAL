"""
Tests for the Meme Caption Generator Lambda handler.

The Bedrock call is mocked throughout, so these run offline with no AWS
credentials. That is deliberate: CI should not need an AWS account, and these
tests cover the parts that actually break in practice (input validation, model
output parsing, error mapping, CORS headers).

    pip install -r requirements-dev.txt
    pytest backend/ -v
"""

from __future__ import annotations

import base64
import importlib
import json
import os
import struct
import zlib
from typing import Any, Dict
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

os.environ.setdefault("ALLOWED_ORIGIN", "*")

import lambda_function as lf  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def make_png(width: int = 4, height: int = 4) -> bytes:
    """A genuinely valid RGB PNG, built without Pillow."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return (
            struct.pack(">I", len(data))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = b"".join(b"\x00" + b"\xff\x5a\xa0" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


PNG = make_png()
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9"
PNG_B64 = base64.b64encode(PNG).decode()


def event(body: Any, method: str = "POST", is_b64: bool = False) -> Dict[str, Any]:
    return {"httpMethod": method, "body": body, "isBase64Encoded": is_b64}


def post(payload: Dict[str, Any]) -> Dict[str, Any]:
    return event(json.dumps(payload))


def bedrock_ok(text: str) -> Dict[str, Any]:
    return {
        "output": {"message": {"content": [{"text": text}]}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 1200, "outputTokens": 40},
    }


@pytest.fixture
def bedrock():
    """Patch the Bedrock client; yields the mock so tests can set behaviour."""
    with patch.object(lf, "_client") as mock:
        mock.return_value.converse.return_value = bedrock_ok(
            '{"captions": ["one", "two", "three"]}'
        )
        yield mock.return_value.converse


def body_of(response: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(response["body"])


# ---------------------------------------------------------------------------
# Image format detection
# ---------------------------------------------------------------------------


def test_detects_png():
    assert lf._detect_format(PNG) == "png"


def test_detects_jpeg_and_normalises_spelling():
    # Converse wants "jpeg", never "jpg".
    assert lf._detect_format(JPEG) == "jpeg"


@pytest.mark.parametrize(
    "data",
    [
        b"GIF89a" + b"\x00" * 16,
        b"RIFF\x00\x00\x00\x00WEBP",
        b"BM" + b"\x00" * 16,
        b"%PDF-1.4",
        b"not an image at all",
    ],
)
def test_rejects_unsupported_formats(data):
    with pytest.raises(ValueError, match="JPG or PNG"):
        lf._detect_format(data)


def test_format_comes_from_bytes_not_client_claim():
    """A client claiming PNG while sending a GIF must still be rejected."""
    payload = {"image": "data:image/png;base64," + base64.b64encode(b"GIF89a" + b"\x00" * 16).decode()}
    result = lf.lambda_handler(post(payload), None)
    assert result["statusCode"] == 400
    assert body_of(result)["error"] == "invalid_request"


# ---------------------------------------------------------------------------
# Base64 decoding
# ---------------------------------------------------------------------------


def test_decodes_plain_base64():
    assert lf._decode_image(PNG_B64) == PNG


def test_decodes_data_url():
    assert lf._decode_image(f"data:image/png;base64,{PNG_B64}") == PNG


def test_decodes_base64_containing_whitespace():
    wrapped = PNG_B64[:10] + "\n  " + PNG_B64[10:]
    assert lf._decode_image(wrapped) == PNG


def test_rejects_data_url_without_base64_marker():
    with pytest.raises(ValueError, match="base64"):
        lf._decode_image("data:image/png,notbase64")


def test_rejects_invalid_base64():
    with pytest.raises(ValueError, match="valid base64"):
        lf._decode_image("!!! definitely not base64 !!!")


def test_rejects_empty_image():
    with pytest.raises(ValueError, match="empty"):
        lf._decode_image("")


def test_rejects_oversized_image_before_decoding():
    """The length guard should fire without allocating the full payload."""
    oversized = base64.b64encode(b"\x00" * (lf.MAX_IMAGE_BYTES + 1024)).decode()
    with pytest.raises(ValueError, match="too large"):
        lf._decode_image(oversized)


# ---------------------------------------------------------------------------
# Request body parsing
# ---------------------------------------------------------------------------


def test_parses_json_string_body():
    assert lf._parse_body(event('{"image":"x"}')) == {"image": "x"}


def test_parses_base64_encoded_body():
    encoded = base64.b64encode(b'{"image":"x"}').decode()
    assert lf._parse_body(event(encoded, is_b64=True)) == {"image": "x"}


def test_parses_direct_invoke_event():
    """aws lambda invoke --payload sends the event with no `body` wrapper."""
    assert lf._parse_body({"image": "x"}) == {"image": "x"}


@pytest.mark.parametrize(
    "bad", [event(None), event("not json"), event("[1,2,3]"), event('"a string"')]
)
def test_rejects_unusable_bodies(bad):
    with pytest.raises(ValueError):
        lf._parse_body(bad)


@pytest.mark.parametrize(
    "key", ["image", "image_base64", "imageBase64", "imageData"]
)
def test_accepts_all_image_key_spellings(key):
    assert lf._extract_b64({key: "abc"}) == "abc"


def test_rejects_missing_image_key():
    with pytest.raises(ValueError, match="No image found"):
        lf._extract_b64({"unrelated": "value"})


# ---------------------------------------------------------------------------
# HTTP method routing
# ---------------------------------------------------------------------------


def test_options_preflight_returns_cors():
    result = lf.lambda_handler(event(None, method="OPTIONS"), None)
    assert result["statusCode"] == 200
    assert result["headers"]["Access-Control-Allow-Methods"] == "OPTIONS,POST"
    assert "Access-Control-Allow-Headers" in result["headers"]


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "PATCH"])
def test_rejects_non_post_methods(method):
    result = lf.lambda_handler(event(None, method=method), None)
    assert result["statusCode"] == 405
    assert body_of(result)["error"] == "method_not_allowed"


def test_reads_http_api_v2_event_shape():
    """HTTP API (payload v2) nests the method under requestContext.http."""
    v2 = {"requestContext": {"http": {"method": "OPTIONS"}}, "body": None}
    assert lf.lambda_handler(v2, None)["statusCode"] == 200


# ---------------------------------------------------------------------------
# Caption extraction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        '{"captions": ["a", "b", "c"]}',
        '```json\n{"captions": ["a", "b", "c"]}\n```',
        '```\n{"captions": ["a", "b", "c"]}\n```',
        'Sure! Here you go: {"captions": ["a", "b", "c"]}',
        '["a", "b", "c"]',
    ],
)
def test_extracts_captions_from_json_variants(raw):
    assert lf._extract_captions(raw) == ["a", "b", "c"]


@pytest.mark.parametrize(
    "raw",
    [
        "1. a\n2. b\n3. c",
        "- a\n- b\n- c",
        "* a\n* b\n* c",
        '1) "a"\n2) "b"\n3) "c"',
        "a\nb\nc",
    ],
)
def test_extracts_captions_from_plain_text(raw):
    assert lf._extract_captions(raw) == ["a", "b", "c"]


def test_strips_conversational_preamble_lines():
    raw = "Here are 3 captions:\n1. a\n2. b\n3. c"
    assert lf._extract_captions(raw) == ["a", "b", "c"]


def test_always_returns_exactly_three():
    assert len(lf._extract_captions('{"captions": ["only one"]}')) == 3
    assert len(lf._extract_captions('{"captions": ["a","b","c","d","e"]}')) == 3


def test_deduplicates_repeated_captions():
    result = lf._extract_captions('{"captions": ["same", "SAME", "different"]}')
    assert result[:2] == ["same", "different"]
    assert len(result) == 3


def test_rejects_output_with_no_captions():
    with pytest.raises(ValueError, match="no usable captions"):
        lf._extract_captions("   \n  \n ")


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_successful_request(bedrock):
    result = lf.lambda_handler(post({"image": PNG_B64}), None)
    assert result["statusCode"] == 200
    assert body_of(result) == {"captions": ["one", "two", "three"]}


def test_success_includes_cors_and_json_headers(bedrock):
    headers = lf.lambda_handler(post({"image": PNG_B64}), None)["headers"]
    assert headers["Access-Control-Allow-Origin"] == "*"
    assert headers["Content-Type"] == "application/json"


def test_sends_correct_bedrock_request(bedrock):
    lf.lambda_handler(post({"image": PNG_B64}), None)
    kwargs = bedrock.call_args.kwargs

    assert kwargs["modelId"] == "amazon.nova-lite-v1:0"
    assert isinstance(kwargs["system"], list)

    # maxTokens must be explicit; leaving it unset over-reserves TPM quota.
    assert kwargs["inferenceConfig"]["maxTokens"] == lf.MAX_TOKENS

    content = kwargs["messages"][0]["content"]
    image_block = next(c["image"] for c in content if "image" in c)
    assert image_block["format"] == "png"

    # boto3 base64-encodes blobs itself, so the handler must pass raw bytes.
    assert image_block["source"]["bytes"] == PNG
    assert any("text" in c for c in content)


def test_accepts_data_url_end_to_end(bedrock):
    payload = {"image": f"data:image/png;base64,{PNG_B64}"}
    assert lf.lambda_handler(post(payload), None)["statusCode"] == 200


# ---------------------------------------------------------------------------
# Bedrock error mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "aws_code,status,error_code",
    [
        ("ThrottlingException", 429, "throttled"),
        ("AccessDeniedException", 403, "access_denied"),
        ("ResourceNotFoundException", 404, "model_not_found"),
        ("ValidationException", 400, "invalid_image"),
        ("ModelTimeoutException", 504, "model_timeout"),
        ("ServiceUnavailableException", 503, "bedrock_unavailable"),
        ("InternalServerException", 503, "bedrock_unavailable"),
        ("SomeFutureException", 502, "bedrock_error"),
    ],
)
def test_maps_bedrock_errors(bedrock, aws_code, status, error_code):
    bedrock.side_effect = ClientError(
        {"Error": {"Code": aws_code, "Message": "simulated"}}, "Converse"
    )
    result = lf.lambda_handler(post({"image": PNG_B64}), None)
    assert result["statusCode"] == status
    assert body_of(result)["error"] == error_code


@pytest.mark.parametrize(
    "aws_code", ["ThrottlingException", "AccessDeniedException", "ValidationException"]
)
def test_errors_still_carry_cors_headers(bedrock, aws_code):
    """
    Without CORS headers on the error path the browser reports a generic CORS
    failure instead of the real message, which makes debugging miserable.
    """
    bedrock.side_effect = ClientError(
        {"Error": {"Code": aws_code, "Message": "simulated"}}, "Converse"
    )
    result = lf.lambda_handler(post({"image": PNG_B64}), None)
    assert "Access-Control-Allow-Origin" in result["headers"]


def test_access_denied_message_is_actionable(bedrock):
    bedrock.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "x"}}, "Converse"
    )
    message = body_of(lf.lambda_handler(post({"image": PNG_B64}), None))["message"]
    assert "model access" in message.lower()


def test_handles_network_failure(bedrock):
    bedrock.side_effect = EndpointConnectionError(endpoint_url="https://bedrock")
    result = lf.lambda_handler(post({"image": PNG_B64}), None)
    assert result["statusCode"] == 502
    assert body_of(result)["error"] == "bedrock_error"


def test_unexpected_exception_does_not_leak_internals(bedrock):
    bedrock.side_effect = RuntimeError("secret internal detail")
    result = lf.lambda_handler(post({"image": PNG_B64}), None)
    assert result["statusCode"] == 500
    assert "secret internal detail" not in result["body"]


# ---------------------------------------------------------------------------
# Model response edge cases
# ---------------------------------------------------------------------------


def test_guardrail_intervention_returns_422(bedrock):
    bedrock.return_value = {
        "output": {"message": {"content": [{"text": "blocked"}]}},
        "stopReason": "guardrail_intervened",
        "usage": {},
    }
    result = lf.lambda_handler(post({"image": PNG_B64}), None)
    assert result["statusCode"] == 422
    assert body_of(result)["error"] == "no_captions"


def test_content_filtered_returns_422(bedrock):
    bedrock.return_value = {
        "output": {"message": {"content": [{"text": "x"}]}},
        "stopReason": "content_filtered",
        "usage": {},
    }
    assert lf.lambda_handler(post({"image": PNG_B64}), None)["statusCode"] == 422


def test_empty_model_output_returns_422(bedrock):
    bedrock.return_value = bedrock_ok("")
    assert lf.lambda_handler(post({"image": PNG_B64}), None)["statusCode"] == 422


def test_recovers_from_unstructured_model_output(bedrock):
    """The model ignoring the JSON instruction should not break the response."""
    bedrock.return_value = bedrock_ok("1. first joke\n2. second joke\n3. third joke")
    result = lf.lambda_handler(post({"image": PNG_B64}), None)
    assert result["statusCode"] == 200
    assert body_of(result)["captions"] == ["first joke", "second joke", "third joke"]


# ---------------------------------------------------------------------------
# Bad requests
# ---------------------------------------------------------------------------


def test_missing_image_returns_400():
    result = lf.lambda_handler(post({"wrong": "key"}), None)
    assert result["statusCode"] == 400
    assert body_of(result)["error"] == "invalid_request"


def test_malformed_json_returns_400():
    result = lf.lambda_handler(event("{not json"), None)
    assert result["statusCode"] == 400


def test_oversized_image_returns_400():
    oversized = base64.b64encode(b"\x00" * (lf.MAX_IMAGE_BYTES + 2048)).decode()
    result = lf.lambda_handler(post({"image": oversized}), None)
    assert result["statusCode"] == 400
    assert "too large" in body_of(result)["message"].lower()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_allowed_origin_env_var_is_respected():
    """CORS must be lockable to a single origin, e.g. a GitHub Pages site."""
    origin = "https://example.github.io"
    with patch.dict(os.environ, {"ALLOWED_ORIGIN": origin}):
        reloaded = importlib.reload(lf)
        try:
            result = reloaded.lambda_handler({"httpMethod": "OPTIONS"}, None)
            assert result["headers"]["Access-Control-Allow-Origin"] == origin
        finally:
            importlib.reload(lf)  # restore for other tests


def test_max_tokens_is_bounded():
    """A runaway default here quietly eats TPM quota and causes throttling."""
    assert 0 < lf.MAX_TOKENS <= 2000


def test_image_limit_leaves_room_for_base64_inflation():
    """
    Lambda's sync payload ceiling is 6 MB and base64 adds ~33%. The cap must
    not be set so high that valid uploads die at the gateway instead of here.
    """
    assert lf.MAX_IMAGE_BYTES <= 6 * 1024 * 1024
