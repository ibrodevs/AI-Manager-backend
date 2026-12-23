"""Provider adapters for the server-side AI orchestrator (AI 04).

Every adapter exposes the same internal message format:
  {"role": "user", "text": str}
  {"role": "assistant", "text": str, "tool_calls": [ToolCall, ...]}
  {"role": "tool", "tool_call_id": str, "content": str}  (JSON text)

API keys are read from Django settings on the server only. Keys and request
bodies are never written to logs or error messages.
"""

import http.client
import json
import re
import socket
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field

from django.conf import settings


class LlmError(Exception):
    """Base class. `code` is the stable, non-secret reason shown to the client."""

    code = "llm_error"


class LlmTimeout(LlmError):
    code = "llm_timeout"


class LlmUnavailable(LlmError):
    code = "llm_unavailable"


class LlmNotConfigured(LlmError):
    code = "no_key"


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict = field(default_factory=dict)


@dataclass
class LlmResult:
    text: str
    tool_calls: list
    input_tokens: int
    output_tokens: int
    model: str
    provider: str


@contextmanager
def _provider_errors():
    """Maps transport failures to stable reasons. Status code only: a body may echo request data."""
    try:
        yield
    except (TimeoutError, socket.timeout) as exc:
        raise LlmTimeout() from exc
    except urllib.error.HTTPError as exc:
        raise LlmUnavailable(f"http_{exc.code}") from exc
    except (urllib.error.URLError, http.client.HTTPException, json.JSONDecodeError, ConnectionError) as exc:
        raise LlmUnavailable() from exc


class AnthropicProvider:
    name = "anthropic"
    endpoint = "https://api.anthropic.com/v1/messages"

    def __init__(self, api_key, model, timeout_s):
        if not api_key:
            raise LlmNotConfigured()
        self.api_key = api_key
        self.model = model
        self.timeout_s = timeout_s

    def _open(self, system, messages, tools, max_tokens, stream=False):
        body = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": _anthropic_messages(messages),
        }
        if tools:
            body["tools"] = [
                {"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]}
                for t in tools
            ]
        if stream:
            body["stream"] = True
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "content-type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
        )
        return urllib.request.urlopen(request, timeout=self.timeout_s)

    def stream(self, system, messages, tools, max_tokens):
        """Yields text as it is generated; returns the same LlmResult as `complete` (tool calls included)."""
        blocks, usage, finished = {}, {"input": 0, "output": 0}, False
        with _provider_errors():
            with self._open(system, messages, tools, max_tokens, stream=True) as response:
                for raw in response:
                    line = raw.decode("utf-8").strip()
                    if not line.startswith("data:"):
                        continue
                    event = json.loads(line[5:])
                    kind = event.get("type")
                    if kind == "message_start":
                        usage["input"] = int((event["message"].get("usage") or {}).get("input_tokens") or 0)
                    elif kind == "content_block_start":
                        blocks[event["index"]] = {**event["content_block"], "json": "", "text": event["content_block"].get("text", "")}
                    elif kind == "content_block_delta":
                        delta = event["delta"]
                        if delta.get("type") == "text_delta":
                            blocks[event["index"]]["text"] += delta["text"]
                            yield delta["text"]
                        elif delta.get("type") == "input_json_delta":
                            blocks[event["index"]]["json"] += delta["partial_json"]
                    elif kind == "message_delta":
                        usage["output"] = int((event.get("usage") or {}).get("output_tokens") or 0)
                    elif kind == "message_stop":
                        finished = True
                    elif kind == "error":
                        raise LlmUnavailable((event.get("error") or {}).get("type", "stream_error"))
            if not finished:
                raise LlmUnavailable("stream_interrupted")
            ordered = [blocks[index] for index in sorted(blocks)]
            return LlmResult(
                text="".join(b["text"] for b in ordered if b.get("type") == "text").strip(),
                tool_calls=[ToolCall(b["id"], b["name"], json.loads(b["json"] or "{}")) for b in ordered if b.get("type") == "tool_use"],
                input_tokens=usage["input"], output_tokens=usage["output"], model=self.model, provider=self.name,
            )

    def complete(self, system, messages, tools, max_tokens, knowledge=None):
        with _provider_errors():
            with self._open(system, messages, tools, max_tokens) as response:
                payload = json.loads(response.read().decode("utf-8"))
        text, calls = [], []
        for block in payload.get("content", []):
            if block.get("type") == "text":
                text.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                calls.append(ToolCall(block["id"], block["name"], block.get("input") or {}))
        usage = payload.get("usage") or {}
        return LlmResult(
            text="".join(text).strip(),
            tool_calls=calls,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            model=self.model,
            provider=self.name,
        )


def _anthropic_messages(messages):
    out = []
    for item in messages:
        if item["role"] == "user":
            out.append({"role": "user", "content": item["text"]})
        elif item["role"] == "assistant":
            blocks = []
            if item.get("text"):
                blocks.append({"type": "text", "text": item["text"]})
            for call in item.get("tool_calls", []):
                blocks.append({"type": "tool_use", "id": call.id, "name": call.name, "input": call.input})
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
        elif item["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": item["tool_call_id"], "content": item["content"]}
            # Anthropic requires all results of one assistant turn in a single user message.
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
    return out


