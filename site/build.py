"""Build the public example into _site: the timeline page on made-up data, and the shop demo with a real Postgres in the browser."""
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT, URL = ROOT / "_site", "https://shivanshubyte.github.io/backstep-ai/"
ABOUT = "AI agents break things. Backstep puts back the files, rows and tables they touched, and keeps the work people did since."
HEAD = f"""<title>Backstep: undo what your AI agent did</title>
<meta name="description" content="{ABOUT}">
<meta property="og:title" content="Backstep: undo what your AI agent did"><meta property="og:description" content="{ABOUT}">
<meta property="og:type" content="website"><meta property="og:url" content="{URL}"><meta property="og:image" content="{URL}preview.png"><meta name="twitter:card" content="summary_large_image">"""


def swap(text, old, new):
    assert text.count(old) == 1, f"timeline.html changed: expected one {old!r}"
    return text.replace(old, new)


shutil.rmtree(OUT, ignore_errors=True)
shutil.copytree(ROOT / "demo", OUT / "shop")
page = (ROOT / "backstep/web/timeline.html").read_text()
page = swap(page, "<title>Backstep</title>", HEAD)
page = swap(page, "<script>\n", '<script src="example.js"></script>\n<script>\n')
page = swap(page, "document.title = `${d.project}, Backstep`; ", "")
(OUT / "index.html").write_text(page)
for f in [ROOT / "site/example.js", ROOT / "site/preview.png", *(ROOT / "backstep/web").glob("*-LICENSE.txt")]:
    shutil.copy(f, OUT)
print(f"Built {OUT}")
