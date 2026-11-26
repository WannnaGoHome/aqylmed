"""ISSAI Oylan adapter. Each generation uses a separate assistant without history.

Official contract: https://oylan.nu.edu.kz/api/v1/api/docs/
Only prompt construction and local validation helpers are inherited from Gemini;
this adapter never creates a Google client or sends a request to Google.
"""
from app.core.errors import AIOutputLimitError, AIStructuredOutputError

import json
import logging
import uuid
import time

import httpx

from app.core.config import settings
from app.core.errors import AIResponseError, ConfigurationError
from app.services.gemini_ai_service import GeminiAIService, LLMUsage

logger = logging.getLogger(__name__)
BASE_URL = "https://oylan.nu.edu.kz/api/v1/"


class OylanAIService(GeminiAIService):
    provider_name = "oylan"

    def __init__(self, client=None, model=None):
        if client is None and not settings.oylan_api_key:
            raise ConfigurationError("OYLAN_API_KEY не задан в .env")
        self.client = client or httpx.Client(
            base_url=BASE_URL,
            headers={"Authorization": "Api-Key " + settings.oylan_api_key},
            timeout=settings.oylan_timeout_seconds,
            follow_redirects=False,
        )
        self.model = model or settings.oylan_model
        self.benchmark_legacy = False

    def _request(self, method, path, **kwargs):
        stage = 'generation' if path.endswith('/interactions/') else 'setup'
        for attempt in range(3):
            try:
                r = self.client.request(method, path, **kwargs)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # Connection was never established, so no generation was submitted.
                logger.warning('Oylan connection failure stage=%s type=%s attempt=%s', stage, type(exc).__name__, attempt + 1)
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise AIResponseError('Не удалось подключиться к Oylan. Повторите обработку позже.') from None
            except httpx.TransportError as exc:
                # Never retry after sending: generation may already be billable.
                logger.warning('Oylan transport failure stage=%s type=%s', stage, type(exc).__name__)
                if isinstance(exc, httpx.ReadTimeout):
                    message = 'Oylan не ответил вовремя. Повторите обработку позже.'
                else:
                    message = 'Соединение с Oylan прервалось. Повторите обработку позже.'
                raise AIResponseError(message) from None
        if r.status_code in (401, 403):
            raise ConfigurationError("Oylan отклонил API-ключ. Проверьте OYLAN_API_KEY.")
        if r.status_code == 402:
            raise AIResponseError("В аккаунте Oylan недостаточно токенов.")
        if r.status_code == 429:
            raise AIResponseError("Достигнут лимит запросов Oylan. Повторите позже.")
        if not r.is_success:
            # Do not include response bodies: they may echo transcripts or secrets.
            raise AIResponseError(f"Oylan вернул HTTP {r.status_code}. Повторите обработку позже.")
        return r

    def check_connection(self):
        models = self._request("GET", "assistant/models/").json()
        if not any(m.get("name") == self.model and m.get("is_active", True) for m in models):
            raise ConfigurationError("Настроенная модель Oylan недоступна аккаунту.")

    def _extract_json_object(self, content):
        # Never mistake a JSON example inside unfinished reasoning for a result.
        content = content.strip()
        if content.startswith('<think>') and '</think>' in content:
            content = content.split('</think>', 1)[1].strip()
        if content.startswith('```json'):
            content = content[len('```json'):].strip()
        elif content.startswith('```'):
            content = content[3:].strip()
        if content.endswith('```'):
            content = content[:-3].strip()
        if not content.startswith('{') or not content.endswith('}'):
            raise ValueError('Expected a complete JSON response')
        return content

    def _generate_structured(self, system_instruction, contents, schema_model, *, response_schema=None, max_output_tokens=None):
        output_limit = max_output_tokens or settings.llm_max_output_tokens
        schema = json.dumps((response_schema or schema_model).model_json_schema(), ensure_ascii=False, separators=(",", ":"))
        instructions = system_instruction + (
            "\nВерни только один JSON-объект без пояснений и Markdown, строго по JSON Schema ниже. "
            "Названия JSON-ключей не переводи. Строки экранируй по правилам JSON.\n" + schema
        )
        if len(instructions) + len(contents) > settings.llm_max_input_chars:
            raise AIResponseError("Транскрипт и схема превышают лимит контекста. Текст не был обрезан.")
        assistant_id = None
        try:
            created = self._request("POST", "assistant/", json={
                "name": "AqylMed-" + uuid.uuid4().hex, "model": self.model,
                "temperature": 0, "max_tokens": output_limit,
                "system_instructions": "", "context": "",
                "is_latin": False, "websearch_enabled": False, "thinking_enabled": False,
            }).json()
            assistant_id = created.get("id")
            if not isinstance(assistant_id, int) or isinstance(assistant_id, bool):
                raise AIResponseError("Oylan не вернул идентификатор запроса.")
            payload = self._request("POST", f"assistant/{assistant_id}/interactions/",
                                    # Non-streaming API stored system_instructions but ignored them in live tests.
                                    # Send instructions once in the request; keep transcript in data tags.
                                    data={"content": instructions + "\n\n" + contents + "\n/no_think\nВерни сразу JSON. Без рассуждений.", "stream": "false"}).json()
            # Documentation returns a list; some server versions return one object.
            if isinstance(payload, list):
                if len(payload) != 1:
                    raise AIResponseError("Oylan вернул неоднозначный ответ.")
                payload = payload[0]
            response = payload.get("response") if isinstance(payload, dict) else None
            if not isinstance(response, dict) or not isinstance(response.get("content"), str):
                raise AIResponseError("Oylan вернул пустой или неподдерживаемый ответ.")
            usage = LLMUsage(self.model, int(response.get("prompt_token_count") or 0),
                             int(response.get("output_token_count") or 0))
            content = response["content"]
            try:
                raw_json = self._extract_json_object(content)
                try:
                    output = schema_model.model_validate_json(raw_json)
                except ValueError:
                    # Oylan may emit literal line breaks inside JSON strings.
                    # Preserve their text; never repair keys, values or truncated JSON.
                    if any(ord(ch) < 32 and ch not in '\n\r\t' for ch in raw_json):
                        raise ValueError('Unsupported control character')
                    normalized = json.dumps(json.loads(raw_json, strict=False), ensure_ascii=False)
                    output = schema_model.model_validate_json(normalized)
            except ValueError:
                logger.warning("Oylan structured output rejected schema=%s output_tokens=%s limit=%s",
                               schema_model.__name__, usage.output_tokens, output_limit)
                if usage.output_tokens >= output_limit:
                    raise AIOutputLimitError("Ответ Oylan достиг лимита токенов; неполный документ не сохранён.", usage) from None
                error = AIStructuredOutputError("Oylan не вернул корректный структурированный документ. Повторите обработку.", usage)
                raise error from None
            return output, usage
        except (ValueError, TypeError, AttributeError):
            raise AIResponseError("Неподдерживаемый формат ответа Oylan.") from None
        finally:
            if isinstance(assistant_id, int) and not isinstance(assistant_id, bool):
                try:
                    self._request("DELETE", f"assistant/{assistant_id}/",
                                  params={"delete_contexts": "true", "clear_base_context": "true"})
                except Exception:
                    # Soft deletion is housekeeping, never discard a valid result.
                    logger.warning("Oylan temporary assistant cleanup failed: id=%s", assistant_id)
