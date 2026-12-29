import logging

from app.agents.context_builder import ContextBuilder
from app.agents.intent_detector import IntentDetector
from app.models.context import MessageContext
from app.models.message import MessageRequest, MessageResponse
from app.services.message_generation_service import MessageGenerationService

logger = logging.getLogger(__name__)


class CommunicationAgentError(Exception):
    """Raised when the communication workflow fails."""


class CommunicationAgent:
    """Resolve message context, then generate only when clarification is complete."""

    def __init__(
        self,
        intent_detector: IntentDetector,
        context_builder: ContextBuilder,
        message_generation_service: MessageGenerationService,
    ) -> None:
        self.intent_detector = intent_detector
        self.context_builder = context_builder
        self.message_generation_service = message_generation_service

    def prepare_context(self, request: MessageRequest) -> MessageContext:
        """Resolve context without invoking the LLM or consuming quota."""
        detected = self.intent_detector.detect(request)
        result = self.context_builder.build_context(request=request, detected=detected)
        return MessageContext(
            **result["context"],
            needs_clarification=result["needs_clarification"],
            missing_fields=result["missing_fields"],
            question=result["question"],
        )

    def generate_from_context(
        self, request: MessageRequest, context: MessageContext
    ) -> MessageResponse:
        """Generate with a resolved context; callers must enforce quota first."""
        if context.needs_clarification:
            raise CommunicationAgentError("Cannot generate before clarification.")
        if any(value is None for value in (
            context.platform, context.relationship, context.language, context.tone
        )):
            raise CommunicationAgentError("Cannot generate with incomplete context.")

        messages = self.message_generation_service.generate(
            message=request.message,
            context=context.model_dump(mode="json", exclude_none=True),
        )
        logger.info("Generated %d message variants.", len(messages))
        return MessageResponse(
            original_message=request.message,
            messages=messages,
            detected_platform=context.platform,
            detected_relationship=context.relationship,
            detected_language=context.language,
            detected_tone=context.tone,
        )

    def process(self, request: MessageRequest) -> MessageContext | MessageResponse:
        """Run the workflow for callers outside the quota-enforcing API."""
        context = self.prepare_context(request)
        if context.needs_clarification:
            return context
        return self.generate_from_context(request, context)
