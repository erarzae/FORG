from forg_api.agent.providers.base import PlanningProvider
from forg_api.agent.providers.gemini_provider import GeminiPlanningProvider
from forg_api.agent.providers.openai_provider import OpenAIPlanningProvider
from forg_api.core.config import Settings


def create_planning_provider(settings: Settings) -> PlanningProvider:
    """Select exactly one configured backend provider; never fall back."""
    if settings.ai_provider == "gemini":
        api_key = (
            settings.gemini_api_key.get_secret_value()
            if settings.gemini_api_key is not None
            else None
        )
        return GeminiPlanningProvider(api_key=api_key, model=settings.gemini_model)
    if settings.ai_provider == "openai":
        api_key = (
            settings.openai_api_key.get_secret_value()
            if settings.openai_api_key is not None
            else None
        )
        return OpenAIPlanningProvider(api_key=api_key, model=settings.openai_model)
    raise ValueError("Unsupported AI_PROVIDER selection.")
