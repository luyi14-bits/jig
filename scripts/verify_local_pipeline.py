"""Opt-in integration check against an actual local Chat Completions server and encoder."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from jig import Jig, OpenAIProvider
from jig.adapters.model_gateway import ModelGateway
from jig.orchestrator.circuit_breaker import DriftDetector
from jig.orchestrator.memory import MemoryManager
from jig.orchestrator.semantic import OnnxEmbedder
from jig.settings import settings


class TracedProvider(OpenAIProvider):
    def __init__(self, model, endpoint):
        super().__init__(api_key="", model=model, base_url=endpoint, timeout=240)
        self.requests = []

    def chat(self, messages, **options):
        self.requests.append(messages)
        response = super().chat(messages, **options)
        if response.finish_reason != "stop" or not response.content.strip():
            raise RuntimeError("Incomplete model response")
        return response


def verify(directory: Path, endpoint: str, model: str) -> None:
    target = urlsplit(endpoint)
    if (target.scheme != "http" or target.hostname not in {"127.0.0.1", "::1"}
            or target.username or target.password or target.query or target.fragment or target.path.rstrip("/") != "/v1"):
        raise ValueError("Expected a loopback HTTP endpoint ending in /v1")
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "*"
    os.environ.pop("JIG_SKILLS_DIR", None)
    settings.flash_model = model
    encoder = OnnxEmbedder(directory)
    backend = TracedProvider(model, endpoint)
    query = "Reply with just one short English sentence about a blue bicycle parked by a lake. No other text."

    def application():
        memory = MemoryManager(scope="local:demo", recall=True, auto_summary=True, embedder=encoder,
                               summary_gateway=ModelGateway(backend), min_similarity=0.2)
        return Jig(provider=backend, memory=memory, recovery=True,
                   drift=DriftDetector(semantic_threshold=0.2, embedder=encoder))

    role = "Luyi14-pm-mentor"
    original = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="jig-live-") as temp:
        os.chdir(temp)
        try:
            for turn in (1, 2):
                app = application()
                if turn == 2:
                    hits = app.memory.search(role, query, session_id="probe")
                    if not hits or hits[0]["session_id"] != previous:
                        raise RuntimeError("The original session was not recalled")
                    print("Retrieved the previous session. Similarity", round(hits[0]["score"], 3), flush=True)
                result = app.run_result(query, include_repo=False)
                if (result.status != "completed" or len(result.completed_steps) != 4 or result.reassignments
                        or "bicy" not in result.output.lower() and "bike" not in result.output.lower()):
                    raise RuntimeError(f"Unexpected pipeline outcome at turn {turn}: {result.status}")
                event = app.memory.session(result.session_id)
                if not event or event["source"] != "flash" or len(backend.requests) != turn * 8:
                    raise RuntimeError("An inference was skipped, retried, or replaced by an excerpt")
                if turn == 2 and hits[0]["content"][:25] not in backend.requests[8][-1]["content"]:
                    raise RuntimeError("Retrieved memory was not passed to the model")
                previous = result.session_id
                print("Completed turn", turn, "with four roles and four local summaries", flush=True)
            other = MemoryManager(scope="local:other", recall=True, embedder=encoder)
            if other.search(role, query, session_id="other"):
                raise RuntimeError("Scoped memory crossed the user boundary")
            print("PASS: 16 local requests, cross-session recall and scope isolation")
        finally:
            os.chdir(original)


if __name__ == "__main__":
    verify(Path(os.environ["JIG_TEST_EMBEDDING_DIR"]).resolve(), os.environ["JIG_TEST_LOCAL_URL"],
           os.environ["JIG_TEST_LOCAL_MODEL"])
