"""Render a validated preview as one read-only HTML file."""

from __future__ import annotations

import base64
import hashlib
import json
from importlib.resources import files
from pathlib import Path

from platformdirs import user_cache_dir

from marvin_pilot.atomic import atomic_write_bytes, exclusive_write_bytes
from marvin_pilot.errors import PlanSemanticError
from marvin_pilot.visualizer import PlanView


def _sha256(content: bytes) -> str:
    return base64.b64encode(hashlib.sha256(content).digest()).decode("ascii")


def snapshot_bytes(view: PlanView, *, existing_subtasks: str, pinned_account: str | None) -> bytes:
    assets = files("marvin_pilot.visualizer_assets")
    template = assets.joinpath("index.html").read_text(encoding="utf-8")
    script = assets.joinpath("app.js").read_text(encoding="utf-8")
    style = assets.joinpath("styles.css").read_text(encoding="utf-8")
    # The browser normalizes CRLF when parsing HTML. Hash the inlined text itself.
    script_hash = _sha256(script.encode("utf-8"))
    style_hash = _sha256(style.encode("utf-8"))
    csp = (
        f"default-src 'none'; script-src 'sha256-{script_hash}'; "
        f"style-src 'sha256-{style_hash}'; img-src data:; connect-src 'none'; "
        "base-uri 'none'; form-action 'none'"
    )
    image = base64.b64encode(assets.joinpath("favicon-64.png").read_bytes()).decode("ascii")
    image_url = f"data:image/png;base64,{image}"
    # This block is data, not executable JavaScript. Escape '<' so even a plan
    # title containing a script end tag cannot escape into the document.
    payload = json.dumps(
        {
            "plan": view.to_dict(),
            "existing_subtasks": existing_subtasks,
            "pinned_account": pinned_account,
        },
        separators=(",", ":"),
    ).replace("<", r"\u003c")
    return (
        template.replace(
            '<meta charset="utf-8">',
            f'<meta charset="utf-8">\n'
            f'    <meta http-equiv="Content-Security-Policy" content="{csp}">\n'
            '    <meta name="referrer" content="no-referrer">',
            1,
        )
        .replace('href="favicon-64.png"', f'href="{image_url}"', 1)
        .replace('src="marvin-pilot.png"', f'src="{image_url}"', 1)
        .replace('<link rel="stylesheet" href="styles.css">', f"<style>{style}</style>", 1)
        .replace('<script src="app.js" defer></script>', "", 1)
        .replace(
            "</body>",
            f'<script id="snapshot-data" type="application/json">{payload}</script>\n'
            f"<script>{script}</script>\n  </body>",
            1,
        )
        .encode("utf-8")
    )


def write_snapshot(content: bytes, *, output: Path | None = None) -> Path:
    if output is not None:
        if output.suffix.lower() != ".html":
            raise PlanSemanticError("--output must be an .html file")
        # An explicit destination is in a caller-owned directory; do not change
        # that directory's permissions or overwrite an existing file.
        path = output.expanduser().absolute()
        try:
            exclusive_write_bytes(path, content, private_parent=False)
        except FileExistsError as exc:
            raise PlanSemanticError(f"snapshot already exists: {path}") from exc
        return path
    digest = hashlib.sha256(content).hexdigest()
    path = Path(user_cache_dir("marvin-pilot")) / "previews" / f"preview-{digest}.html"
    atomic_write_bytes(path, content)
    return path.absolute()
