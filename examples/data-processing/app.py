"""Exercise the four-stage planning workflow on a dataset description offline."""

from jig import Jig


def analyze_dataset(description: str) -> str:
    """Plan a workflow from text only. No CSV files are opened or transformed."""
    result = Jig(api_key="").run_result(
        f"Suggest validation and processing steps for this dataset:\n{description}",
        include_repo=False,
    )
    if result.status not in {"mock", "completed"}:
        raise RuntimeError(result.summary)
    return f"{' -> '.join(result.completed_steps)}\n{result.output}"


if __name__ == "__main__":
    print(analyze_dataset("CSV with 10k rows and columns date, revenue, user_id and region."))
