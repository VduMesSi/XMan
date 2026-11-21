from fastapi import FastAPI

app = FastAPI(
    title="Xray Manager",
    version="0.1.0",
    description="NAS-hosted Xray and IPv6 pool management.",
)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "xray-manager"}
