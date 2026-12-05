"""Per-request content logging policy; token usage accounting remains enabled."""

from contextlib import contextmanager
from contextvars import ContextVar

_content_logging = ContextVar('model_content_logging', default=True)


def content_logging_enabled():
    return _content_logging.get()


@contextmanager
def without_model_content_logging():
    token = _content_logging.set(False)
    try:
        yield
    finally:
        _content_logging.reset(token)


def error_detail(error):
    if not content_logging_enabled():
        return type(error).__name__
    return f'{type(error).__name__}: {error}'
