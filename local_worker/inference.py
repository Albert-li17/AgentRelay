"""Model profiles and provider-neutral Worker inference interface."""
import hashlib
import json
from pathlib import Path
import re
from typing import Protocol

DEFAULT_MODE = "fast"
MODES = ("fast", "deep")
DEFAULT_CONFIG = json.loads(Path(__file__).with_name("model-profiles.json").read_text())
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*(?::[A-Za-z0-9][A-Za-z0-9._-]*)?\Z")
CLOUD_TAG = re.compile(r"(?:^|[:/._-])cloud(?:$|[:/._-])", re.I)


class IncompleteReply(RuntimeError):
    """The provider did not deliver a complete bounded reply."""


class RetryableInference(RuntimeError):
    """The inference server failed and may accept a smaller request."""


class Backend(Protocol):
    def describe(self, profile): ...
    def chat(self, profile, model, messages, tools): ...
    def version(self): ...


def local_model_name(name):
    return (isinstance(name, str) and len(name) <= 160 and MODEL_NAME.fullmatch(name)
            and not CLOUD_TAG.search(name) and all(part not in ("", ".", "..") for part in name.split("/")))


def validate_profile(mode, profile):
    defaults = DEFAULT_CONFIG["profiles"][mode]
    if not isinstance(profile, dict) or profile.keys() != defaults.keys():
        raise ValueError(f"{mode}: use the fields in the shipped model profile")
    if not local_model_name(profile["model"]):
        raise ValueError(f"{mode}: provide an installed local model tag")
    for key in ("num_ctx", "num_predict", "num_thread"):
        if type(profile[key]) is not int or not 1 <= profile[key] <= defaults[key]:
            raise ValueError(f"{mode}.{key}: use an integer from 1 to {defaults[key]}")
    if profile["num_ctx"] < 1024 or profile["num_predict"] >= profile["num_ctx"]:
        raise ValueError(f"{mode}: context must be at least 1024 and exceed generation limit")
    if type(profile["temperature"]) not in (int, float) or not 0 <= profile["temperature"] <= 2:
        raise ValueError(f"{mode}.temperature: use a number from 0 to 2")
    thinking = profile["think"]
    if not (thinking is None or type(thinking) is bool
            or isinstance(thinking, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,24}", thinking)):
        raise ValueError(f"{mode}.think: use true, false, null or a supported named thinking level")
    if profile["tools"] not in ("auto", "native", "json"):
        raise ValueError(f"{mode}.tools: use auto, native or json")
    if not isinstance(profile["keep_alive"], str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,2}[sm])", profile["keep_alive"]):
        raise ValueError(f"{mode}.keep_alive: use 0 or a duration in seconds or minutes")
    return dict(profile)


def validate_config(config):
    if (not isinstance(config, dict) or config.keys() != {"version", "backend", "profiles"}
            or type(config["version"]) is not int or config["version"] != 1
            or config["backend"] != "ollama"):
        raise ValueError("Use model config version 1 with the ollama backend")
    profiles = config["profiles"]
    if not isinstance(profiles, dict) or profiles.keys() != set(MODES):
        raise ValueError("Model configuration requires Fast and Deep profiles")
    return {**config, "profiles": {mode: validate_profile(mode, profiles[mode]) for mode in MODES}}


def load_config(path):
    return validate_config(json.loads(Path(path).read_text(encoding="utf-8")))


def active_config(state):
    path = state / "model-profiles.json"
    return load_config(path) if path.exists() else validate_config(DEFAULT_CONFIG)


def config_id(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def backend_for(name, request=None):
    if name == "ollama":
        from .ollama_api import OllamaBackend
        return OllamaBackend(request)
    raise ValueError("Unsupported local inference backend")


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


