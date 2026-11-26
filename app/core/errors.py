class ConfigurationError(Exception):
    """Не хватает настроек (ключ API, токен и т.п.)."""


class ProcessingError(Exception):
    """Ошибка обработки консультации с понятным для врача текстом."""


class AIResponseError(Exception):
    """Языковая модель вернула неподходящий ответ."""


class BudgetExceededError(Exception):
    """Месячный лимит расходов на внешние API исчерпан."""


class AIOutputLimitError(AIResponseError):
    """Generation stopped at its output limit; usage is still billable."""

    def __init__(self, message, usage):
        super().__init__(message)
        self.usage = usage


class AIStructuredOutputError(AIResponseError):
    """A completed generation failed JSON/schema validation; safe to retry boundedly."""

    def __init__(self, message, usage):
        super().__init__(message)
        self.usage = usage
