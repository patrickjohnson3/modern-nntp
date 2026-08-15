"""Public API for the synchronous modern-nntp client."""

from ._connection import (
    ActiveGroup,
    ArticleContent,
    ArticleIdentity,
    Connection,
    GreetingRejected,
    GroupSelection,
    HeaderValue,
    OverviewFormat,
    OverviewRecord,
    ProtocolError,
    connect,
    connect_tls,
)
from ._response import ResponseClass, StatusResponse

__all__ = (
    "ActiveGroup",
    "ArticleContent",
    "ArticleIdentity",
    "Connection",
    "GreetingRejected",
    "GroupSelection",
    "HeaderValue",
    "OverviewFormat",
    "OverviewRecord",
    "ProtocolError",
    "ResponseClass",
    "StatusResponse",
    "connect",
    "connect_tls",
)
