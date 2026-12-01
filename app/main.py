from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.apps import router as apps_router
from app.api.dashboard import router as dashboard_router
from app.config import get_settings
from app.db import dispose_engine
from app.proxy.middleware import AppHostMiddleware


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()  # fails fast if SECRET_KEY is missing
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    yield
    dispose_engine()


app = FastAPI(title="Small Cloud", lifespan=lifespan)
app.state.runtime = None
app.add_middleware(AppHostMiddleware)
app.include_router(apps_router)
app.include_router(dashboard_router)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