class OfflineTestProvider:
    """Deterministic rules for CI and local development without a paid key.

    Labelled `offline_test` in every reply. It calls the same server tools as the
    real model and only states facts that a tool returned.
    """

    name = "offline_test"

    def __init__(self, model="offline-test-rules"):
        self.model = model

    def complete(self, system, messages, tools, max_tokens, knowledge=None):
        knowledge = knowledge or {}
        last = messages[-1]
        if last["role"] == "tool":
            return LlmResult(_offline_answer(messages), [], 0, 0, self.model, self.name)
        user_text = last["text"]
        history = [m["text"] for m in messages if m["role"] == "user"]
        calls = []
        lowered = user_text.lower()
        if re.search(r"сколько|стоит|цен", lowered):
            calls.append(ToolCall("offline_1", "get_service", {"query": user_text}))
        elif re.search(r"запис|запиш|заявк|перезвон|заказ", lowered):
            phone = _phone(user_text) or next((p for p in map(_phone, history[:-1]) if p), None)
            if not phone and "phone=\"caller\"" in system:
                phone = "caller"  # a phone call with a visible number: the server fills it in
            name = _name(user_text)
            if phone and name:
                calls.append(ToolCall("offline_1", "create_lead", {
                    "type": "booking" if re.search(r"запис|запиш", lowered) else "callback",
                    "name": name,
                    "phone": phone,
                    "service": _service_in_history(knowledge.get("services", []), history),
                    "comment": user_text[:300],
                }))
            else:
                return LlmResult(
                    "Чтобы оформить заявку, назовите, пожалуйста, имя и номер телефона.",
                    [], 0, 0, self.model, self.name,
                )
        else:
            calls.append(ToolCall("offline_1", "search_kb", {"query": user_text}))
        return LlmResult("", calls, 0, 0, self.model, self.name)


def _offline_answer(messages):
    tool_messages = []
    for item in reversed(messages):
        if item["role"] == "tool":
            tool_messages.append(json.loads(item["content"]))
        else:
            break
    for result in tool_messages:
        if result.get("tool") == "create_lead":
            if result.get("ok"):
                return (
                    f"Готово, заявка №{result['leadNumber']} создана. "
                    "Администратор свяжется с вами и подтвердит время."
                )
            return "Не удалось сохранить заявку. Повторите, пожалуйста, позже."
        if result.get("tool") == "get_service":
            if result.get("found") and result.get("priceText"):
                return f"{result['name']}: {result['priceText']}. Сведения из опубликованной базы знаний."
            if result.get("found"):
                return f"По услуге «{result['name']}» цену нужно уточнить у сотрудника."
            return "Такой услуги нет в опубликованной базе знаний. Уточните, пожалуйста, название у сотрудника."
    return "Уточните, пожалуйста, вопрос: какую услугу или какие сведения вы ищете?"


def _phone(text):
    match = re.search(r"\+?\d[\d\s()\-]{8,}\d", text or "")
    if not match:
        return None
    digits = re.sub(r"[\s()\-]", "", match.group(0))
    return digits if digits.startswith("+") else None


def _name(text):
    match = re.search(r"(?:меня зовут|имя)\s+([A-Za-zА-Яа-яЁё]{2,30})", text or "", re.IGNORECASE)
    return match.group(1) if match else None


def _service_in_history(services, history):
    """Most recent published service name mentioned in the dialog, or empty string."""
    for text in reversed(history):
        found = _match_service(services, text)
        if found:
            return found["name"]
    return ""


def _match_service(services, query):
    """Shared token matcher (4-char prefixes handle Russian inflection)."""
    tokens = [t[:4] for t in re.findall(r"[A-Za-zА-Яа-яЁё]+", (query or "").lower()) if len(t) >= 3]
    best, best_score = None, 0
    for service in services:
        names = re.findall(r"[A-Za-zА-Яа-яЁё]+", " ".join([service.get("name", "")] + service.get("synonyms", [])).lower())
        prefixes = {n[:4] for n in names if len(n) >= 3}
        score = sum(1 for t in tokens if t in prefixes)
        if score > best_score:
            best, best_score = service, score
    return best


def get_providers():
    """Ordered chain: primary, then fallback. Providers without configuration are skipped."""
    chain = []
    for name in [settings.AI_PRIMARY_PROVIDER, settings.AI_FALLBACK_PROVIDER]:
        try:
            if name == "anthropic":
                chain.append(AnthropicProvider(settings.ANTHROPIC_API_KEY, settings.AI_MODEL, settings.AI_LLM_TIMEOUT_S))
            elif name == "offline_test" and settings.AI_OFFLINE_TEST_MODE:
                chain.append(OfflineTestProvider())
        except LlmNotConfigured:
            continue
    if not chain:
        raise LlmNotConfigured()
    return chain
