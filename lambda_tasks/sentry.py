"""Sentry tracing/scope helpers for task execution.

This library does not initialise Sentry itself — the host application owns
``sentry_sdk.init(...)``. These helpers trace each task and attribute errors to
the running task rather than to the Lambda function name (set by
``AwsLambdaIntegration``) or to ``"--"`` (on AWS Batch, where no request or
Lambda integration is active).

Trace shape depends on whether a trace is already active:

* **Lambda** — ``AwsLambdaIntegration`` starts a transaction per invocation, so
  the task is traced as a **child span** of it. One transaction per invocation,
  with the task span nested inside — not a second, competing transaction.
* **Batch** (and anywhere nothing is active) — the task starts its **own root
  transaction**, so it is still traced on its own.

Why the child span matters: starting a nested *transaction* per task produced a
second transaction that inherited (rather than independently re-rolled) the
invocation's sampling decision, roughly doubling transaction volume and
defeating ``traces_sample_rate``. A child span is sent only if its parent
transaction is sampled, so sampling is respected.

Error attribution does not depend on the trace being sampled: the ``lambda_task``
scope tag carries the task name on every error event regardless.

SDK support
-----------
Requires sentry-sdk 3.0 or later (stream mode). ``start_span`` is both a root
(when nothing is active) and a child (when something is), and metadata is
attached to spans via ``set_attribute``.

Everything here degrades to a no-op when ``sentry_sdk`` is not installed or no
client is active, so the library has no hard dependency on Sentry.
"""

import contextlib
import os
from collections.abc import Iterator
from typing import Any

try:
    import sentry_sdk
except ImportError:
    sentry_sdk = None  # ty: ignore[invalid-assignment]


def _runtime_environment() -> str | None:
    """Return the environment the task is executing in, or ``None``.

    ``AWS_LAMBDA_FUNCTION_NAME`` on Lambda, ``AWS_BATCH_JQ_NAME`` (the Batch job
    queue the job was submitted to) on Batch. ``None`` when neither is present
    (e.g. local or eager execution).
    """
    return os.environ.get("AWS_LAMBDA_FUNCTION_NAME") or os.environ.get(
        "AWS_BATCH_JQ_NAME"
    )


def _start_task_root(*, task_name: str) -> Any:
    """Start and return the per-task span context manager.

    On SDK 3.0 ``start_span`` is automatically a root when nothing is active
    (e.g. AWS Batch) and a child of the active span otherwise (e.g. when
    ``AwsLambdaIntegration`` has started an invocation span), so no manual
    active-trace check is needed.

    Starting a child span rather than a nested root keeps sampling intact: a
    child is sent only if its parent is sampled, so one invocation yields one
    trace with the task span nested inside it.
    """
    return sentry_sdk.start_span(name=task_name)


def handler_error_scope(
    *, message_id: str | None = None
) -> "contextlib.AbstractContextManager[Any]":
    """Scope a handler-level failure's tags so a subsequent error *log* carries them.

    Pre-execution failures in the Lambda/Batch handler (malformed message,
    un-importable task, misconfiguration, cold-start errors) happen outside any
    task scope. The handler logs them at ERROR; with the host's
    ``LoggingIntegration(event_level=ERROR)`` that log becomes the Sentry event.
    Entering this context first tags an isolated scope so the resulting event is
    distinguishable (``lambda_task.handler_error``) and carries the message id.

    Usage::

        with handler_error_scope(message_id=...):
            logger.error("...", exc_info=True)

    A no-op (returns a null context) when ``sentry_sdk`` is unavailable or
    uninitialised.
    """
    if not (sentry_sdk and sentry_sdk.is_initialized()):
        return contextlib.nullcontext()

    @contextlib.contextmanager
    def _scope() -> Iterator[None]:
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("lambda_task.handler_error", True)
            if message_id is not None:
                scope.set_tag("lambda_task.message_id", message_id)
            yield

    return _scope()


@contextlib.contextmanager
def task_scope(*, task_name: str, message_id: str, n_retries: int) -> Iterator[None]:
    """Run the enclosed task body inside a per-task Sentry trace.

    Opens an isolated scope and traces the task — as a child span of the active
    invocation transaction on Lambda, or as its own root transaction when
    nothing is active (Batch). Records ``lambda_task``, ``lambda_task.message_id``,
    ``lambda_task.n_retries`` and (when derivable) ``lambda_task.runtime`` as
    both span metadata and scope tags, so errors are attributed to the task even
    when the trace is not sampled.

    The scope is isolated via ``new_scope`` so records processed one after
    another in the same Lambda invocation do not leak their task name into one
    another.

    A no-op when ``sentry_sdk`` is unavailable or uninitialised.
    """
    if not (sentry_sdk and sentry_sdk.is_initialized()):
        yield
        return

    runtime = _runtime_environment()

    with sentry_sdk.new_scope() as scope:
        # Attribute error events and the trace to the task via tags/attributes.
        # We deliberately do NOT call scope.set_transaction_name(task_name):
        # on Lambda the task runs inside the invocation transaction, and
        # renaming it (a) fights across sibling records in a batch and (b) on
        # SDK 3.0 stream mode corrupts the root-segment naming. The
        # ``lambda_task`` tag below is the reliable, version-independent
        # attribution; the task span itself is named after the task.
        scope.set_tag("lambda_task", task_name)
        scope.set_tag("lambda_task.message_id", message_id)
        scope.set_tag("lambda_task.n_retries", n_retries)
        if runtime:
            scope.set_tag("lambda_task.runtime", runtime)

        with _start_task_root(task_name=task_name) as span:
            span.set_attribute("lambda_task", task_name)
            span.set_attribute("lambda_task.message_id", message_id)
            span.set_attribute("lambda_task.n_retries", n_retries)
            if runtime:
                span.set_attribute("lambda_task.runtime", runtime)

            yield
