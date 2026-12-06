"""Bundle the offline slide deck with its styles, navigation and logos."""

from base64 import b64encode
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main():
    source = (ROOT / "deck.html").read_text(encoding="utf-8")
    theme = (ROOT / "theme.css").read_text(encoding="utf-8")
    script = (ROOT / "deck.js").read_text(encoding="utf-8")
    bundle = source.replace('<link rel="stylesheet" href="theme.css">', f"<style>\n{theme}</style>")
    bundle = bundle.replace('<script src="deck.js"></script>', f"<script>\n{script}</script>")
    for name, media_type in (
        ("zetta-scale-logo.svg", "image/svg+xml"),
        ("hermes-brand.png", "image/png"),
    ):
        asset = f"assets/{name}"
        data = b64encode((ROOT / asset).read_bytes()).decode("ascii")
        bundle = bundle.replace(f'src="{asset}"', f'src="data:{media_type};base64,{data}"')

    renders = ROOT / "renders"
    renders.mkdir(exist_ok=True)
    (renders / "reuse-first.html").write_bytes(bundle.encode("utf-8"))


if __name__ == "__main__":
    main()
