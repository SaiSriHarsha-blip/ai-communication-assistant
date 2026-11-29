import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.exception_handler import register_exception_handlers


def test_unhandled_exception_returns_safe_500_and_logs_exception(
    caplog,
):
    test_app = FastAPI()
    register_exception_handlers(test_app)

    @test_app.get("/test-unhandled-error")
    def trigger_unhandled_exception():
        raise RuntimeError("Sensitive internal failure detail")

    with caplog.at_level(
        logging.ERROR,
        logger="app.core.exception_handler",
    ):
        with TestClient(
            test_app,
            raise_server_exceptions=False,
        ) as client:
            response = client.get("/test-unhandled-error")

    assert response.status_code == 500
    assert response.json() == {
        "success": False,
        "error": "Internal Server Error",
    }

    assert "Sensitive internal failure detail" not in response.text

    assert any(
        record.name == "app.core.exception_handler"
        and record.exc_info is not None
        and "Sensitive internal failure detail" in record.getMessage()
        for record in caplog.records
    )
