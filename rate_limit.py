"""
Rate limiter for FastAPI. Use default_limits for global cap; override per-route with @limiter.limit().
"""
from slowapi import Limiter
from slowapi.util import get_remote_address

limiter = Limiter(
    key_func=get_remote_address,
    default_limits=["200/minute"],
)
