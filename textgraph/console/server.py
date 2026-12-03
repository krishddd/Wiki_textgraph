"""``textgraph console`` — a local, zero-dependency web UI over the QueryEngine (G2).

A thin ``http.server`` wrapper around the pure :func:`textgraph.console.api.route`
function: it builds a :class:`QueryEngine` from a corpus (or a ``.duckdb`` snapshot),
binds to localhost, and serves the self-contained console page + JSON API. No external
frameworks; read-only by default. The only mutation is optional file ingestion, wired only
when ``allow_ingest`` is set (``--allow-ingest``): a ``POST /api/ingest`` writes the upload
into the corpus dir and hot-swaps a freshly-rebuilt engine. All the read logic lives in
:mod:`textgraph.console.api` and the ingest core in :mod:`textgraph.console.ingest`, both
unit-tested without a socket.
"""

from __future__ import annotations

import json
import tempfile
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from textgraph.console.annotations import AnnotationStore
from textgraph.console.api import route
from textgraph.console.session import SessionStore
from textgraph.l8_retrieval.engine import QueryEngine


def _now() -> str:
    """UTC timestamp for collaboration attribution (sidecar-only, never in graph.json)."""
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_console_embedder() -> Any:
    """Attach a dense embedder when EMBED_MODEL / TEXTGRAPH_EMBED_MODEL is set in env."""
    import os

    model = os.environ.get("TEXTGRAPH_EMBED_MODEL") or os.environ.get("EMBED_MODEL") or ""
    base_url = (
        os.environ.get("TEXTGRAPH_EMBED_BASE_URL")
        or os.environ.get("EMBED_BASE_URL")
        or os.environ.get("TEXTGRAPH_LLM_BASE_URL")
        or os.environ.get("MODEL_BASE_URL")
        or ""
    )
    if not (model and base_url):
        return None
    from textgraph.core.config import Config
    from textgraph.l8_retrieval.dense import resolve_text_embedder

    return resolve_text_embedder(
        Config(embed_backend="openai", embed_base_url=base_url, embed_model=model)
    )


def build_engine(source: str | Path) -> QueryEngine:
    """Build a QueryEngine from a corpus dir, a ``.duckdb`` file, or a built ``graph.json``.

    Passing a ``graph.json`` (or a build-output directory containing one) serves the
    *already-built* graph without re-running the pipeline — so an LLM-enriched build
    (``build --llm-extract``) shows all its relations in the UI, instead of the console
    silently rebuilding with the deterministic default.
    """
    embedder = _resolve_console_embedder()
    path = Path(source)
    if path.is_dir() and (path / "graph.json").is_file():
        path = path / "graph.json"  # a build-output dir -> serve its graph.json
    if path.is_file() and path.suffix == ".json":
        from textgraph.l9_artifacts.graph_json import load_graph_json

        nodes, edges = load_graph_json(path)
        return QueryEngine(nodes, edges, text_embedder=embedder)
    if path.is_file() and path.suffix == ".duckdb":
        from textgraph.store.duckdb_store import load_graph

        nodes, edges = load_graph(path)
        return QueryEngine(nodes, edges, text_embedder=embedder)
    from textgraph.pipeline import build

    result = build(path)
    return QueryEngine(result.nodes, result.edges, text_embedder=embedder)


@dataclass
class _State:
    """Server-held mutable state: the current engine + ingestion/auth config.

    Concurrency model: ``ThreadingHTTPServer`` serves each request on its own thread. Reads
    are safe — swapping ``engine`` is a single atomic reference assignment (GIL), so a reader
    sees either the old or the new engine, never a torn one. The only mutation, ingestion, is
    serialized by ``ingest_lock`` so two concurrent uploads can't race the rebuild/swap.
    """

    engine: QueryEngine
    source: str | None
    allow_ingest: bool
    cache_dir: str | None
    token: str | None = None
    analyst: str = ""  # declared identity for collaboration attribution (not a security boundary)
    ingest_lock: threading.Lock = field(default_factory=threading.Lock)
    sessions: SessionStore = field(default_factory=SessionStore)
    annotations: AnnotationStore = field(default_factory=lambda: AnnotationStore(None))


