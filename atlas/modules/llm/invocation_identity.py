"""Who served an LLM call, for its usage record (issue #1328).

Kept apart from :mod:`usage_tracking` so that module imports nothing from
Atlas: it is imported by the chat service, the tool recorder and the callers,
and must not pull the gateway client into their import graph.
"""

from typing import Dict, Optional

from atlas.modules.config.litellm_gateway_models import parse_gateway_model_key

from .litellm_gateway_client import cached_team_label
from .models import split_provider


def model_identity(model_name: Optional[str], litellm_model: Optional[str]) -> Dict[str, Optional[str]]:
    """Atlas model key, provider, LiteLLM model and gateway team of a call.

    The team id comes from a gateway model key (``<gateway>::<team>::<model>``);
    its display name from the gateway client's team cache when one is warm --
    never from a new request. Anything not known stays None.
    """
    provider: Optional[str] = None
    if litellm_model:
        provider, _ = split_provider(litellm_model)
        if provider == "unknown":
            provider = None
    team_id: Optional[str] = None
    team_name: Optional[str] = None
    ref = parse_gateway_model_key(model_name) if model_name else None
    if ref is not None:
        team_id = ref.team_id
        team_name = cached_team_label(ref.gateway, ref.team_id)
    return {
        "model": model_name or None,
        "provider": provider,
        "provider_model": litellm_model or None,
        "team_id": team_id,
        "team_name": team_name,
    }
