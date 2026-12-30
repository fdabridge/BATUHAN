"""Direct IFC US transport. Never fall through to another tenant or provider."""
import json
import logging
import time

import httpx

from ai.openai_client import AIMessage, TextBlock, ToolUseBlock

MODEL = "claude-opus-5-5"
API = "https://api.anthropic.com/v1"
logger = logging.getLogger(__name__)


class Unavailable(RuntimeError):
    """Safe to return to a caller. Do not include response bodies or input text."""


def configured(s):
    return bool(
        s.ifc_us_anthropic_enabled and s.ifc_us_anthropic_api_key.strip().startswith("sk-ant-")
        and s.ifc_us_anthropic_org_id.strip()
        and s.ifc_us_ai_other_forecast_cents >= 0
        and 0 < s.ifc_us_ai_budget_cents <= 20_000 - s.ifc_us_ai_other_forecast_cents
        and 0 < s.ifc_us_ai_cycle_start <= time.time() < s.ifc_us_ai_cycle_end
        and s.ifc_us_ai_cycle_end - s.ifc_us_ai_cycle_start <= 32 * 86400
    )


# An operator provisions the counter ONCE using SET ... NX after checking spend.
# Lost Redis data must not silently renew the grant. Atomic across API and worker.
_ADJUST = """
local old = redis.call('GET', KEYS[1])
if not old then return -1 end
local new = tonumber(old) + tonumber(ARGV[1])
if new < 0 or (ARGV[3] == 'reserve' and new > tonumber(ARGV[2])) then return -1 end
return redis.call('INCRBY', KEYS[1], ARGV[1])
"""


def _redis(s):
    import redis
    return redis.from_url(s.redis_url, socket_timeout=2, socket_connect_timeout=2)


def _adjust(cache, s, amount, action):
    key = f"ifc-us:ai:usd-micro:{s.ifc_us_ai_cycle_start}"
    cap = s.ifc_us_ai_budget_cents * 10_000
    total = cache.eval(_ADJUST, 1, key, amount, cap, action)
    if total < 0:
        logger.warning("IFC US AI %s blocked: check ledger and allocated limit", action)
        raise Unavailable("US AI spending limit reached or ledger unavailable.")
    if action == "settle":
        elapsed = max(1, time.time() - s.ifc_us_ai_cycle_start)
        forecast = int(total * (s.ifc_us_ai_cycle_end - s.ifc_us_ai_cycle_start) / elapsed)
        log = logger.warning if forecast > cap or total >= cap else logger.info
        log("IFC US AI estimate USD micros: used_or_reserved=%d projected=%d limit=%d",
            total, forecast, cap)


def _cost(usage):
    # USD millionths at standard Opus 5.5 rates. No cache writes requested.
    # Conservatively count unexpected cache reads/writes at full and 1h rates.
    values = [usage["input_tokens"], usage["output_tokens"],
              usage.get("cache_read_input_tokens", 0), usage.get("cache_creation_input_tokens", 0)]
    if any(type(v) is not int or v < 0 for v in values) or not any(values):
        raise Unavailable("Missing AI usage; reservation retained.")
    return sum(v * price for v, price in zip(values, (4, 20, 4, 8)))


def _send(s, payload):
    headers = {"x-api-key": s.ifc_us_anthropic_api_key.strip(), "anthropic-version": "2023-06-01"}
    cache = _redis(s)
    with httpx.Client(headers=headers, follow_redirects=False, trust_env=False,
                      timeout=httpx.Timeout(120, connect=5)) as client:
        # Authenticate before sending any customer text. Never follow redirects.
        check = client.get(f"{API}/models/{MODEL}", timeout=8)
        if (check.status_code != 200 or check.headers.get("anthropic-organization-id") != s.ifc_us_anthropic_org_id
                or check.json().get("id") != MODEL):
            raise Unavailable("Check IFC US AI organization and model access.")
        # Conservative byte estimate plus framing/schema allowance and full output.
        reserve = (len(json.dumps(payload).encode()) + 4096) * 4 + payload["max_tokens"] * 20
        if not configured(s):
            raise Unavailable("US AI budget window closed.")
        _adjust(cache, s, reserve, "reserve")
        response = client.post(f"{API}/messages", json=payload)
        if response.status_code != 200:
            # Release only unequivocal, pre-inference rejections. On an ambiguous
            # timeout or failure keep the reservation until reconciliation.
            if response.status_code in (400, 401, 403, 404, 413, 429):
                _adjust(cache, s, -reserve, "settle")
            raise Unavailable(f"US AI request failed (HTTP {response.status_code}).")
        body = response.json()
        cost = _cost(body["usage"])
        _adjust(cache, s, cost - reserve, "settle")
        logger.info("IFC US AI model=%s estimated_usd_micros=%d", MODEL, cost)
        return body, response.headers.get("request-id", "")


def _schema(value):
    # Minimum constraints are enforced locally; never change shared tool schemas.
    if isinstance(value, dict):
        return {k: _schema(v) for k, v in value.items() if k not in ("minimum", "minItems")}
    if isinstance(value, list):
        return [_schema(v) for v in value]
    return value


def complete(s, *, messages, max_tokens, system=None, tools=None, tool_choice=None,
             schema=None, effort="medium"):
    if not configured(s):
        raise Unavailable("US AI requires an approved key, organization and active budget.")
    if type(max_tokens) is not int or not 0 < max_tokens <= 128000:
        raise ValueError("Invalid response limit.")
    config = {"effort": effort}
    if tools or tool_choice:
        if (not tools or len(tools) != 1 or schema is not None
                or tool_choice != {"type": "tool", "name": tools[0]["name"]}):
            raise ValueError("Expected one structured output schema.")
        schema = tools[0]["input_schema"]
        system = ((system or "") + "\n" + tools[0]["description"]
                  + "\nTool submissions here mean returning the JSON object only. No tool call is needed.")
    if schema is not None:
        config["format"] = {"type": "json_schema", "schema": _schema(schema)}
    payload = {"model": MODEL, "max_tokens": max_tokens, "messages": messages, "output_config": config}
    if system:
        payload["system"] = system
    try:
        body, request_id = _send(s, payload)
        if body.get("model") != MODEL or body.get("stop_reason") != "end_turn":
            raise Unavailable("The AI response was incomplete. No partial output was accepted.")
        text = "\n".join(b["text"] for b in body["content"] if b["type"] == "text").strip()
        if not text:
            raise Unavailable("The AI response contained no usable text.")
        content = [TextBlock(text=text)]
        if tools:
            result = json.loads(text)
            if not isinstance(result, dict) or not all(k in result for k in schema["required"]):
                raise Unavailable("Invalid document response.")
            if "days" in schema["required"]:
                if not result["days"] or any(type(day["day_number"]) is not int or day["day_number"] < 1
                                              for day in result["days"]):
                    raise Unavailable("Invalid schedule days.")
            content = [ToolUseBlock(name=tools[0]["name"], input=result)]
        usage = dict(body["usage"])
        cached = usage.get("cache_read_input_tokens", 0)
        usage["input_tokens"] += cached + usage.get("cache_creation_input_tokens", 0)
        usage["input_tokens_details"] = {"cached_tokens": cached}
        return AIMessage(content=content, model=MODEL, request_id=request_id, usage=usage)
    except Unavailable:
        raise
    except Exception as exc:
        logger.warning("IFC US AI unavailable: %s", type(exc).__name__)
        raise Unavailable("US AI service or spending ledger unavailable.") from None