def _make_handler(state: _State) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, ctype: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: object) -> None:
            self._send(status, "application/json", json.dumps(payload, ensure_ascii=False).encode())

        def _route(self, params: dict[str, str]) -> None:
            parsed = urlparse(self.path)
            merged = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            merged.update(params)
            status, ctype, body = route(
                state.engine, parsed.path, merged, sessions=state.sessions, source=state.source
            )
            self._send(status, ctype, body)

        def _authed(self) -> bool:
            # Optional bearer-token auth (only enforced when --token was given). The page
            # itself is always served; only /api/* requires the token.
            if not state.token or not urlparse(self.path).path.startswith("/api/"):
                return True
            header = self.headers.get("Authorization", "")
            supplied = header[7:] if header.startswith("Bearer ") else ""
            if not supplied:
                supplied = parse_qs(urlparse(self.path).query).get("token", [""])[0]
            if supplied == state.token:
                return True
            self._json(401, {"error": "unauthorized"})
            return False

        def do_GET(self) -> None:
            if not self._authed():
                return
            path = urlparse(self.path).path
            # /api/config reports server-level flags the read-only route() can't know.
            if path == "/api/config":
                self._json(
                    200,
                    {
                        "ingest": state.allow_ingest,
                        "auth": bool(state.token),
                        "annotate": True,  # annotations are always available (sidecar only)
                        "analyst": state.analyst,  # declared collaboration identity (may be "")
                    },
                )
                return
            if path == "/api/annotations":
                self._json(200, state.annotations.to_payload())
                return
            if path == "/api/collab":
                # The full collaboration overlay + a monotonic version for cheap poll-sync.
                self._json(200, state.annotations.payload(analyst=state.analyst))
                return
            if path == "/api/export":
                self._export()
                return
            if path == "/api/docs":
                from textgraph.console.ingest import list_documents

                docs = list_documents(state.source) if state.source else []
                self._json(200, {"docs": docs, "can_edit": state.allow_ingest and bool(docs)})
                return
            self._route({})

        def _export(self) -> None:
            # Save a graph.json snapshot of the CURRENT graph (reflects any in-UI ingest).
            # A corpus-dir console rebuilds from source for a complete artifact (with docs);
            # a .duckdb / no-source console serializes the live engine's nodes + edges.
            if state.source and Path(state.source).is_dir():
                from textgraph.pipeline import build_graph_bytes

                body = build_graph_bytes(Path(state.source))
            else:
                from textgraph.console.api import export_graph_bytes

                body = export_graph_bytes(state.engine)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Disposition", 'attachment; filename="graph.json"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            if not self._authed():
                return
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(length) if length else b""
            if parsed.path == "/api/ingest":
                self._ingest(raw)
                return
            if parsed.path == "/api/remove":
                self._remove(raw)
                return
            if parsed.path == "/api/annotate":
                self._annotate(raw)
                return
            if parsed.path == "/api/assign":
                self._assign(raw)
                return
            # Other POSTs (the chat) carry JSON/urlencoded params merged into route().
            params: dict[str, str] = {}
            if raw:
                ctype = self.headers.get("Content-Type", "")
                try:
                    if "application/json" in ctype:
                        params = {str(k): str(v) for k, v in json.loads(raw).items()}
                    else:
                        params = {k: v[0] for k, v in parse_qs(raw.decode("utf-8")).items()}
                except (ValueError, UnicodeDecodeError):
                    params = {}
            self._route(params)

        def _ingest(self, raw: bytes) -> None:
            if not state.allow_ingest or not state.source:
                self._json(
                    403, {"ok": False, "error": "ingestion disabled (start with --allow-ingest)"}
                )
                return
            from textgraph.console.chat import forget
            from textgraph.console.ingest import ingest_files, parse_multipart

            uploads = parse_multipart(self.headers.get("Content-Type", ""), raw)
            if not uploads:
                self._json(400, {"ok": False, "error": "no files in request"})
                return
            # Serialize ingests so two concurrent uploads can't race the rebuild + swap.
            with state.ingest_lock:
                before = {state.engine._name(n) for n in state.engine._entity_ids}
                res = ingest_files(state.source, uploads, cache_dir=state.cache_dir)
                if not res.ok:
                    self._json(
                        400, {"ok": False, "error": "no accepted files", "rejected": res.rejected}
                    )
                    return
                old = state.engine
                state.engine = QueryEngine(res.nodes, res.edges)
                forget(old)  # the swapped-out engine's cached reasoner is now stale
                state.sessions.clear()  # node ids may have changed; drop stale conversation memory
                after = {state.engine._name(n) for n in state.engine._entity_ids}
            self._json(
                200,
                {
                    "ok": True,
                    "written": res.written,
                    "rejected": res.rejected,
                    "added_entities": sorted(after - before),
                },
            )

        def _remove(self, raw: bytes) -> None:
            if not state.allow_ingest or not state.source:
                self._json(403, {"ok": False, "error": "editing disabled (start --allow-ingest)"})
                return
            try:
                name = str(json.loads(raw or b"{}").get("name", ""))
            except (ValueError, UnicodeDecodeError):
                name = ""
            if not name:
                self._json(400, {"ok": False, "error": "no document name given"})
                return
            from textgraph.console.chat import forget
            from textgraph.console.ingest import remove_document

            with state.ingest_lock:
                res = remove_document(state.source, name, cache_dir=state.cache_dir)
                if not res.ok:
                    self._json(404, {"ok": False, "error": f"cannot remove: {name}"})
                    return
                old = state.engine
                state.engine = QueryEngine(res.nodes, res.edges)
                forget(old)
                state.sessions.clear()  # drop conversation memory tied to the old graph
            self._json(200, {"ok": True, "removed": name, "nodes": len(res.nodes)})

        def _annotate(self, raw: bytes) -> None:
            # Annotations are a sidecar overlay; they never touch graph.json, so they're always
            # allowed (no --allow-ingest gate). Body: {node, status, note}. Attribution comes
            # from the server's declared analyst, stamped with the write time.
            try:
                body = json.loads(raw or b"{}")
            except (ValueError, UnicodeDecodeError):
                self._json(400, {"ok": False, "error": "invalid JSON"})
                return
            node = str(body.get("node", "")).strip()
            if not node:
                self._json(400, {"ok": False, "error": "no node id"})
                return
            stored = state.annotations.set(
                node,
                status=str(body.get("status", "none")),
                note=str(body.get("note", "")),
                author=state.analyst,
                at=_now(),
            )
            self._json(
                200,
                {
                    "ok": True,
                    "node": node,
                    "annotation": stored,
                    "version": state.annotations.version,
                },
            )

        def _assign(self, raw: bytes) -> None:
            # Assign an entity to an analyst (sidecar only). Body: {node, analyst}.
            try:
                body = json.loads(raw or b"{}")
            except (ValueError, UnicodeDecodeError):
                self._json(400, {"ok": False, "error": "invalid JSON"})
                return
            node = str(body.get("node", "")).strip()
            if not node:
                self._json(400, {"ok": False, "error": "no node id"})
                return
            assignee = state.annotations.assign(
                node, str(body.get("analyst", "")), author=state.analyst, at=_now()
            )
            self._json(
                200,
                {
                    "ok": True,
                    "node": node,
                    "assignee": assignee,
                    "version": state.annotations.version,
                },
            )

        def log_message(self, *args: object) -> None:
            pass  # keep the console quiet

    return Handler


