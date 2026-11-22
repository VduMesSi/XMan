from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

from .proxy.pac import PacBuilder

app = FastAPI(title="Xray Manager PAC", docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/pac", response_class=PlainTextResponse)
async def pac() -> str:
    return PacBuilder(
        Path(os.getenv("GEO_DIR", "/opt/xray-manager/geo")),
        os.getenv("NAS_LAN_HOST", "192.168.2.222"),
        7578,
    ).render()


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "xray-manager-pac"}
