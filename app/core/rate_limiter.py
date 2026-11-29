# pyrefly: ignore [missing-import]
from slowapi import Limiter

from app.services.quota_service import resolve_client_ip

limiter = Limiter(key_func=resolve_client_ip)