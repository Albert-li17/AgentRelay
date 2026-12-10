"""Loopback-only Ollama transport and local model selection."""
import http.client
import json
import re
import time

from .settings import PREFERRED, Settings, local_model_name

HOST = "127.0.0.1"
DEFAULT_MODE = "fast"
MODES = {
    "fast": {"think": False, "num_ctx": 8192, "num_predict": 4096, "temperature": 0.2},
    "deep": {"think": True, "num_ctx": 16384, "num_predict": 8192, "temperature": 0.2},
}
KEEP_ALIVE = "3m"
API_MAX = 1024 * 1024


class IncompleteReply(RuntimeError):
    """The transport did not deliver a complete bounded Ollama reply."""


def call(path, body=None, timeout=180, *, port=Settings.port):
    conn = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        conn.request("GET" if body is None else "POST", path,
                     body=None if body is None else json.dumps(body),
                     headers={"Content-Type": "application/json"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"Ollama returned HTTP {response.status} for {path}")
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


def discover(request, preferred=None):
    tags = request("/api/tags")
    available = {name: item for item in tags.get("models", []) if (name := local_name(item))}
    ordered = sorted(available, key=lambda n: (n.casefold() != PREFERRED.casefold(),
                                                available[n]["size"], n.casefold()))
    if preferred:
        ordered = [name for name in ordered if name.casefold() == preferred.casefold()]
    if not ordered:
        raise RuntimeError(f"No matching local Qwen model is installed ({preferred or 'auto'})")
    for name in ordered:
        detail = request("/api/show", {"model": name})
        model = local_detail(name, available[name], detail)
        if model:
            return model
    raise RuntimeError("Matching Qwen models are marked as remote")


def local_detail(name, tag, detail):
    info = detail.get("model_info") or {}
    if (detail.get("remote_host") or detail.get("remote_model")
            or detail.get("requires") == "cloud"
            or any(info.get(k) for k in ("remote_host", "remote_model"))):
        return None
    contexts = [v for k, v in info.items()
                if k.endswith(".context_length") and type(v) is int and v > 0]
    return {
        "name": name, "bytes": tag["size"],
        "quantization": (detail.get("details") or {}).get("quantization_level"),
        "native_tools": "tools" in (detail.get("capabilities") or []),
        "model_context": min(contexts, default=None),
    }


def chat_payload(model, messages, mode=DEFAULT_MODE, *, threads=None):
    settings = MODES[mode]
    options = {key: settings[key] for key in ("num_ctx", "num_predict", "temperature")}
    if threads is not None:
        options["num_thread"] = threads
    return {
        "model": model["name"], "messages": messages, "stream": False,
        "keep_alive": KEEP_ALIVE, "think": settings["think"],
        "options": options,
    }


def metrics(reply, elapsed, tool_calls=0):
    def count(key):
        value = reply.get(key)
        return value if type(value) is int and value >= 0 else None

    def seconds(key):
        value = count(key)
        return round(value / 1e9, 6) if value is not None else None

    prompt, generated, eval_ns = (count(key) for key in
                                  ("prompt_eval_count", "eval_count", "eval_duration"))
    reason = reply.get("done_reason")
    return {
        "prompt_tokens": prompt, "generated_tokens": generated,
        "total_tokens": prompt + generated if prompt is not None and generated is not None else None,
        "cached_prompt_tokens": count("prompt_eval_cached_count"),
        "tokens_per_second": round(generated * 1e9 / eval_ns, 2)
        if eval_ns and generated is not None else None,
        "wall_seconds": round(elapsed, 6), "ollama_seconds": seconds("total_duration"),
        "load_seconds": seconds("load_duration"), "prefill_seconds": seconds("prompt_eval_duration"),
        "generation_seconds": seconds("eval_duration"),
        "tool_calls": tool_calls,
        "done_reason": reason if reason in ("stop", "length", "tool_calls", "load", "unload") else None,
    }


def incomplete(reply):
    return reply.get("done") is False or reply.get("done_reason") not in (None, "", "stop", "tool_calls")


def parse_tool_call(raw_call):
    function = raw_call["function"]
    name = function["name"]
    arguments = function.get("arguments", {})
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    if not isinstance(name, str) or not name or not isinstance(arguments, dict):
        raise ValueError("Invalid native tool name or arguments")
    return {**raw_call, "function": {**function, "arguments": arguments}}


def probe_model(mode=DEFAULT_MODE, *, settings=Settings()):
    def request(path, body=None, timeout=5):
        return call(path, body, timeout=timeout, port=settings.port)

    model = discover(request, settings.model)
    tool = {
        "type": "function",
        "function": {
            "name": "check_value", "description": "Check a value",
            "parameters": {"type": "object", "properties": {"value": {"type": "integer"}},
                           "required": ["value"]},
        },
    }
    messages = [{"role": "user", "content": "Call check_value with the integer 42."}]
    payload = chat_payload(model, messages, mode, threads=settings.threads)
    if model["native_tools"]:
        payload["tools"] = [tool]
    else:
        messages[0]["content"] = "Respond in JSON with an integer field value set to 42."
        payload["format"] = "json"
    start = time.monotonic()
    answer = request("/api/chat", payload, timeout=300)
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
        followup = request("/api/chat", payload, timeout=180)
        followup_message = followup.get("message", {})
        followup_metrics = metrics(followup, time.monotonic() - followup_start,
                                   len(followup_message.get("tool_calls") or []))
        followup_verified = not incomplete(followup) and re.search(
            r"\b8421\b", followup_message.get("content", "")) is not None
    context_start = time.monotonic()
    filler = " blue square" * ((MODES[mode]["num_ctx"] - 1024) // 2)
    context_messages = [{"role": "user", "content":
                         f"Remember code QUARTZ8421. Filler:{filler}\n"
                         "Return only the code from the beginning of this message."}]
    context_payload = chat_payload(model, context_messages, mode, threads=settings.threads)
    context_payload["options"]["num_predict"] = 48 if mode == DEFAULT_MODE else 1024
    context_reply = request("/api/chat", context_payload, timeout=300)
    warm = request("/api/ps", timeout=5)
    loaded = next((p for p in warm.get("models", [])
                   if (p.get("name") or p.get("model")) == model["name"]), {})
    return {
        "model": model, "mode": mode, "settings": MODES[mode],
        "ollama_version": request("/api/version", timeout=5).get("version"),
        "native_tool_round_trip": native_verified and followup_verified,
        "structured_json_verified": structured_verified,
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
