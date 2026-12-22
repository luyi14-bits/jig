"""Offline review demo. Use the optional ASGI factory to expose POST /review."""

from jig import Jig


def review_code(code_snippet: str) -> dict:
    """Treat the snippet as text, even when a provider key exists locally."""
    result = Jig(api_key="").run_skill(
        "Luyi14-code-review", f"Review this Python snippet for readability:\n{code_snippet}"
    )
    if "PIPELINE_COMPLETED" not in result.decisions:
        raise RuntimeError(result.summary)
    return {"mock": result.artifacts["mock"], "output": result.artifacts["output"]}


def create_app():
    """Create the optional local API. Importing this module starts no listener."""
    from fastapi import FastAPI
    from pydantic import BaseModel, ConfigDict, Field

    class ReviewRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        code: str = Field(max_length=2000, pattern=r"\S")

    app = FastAPI(title="Jig offline review demo")

    @app.post("/review")
    def review(request: ReviewRequest) -> dict:
        return review_code(request.code)

    return app


if __name__ == "__main__":
    print(review_code("def add(a, b):\n    return a + b")["output"])
