from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class SelectorConfig(uvicorn.Config):
    def get_loop_factory(self):
        return asyncio.SelectorEventLoop


if __name__ == "__main__":
    config = SelectorConfig("apps.api.main:app", host="0.0.0.0", port=8001)
    uvicorn.Server(config).run()
