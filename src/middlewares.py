import time
from http import HTTPStatus

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from src.utils import logger


class LogRequest(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint):
        """Log requests."""
        if request.url.path != "/v1" or request.method != "POST":
            return await call_next(request)

        start_time = time.perf_counter()
        response = await call_next(request)
        process_time = time.perf_counter() - start_time

        log = logger.info if response.status_code == HTTPStatus.OK else logger.warning
        log(
            "%s %s: HTTP %s in %.2fs",
            request.method,
            request.url.path,
            response.status_code,
            process_time,
        )

        return response
