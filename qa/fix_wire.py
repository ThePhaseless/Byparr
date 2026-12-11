"""Two Playwright wire fixes for invisible-playwright 0.63.1, applied to the QA server at build time only."""
from importlib.metadata import distribution
from pathlib import Path

pkg = distribution('invisible-playwright')
if pkg.version != '0.63.1':
    raise SystemExit('Recheck upstream before applying the 0.63.1 protocol fixes')


def replace_once(file: str, old: str, new: str) -> None:
    path = Path(str(pkg.locate_file(f'invisible_playwright/_juggler/{file}')))
    source = path.read_text()
    if source.count(old) != 1:
        raise SystemExit(f'Unexpected {file}; refusing to patch')
    path.write_text(source.replace(old, new))


# An absent optional channel is omitted, never encoded as JSON null.
replace_once('server.py', '"parentFrame": parent_frame.channel if parent_frame else None,',
             '**({"parentFrame": parent_frame.channel} if parent_frame else {}),')
# Wait telemetry is one-way. A reply has no pending callback and disconnects the JS client.
replace_once('remote.py', '        msg_id = message.get("id")\n        try:',
             '        if message.get("method") == "__waitInfo__":\n            return\n        msg_id = message.get("id")\n        try:')