def _autoconfig_ollama() -> None:  # pragma: no cover - probes local Ollama daemon
    """Auto-detect a running local Ollama server on 127.0.0.1:11434 when no LLM env is set."""
    import os
    import urllib.request

    if os.environ.get("MODEL_BASE_URL") or os.environ.get("TEXTGRAPH_LLM_BASE_URL"):
        return
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:11434/api/tags", timeout=0.6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return
    names = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
    if not names:
        return
    embed_m = next((n for n in names if "embed" in n), "")
    chat_m = next(
        (n for n in names if "embed" not in n and "guard" not in n),
        names[0],
    )
    os.environ.setdefault("NO_PROXY", "localhost,127.0.0.1")
    os.environ["MODEL_BASE_URL"] = "http://127.0.0.1:11434/v1"
    os.environ["MODEL_NAME"] = chat_m
    os.environ.setdefault("API_KEY", "ollama")
    if embed_m:
        os.environ.setdefault("EMBED_BASE_URL", "http://127.0.0.1:11434/v1")
        os.environ.setdefault("EMBED_MODEL", embed_m)
    print(f"Ollama auto-connected: chat={chat_m}" + (f" · embed={embed_m}" if embed_m else ""))


def serve(
    engine: QueryEngine,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    source: str | Path | None = None,
    allow_ingest: bool = False,
    token: str | None = None,
    annotations_path: str | Path | None = None,
    analyst: str = "",
) -> None:  # pragma: no cover - binds a socket
    """Serve the console until interrupted (Ctrl-C).

    Pass ``source`` + ``allow_ingest=True`` to enable file-attach ingestion; ``token`` turns
    on bearer-token auth on ``/api/*`` (recommended before binding a non-localhost host);
    ``annotations_path`` persists the collaboration overlay (annotations + assignments) to a
    sidecar JSON (never touches ``graph.json``); ``analyst`` is the declared identity stamped on
    this console's edits (collaboration attribution, not a security boundary).
    """
    from textgraph.console.annotations import AnnotationStore

    _autoconfig_ollama()
    cache_dir = tempfile.mkdtemp(prefix="tg-console-") if (allow_ingest and source) else None
    state = _State(engine, str(source) if source else None, allow_ingest, cache_dir, token)
    state.analyst = analyst.strip()[:120]
    state.annotations = AnnotationStore(annotations_path)
    server = ThreadingHTTPServer((host, port), _make_handler(state))
    extra = ("  · ingest ON" if state.allow_ingest else "") + ("  · auth ON" if token else "")
    print(f"TextGraph console: http://{host}:{port}  (Ctrl-C to stop){extra}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
