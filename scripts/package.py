"""Build a source plugin ZIP using a strict allowlist (never include credentials/runtime/cache)."""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(__file__).resolve().parents[1]
output = root / "dist/moodle-labs-0.3.2.zip"
output.parent.mkdir(exist_ok=True)
files = [
    root / name
    for name in (
        "plugin.json",
        "mcp.json",
        "README.md",
        "requirements.lock",
        "install.ps1",
        ".agents/plugins/marketplace.json",
    )
]
for directory in ("src", "skills", "scripts"):
    files.extend(
        p
        for p in (root / directory).rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix in {".py", ".ps1", ".md", ".yaml"}
    )
with ZipFile(output, "w", ZIP_DEFLATED) as archive:
    for path in sorted(files):
        archive.write(path, path.relative_to(root).as_posix())
print(output)
