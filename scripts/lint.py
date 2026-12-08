import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "src" / "barge"
NETWORK = {"request", "get", "post", "put", "delete", "head", "patch"}


def check(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    problems = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "requests"
            and node.func.attr in NETWORK
            and not any(k.arg == "timeout" for k in node.keywords)
        ):
            problems.append(f"{path}:{node.lineno}: requests.{node.func.attr} without timeout")
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            problems.append(f"{path}:{node.lineno}: bare except")
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "uakt" in node.value:
            problems.append(f"{path}:{node.lineno}: uakt literal")
    if (
        path.name not in {"akash.py", "client.py", "fake.py"}
        and "import requests" in path.read_text()
    ):
        problems.append(f"{path}: requests outside an allowed client")
    return problems


def main() -> int:
    problems = []
    for path in sorted(ROOT.rglob("*.py")):
        problems.extend(check(path))
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
