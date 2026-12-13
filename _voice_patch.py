"""
🩹 Local patches for strands' OpenAIRealtimeModel (written against strands-agents 1.59).

Import this module BEFORE building the voice agent (voice_agent.py does, at module level).
Each patch checks the private method it wraps and, if a strands release lacks it, logs and
leaves the method alone instead of crashing.

1. Images in tool results. rover_see / rover_screenshot (and rover_move with wait=True) return
   inline images. The Realtime API accepts only text/json in a `function_call_output`, and
   strands raises on anything else. The images go in first as silent user `input_image` items
   (no response requested); then the text/json part goes through strands' own
   `_send_input_item`, which does the pending-tool bookkeeping and asks for the reply only
   when its gate allows (not while the owner is mid-sentence, not over another response).

2. Reconnects. strands restarts the session on a schedule (~45 min) and replays the
   conversation; its replay raises on the same image blocks, which ended the voice session
   about 45 minutes into any session where Scout had looked. Image blocks in replayed tool
   results become a short text note.

3. Tool-call JSON. strands parses tool arguments from `response.output_item.done` with a bare
   json.loads; one malformed call raised inside receive() and ended the session. The
   arguments are repaired (json_repair) or, failing that, replaced with {} so the tool runs
   and returns an error the model can read.

4. Barge-in helpers for the rover audio streams. The model writes a reply much faster than it
   is spoken, so by the time the owner talks over Scout the reply is usually complete on the
   server, and the server's own turn detection has nothing left to cancel; only the client can
   stop the audio. `cancel_response(model)` stops a reply that is still being written, and
   `truncate_reply(model, response_id, ms)` cuts the reply in the conversation down to what the
   owner actually heard, so Scout does not believe it said the rest (over a WebSocket the client
   has to do this; the server cannot know what was played).

5. `add_context(model, text)`: a system note in the conversation that asks for no reply, used to
   give the voice session what was said on the other channels (memory.py).
"""
from __future__ import annotations

import base64
import copy
import json
import logging

from tools import _bidi_compat as _bidi

logger = logging.getLogger(__name__)

_Model = _bidi.model_class("openai")


def _has(*names: str) -> bool:
    missing = [n for n in names if not hasattr(_Model, n)]
    if missing:
        logger.warning("voice patch skipped: %s lacks %s (strands %s)", _Model.__name__, missing, _bidi.BIDI_PACKAGE)
    return not missing


def _split_tool_result(tool_result) -> tuple[str, list, list]:
    """(tool_use_id, text/json blocks, image blocks) for a ToolResultBlock or a dict."""
    if isinstance(tool_result, dict):
        tool_use_id = tool_result.get("toolUseId")
        content = tool_result.get("content", []) or []
    else:
        tool_use_id = tool_result.tool_use_id
        content = tool_result.content or []
    text_blocks: list = []
    image_blocks: list = []
    for block in content:
        if "image" in block:
            image_blocks.append(block)
        elif "text" in block or "json" in block:
            text_blocks.append(block)
        else:
            logger.debug("dropping unsupported tool-result block: %s", list(block.keys()))
    return tool_use_id, text_blocks, image_blocks


def _image_item(block: dict) -> dict:
    """The conversation item for one image block (OpenAI input_image wire format)."""
    img = block["image"]
    fmt = img.get("format", "jpeg")
    raw = img["source"]["bytes"]
    part = {"type": "input_image", "image_url": f"data:image/{fmt};base64," + base64.b64encode(raw).decode("ascii")}
    return {"type": "message", "role": "user", "content": [part]}


# ── 1. images in tool results ─────────────────────────────────────────────
async def _patched_send_tool_result(self, tool_result) -> None:
    tool_use_id, text_blocks, image_blocks = _split_tool_result(tool_result)
    for block in image_blocks:                     # silent: no response.create for these
        await self._send_event({"type": "conversation.item.create", "item": _image_item(block)})
    output = json.dumps(text_blocks or [{"text": f"[{len(image_blocks)} image(s) returned above]"}])
    await self._send_input_item({"type": "function_call_output", "call_id": tool_use_id, "output": output})


if _has("_send_tool_result", "_send_event", "_send_input_item"):
    _Model._send_tool_result = _patched_send_tool_result


