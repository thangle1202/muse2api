"""Every local module the bridge imports must be copied into the image (2026-12-21: egress.py was missing, the new
container could not start and the updater rolled back)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_dockerfile_copies_every_imported_module():
    copy = (ROOT / "Dockerfile").read_text()
    modules = {p.stem for p in ROOT.glob("*.py")}
    used = set()
    for module in modules:
        used |= set(re.findall(r"^(?:from|import) (\w+)", (ROOT / f"{module}.py").read_text(), re.M)) & modules
    missing = sorted(m for m in used | {"app"} if not re.search(rf"\b{m}\.py\b", copy))
    assert not missing, f"Dockerfile does not copy: {missing}"


if __name__ == "__main__":
    test_dockerfile_copies_every_imported_module()
    print("ok")
