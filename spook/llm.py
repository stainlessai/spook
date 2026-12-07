"""Model providers for spook's analysis calls.

spook makes three kinds of call, each a "role": `agent` (a per-agent summary), `graph`
(a Mission's task graph) and `chat` (the Chat tab). Each role is sent to a model on a
provider, configured in config.toml:

    [providers.ollama]
    type = "ollama"                      # claude-cli | anthropic | openai | ollama
    base_url = "http://localhost:11434"

    [models]
    agent = "ollama:qwen2.5:32b"         # provider:model
    graph = "claude:sonnet"
    chat  = "claude:sonnet"

`claude` (headless Claude Code) is built in and is the default. A model without a known
provider prefix ("sonnet") means the claude provider, so old configs with
`agent_model = "sonnet"` keep working.

Every backend takes (system, prompt, JSON schema) and returns (data, usage). The answer is
checked against the schema here as well, since not every server enforces it.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .paths import load_config, state_dir

ROLES = ("agent", "graph", "chat")
TYPES = ("claude-cli", "anthropic", "openai", "ollama")
BUILTIN = {"claude": {"type": "claude-cli"}}

# What an Anthropic API call costs, USD per million tokens (input, output), so Activity can
# show it. Prices as of 2026-11; set input_price / output_price on the provider to override.
ANTHROPIC_PRICES = {
    "claude-fable-5-2": (8.0, 40.0), "claude-opus-5-5": (4.0, 20.0), "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0), "claude-sonnet-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.0, 5.0),
}
# Models that can decline a request on safety grounds; for them, the API re-runs a declined
# request on a fallback model ("fallbacks": "default") instead of returning a refusal.
ANTHROPIC_FALLBACK_MODELS = ("claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5",
                             "claude-sonnet-5-5")
OLLAMA_NUM_CTX = 32768      # Ollama's own default window is small and it cuts input silently.
CHARS_PER_TOKEN = 3         # Conservative, for turning a token window into a character budget.


class ConfigError(Exception):
    """config.toml names a provider or type that doesn't exist."""


class CallError(Exception):
    """A call failed; the message says why, in words a person can act on."""


@dataclass
class Target:
    role: str
    provider: str
    model: str
    cfg: dict = field(default_factory=dict)

    @property
    def type(self) -> str:
        return self.cfg["type"]

    @property
    def label(self) -> str:
        return self.model if self.provider == "claude" else f"{self.provider}:{self.model}"

    def context_chars(self) -> int | None:
        """Most characters of input one call can take, or None for no limit beyond spook's own."""
        if self.cfg.get("context_chars"):
            return int(self.cfg["context_chars"])
        if self.type == "ollama":
            num_ctx = int(self.cfg.get("num_ctx", OLLAMA_NUM_CTX))
            return int(num_ctx * 0.75) * CHARS_PER_TOKEN   # A quarter of the window left for the answer.
        return None


def providers(cfg: dict | None = None) -> dict[str, dict]:
    cfg = cfg if cfg is not None else load_config()
    out = {k: dict(v) for k, v in BUILTIN.items()}
    for name, p in (cfg.get("providers") or {}).items():
        out[name] = {**out.get(name, {}), **p}
    for name, p in out.items():
        if p.get("type") not in TYPES:
            raise ConfigError(f"provider {name!r}: type must be one of {', '.join(TYPES)} (got {p.get('type')!r})")
    return out


def spec(role: str, cfg: dict | None = None) -> str:
    """The configured "provider:model" for a role: [models].role, then [models].default, then
    the older `<role>_model` setting (a Claude Code model)."""
    cfg = cfg if cfg is not None else load_config()
    models = cfg.get("models") or {}
    return models.get(role) or models.get("default") or cfg.get(f"{role}_model") or "sonnet"


def target(role: str, cfg: dict | None = None, override: str | None = None) -> Target:
    if role not in ROLES and override is None:
        raise ConfigError(f"unknown role {role!r}")
    cfg = cfg if cfg is not None else load_config()
    provs = providers(cfg)
    s = override or spec(role, cfg)
    name, _, model = s.partition(":")
    if not model or name not in provs:
        if name not in provs and model and name.isidentifier() and (cfg.get("providers") or {}):
            # "ollma:qwen" with a typo looks like a Claude model "ollma:qwen"; say so instead.
            raise ConfigError(f"{role}: no provider named {name!r} (have {', '.join(provs)})")
        name, model = "claude", s
    return Target(role, name, model, provs[name])