# ── 2. reconnect replay without images ────────────────────────────────────
def _strip_tool_images(messages):
    out = copy.deepcopy(messages)
    for msg in out or []:
        for block in msg.get("content", []) or []:
            tr = block.get("toolResult") if isinstance(block, dict) else None
            if not tr:
                continue
            kept, dropped = [], 0
            for b in tr.get("content", []) or []:
                if "text" in b or "json" in b:
                    kept.append(b)
                else:
                    dropped += 1
            if dropped:
                kept.append({"text": f"[{dropped} image(s) from before the reconnect omitted]"})
                tr["content"] = kept
    return out


if _has("_add_conversation_history"):
    _orig_history = _Model._add_conversation_history

    async def _patched_add_conversation_history(self, messages, *args, **kwargs):
        return await _orig_history(self, _strip_tool_images(messages), *args, **kwargs)

    _Model._add_conversation_history = _patched_add_conversation_history


# ── 3. tool-call JSON ─────────────────────────────────────────────────────
try:
    from json_repair import repair_json as _repair_json
except Exception:  # pragma: no cover
    _repair_json = None


def _valid_arguments(raw, call_id=None) -> str:
    """`raw` if it is valid JSON, else a repaired version, else '{}'."""
    if not isinstance(raw, str) or not raw.strip():
        return "{}"
    try:
        json.loads(raw)
        return raw
    except json.JSONDecodeError as e:
        if _repair_json is not None:
            try:
                fixed = _repair_json(raw)
                json.loads(fixed)
                logger.warning("call_id=<%s> | repaired malformed tool-call JSON (%s)", call_id, e)
                return fixed
            except Exception:
                pass
        logger.error("call_id=<%s> | unrepairable tool-call JSON (%s); calling with {} — raw=%r", call_id, e, raw[:300])
        return "{}"


if _has("_convert_openai_event"):
    _orig_convert = _Model._convert_openai_event

    def _patched_convert_openai_event(self, openai_event, *args, **kwargs):
        kind = openai_event.get("type")
        if kind == "response.output_item.done":
            item = openai_event.get("item") or {}
            if item.get("type") == "function_call":
                item["arguments"] = _valid_arguments(item.get("arguments"), item.get("call_id"))
        elif kind == "response.output_audio.delta":
            _remember_audio_item(self, openai_event)
        return _orig_convert(self, openai_event, *args, **kwargs)

    _Model._convert_openai_event = _patched_convert_openai_event


# ── 4. barge-in helpers ───────────────────────────────────────────────────
def _remember_audio_item(model, openai_event: dict) -> None:
    """Note which conversation item carries each reply's audio (for truncate_reply)."""
    items = model.__dict__.setdefault("_scout_audio_items", {})
    rid = openai_event.get("response_id")
    if rid and rid not in items and openai_event.get("item_id"):
        items[rid] = (openai_event["item_id"], int(openai_event.get("content_index") or 0))
        while len(items) > 16:
            items.pop(next(iter(items)))


async def truncate_reply(model, response_id, audio_end_ms: int) -> bool:
    """Cut reply `response_id` in the conversation down to its first `audio_end_ms` of audio."""
    item = (getattr(model, "_scout_audio_items", None) or {}).get(response_id)
    if not item or not hasattr(model, "_send_event"):
        return False
    try:
        await model._send_event({"type": "conversation.item.truncate", "item_id": item[0],
                                 "content_index": item[1], "audio_end_ms": max(0, int(audio_end_ms))})
        return True
    except Exception as e:
        logger.warning("conversation.item.truncate failed: %s", e)
        return False


async def add_context(model, text: str) -> bool:
    """Add `text` to the conversation as a system note, without asking for a reply."""
    if not text or not hasattr(model, "_send_event") or getattr(model, "_websocket", None) is None:
        return False
    try:
        await model._send_event({"type": "conversation.item.create", "item": {
            "type": "message", "role": "system", "content": [{"type": "input_text", "text": text}]}})
        return True
    except Exception as e:
        logger.warning("context note failed: %s", e)
        return False


async def cancel_response(model) -> bool:
    """Stop the reply Scout is giving, on the server, now. True if a cancel was sent."""
    state = getattr(model, "_session_state", None)
    if state is None or not getattr(state, "active_responses", None) or not hasattr(model, "_send_event"):
        return False
    try:
        await model._send_event({"type": "response.cancel"})
        return True
    except Exception as e:
        logger.warning("response.cancel failed: %s", e)
        return False
