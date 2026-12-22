"""Run the bundled code-review role offline on a supplied snippet."""

from jig import Jig


def audit_code(file_path: str, code: str) -> str:
    """Use the file name only as a label. Never read or execute the snippet."""
    prompt = f"Review {file_path} for bugs and readability.\n\n{code}"
    result = Jig(api_key="").run_skill("Luyi14-code-review", prompt)
    if "PIPELINE_COMPLETED" not in result.decisions:
        raise RuntimeError(result.summary)
    return result.artifacts["output"]


if __name__ == "__main__":
    sample = "def average(values):\n    return sum(values) / len(values)"
    print(audit_code("example.py", sample))
