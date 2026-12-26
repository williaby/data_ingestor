"""Marker's OpenAI-compatible service, connected straight to the model server on this machine.

Marker loads the class by the path that ``pdf_parser`` configures. Marker and openai are optional installs,
so nothing else imports this module.
"""

import httpx
import openai  # type: ignore[import-not-found,unused-ignore]
from marker.services.openai import OpenAIService  # type: ignore[import-not-found,unused-ignore]

from data_ingestor.utils.llm_endpoint import local_http_client, require_local_llm_endpoint


class LocalOpenAIService(OpenAIService):  # type: ignore[misc,unused-ignore]
    """OpenAIService whose requests cannot be sent to a proxy or redirected elsewhere."""

    _connection: httpx.Client | None = None

    def get_client(self) -> "openai.OpenAI":
        """Return the client Marker sends page text and images with."""
        require_local_llm_endpoint(self.openai_base_url)
        self._connection = self._connection or local_http_client()
        return openai.OpenAI(api_key=self.openai_api_key, base_url=self.openai_base_url, http_client=self._connection)
