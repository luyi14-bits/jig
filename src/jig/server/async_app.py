"""轻量 FastAPI 服务，技能目录由部署方配置。"""

from __future__ import annotations

from .. import __version__
from ..runtime import protect_scoped_service, runtime_options
from ..orchestrator.dispatcher import Dispatcher

try:
    from fastapi import FastAPI
except ImportError:
    app = None
else:
    from pydantic import BaseModel, ConfigDict, Field

    app = FastAPI(title="Jig API", version=__version__)
    protect_scoped_service(app)

    class ExecuteRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        prompt: str = Field(min_length=1, max_length=102400, pattern=r"\S")

    @app.post("/execute")
    def execute(request: ExecuteRequest) -> dict[str, str]:
        # FastAPI runs synchronous routes in a worker, including skill loading.
        result = Dispatcher(**runtime_options()).dispatch(request.prompt, include_repo=False)
        if getattr(result, "status", None) in {"pending", "failed", "rejected"}:
            return {"result": result.summary, "session_id": result.session_id, "status": result.status}
        return {"result": result.summary}

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": app.version}
