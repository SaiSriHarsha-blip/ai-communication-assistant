import logging
import os
from pathlib import Path

# pyrefly: ignore [missing-import]
from google import genai
# pyrefly: ignore [missing-import]
from google.genai import types
# pyrefly: ignore [missing-import]
from google.genai.errors import APIError
import httpx

from app.config import settings
from app.models.gemini_response import GeminiResponse
from app.services.base_llm import BaseLLM

logger = logging.getLogger(__name__)


class GeminiServiceError(Exception):
    """Raised when Gemini service encounters an error."""


class GeminiTimeoutError(GeminiServiceError):
    """Raised when a Gemini API request exceeds the configured timeout."""


class GeminiService(BaseLLM):
    """
    Google Gemini implementation.

    Responsibilities:
    - Initialize Gemini client
    - Generate responses using structured output schemas
    - Handle API errors
    """

    DEFAULT_MODEL = "gemini-2.5-flash"

    def __init__(
        self,
        api_key: str | None = None,
        model_name: str | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        key = api_key or (
            settings.GEMINI_API_KEY.get_secret_value()
            if settings.GEMINI_API_KEY
            else ""
        )

        if not key:
            raise GeminiServiceError(
                "GEMINI_API_KEY not found. Please configure your .env file."
            )

        self.model_name = (
            model_name or settings.GEMINI_MODEL or self.DEFAULT_MODEL
        )
        self.timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else settings.GEMINI_TIMEOUT_SECONDS
        )
        if self.timeout_seconds <= 0:
            raise GeminiServiceError("Gemini timeout must be positive.")

        timeout_ms = max(1, int(round(self.timeout_seconds * 1000)))

        try:
            self.client = genai.Client(
                api_key=key,
                http_options=types.HttpOptions(timeout=timeout_ms),
            )

            logger.info(
                "Gemini initialized successfully (%s, timeout=%.1fs)",
                self.model_name,
                self.timeout_seconds,
            )

        except Exception as exc:
            logger.exception("Failed to initialize Gemini.")

            raise GeminiServiceError(
                f"Gemini initialization failed: {exc}"
            ) from exc

    def generate(
        self,
        prompt: str,
        temperature: float = 0.3,
        max_output_tokens: int = 1024,
        *,
        system_instruction: str | None = None,
    ) -> GeminiResponse:
        """
        Generate structured response using Gemini.
        """

        if not prompt.strip():
            raise GeminiServiceError(
                "Prompt cannot be empty."
            )

        logger.info("Sending prompt to Gemini for structured output...")

        try:
            response = self.client.models.generate_content(
                model=self.model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=temperature,
                    max_output_tokens=max_output_tokens,
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_schema=GeminiResponse,
                ),
            )

            if response is None:
                raise GeminiServiceError(
                    "Gemini returned no response."
                )

            parsed = getattr(response, "parsed", None)

            if not parsed:
                raise GeminiServiceError(
                    "Gemini returned an empty or unparseable structured response."
                )

            logger.info("Gemini structured generation successful.")

            return parsed

        except (httpx.TimeoutException, TimeoutError) as exc:
            logger.warning(
                "Gemini request timed out after %.1fs.",
                self.timeout_seconds,
            )

            raise GeminiTimeoutError(
                "AI generation service timed out. Please try again."
            ) from exc

        except APIError as exc:
            logger.exception("Gemini API Error")

            raise GeminiServiceError(
                f"Gemini API Error: {exc}"
            ) from exc

        except Exception as exc:
            logger.exception("Unexpected Gemini error")

            raise GeminiServiceError(
                f"Unexpected Gemini error: {exc}"
            ) from exc