def input_budget(role: str, wanted: int, share: float = 0.7) -> int:
    """How many characters of conversation to send in one call for a role: spook's own setting,
    capped to `share` of the model's window when it's known (the rest is for the instructions,
    the previous record and the like)."""
    try:
        ctx = target(role).context_chars()
    except ConfigError:
        return wanted
    return min(wanted, int(ctx * share)) if ctx else wanted


# --- the call ------------------------------------------------------------------------------

def call(t: Target, system: str, prompt: str, schema: dict, timeout: int) -> tuple[dict, dict]:
    """Ask t's model; return (the JSON answer, usage: cost, tokens_in, tokens_out)."""
    ctx = t.context_chars()
    size = len(system) + len(prompt)
    if ctx and size > ctx:
        raise CallError(f"this call is {size:,} characters, more than {t.label} takes ({ctx:,}; set "
                        f"context_chars or num_ctx on provider {t.provider!r}, or use a larger model for "
                        f"the {t.role} role)")
    fn = {"claude-cli": _claude_cli, "anthropic": _anthropic, "openai": _openai, "ollama": _ollama}[t.type]
    data, usage = fn(t, system, prompt, schema, timeout)
    problem = check(schema, data)
    if problem:
        raise CallError(f"{t.label} answered JSON that doesn't fit the schema: {problem}")
    return data, usage


def _price(t: Target, tokens_in: int, tokens_out: int) -> float | None:
    if "input_price" in t.cfg or "output_price" in t.cfg:
        pin, pout = float(t.cfg.get("input_price", 0)), float(t.cfg.get("output_price", 0))
    elif t.type == "anthropic" and t.model in ANTHROPIC_PRICES:
        pin, pout = ANTHROPIC_PRICES[t.model]
    elif t.type == "ollama":
        return 0.0
    else:
        return None
    return (tokens_in * pin + tokens_out * pout) / 1e6


def _parse_json(text: str, who: str) -> dict:
    """The JSON object in a model's reply, allowing for ``` fences or a little text around it."""
    s = text.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        a, b = s.find("{"), s.rfind("}")
        if 0 <= a < b:
            try:
                return json.loads(s[a:b + 1])
            except json.JSONDecodeError:
                pass
        raise CallError(f"{who} didn't answer with JSON: {text[:300]!r}") from None


def _http(url: str, body: dict, headers: dict, timeout: int, who: str) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        raise CallError(f"{who}: HTTP {e.code} from {url}: {detail}") from None
    except urllib.error.URLError as e:
        raise CallError(f"{who}: can't reach {url} ({e.reason}); is the server running?") from None
    except TimeoutError:
        raise CallError(f"{who}: no answer from {url} within {timeout}s") from None


def _api_key(t: Target, required: bool) -> str | None:
    var = t.cfg.get("api_key_env")
    if not var:
        if required:
            raise CallError(f"provider {t.provider!r} needs api_key_env, the name of the variable holding its key")
        return None
    key = os.environ.get(var)
    if not key:
        raise CallError(f"provider {t.provider!r}: ${var} isn't set")
    return key


def strict_schema(schema: dict) -> dict:
    """The schema with additionalProperties: false on every object, as strict structured-output
    modes (Anthropic, OpenAI) require. spook's schemas already list every property as required."""
    s = copy.deepcopy(schema)

    def walk(n):
        if isinstance(n, dict):
            if n.get("type") == "object":
                n.setdefault("additionalProperties", False)
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    walk(s)
    return s


def check(schema: dict, data, path: str = "$") -> str | None:
    """First way data doesn't fit schema (types, required keys, enums), or None."""
    kind = schema.get("type")
    ok = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float)}
    if kind in ok and (not isinstance(data, ok[kind]) or (kind in ("integer", "number") and isinstance(data, bool))):
        return f"{path} should be {kind}, got {type(data).__name__}"
    if "enum" in schema and data not in schema["enum"]:
        return f"{path} is {data!r}, not one of {schema['enum']}"
    if kind == "object":
        for k in schema.get("required", []):
            if k not in data:
                return f"{path}.{k} is missing"
        for k, sub in schema.get("properties", {}).items():
            if k in data:
                p = check(sub, data[k], f"{path}.{k}")
                if p:
                    return p
    if kind == "array" and "items" in schema:
        for i, x in enumerate(data):
            p = check(schema["items"], x, f"{path}[{i}]")
            if p:
                return p
    return None


# --- backends ------------------------------------------------------------------------------

