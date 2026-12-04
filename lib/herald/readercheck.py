"""Check public-facing text against the reader it is actually for.

Writing for the wrong reader was the user's most frequent correction in
November 2026: website copy saying the data shown is made up, a store page
calling itself "a normal Mac app", a specific person's texting stats on a
public screenshot, "just for fun, not science" on a story card. The rule was
added to the constitution on 17 November and corrected four more times by 1
December. A rule read at the start of a long session fades; a check run at the
moment of publishing does not.

`check()` takes a file or a URL and the reader's name, gathers the visible text,
and asks the configured engine (one call through think.think, at publish time
only) to quote every sentence that reader would not miss or that is written for
the person who commissioned the work. The user's own recorded cases (the
"Writing for the reader" section of identity/preferences.md, if present) go in
the prompt so the judgment matches theirs, not a generic style guide.
"""

from __future__ import annotations

import pathlib
import re

from . import config

SCHEMA = {
    "type": "object",
    "properties": {"findings": {"type": "array", "items": {
        "type": "object",
        "properties": {"quote": {"type": "string"}, "why": {"type": "string"},
                       "fix": {"type": "string"}},
        "required": ["quote", "why", "fix"]}}},
    "required": ["findings"],
}

PROMPT = """You are checking text that is about to be published. Its actual reader is: {reader}.

Quote every sentence or phrase that this reader would not miss if it were cut, or
that is written for the person who commissioned the work rather than for this
reader. Typical cases: how it was made or who/what built it; internal mechanics
and implementation details the reader cannot use; disclaimers that an image or
example is illustrative, simulated or made up; facts already implied by the
thing existing (a listed project was finished, a shown feature works); the
brief's own reasons ("so it goes viral"); options or instructions the reader
cannot act on; private specifics from the author's life presented as examples;
hedges and jokes that undercut the product to this reader.

Do not flag technical vocabulary the reader would know, or real information the
reader needs. Quote exactly. For each, say why this reader would not miss it and
give a concrete fix (usually: cut it, or the rewritten sentence). Return an
empty list if nothing qualifies.
{cases}
TEXT
----
{text}
"""


def user_cases() -> str:
    path = config.IDENTITY / "preferences.md"
    try:
        text = path.read_text()
    except OSError:
        return ""
    m = re.search(r"^## Writing for the reader\s*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    if not m:
        return ""
    return ("\nThe owner's own past corrections, which show what they mean:\n"
            + m.group(1).strip()[:6000] + "\n")


def gather(source: str) -> str:
    if re.match(r"https?://", source):
        from playwright.sync_api import sync_playwright  # noqa: PLC0415
        from . import preview  # noqa: PLC0415
        host, ip = preview.identity()
        args = ["--no-sandbox"] + ([f"--host-resolver-rules=MAP {host} {ip}"] if host and ip else [])
        with sync_playwright() as p:
            browser = p.chromium.launch(args=args)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.goto(source, wait_until="load", timeout=30000)
            page.wait_for_timeout(2000)
            # Visible text plus the words a crawler, a screen reader or a link preview sees.
            text = page.evaluate("""() => {
                const meta = [...document.querySelectorAll('title,meta[name=description],'
                  + 'meta[property^="og:"],img[alt]')].map(e => e.alt || e.content || e.textContent);
                return document.body.innerText + '\\n\\n' + meta.filter(Boolean).join('\\n');
            }""")
            browser.close()
            return text
    raw = pathlib.Path(source).expanduser().read_text(errors="replace")
    if source.endswith((".html", ".htm")):
        raw = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", raw)
        raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    return re.sub(r"[ \t]+", " ", raw)


def check(source: str, reader: str) -> list[dict]:
    from . import think  # noqa: PLC0415
    text = gather(source).strip()
    if not text:
        raise RuntimeError(f"no text found in {source}")
    prompt = PROMPT.format(reader=reader, cases=user_cases(), text=text[:60000])
    r = think.think(prompt, label="reader-check", json_schema=SCHEMA, effort="medium")
    if not r.ok:
        raise RuntimeError(r.error or "reader check failed")
    data = r.json()
    if data is None:
        raise RuntimeError("the reader check did not return JSON")
    return data.get("findings", [])
