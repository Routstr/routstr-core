"""Which spelling of the chat output cap a model accepts."""

from litellm.llms.openai.chat.gpt_5_transformation import OpenAIGPT5Config
from litellm.llms.openai.chat.o_series_transformation import OpenAIOSeriesConfig

_O_SERIES = OpenAIOSeriesConfig()


def rejects_max_tokens(model: str) -> bool:
    """Whether ``model`` is an OpenAI reasoning model, which 400s on ``max_tokens``."""
    return OpenAIGPT5Config.is_model_gpt_5_model(
        model
    ) or _O_SERIES.is_model_o_series_model(model)
