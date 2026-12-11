# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==2.3.0"]
# ///
"""Drive the real stdio MCP; run after building the QA image."""

import asyncio
import json

from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    compose = str(Path(__file__).with_name('compose.yaml'))
    command = StdioServerParameters(command='docker', args=[
        'compose', '-p', 'byparrplus-qa', '-f', compose, 'run', '--rm', '-T', '--no-deps', 'browser',
    ])
    async with asyncio.timeout(120), stdio_client(command) as (reader, writer), ClientSession(reader, writer) as mcp:
        await mcp.initialize()
        async def tool(name, args):
            response = await mcp.call_tool(name, args)
            return '\n'.join(i.text for i in response.content if i.type == 'text'), response.is_error
        page, failed = await tool('browser_navigate', {'url': 'http://example.localhost:8010/'})
        assert not failed and 'Example Domain' in page, page
        typed, failed = await tool('browser_type', {'target': '#name', 'text': 'QA', 'element': 'Name'})
        assert not failed, typed
        clicked, failed = await tool('browser_click', {'target': '#save', 'element': 'Save'})
        assert not failed, clicked
        result, failed = await tool('browser_evaluate', {'function': "() => document.querySelector('output').textContent"})
        assert not failed and 'Saved: QA' in result, result
        denied, failed = await tool('browser_navigate', {'url': 'http://blocked.localhost:8010/'})
        assert failed or any(s in denied.lower() for s in ('blocked', 'forbidden', 'denied', '403')), denied
        assert 'heading "Example Domain"' not in denied, denied
        print(json.dumps({'allowed': 'Example Domain', 'interaction': 'Saved: QA', 'unlisted_origin': denied[:400]}))


if __name__ == '__main__':
    asyncio.run(main())
