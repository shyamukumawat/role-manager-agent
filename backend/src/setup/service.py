"""Setup templates: CloudFormation YAML files in `settings.setup_templates_dir`.

Only names matching NAME_PATTERN that are regular files directly inside the directory are served;
anything else (traversal, absolute paths, symlinks out of the directory) is `template_not_found`.
"""

import re
from pathlib import Path

from src.common.errors import NotFound
from src.config import get_settings
from src.setup.schemas import TemplateOut

NAME_PATTERN = re.compile(r"^[a-z0-9-]+\.yaml$")
_BLOCK_INDICATORS = re.compile(r"^[>|][+-]?\d*$")


def _templates_dir() -> Path:
    return Path(get_settings().setup_templates_dir)


def _not_found(name: str) -> NotFound:
    return NotFound("Setup template not found", code="template_not_found",
                    details={"name": name[:200]})


def resolve_template(name: str) -> Path:
    if not NAME_PATTERN.fullmatch(name):
        raise _not_found(name)
    base = _templates_dir().resolve()
    path = (base / name).resolve()
    if path.parent != base or not path.is_file():
        raise _not_found(name)
    return path


def parse_description(text: str) -> str | None:
    """The top-level `Description:` of a CloudFormation template (plain, quoted or a > / | block).
    Simple text parsing, not a YAML parser."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not line.startswith("Description:"):
            continue
        value = line[len("Description:"):].strip()
        if value and not _BLOCK_INDICATORS.match(value):
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            return value or None
        literal = value.startswith("|")
        block: list[str] = []
        for nxt in lines[i + 1:]:
            if nxt.strip() and not nxt[:1].isspace():
                break  # next top-level key
            block.append(nxt.strip())
        while block and not block[-1]:
            block.pop()
        joined = "\n".join(block) if literal else " ".join(b for b in block if b)
        return joined.strip() or None
    return None


def list_templates() -> list[TemplateOut]:
    base = _templates_dir()
    if not base.is_dir():
        return []
    items = []
    for path in sorted(base.iterdir()):
        if not NAME_PATTERN.fullmatch(path.name) or not path.is_file():
            continue
        try:
            resolved = resolve_template(path.name)
            description = parse_description(resolved.read_text(encoding="utf-8",
                                                               errors="replace"))
        except NotFound:
            continue
        items.append(TemplateOut(name=path.name, size=resolved.stat().st_size,
                                 description=description))
    return items


def read_template(name: str) -> bytes:
    return resolve_template(name).read_bytes()
