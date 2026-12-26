"""Marker's OpenAI-compatible service, connected straight to the model server on this machine.

Marker loads the class by the path that ``pdf_parser`` configures. Marker and openai are optional installs,
so nothing else imports this module.
"""

from collections import Counter
from typing import Any

import httpx
import openai  # type: ignore[import-not-found,unused-ignore]
from marker.services.openai import OpenAIService  # type: ignore[import-not-found,unused-ignore]

from data_ingestor.utils.llm_endpoint import local_http_client, require_local_llm_endpoint


class LocalOpenAIService(OpenAIService):  # type: ignore[misc,unused-ignore]
    """OpenAIService whose requests cannot be sent to a proxy or redirected elsewhere."""

    _connection: httpx.Client | None = None
    # pdf_parser passes a counter through the config, under this name
    request_counts: Counter[str] | None = None

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Send one request and count whether it was answered.

        # #CRITICAL: Data Integrity: Marker raises nothing for a server that is down, an error status, a
        # timeout or a reply it cannot read. It returns an empty answer and goes on without that correction
        # #VERIFY: tests/unit/test_marker_llm_guard.py::test_requests_that_got_no_answer_are_reported
        """
        response = None
        try:
            response = super().__call__(*args, **kwargs)
        finally:  # it also raises, before sending, for a client it cannot build; Marker catches that too
            if self.request_counts is not None:
                self.request_counts["answered" if response else "failed"] += 1
        return response

    def get_client(self) -> "openai.OpenAI":
        """Return the client Marker sends page text and images with."""
        require_local_llm_endpoint(self.openai_base_url)
        self._connection = self._connection or local_http_client()
        return openai.OpenAI(api_key=self.openai_api_key, base_url=self.openai_base_url, http_client=self._connection)
