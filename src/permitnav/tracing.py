"""Tracing with OpenTelemetry (phase 3): one trace per question, sent to Langfuse.

Spans: `ask` (an API request) > `answer` > `retrieve` (> `embed`, `translate`, `embed`,
`rerank`) and `generate` (a model call; again when a reply is asked for a second time).
From the CLI, `answer` is the root. Model calls are Langfuse "generations" with model,
token usage and cost, so a trace's cost is the question's cost.

Two content modes. No setting can make the service record what other people write:
- `metadata` (the API, `permitnav ask`): lengths, timings, token counts, costs, the answer
  kind and the retrieved unit ids. Never the question, the answer, a translation, a prompt,
  a source's text or an error message. This is the privacy rule phase 6 builds on.
- `full`: the texts too. For eval commands, where every question is from the golden set,
  and for one API request at a time when it proved to be the maintainer's own (`request`,
  called by the API only for a request sent with MAINTAINER_TOKEN). The process-wide mode
  of the API stays `metadata`.

A request can also carry a conversation id and a user label (`request`): every span of the
trace then gets `langfuse.session.id` / `langfuse.user.id`, which is what Langfuse's
Sessions and Users pages group by. The conversation id is a random value made by the
browser; the only user label is "maintainer".

Exporters, from the environment: Langfuse when LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY
are set (LANGFUSE_HOST defaults to the EU region), a JSON-lines file when PERMITNAV_TRACE_FILE
is set (development only: anywhere else the service refuses to start with it),
neither otherwise (spans are then never recorded, at almost no cost). The provider
is installed once per process (OpenTelemetry allows one); `flush()` sends what is buffered.
Only questions are traced: a sampler drops every other HTTP request (health checks, scanners),
which FastAPI would otherwise trace (`keep_trace`). The CLI traces `ask`, and eval commands
only with `--trace` (`cli.traces`).

Plain OpenTelemetry, no vendor SDK: the backend is a configuration choice.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode

from permitnav.llm.port import LLM, Completion, CompletionRequest
from permitnav.textless import Misconfigured

TRACER = trace.get_tracer("permitnav")
LANGFUSE_EU = "https://cloud.langfuse.com"
CONTENT_MODES = ("metadata", "full")
_content = "metadata"
# One request's own settings (`request`): they travel with the request into worker threads
# that copy its context, and never reach another request.
_request_full: ContextVar[bool] = ContextVar("permitnav_trace_full", default=False)
_request_attributes: ContextVar[Mapping[str, str] | None] = ContextVar(
    "permitnav_trace_attributes", default=None
)


def content_mode() -> str:
    """The mode in force here: the process's, or "full" inside a request that asked for it."""
    return "full" if _request_full.get() else _content


@contextmanager
def request(
    *, full: bool = False, session: str | None = None, user: str | None = None
) -> Iterator[None]:
    """Settings for the spans started inside: `full` records the texts (only for the
    maintainer's own request, see the module text); `session` and `user` are put on every
    span as Langfuse's conversation and user."""
    attributes = {}
    if session:
        attributes["langfuse.session.id"] = session
    if user:
        attributes["langfuse.user.id"] = user
    was_full = _request_full.set(full)
    was_attributes = _request_attributes.set(attributes)
    try:
        yield
    finally:
        _request_attributes.reset(was_attributes)
        _request_full.reset(was_full)


def label(current: Span) -> None:
    """Put the versions and the request's conversation and user on a span that was started
    before `request` (the HTTP request's own span)."""
    if current.is_recording():
        set_attributes(current, **_versions)
        set_attributes(current, **(_request_attributes.get() or {}))


def trace_id(current: Span | None = None) -> str | None:
    """The id Langfuse knows the current trace by (32 hex characters), or None when the
    trace is not recorded (no exporter, or dropped by the sampler)."""
    context = (current or trace.get_current_span()).get_span_context()
    if not context.is_valid or not context.trace_flags.sampled:
        return None
    return format(context.trace_id, "032x")


def set_content_mode(mode: str) -> None:
    global _content
    if mode not in CONTENT_MODES:
        raise ValueError(f"trace content must be one of {CONTENT_MODES}, not {mode!r}")
    _content = mode


