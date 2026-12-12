"""Text-model selection for the scout text personas (main/dashboard, telegram, thinker).

SCOUT_MODEL_PROVIDER picks the backend:
    bedrock (default)  Strands' default BedrockModel: AWS credential chain or
                       AWS_BEARER_TOKEN_BEDROCK. Same behaviour as before this module.
    openai             OpenAI: OPENAI_API_KEY, model OPENAI_MODEL_ID.

With openai, OPENAI_API picks the endpoint:
    responses (default)  /v1/responses. Needed for gpt-6.x and other reasoning models,
                         which refuse function tools on Chat Completions unless reasoning is off.
    chat                 /v1/chat/completions.
OPENAI_REASONING_EFFORT (e.g. low|medium|high) and OPENAI_MAX_OUTPUT_TOKENS are passed
through when set, in the shape each endpoint expects.

The voice persona is separate: it uses VOICE_PROVIDER / VOICE_MODEL (realtime).
Everything is read at call time, so a cockpit config change applies on the next agent build.
"""
from __future__ import annotations

import os
from typing import Any, Optional

DEFAULT_OPENAI_MODEL = "gpt-6.2-sol"


def provider() -> str:
    return (os.getenv("SCOUT_MODEL_PROVIDER") or "bedrock").strip().lower()


def openai_api() -> str:
    return (os.getenv("OPENAI_API") or "responses").strip().lower()


def model_id_env() -> str:
    """The env var that holds the active provider's model id."""
    return "OPENAI_MODEL_ID" if provider() == "openai" else "STRANDS_MODEL_ID"


def model_id() -> str:
    """The model id the active provider uses ("" = the provider's default)."""
    if provider() == "openai":
        return os.getenv("OPENAI_MODEL_ID") or DEFAULT_OPENAI_MODEL
    return os.getenv("STRANDS_MODEL_ID", "")


def build_model() -> Optional[Any]:
    """The model for Agent(model=...). None leaves Strands on its default (Bedrock)."""
    p = provider()
    if p == "bedrock":
        return None
    if p != "openai":
        raise ValueError(f"unknown SCOUT_MODEL_PROVIDER={p!r} (use bedrock or openai)")

    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("SCOUT_MODEL_PROVIDER=openai but OPENAI_API_KEY is not set")
    effort = os.getenv("OPENAI_REASONING_EFFORT")
    max_out = os.getenv("OPENAI_MAX_OUTPUT_TOKENS")
    params: dict[str, Any] = {}
    api = openai_api()

    if api == "responses":
        from strands.models.openai_responses import OpenAIResponsesModel as cls

        if effort:
            params["reasoning"] = {"effort": effort}
        if max_out:
            params["max_output_tokens"] = int(max_out)
    elif api == "chat":
        from strands.models.openai import OpenAIModel as cls

        if effort:
            params["reasoning_effort"] = effort
        if max_out:
            params["max_completion_tokens"] = int(max_out)
    else:
        raise ValueError(f"unknown OPENAI_API={api!r} (use responses or chat)")

    config: dict[str, Any] = {"model_id": model_id()}
    if params:
        config["params"] = params
    return cls(client_args={"api_key": api_key}, **config)
