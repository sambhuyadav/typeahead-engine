"""
html_to_pdf.py
==============
Render a local HTML file to PDF via Chrome's DevTools Protocol (Page.printToPDF),
working around Chrome's ~8-page output cap by rendering in 8-page CHUNKS
(pageRanges) and stitching them with `pdfunite` (poppler).

Why: both `chrome --headless --print-to-pdf` AND a single CDP printToPDF call cap
output at ~8 pages on Chrome 149. Requesting explicit 8-page ranges stays under the
cap per call; we loop ranges until Chrome reports the start is past the last page,
then merge the parts into one PDF.

Usage:  python3 scripts/html_to_pdf.py <input.html> <output.pdf>
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

import websockets

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PORT = 9242
CHUNK = 8  # pages per printToPDF call (stay at/under Chrome's cap)


def _debugger_url() -> str:
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json") as r:
                targets = json.loads(r.read())
            for t in targets:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return t["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError("Chrome debugging endpoint did not come up")


async def _render_chunks(ws_url: str, parts_dir: str) -> list[str]:
    parts: list[str] = []
    async with websockets.connect(ws_url, max_size=None) as ws:
        mid = 0

        async def call(method, params=None):
            nonlocal mid
            mid += 1
            this_id = mid
            await ws.send(json.dumps({"id": this_id, "method": method, "params": params or {}}))
            while True:
                msg = json.loads(await ws.recv())
                if msg.get("id") == this_id:
                    return msg

        await call("Page.enable")
        await asyncio.sleep(0.6)  # let layout settle (system fonts, no JS)

        start = 1
        while True:
            rng = f"{start}-{start + CHUNK - 1}"
            msg = await call("Page.printToPDF", {
                "printBackground": True,
                "preferCSSPageSize": True,
                "displayHeaderFooter": False,
                "pageRanges": rng,
            })
            if "error" in msg:  # start is past the last page -> done
                break
            part = os.path.join(parts_dir, f"part_{start:03}.pdf")
            with open(part, "wb") as f:
                f.write(base64.b64decode(msg["result"]["data"]))
            parts.append(part)
            start += CHUNK
    return parts


def main() -> None:
    src, out = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2])
    profile = tempfile.mkdtemp()
    parts_dir = tempfile.mkdtemp()
    proc = subprocess.Popen(
        [CHROME, "--headless=new", "--disable-gpu", "--no-sandbox",
         f"--remote-debugging-port={PORT}", f"--user-data-dir={profile}",
         f"file://{src}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        ws_url = _debugger_url()
        parts = asyncio.run(_render_chunks(ws_url, parts_dir))
    finally:
        proc.terminate()

    if not parts:
        raise RuntimeError("no pages rendered")
    if len(parts) == 1:
        os.replace(parts[0], out)
    else:
        subprocess.run(["pdfunite", *parts, out], check=True)
    print(f"wrote {out} from {len(parts)} chunk(s)")


if __name__ == "__main__":
    main()