_provider: Any = None
# Put on every span of the process: which deployment and answer configuration made it
# (`set_versions`). Langfuse reads release and version per span, not per trace.
_versions: dict[str, str] = {}


def set_versions(release: str | None = None, version: str | None = None) -> None:
    """`release`: the deployed commit; `version`: the answer configuration
    (permitnav.versions). Names made by the code, never text from a person."""
    _versions.clear()
    if release:
        _versions["langfuse.release"] = release
    if version:
        _versions["langfuse.version"] = version


def tag(current: Span, *tags: str) -> None:
    """Descriptive labels for a trace (its answer kind, its topic), as Langfuse tags:
    something to filter by, not a score. On an open span only. They replace the tags set
    before, so all of a trace's tags are set together."""
    if tags and current.is_recording():
        current.set_attribute("langfuse.trace.tags", list(tags))


QUESTION_PATHS = ("/ask", "/ask/stream")


def keep_trace(name: str, attributes: Mapping[str, Any] | None = None) -> bool:
    """Whether a trace is worth recording, from its root span as it starts. FastAPI traces
    every request once a tracer is installed: health checks (every minute, from the uptime
    check, Docker and deploys) and internet scanners made ~97% of the traces and used half
    the Langfuse plan's monthly units in a day. Kept: questions (`POST /ask`) and every trace
    that does not start at an HTTP request (`answer`, `retrieve`, … from the CLI and evals).

    FastAPI names the span only by its method ("POST") when it starts and adds the route
    after routing, so the request is read from the start attributes, not the name."""
    attributes = attributes or {}
    method = attributes.get("http.request.method")
    if method is None:
        return True
    return method == "POST" and attributes.get("url.path") in QUESTION_PATHS


def _questions_only():
    from opentelemetry.sdk.trace.sampling import (
        Decision,
        ParentBased,
        Sampler,
        SamplingResult,
    )

    class RootByName(Sampler):
        def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None,
                          links=None, trace_state=None):  # fmt: skip
            keep = keep_trace(name, attributes)
            decision = Decision.RECORD_AND_SAMPLE if keep else Decision.DROP
            return SamplingResult(decision, attributes if keep else None, trace_state)

        def get_description(self) -> str:
            return "RootByName(questions only)"

    # a dropped root drops its children too (fastapi.endpoint, fastapi.serialization, …).
    # A caller's `traceparent` header decides nothing: a request that names a parent trace
    # is judged as any other, or a health check or a scanner could ask to be traced.
    return ParentBased(root=RootByName(), remote_parent_sampled=RootByName(),
                       remote_parent_not_sampled=RootByName())  # fmt: skip


def configure(service: str, content: str = "metadata") -> bool:
    """Set the content mode and, the first time, install a tracer provider with the
    exporters the environment asks for. True when spans are being exported."""
    global _provider
    set_content_mode(content)
    if _provider is not None:
        return True
    exporters = _exporters()
    if not exporters:
        return False
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({"service.name": service, "deployment.environment": _environment()})
    provider = TracerProvider(resource=resource, sampler=_questions_only())
    for exporter in exporters:
        provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    _provider = provider
    return True


def flush() -> None:
    """Send buffered spans (before a command exits, or the API shuts down)."""
    if _provider is not None:
        _provider.force_flush()


def _environment() -> str:
    return os.environ.get("PERMITNAV_ENV", "development")


def _exporters() -> list[Any]:
    exporters: list[Any] = []
    public = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    secret = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
    if public and secret:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        host = os.environ.get("LANGFUSE_HOST", "").strip() or LANGFUSE_EU
        exporters.append(
            OTLPSpanExporter(
                endpoint=langfuse_endpoint(host), headers=langfuse_headers(public, secret)
            )
        )
    if path := os.environ.get("PERMITNAV_TRACE_FILE", "").strip():
        if os.environ.get("PERMITNAV_ENV", "").strip() != "development":
            # A file of traces on a server is one more place to keep, back up and delete.
            # Said, not assumed: a server that sets no PERMITNAV_ENV is not a laptop.
            raise Misconfigured(
                "PERMITNAV_TRACE_FILE is for development only: set PERMITNAV_ENV=development"
                " with it, or unset it"
            )
        exporters.append(JsonLinesExporter(Path(path)))
    return exporters


