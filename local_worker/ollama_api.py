"""Loopback-only Ollama transport and local model selection."""
import http.client
import json
import re
import time

from .inference import (DEFAULT_CONFIG, DEFAULT_MODE, IncompleteReply, incomplete, local_model_name,
                       metrics, parse_tool_call)

HOST = "127.0.0.1"
PORT = 11434
PREFERRED = DEFAULT_CONFIG["profiles"]["fast"]["model"]
MODES = DEFAULT_CONFIG["profiles"]
API_MAX = 1024 * 1024


class HTTPError(RuntimeError):
    def __init__(self, status, path):
        super().__init__(f"Ollama returned HTTP {status} for {path}")
        self.status = status


def call(path, body=None, timeout=180):
    conn = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
    try:
        conn.request("GET" if body is None else "POST", path,
                     body=None if body is None else json.dumps(body),
                     headers={"Content-Type": "application/json"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise HTTPError(response.status, path)
            data = response.read(API_MAX + 1)
        if len(data) > API_MAX:
            raise IncompleteReply("Ollama response exceeds the local byte limit")
        try:
            result = json.loads(data)
        except (ValueError, UnicodeError) as exc:
            raise IncompleteReply("Ollama returned incomplete or invalid JSON") from exc
        if not isinstance(result, dict):
            raise RuntimeError("Unexpected Ollama response")
        return result
    except http.client.IncompleteRead as exc:
        raise IncompleteReply("Ollama response ended before it was complete") from exc
    finally:
        conn.close()


def local_name(item):
    name = item.get("name") or item.get("model")
    if (not local_model_name(name)
            or item.get("remote_host") or item.get("remote_model")
            or item.get("size", 0) <= 0):
        return None
    return name


def discover(request, profile=None):
    profile = profile or MODES[DEFAULT_MODE]
    target = profile["model"]
    tags = request("/api/tags")
    available = {name: item for item in tags.get("models", []) if (name := local_name(item))}
    name = next((name for name in available if name.casefold() == target.casefold()), None)
    if name is None:
        raise RuntimeError(f"Local Ollama did not list the configured model {target}")
    detail = request("/api/show", {"model": name})
    info = detail.get("model_info") or {}
    if (detail.get("remote_host") or detail.get("remote_model")
            or detail.get("requires") == "cloud"
            or any(info.get(k) for k in ("remote_host", "remote_model"))):
        raise RuntimeError("Configured model is marked as remote")
    contexts = [v for k, v in info.items()
                if k.endswith(".context_length") and type(v) is int and v > 0]
    model_context = min(contexts, default=None)
    capabilities = detail.get("capabilities") or []
    thinking = detail.get("thinking")
    thinking = thinking if isinstance(thinking, dict) else {}
    values = thinking.get("values")
    explicit = isinstance(values, list)
    unsupported = thinking.get("supported") is False
    support = (False if unsupported else any(value is True or isinstance(value, str) for value in values)
               if explicit else True if "thinking" in capabilities else None)
    configured_thinking = profile["think"]
    named_unavailable = isinstance(configured_thinking, str) and explicit and configured_thinking not in values
    if configured_thinking not in (None, False) and (support is False or named_unavailable):
        raise RuntimeError(f"{name} does not support the configured thinking level")
    if configured_thinking is False and support is True and explicit and not any(value is False for value in values):
        raise RuntimeError(f"{name} cannot disable thinking. Configure a supported thinking level.")
    if model_context is not None and profile["num_ctx"] > model_context:
        raise RuntimeError(f"{name} advertises {model_context} context tokens; reduce num_ctx")
    native = "tools" in capabilities
    if profile["tools"] == "native" and not native:
        raise RuntimeError(f"{name} does not advertise native tool calling")
    return {
        "name": name, "bytes": available[name]["size"],
        "quantization": (detail.get("details") or {}).get("quantization_level"),
        "native_tools": native and profile["tools"] != "json",
        "supports_native_tools": native, "supports_thinking": support,
        "thinking_values": values if explicit else None, "model_context": model_context,
        "digest": available[name].get("digest"),
    }


def chat_payload(model, messages, mode=DEFAULT_MODE, *, profile=None):
    settings = profile or MODES[mode]
    payload = {
        "model": model["name"], "messages": messages, "stream": False,
        "keep_alive": settings["keep_alive"], "options": {key: settings[key] for key in
            ("num_thread", "num_ctx", "num_predict", "temperature")},
    }
    if settings["think"] is not None and (settings["think"] is not False or model["supports_thinking"] is not False):
        payload["think"] = settings["think"]
    return payload


class OllamaBackend:
    def __init__(self, request=None):
        self.request = request or (lambda path, body=None: call(path, body, timeout=300 if path == "/api/chat" else 5))

    def describe(self, profile):
        return discover(self.request, profile)

    def version(self):
        return self.request("/api/version").get("version")

    def chat(self, profile, model, messages, tools):
        payload = chat_payload(model, messages, profile=profile)
        if model["native_tools"]:
            payload["tools"] = tools
        else:
            payload["format"] = "json"
        return self.request("/api/chat", payload)


def probe_model(mode=DEFAULT_MODE, profile=None):
    profile = profile or MODES[mode]
    model = discover(lambda path, body=None: call(path, body, timeout=5), profile)
    tool = {
        "type": "function",
        "function": {
            "name": "check_value", "description": "Check a value",
            "parameters": {"type": "object", "properties": {"value": {"type": "integer"}},
                           "required": ["value"]},
        },
    }
    messages = [{"role": "user", "content": "Call check_value with the integer 42."}]
    payload = chat_payload(model, messages, mode, profile=profile)
    if model["native_tools"]:
        payload["tools"] = [tool]
    else:
        messages[0]["content"] = "Respond in JSON with an integer field value set to 42."
        payload["format"] = "json"
    start = time.monotonic()
    answer = call("/api/chat", payload, timeout=300)
    latency = round(time.monotonic() - start, 2)
    followup_verified = False
    prompt = answer.get("message", {})
    calls = prompt.get("tool_calls") or []
    native_verified = False
    structured_verified = False
    if not incomplete(answer):
        try:
            if model["native_tools"] and len(calls) == 1:
                tool_call = parse_tool_call(calls[0])
                native_verified = (tool_call["function"]["name"] == "check_value"
                                   and tool_call["function"]["arguments"] == {"value": 42})
            elif not model["native_tools"]:
                structured_verified = json.loads(prompt.get("content", "")).get("value") == 42
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
    followup_metrics = None
    if native_verified:
        response = {"role": "tool", "tool_name": "check_value",
                    "content": '{"verified":true,"code":8421}'}
        if isinstance(tool_call.get("id"), str):
            response["tool_call_id"] = tool_call["id"]
        messages.extend([{**prompt, "tool_calls": [tool_call]}, response,
                         {"role": "user", "content": "Reply with the code the tool returned."}])
        followup_start = time.monotonic()
        followup = call("/api/chat", payload, timeout=180)
        followup_message = followup.get("message", {})
        followup_metrics = metrics(followup, time.monotonic() - followup_start,
                                   len(followup_message.get("tool_calls") or []))
        followup_verified = not incomplete(followup) and re.search(
            r"\b8421\b", followup_message.get("content", "")) is not None
    context_start = time.monotonic()
    filler = " blue square" * ((profile["num_ctx"] - 1024) // 2)
    context_messages = [{"role": "user", "content":
                         f"Remember code QUARTZ8421. Filler:{filler}\n"
                         "Return only the code from the beginning of this message."}]
    context_payload = chat_payload(model, context_messages, mode, profile=profile)
    context_payload["options"]["num_predict"] = min(profile["num_predict"], 48 if mode == DEFAULT_MODE else 1024)
    context_reply = call("/api/chat", context_payload, timeout=300)
    warm = call("/api/ps", timeout=5)
    loaded = next((p for p in warm.get("models", [])
                   if (p.get("name") or p.get("model")) == model["name"]), {})
    return {
        "model": model, "mode": mode, "settings": profile,
        "ollama_version": call("/api/version", timeout=5).get("version"),
        "native_tool_round_trip": native_verified and followup_verified,
        "structured_json_verified": structured_verified,
        "thinking_observed": bool(prompt.get("thinking")),
        "first_inference": metrics(answer, latency, len(calls)),
        "tool_followup": followup_metrics,
        "context_probe": {
            "prefill_tokens": context_reply.get("prompt_eval_count"),
            "retrieval_verified": not incomplete(context_reply)
            and "QUARTZ8421" in context_reply.get("message", {}).get("content", ""),
            "seconds": round(time.monotonic() - context_start, 2),
        },
        "allocated_context": loaded.get("context_length"),
        "loaded_vram_bytes": loaded.get("size_vram"),
    }