def _claude_cli(t: Target, system: str, prompt: str, schema: dict, timeout: int):
    """Headless Claude Code: no tools, no MCP servers, no saved session, in an empty folder."""
    env = dict(os.environ)
    if load_config()["strip_api_key"]:
        env.pop("ANTHROPIC_API_KEY", None)  # Use the claude.ai login rather than billing a key.
    for k in list(env):  # Don't look like a child of whatever session launched spook.
        if k.startswith("CLAUDE_CODE_") and k not in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
            env.pop(k)
    cwd = state_dir() / "claude-cwd"
    cwd.mkdir(exist_ok=True)
    cmd = [t.cfg.get("command", "claude"), "-p", "--model", t.model, "--tools", "", "--strict-mcp-config",
           "--no-session-persistence", "--output-format", "json", "--system-prompt", system,
           "--json-schema", json.dumps(schema)]
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, cwd=cwd, env=env)
    except FileNotFoundError:
        raise CallError(f"{cmd[0]!r} isn't on the PATH (Claude Code is needed for the claude provider)") from None
    try:
        stdout, stderr = proc.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise CallError(f"timed out after {timeout}s") from None
    out = stdout.strip()
    try:
        res = json.loads(out[out.find("{"):])
    except json.JSONDecodeError:
        raise CallError(f"claude -p returned non-JSON (exit {proc.returncode}): {stderr[-500:]}") from None
    if res.get("is_error") or res.get("structured_output") is None:
        raise CallError(f"claude -p failed: {res.get('result') or res.get('terminal_reason')}")
    u = res.get("usage") or {}
    return res["structured_output"], {
        "cost": res.get("total_cost_usd"), "duration_ms": res.get("duration_ms"),
        "tokens_in": (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
        + (u.get("cache_creation_input_tokens") or 0),
        "tokens_out": u.get("output_tokens")}


def _anthropic(t: Target, system: str, prompt: str, schema: dict, timeout: int):
    """The Claude API through the Anthropic SDK, with structured output. Credentials: the variable
    named by api_key_env, else whatever the SDK finds (ANTHROPIC_API_KEY, `ant auth login`)."""
    import anthropic
    client = anthropic.Anthropic(api_key=_api_key(t, required=False), base_url=t.cfg.get("base_url"),
                                 timeout=timeout)
    output_config = {"format": {"type": "json_schema", "schema": strict_schema(schema)}}
    if t.cfg.get("effort"):
        output_config["effort"] = t.cfg["effort"]
    args = dict(model=t.model, max_tokens=int(t.cfg.get("max_tokens", 64000)), system=system,
                messages=[{"role": "user", "content": prompt}], output_config=output_config)
    try:
        if t.model in ANTHROPIC_FALLBACK_MODELS and t.cfg.get("fallbacks", True):
            with client.beta.messages.stream(**args, betas=["server-side-fallback-2026-07-01"],
                                             fallbacks="default") as s:
                msg = s.get_final_message()
        else:
            with client.messages.stream(**args) as s:
                msg = s.get_final_message()
    except anthropic.AuthenticationError:
        raise CallError(f"{t.label}: the API key was rejected (run `ant auth login`, or set ANTHROPIC_API_KEY "
                        f"or api_key_env)") from None
    except anthropic.NotFoundError as e:
        raise CallError(f"{t.label}: model or endpoint not found ({e.message})") from None
    except anthropic.RateLimitError:
        raise CallError(f"{t.label}: rate limited, still after retries") from None
    except anthropic.APIStatusError as e:
        raise CallError(f"{t.label}: HTTP {e.status_code}: {e.message}") from None
    except anthropic.APIConnectionError:
        raise CallError(f"{t.label}: can't reach the API") from None
    if msg.stop_reason == "refusal":
        raise CallError(f"{t.label} declined the request ({getattr(msg.stop_details, 'category', None)})")
    if msg.stop_reason == "max_tokens":
        raise CallError(f"{t.label}: the answer ran past max_tokens ({args['max_tokens']}); raise it on the provider")
    text = next((b.text for b in msg.content if b.type == "text"), "")
    u = msg.usage
    tin = (u.input_tokens or 0) + (u.cache_read_input_tokens or 0) + (u.cache_creation_input_tokens or 0)
    return _parse_json(text, t.label), {"tokens_in": tin, "tokens_out": u.output_tokens,
                                        "cost": _price(t, tin, u.output_tokens)}


def _openai(t: Target, system: str, prompt: str, schema: dict, timeout: int):
    """Any server with OpenAI's chat completions API: OpenAI, LM Studio, llama.cpp, vLLM,
    OpenRouter, Groq, ... Asks for the schema as structured output, and falls back to plain
    JSON mode, then to instructions only, for servers that don't support it."""
    base = t.cfg.get("base_url", "https://api.openai.com/v1").rstrip("/")
    key = _api_key(t, required=False)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    headers.update(t.cfg.get("headers") or {})
    sys_text = f"{system}\n\nReply with only a JSON object that matches this JSON schema:\n{json.dumps(schema)}"
    body = {"model": t.model, "messages": [{"role": "system", "content": sys_text},
                                           {"role": "user", "content": prompt}], **(t.cfg.get("options") or {})}
    modes = {"schema": {"type": "json_schema", "json_schema": {"name": "spook", "strict": True,
                                                               "schema": strict_schema(schema)}},
             "object": {"type": "json_object"}, "prompt": None}
    order = [t.cfg["json_mode"]] if t.cfg.get("json_mode") else ["schema", "object", "prompt"]
    for i, mode in enumerate(order):
        if modes.get(mode, "x") == "x":
            raise CallError(f"provider {t.provider!r}: json_mode must be schema, object or prompt")
        b = {**body, **({"response_format": modes[mode]} if modes[mode] else {})}
        try:
            res = _http(f"{base}/chat/completions", b, headers, timeout, t.label)
            break
        except CallError as e:
            # A 400 about the format means the server doesn't support it: try the next mode.
            if i + 1 < len(order) and "HTTP 400" in str(e) and ("response_format" in str(e) or "json" in str(e).lower()):
                continue
            raise
    choice = (res.get("choices") or [{}])[0]
    if choice.get("finish_reason") == "length":
        raise CallError(f"{t.label}: the answer was cut off at the output limit")
    u = res.get("usage") or {}
    tin, tout = u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0
    return _parse_json((choice.get("message") or {}).get("content") or "", t.label), {
        "tokens_in": tin, "tokens_out": tout, "cost": _price(t, tin, tout)}


def _ollama(t: Target, system: str, prompt: str, schema: dict, timeout: int):
    """Ollama's own API, which takes the schema as `format` and the window size as num_ctx
    (its OpenAI-style endpoint can't set the window, and a full window is cut silently)."""
    base = t.cfg.get("base_url", "http://localhost:11434").rstrip("/")
    num_ctx = int(t.cfg.get("num_ctx", OLLAMA_NUM_CTX))
    sys_text = f"{system}\n\nReply with only a JSON object that matches this JSON schema:\n{json.dumps(schema)}"
    body = {"model": t.model, "stream": False, "format": schema,
            "messages": [{"role": "system", "content": sys_text}, {"role": "user", "content": prompt}],
            "options": {"num_ctx": num_ctx, **(t.cfg.get("options") or {})}}
    if "keep_alive" in t.cfg:
        body["keep_alive"] = t.cfg["keep_alive"]
    try:
        res = _http(f"{base}/api/chat", body, {}, timeout, t.label)
    except CallError as e:
        if "HTTP 404" in str(e) and "not found" in str(e):
            raise CallError(f"{t.label}: Ollama doesn't have {t.model!r}; run `ollama pull {t.model}`") from None
        raise
    tin, tout = res.get("prompt_eval_count") or 0, res.get("eval_count") or 0
    if res.get("done_reason") == "length" or tin + tout >= num_ctx:
        raise CallError(f"{t.label}: ran out of its {num_ctx}-token window ({tin} in, {tout} out); raise num_ctx "
                        f"on provider {t.provider!r} if the model allows it")
    return _parse_json((res.get("message") or {}).get("content") or "", t.label), {
        "tokens_in": tin, "tokens_out": tout, "cost": 0.0}


def test(t: Target, timeout: int = 300) -> tuple[bool, str]:
    """A tiny structured request, to check a provider and model work. Returns (ok, report)."""
    schema = {"type": "object", "properties": {"word": {"type": "string"}, "sum": {"type": "integer"}},
              "required": ["word", "sum"]}
    t0 = time.time()
    try:
        data, usage = call(t, "You answer in JSON.", 'Set word to "ghost" and sum to 2 + 3.', schema, timeout)
    except (CallError, ConfigError) as e:
        return False, str(e)
    secs = time.time() - t0
    right = data.get("word", "").lower() == "ghost" and data.get("sum") == 5
    cost = usage.get("cost")
    bits = [f"{secs:.1f}s", f"{usage.get('tokens_in') or '?'} in / {usage.get('tokens_out') or '?'} out"]
    if cost is not None:
        bits.append(f"${cost:.4f}")
    return right, ("valid JSON, right answer" if right else f"valid JSON but a wrong answer: {data}") + \
        f" ({', '.join(bits)})"
