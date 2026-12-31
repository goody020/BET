from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from history import router as history_router
from basketball import router as basketball_router
from app import app as api_app, engine, Base
from flutterwave import router as flutterwave_router
from picks import router as picks_router
from performance import router as performance_router
from admin import router as admin_router
from odds_guard_admin import router as odds_guard_router
from basketball_shadow import router as basketball_shadow_router
from basketball_multileague import router as basketball_league_router
from basketball_reference_capture import router as basketball_prices_router
from basketball_oddspapi_probe import router as basketball_oddspapi_router
from basketball_oddspapi_research import router as basketball_line_research_router
from basketball_points_shadow import router as basketball_points_research_router
from apisports_private_probe import router as api_basketball_private_router

import sports_models

from automation import start_scheduler, stop_scheduler, maybe_run_automation


api_app.include_router(flutterwave_router)
api_app.include_router(picks_router)
api_app.include_router(performance_router)
api_app.include_router(admin_router)
api_app.include_router(odds_guard_router)
api_app.include_router(history_router)
api_app.include_router(basketball_router)
api_app.include_router(basketball_shadow_router)
api_app.include_router(basketball_league_router)
api_app.include_router(basketball_prices_router)
api_app.include_router(basketball_oddspapi_router)
api_app.include_router(basketball_line_research_router)
api_app.include_router(basketball_points_research_router)
api_app.include_router(api_basketball_private_router)
Base.metadata.create_all(bind=engine)


web = FastAPI(title="CS/HTFT Platform")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

STATIC_DIR.mkdir(exist_ok=True)

web.mount("/api", api_app)
web.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@web.on_event("startup")
def on_startup():
    start_scheduler()


@web.on_event("shutdown")
def on_shutdown():
    stop_scheduler()


@web.get("/")
def root():
    maybe_run_automation()
    return RedirectResponse(url="/app")

@web.get("/sw.js")
def service_worker():
    return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript")

@web.get("/manifest.webmanifest")
def manifest():
    return FileResponse(STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")


@web.get("/app", response_class=HTMLResponse)
def app_page():
    maybe_run_automation()
    index_file = STATIC_DIR / "index.html"

    if not index_file.exists():
        return "<h1>Missing frontend file</h1><p>Create backend/static/index.html</p>"

    return index_file.read_text(encoding="utf-8")