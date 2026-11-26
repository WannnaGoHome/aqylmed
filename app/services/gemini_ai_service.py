from app.core.errors import AIOutputLimitError, AIStructuredOutputError
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Callable, TypeVar

from pydantic import BaseModel, Field, create_model

from app.core.config import settings
from app.core.errors import AIResponseError, ConfigurationError
from app.core.retry import is_transient_error
from app.schemas.consultation_ai_output import ConsultationAIOutput, AudioConsultationAIOutput
from app.schemas.dialogue_processing import DialogueProcessingResult
from app.schemas.transcript_segment import SpeakerTranscriptSegment

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


@dataclass
class LLMUsage:
    model: str
    input_tokens: int = 0
    output_tokens: int = 0  # включая токены «рассуждений», они тарифицируются как output


class GeminiAIService:
    provider_name = "gemini"

    def __init__(self, client=None, model: str | None = None, sleep: Callable[[float], None] = time.sleep, benchmark_legacy: bool = False):
        if client is None:
            if not settings.gemini_api_key:
                raise ConfigurationError("GEMINI_API_KEY не задан в .env")
            from google import genai

            client = genai.Client(api_key=settings.gemini_api_key)
        self.benchmark_legacy = benchmark_legacy
        self.client = client
        self.model = model or settings.gemini_model
        self._sleep = sleep

    # ---------- промпты ----------
    def _load_prompt(self, prompt_name: str) -> str:
        return (settings.prompts_dir / prompt_name).read_text(encoding="utf-8")

    def _build(self, prompt_name: str, placeholder: str, tag: str, payload: str) -> tuple[str, str]:
        """Инструкции идут в system_instruction, а речь пациента — отдельно, в теги данных.
        Так слова из записи не смешиваются с правилами."""
        template = self._load_prompt(prompt_name).replace("\r\n", "\n")
        instructions = template.split(placeholder)[0].rstrip()
        return instructions, f"<{tag}>\n{payload}\n</{tag}>"

    def _extract_json_object(self, content: str) -> str:
        content = content.strip()

        if content.startswith("```json"):
            content = content.removeprefix("```json").strip()

        if content.startswith("```"):
            content = content.removeprefix("```").strip()

        if content.endswith("```"):
            content = content.removesuffix("```").strip()

        match = re.search(r"\{.*\}", content, re.DOTALL)

        if not match:
            raise ValueError("В ответе модели не найден JSON")

        return match.group(0)

    # ---------- вызов модели ----------
    def _generate_structured(
        self, system_instruction: str, contents: str, schema_model: type[T],
        *, response_schema: type[BaseModel] | None = None, max_output_tokens: int | None = None
    ) -> tuple[T, LLMUsage]:
        if len(contents) + len(system_instruction) > settings.llm_max_input_chars:
            raise AIResponseError("Транскрипт превышает лимит контекста. Увеличьте LLM_MAX_INPUT_CHARS или разделите приём; текст не был обрезан.")
        from google.genai import types

        total = LLMUsage(model=self.model)
        attempts = max(1, settings.llm_max_attempts)
        last_error: Exception | None = None

        for attempt in range(1, attempts + 1):
            try:
                response = self.client.models.generate_content(
                    model=self.model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        temperature=0,
                        response_schema=None if self.benchmark_legacy else (response_schema or schema_model),
                        max_output_tokens=None if self.benchmark_legacy else (max_output_tokens or settings.llm_max_output_tokens),
                    ),
                )
            except Exception as exc:
                code = getattr(exc, 'code', None) or getattr(exc, 'status_code', None)
                if code == 429:
                    # Daily quotas cannot recover through immediate retries. Never
                    # expose provider diagnostics, credentials or request data.
                    diagnostic = str(exc).lower()
                    if any(marker in diagnostic for marker in ('perday', 'per day', 'requests per day', 'daily')):
                        raise AIResponseError(
                            'Исчерпана суточная квота Google Gemini для выбранной модели. '
                            'Дождитесь обновления квоты или проверьте тариф и лимиты проекта в Google AI Studio. '
                            'Повторные нажатия сейчас не помогут.'
                        ) from None
                    if attempt >= attempts:
                        raise AIResponseError(
                            'Google Gemini ограничил частоту или объём запросов. '
                            'Повторите позже и проверьте квоты проекта в Google AI Studio.'
                        ) from None
                if attempt >= attempts or not is_transient_error(exc):
                    raise
                delay = min(8.0, 2.0 ** (attempt - 1))
                logger.warning("Gemini transient error (%s), retry in %.0fs", type(exc).__name__, delay)
                self._sleep(delay)
                last_error = exc
                continue

            meta = getattr(response, "usage_metadata", None)
            total.input_tokens += getattr(meta, "prompt_token_count", 0) or 0
            total.output_tokens += (getattr(meta, "candidates_token_count", 0) or 0) + (
                getattr(meta, "thoughts_token_count", 0) or 0
            )

            candidates = getattr(response, "candidates", None) or []
            if any(str(getattr(c, "finish_reason", "")).endswith("MAX_TOKENS") for c in candidates):
                raise AIOutputLimitError("Ответ модели достиг лимита токенов; неполный документ не сохранён.", total)
            content = response.text
            if not content:
                last_error = AIResponseError("Модель вернула пустой ответ")
                continue
            try:
                try:
                    return schema_model.model_validate_json(content), total
                except ValueError:
                    return schema_model.model_validate_json(self._extract_json_object(content)), total
            except ValueError as exc:  # включает pydantic.ValidationError
                last_error = exc
                logger.warning("Gemini returned invalid JSON (attempt %d/%d)", attempt, attempts)

        raise AIStructuredOutputError(
            "Модель не вернула корректный структурированный ответ. Повторите попытку.", total
        ) from last_error

    # ---------- публичные методы ----------
    def process_dialogue(self, speaker_transcript: str) -> tuple[DialogueProcessingResult, LLMUsage]:
        system, contents = self._build(
            "dialogue_processing_prompt.txt", "{speaker_transcript}", "transcript", speaker_transcript
        )
        return self._generate_structured(system, contents, DialogueProcessingResult)

    def generate_consultation_output(self, dialogue_text: str, *, document_type: str = "initial") -> tuple[ConsultationAIOutput, LLMUsage]:
        system, contents = self._build(
            "consultation_output_legacy.txt" if self.benchmark_legacy else "consultation_output_prompt.txt", "{dialogue_text}", "dialogue", dialogue_text
        )
        kind = {"initial": "первичного приёма", "examination": "осмотра", "discharge": "выписки"}[document_type]
        system += f"\nСформируй документ {kind}."
        if self.benchmark_legacy:
            system += " Используй только сведения из диалога. Не выдумывай госпитализацию, обследования или исход лечения; отсутствующее укажи в missing_information."
        return self._generate_structured(system, contents, ConsultationAIOutput)

    def generate_audio_output(self, segments: list[SpeakerTranscriptSegment], *, document_type: str = "initial") -> tuple[AudioConsultationAIOutput, LLMUsage]:
        # Timestamps and speaker labels are data, not repeated instructions/history.
        payload = json.dumps([dict(segment_index=i, **s.model_dump()) for i, s in enumerate(segments)], ensure_ascii=False, separators=(",", ":"))
        system, contents = self._build("consultation_output_prompt.txt", "{dialogue_text}", "segments", payload)
        system += (
            f"\nТип документа: {document_type}. Вход — упорядоченные ASR-сегменты с исходными временными метками. "
            f"Всего сегментов: {len(segments)}. Верни roles: ровно {len(segments)} меток doctor/patient/unknown, по одной на каждый segment_index в исходном порядке. "
            "Не объединяй сегменты одного говорящего и не возвращай только список участников. "
            "Определяй роли по смыслу, а не по порядковому номеру speaker. При смешанной реплике или сомнении ставь unknown. "
            "Не переписывай транскрипт. Не считай вопрос врача утверждением пациента; учитывай отрицания и исправления."
        )
        # Constrain the provider's output; validate the returned document separately so
        # a role-count defect cannot discard an otherwise usable, unconfirmed draft.
        response_schema = create_model(
            "SegmentCountAudioOutput", __base__=AudioConsultationAIOutput,
            roles=(AudioConsultationAIOutput.model_fields["roles"].annotation,
                   Field(min_length=len(segments), max_length=len(segments))),
        )
        output, usage = self._generate_structured(
            system, contents, AudioConsultationAIOutput, response_schema=response_schema)
        if len(output.roles) != len(segments):
            logger.warning("%s role count mismatch: expected=%d received=%d; roles require review",
                           self.provider_name, len(segments), len(output.roles))
            # Never pad/truncate: the missing label may be in the middle, shifting
            # every subsequent attribution. Preserve all text without guessing.
            output.roles = ["unknown"] * len(segments)
            output.medical_document.missing_information.append(
                "Модель нарушила соответствие ролей фрагментам записи. Все роли отмечены как неопределённые; "
                "проверьте принадлежность сведений и рекомендации по исходному аудио.")
        return output, usage