def langfuse_endpoint(host: str) -> str:
    """Langfuse's OTLP/HTTP traces endpoint (it accepts no gRPC)."""
    return f"{host.rstrip('/')}/api/public/otel/v1/traces"


def langfuse_headers(public: str, secret: str) -> dict[str, str]:
    auth = base64.b64encode(f"{public}:{secret}".encode()).decode()
    return {
        "Authorization": f"Basic {auth}",
        # Without it, Langfuse may show directly ingested traces up to ~10 minutes late.
        "x-langfuse-ingestion-version": "4",
    }


class JsonLinesExporter:
    """Writes each finished span as one JSON line (local development, tests)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def export(self, spans: Sequence[Any]) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        with self._path.open("a", encoding="utf-8") as f:
            for span in spans:
                f.write(json.dumps(json.loads(span.to_json())) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


@contextmanager
def span(name: str, kind: str = "span", **attributes: Any) -> Iterator[Span]:
    """A span with a Langfuse observation type ("span", "retriever", "generation", …).
    Attribute values that are None are left out."""
    # Exceptions are recorded by type only: their messages can hold provider account
    # details or echo the question (OpenTelemetry's default records message and stack).
    with TRACER.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False
    ) as current:
        current.set_attribute("langfuse.observation.type", kind)
        set_attributes(current, **_versions)
        set_attributes(current, **(_request_attributes.get() or {}))
        set_attributes(current, **attributes)
        try:
            yield current
        except Exception as error:
            current.set_status(Status(StatusCode.ERROR, type(error).__name__))
            current.set_attribute("langfuse.observation.level", "ERROR")
            raise


def set_attributes(current: Span, **attributes: Any) -> None:
    for key, value in attributes.items():
        if value is None:
            continue
        if isinstance(value, dict):
            value = json.dumps(value, ensure_ascii=False)
        current.set_attribute(key, value)


def text(current: Span, *, input: Any = None, output: Any = None) -> None:
    """Record input and output texts, in full-content mode only (and only on a span that
    is still open: a request's own span can end before a worker thread is done with it)."""
    if content_mode() != "full" or not current.is_recording():
        return
    if input is not None:
        current.set_attribute("langfuse.observation.input", json.dumps(input, ensure_ascii=False))
    if output is not None:
        current.set_attribute("langfuse.observation.output", json.dumps(output, ensure_ascii=False))


def complete(llm: LLM, request: CompletionRequest, name: str) -> Completion:
    """A model call as a Langfuse generation: model, tokens, cost, finish reason."""
    with span(name, "generation", **{"gen_ai.request.model": request.model}) as current:
        current.set_attribute("gen_ai.request.max_tokens", request.max_tokens)
        if request.reasoning_effort:  # it changes latency, cost and the answer: a setting, not text
            current.set_attribute("permitnav.reasoning_effort", request.reasoning_effort)
        if request.response_schema is not None:  # a setting too: it changes the answers
            current.set_attribute("permitnav.structured", True)
        if policy := getattr(llm, "data_policy", ""):  # which endpoints may serve the call
            current.set_attribute("permitnav.data_policy", policy)
        text(current, input={"system": request.system, "messages": request.messages})
        completion = llm.complete(request)
        record_completion(current, completion)
        text(current, output=completion.text)
        return completion


def record_completion(current: Span, completion: Completion) -> None:
    set_attributes(
        current,
        **{
            "gen_ai.response.model": completion.model or None,
            "gen_ai.usage.input_tokens": completion.input_tokens,
            "gen_ai.usage.output_tokens": completion.output_tokens,
            "langfuse.observation.usage_details": {
                "input": completion.input_tokens,
                "output": completion.output_tokens,
            },
            "langfuse.observation.cost_details": (
                {"total": completion.cost_usd} if completion.cost_usd is not None else None
            ),
            "permitnav.finish_reason": completion.extra.get("finish_reason"),
        },
    )
