import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.auth import AppError
from app.config import settings
from app.database import init_db
from app.middleware.rate_limit import RateLimitMiddleware
from app.redis_client import get_redis
from app.routers import auth, eval, orders, payments, riders, support
from app.workers.dispatch_worker import run_dispatch_worker_loop, run_sweeper_loop


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await get_redis()

    stop_event = asyncio.Event()
    tasks: list[asyncio.Task] = []
    if settings.RUN_EMBEDDED_WORKER:
        tasks.append(asyncio.create_task(run_dispatch_worker_loop(stop_event)))
        tasks.append(asyncio.create_task(run_sweeper_loop(stop_event)))

    try:
        yield
    finally:
        stop_event.set()
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(
    title="Tomato Live API",
    description="Real-time order dispatch, rider location tracking, payment webhooks, and grounded AI support.",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(RateLimitMiddleware)


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError):
    return JSONResponse(status_code=exc.status_code, content=exc.detail)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "Request validation failed",
                "details": exc.errors(),
            }
        },
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "error": {
                "code": "INTERNAL_SERVER_ERROR",
                "message": "An unexpected error occurred",
                "details": str(exc) if settings.ENV == "development" else None,
            }
        },
    )


@app.get("/", tags=["Health"])
async def root():
    return {
        "service": settings.APP_NAME,
        "status": "ok",
        "docs": "/docs",
        "health": "/health",
        "frontend": "https://tomato-live-ui.netlify.app",
    }


@app.get("/health", tags=["Health"])
async def health():
    redis = await get_redis()
    await redis.ping()
    return {"status": "ok", "service": settings.APP_NAME}


app.include_router(auth.router)
app.include_router(orders.router)
app.include_router(riders.router)
app.include_router(payments.router)
app.include_router(support.router)
app.include_router(eval.router)
