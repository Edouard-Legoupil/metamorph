"""An abandoned request is not an application error.

Starlette's ``BaseHTTPMiddleware`` raises ``RuntimeError("No response returned.")``
when the downstream app finished without sending a response — which is what a
client disconnect looks like from inside the server. The global handler logged it
with a full traceback at ERROR, so every font a browser abandoned mid-load
produced an alarming stack trace. In one restart, twenty of those buried the
errors that mattered.
"""

from __future__ import annotations

import asyncio

from app.core.errors import _client_disconnected, STATUS_CLIENT_CLOSED


def test_starlette_no_response_returned_is_a_disconnect():
    assert _client_disconnected(RuntimeError("No response returned."))


def test_a_disconnect_inside_an_exception_group_is_recognised():
    """The real shape: ExceptionGroup(TaskGroup) wrapping the RuntimeError."""

    inner = RuntimeError("No response returned.")
    grouped = ExceptionGroup("unhandled errors in a TaskGroup", [inner])
    assert _client_disconnected(grouped)


def test_a_cancelled_request_is_a_disconnect():
    assert _client_disconnected(asyncio.CancelledError())


def test_a_cause_chain_is_followed():
    """The disconnect can be wrapped by a middleware's own error."""

    class ClientDisconnect(Exception):
        pass

    wrapper = RuntimeError("middleware gave up")
    wrapper.__cause__ = ClientDisconnect()
    assert _client_disconnected(wrapper)


def test_the_uvicorn_client_disconnect_type_is_recognised():
    class ClientDisconnect(Exception):
        """Stands in for uvicorn.protocols.utils.ClientDisconnect."""

    assert _client_disconnected(ClientDisconnect())


def test_a_real_application_error_is_not_mistaken_for_a_disconnect():
    """The guard must not swallow bugs.

    Every one of these is an ordinary failure that must still be logged as an
    error with its traceback. ``ConnectionError`` is the important case: a
    dependency that cannot be reached looks superficially like a caller that
    left, and hiding it behind a debug line would be exactly the wrong trade.
    """
    for error in [
        ValueError("bad input"),
        KeyError("missing"),
        RuntimeError("No response from the embedding server"),
        ConnectionError("embedding server refused the connection"),
        TimeoutError("upstream timed out"),
    ]:
        assert not _client_disconnected(error), error


def test_the_status_is_the_conventional_client_closed_code():
    assert STATUS_CLIENT_CLOSED == 499
