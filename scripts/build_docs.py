"""Generate a data-only bundle without importing optional runtime dependencies."""

import ast
import json
import re
import sys
import tomllib
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sections = []
for path, marker in [("docs/guide.md", "# "), ("README.md", "## ")]:
    source = (root / path).read_text(encoding="utf-8")
    for section in re.split("^" + marker, source, flags=re.M)[1:]:
        title, _, body = section.partition("\n")
        if (
            title in {"Run locally", "Cloud access", "Publishing documentation"}
            and path == "README.md"
        ):
            continue
        body = re.sub(
            r"\]\(examples/([^)]+)\)",
            r"](https://github.com/Rubinjo/redaxa-sdk/blob/main/examples/\1)",
            body,
        )
        body = body.replace("](docs/guide.md#", "](#")
        sections.append({"title": title, "body": body.strip()})

reference = []
for module in ("client", "documents", "policy", "session"):
    tree = ast.parse((root / "src/redaxa" / f"{module}.py").read_text(encoding="utf-8"))
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or cls.name.startswith("_"):
            continue
        lines = []
        for method in cls.body:
            if isinstance(method, ast.AnnAssign):
                lines.append(ast.unparse(method))
            if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if method.name.startswith("_") and method.name != "__init__":
                    continue
                method.body = [ast.Pass()]
                lines.append(ast.unparse(method).split(":\n")[0])
        if lines:
            reference.append(f"## {cls.name}\n\n~~~python\n" + "\n".join(lines) + "\n~~~")
sections.append({"title": "Python API", "body": "\n\n".join(reference)})
for sample in ("local.py", "telemetry.py", "observability.py"):
    code = (root / "examples" / sample).read_text(encoding="utf-8")
    url = f"https://github.com/Rubinjo/redaxa-sdk/blob/main/examples/{sample}"
    sections.append({"title": sample, "body": f"[View on GitHub]({url})\n\n~~~python\n{code}\n~~~"})
for item in sections:
    for snippet in re.findall(r"(?:~~~|\x60{3})python\n(.*?)(?:~~~|\x60{3})", item["body"], re.S):
        if item["title"] != "Python API":
            ast.parse(snippet)
version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
bundle = {"schema": 1, "version": version, "sections": sections}
Path(sys.argv[1]).write_text(json.dumps(bundle, indent=2), encoding="utf-8")
