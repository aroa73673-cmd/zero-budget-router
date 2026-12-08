import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from app.config import EngineConfig
from app.security import redact_secrets


class ProviderCallError(RuntimeError):
    def __init__(self, status_code: int, message: str, secrets: list[str] | None = None):
        super().__init__(redact_secrets(f"HTTP {status_code}: {message}", extra_secrets=secrets))
        self.status_code = status_code


@dataclass(frozen=True)
class CompletionResult:
    text: str
    input_tokens: int
    output_tokens: int


def _post_json(url: str, headers: dict[str, str], payload: dict, secrets: list[str], timeout_s: float = 120.0) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", **headers}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise ProviderCallError(exc.code, detail, secrets=secrets) from None
    except json.JSONDecodeError as exc:
        raise ProviderCallError(502, f"Malformed JSON response: {exc}", secrets=secrets) from None
    except Exception as exc:
        raise ProviderCallError(0, f"Transport error: {exc}", secrets=secrets) from None


def call_provider(
    provider_id: str,
    model_id: str,
    prompt_text: str,
    max_output_tokens: int,
    cfg: EngineConfig,
) -> CompletionResult:
    secrets = [cfg.requesty_api_key, cfg.openrouter_api_key, cfg.gemini_api_key, cfg.anthropic_api_key]
    try:
        if provider_id == "local_ollama":
            data = _post_json(
                f"{cfg.ollama_base_url.rstrip('/')}/api/generate",
                {},
                {"model": model_id, "prompt": prompt_text, "stream": False, "options": {"num_predict": max_output_tokens}},
                secrets=secrets,
            )
            return CompletionResult(
                text=str(data.get("response", "")),
                input_tokens=int(data.get("prompt_eval_count", 0)),
                output_tokens=int(data.get("eval_count", 0)),
            )

        if provider_id == "requesty_free":
            if not cfg.requesty_api_key:
                raise ProviderCallError(401, "REQUESTY_API_KEY missing", secrets=secrets)
            data = _post_json(
                "https://router.requesty.ai/v1/chat/completions",
                {"Authorization": f"Bearer {cfg.requesty_api_key}"},
                {"model": model_id, "messages": [{"role": "user", "content": prompt_text}], "max_tokens": max_output_tokens},
                secrets=secrets,
            )
            usage = data.get("usage", {})
            return CompletionResult(
                text=str(data["choices"][0]["message"]["content"]),
                input_tokens=int(usage.get("prompt_tokens", 0)),
                output_tokens=int(usage.get("completion_tokens", 0)),
            )

        if provider_id == "openrouter_free":
            if not cfg.openrouter_api_key:
                raise ProviderCallError(401, "OPENROUTER_API_KEY missing", secrets=secrets)
            data = _post_json(
                "https://openrouter.ai/api/v1/chat/completions",
                {"Authorization": f"Bearer {cfg.openrouter_api_key}"},
                {
                    "model": model_id,
                    "messages": [{"role": "user", "content": prompt_text}],
                    "max_tokens": max_output_tokens,
                    "provider": {"allow_fallbacks": False},
                },
                secrets=secrets,
            )
            usage = data.get("usage", {})
            return CompletionResult(
                text=str(data["choices"][0]["message"]["content"]),
                input_tokens=int(usage.get("prompt_tokens", 0)),
                output_tokens=int(usage.get("completion_tokens", 0)),
            )

        if provider_id == "gemini_free":
            if not cfg.gemini_api_key:
                raise ProviderCallError(401, "GEMINI_API_KEY missing", secrets=secrets)
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
            data = _post_json(
                url,
                {"x-goog-api-key": cfg.gemini_api_key},
                {
                    "contents": [{"parts": [{"text": prompt_text}]}],
                    "generationConfig": {"maxOutputTokens": max_output_tokens},
                },
                secrets=secrets,
            )
            text = str(data["candidates"][0]["content"]["parts"][0]["text"])
            meta = data.get("usageMetadata", {})
            return CompletionResult(
                text=text,
                input_tokens=int(meta.get("promptTokenCount", 0)),
                output_tokens=int(meta.get("candidatesTokenCount", 0)),
            )

        if provider_id == "anthropic_grant":
            if not cfg.anthropic_api_key:
                raise ProviderCallError(401, "ANTHROPIC_API_KEY missing", secrets=secrets)
            data = _post_json(
                "https://api.anthropic.com/v1/messages",
                {"x-api-key": cfg.anthropic_api_key, "anthropic-version": "2023-06-01"},
                {"model": model_id, "max_tokens": max_output_tokens, "messages": [{"role": "user", "content": prompt_text}]},
                secrets=secrets,
            )
            text = "".join(str(b.get("text", "")) for b in data.get("content", []) if b.get("type") == "text")
            usage = data.get("usage", {})
            return CompletionResult(
                text=text,
                input_tokens=int(usage.get("input_tokens", 0)),
                output_tokens=int(usage.get("output_tokens", 0)),
            )
    except ProviderCallError:
        raise
    except Exception as exc:
        raise ProviderCallError(502, f"Malformed provider payload: {exc}", secrets=secrets) from None

    raise ProviderCallError(400, f"Unsupported provider '{provider_id}'", secrets=secrets)
