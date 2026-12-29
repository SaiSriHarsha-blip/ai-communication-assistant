from typing import Union
from uuid import uuid4
import logging

# pyrefly: ignore [missing-import]
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    status,
)

from app.security.prompt_guard import contains_prompt_injection

from app.models.context import MessageContext
from app.models.message import MessageRequest, MessageResponse

from app.agents.communication_agent import CommunicationAgent
from app.agents.context_builder import ContextBuilder
from app.agents.intent_detector import IntentDetector
from app.agents.prompt_router import PromptRouter

from app.services.gemini_service import GeminiTimeoutError
from app.services.prompt_renderer import PromptRenderer
from app.services.llm_factory import LLMFactory
from app.services.message_generation_service import (
    MessageGenerationService,
)

from app.config import settings
from app.core.auth import AuthPrincipal, get_current_principal
from app.core.rate_limiter import limiter
from app.services.quota_service import (
    QuotaExceededError,
    QuotaService,
    QuotaServiceUnavailableError,
    get_quota_service,
    resolve_client_ip,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Messages"])


def get_communication_agent() -> CommunicationAgent:
    """
    Dependency provider for CommunicationAgent.
    """

    llm = LLMFactory().get_provider("gemini")

    message_generation_service = MessageGenerationService(
        prompt_router=PromptRouter(),
        prompt_renderer=PromptRenderer(),
        llm=llm,
    )

    return CommunicationAgent(
        intent_detector=IntentDetector(),
        context_builder=ContextBuilder(),
        message_generation_service=message_generation_service,
    )


@router.post(
    "/generate-message",
    response_model=Union[MessageContext, MessageResponse],
    summary="Generate AI Message",
)
@limiter.limit(settings.RATE_LIMIT)
def generate_message(
    request: Request,
    message_request: MessageRequest,
    principal: AuthPrincipal = Depends(get_current_principal),
    quota_service: QuotaService = Depends(get_quota_service),
    communication_agent: CommunicationAgent = Depends(
        get_communication_agent
    ),
):
    """
    Complete AI Communication workflow.
    """

    request_id = uuid4().hex[:12]

    try:
        platform_name = (
            message_request.platform.value
            if message_request.platform is not None
            else None
        )
        logger.info(
            "Message generation request received | request_id=%s role=%s platform=%s message_length=%d",
            request_id,
            principal.role,
            platform_name,
            len(message_request.message),
        )

        if contains_prompt_injection(message_request.message):
            logger.warning(
                "Prompt injection attempt detected | request_id=%s role=%s",
                request_id,
                principal.role,
            )

            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Potential prompt injection detected. Request rejected.",
            )

        context = communication_agent.prepare_context(message_request)
        if context.needs_clarification:
            return context

        client_ip = resolve_client_ip(request)
        reservation_id = str(uuid4())
        try:
            quota_service.consume_quota(
                principal, client_ip, reservation_id=reservation_id
            )
        except QuotaExceededError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=str(exc),
                headers={"Retry-After": str(exc.status.retry_after)},
            ) from exc
        except QuotaServiceUnavailableError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            ) from exc

        try:
            response = communication_agent.generate_from_context(message_request, context)
        except Exception:
            # Preserve the original generation error, even if the database is
            # unavailable. Settlement retries cannot decrement another request.
            try:
                quota_service.finish_quota(reservation_id, refund=True)
            except QuotaServiceUnavailableError:
                logger.error(
                    "Quota refund could not be confirmed | reservation_id=%s request_id=%s",
                    reservation_id, request_id,
                )
            raise

        # The response was generated successfully. Do not refund a completed
        # generation or turn successful output into an error if settlement fails.
        try:
            quota_service.finish_quota(reservation_id, refund=False)
        except QuotaServiceUnavailableError:
            logger.error(
                "Quota completion could not be confirmed | reservation_id=%s request_id=%s",
                reservation_id, request_id,
            )

        logger.info(
            "Workflow completed successfully | request_id=%s role=%s",
            request_id,
            principal.role,
        )

        return response

    except HTTPException:
        raise

    except GeminiTimeoutError as exc:
        logger.warning(
            "Message generation timed out | request_id=%s role=%s",
            request_id,
            principal.role,
        )

        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=str(exc),
        ) from exc

    except Exception:
        logger.exception(
            "Message generation failed | request_id=%s role=%s",
            request_id,
            principal.role,
        )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error.",
        )

