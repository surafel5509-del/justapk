import os
import re
import shutil
import tempfile
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from justapk import APKDownloader

app = FastAPI(title="JustAPK API", version="1.0.0",
              description="HTTP API for the JustAPK multi-source Android app search and download engine.")

origins = [x.strip() for x in os.getenv("CORS_ORIGINS", "*").split(",") if x.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if "*" in origins else origins,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

API_KEY = os.getenv("API_KEY", "").strip()
downloader = APKDownloader(auto_convert_xapk=False)
PACKAGE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{1,254}$")


def authorize(x_api_key: str | None = Header(default=None)):
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="A valid X-API-Key header is required.")


def check_package(package: str) -> str:
    package = package.strip()
    if not PACKAGE_RE.fullmatch(package):
        raise HTTPException(status_code=422, detail="Invalid Android package name.")
    return package


class DownloadRequest(BaseModel):
    package: str = Field(min_length=3, max_length=255)
    source: str | None = None
    version: str | None = None


@app.get("/")
def root():
    return {"name": "JustAPK API", "status": "online", "docs": "/docs",
            "endpoints": ["/health", "/search?q=telegram", "/info/{package}", "/sources", "/download"]}


@app.get("/health")
def health():
    return {"status": "ok", "sources": downloader.source_names}


@app.get("/sources", dependencies=[Depends(authorize)])
def sources():
    return {"sources": downloader.source_names}


@app.get("/search", dependencies=[Depends(authorize)])
def search(q: str = Query(min_length=2, max_length=100), source: str | None = None):
    try:
        results = downloader.search(q, source=source)
        return {"query": q, "results": [app.to_dict() for app in results]}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/info/{package}", dependencies=[Depends(authorize)])
def info(package: str, source: str | None = None):
    package = check_package(package)
    try:
        result = downloader.info(package, source=source)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if result is None:
        raise HTTPException(status_code=404, detail="App information was not found.")
    return result.to_dict()


@app.post("/download", dependencies=[Depends(authorize)])
def download(payload: DownloadRequest):
    package = check_package(payload.package)
    if payload.version and not re.fullmatch(r"[A-Za-z0-9.+_-]{1,40}", payload.version):
        raise HTTPException(status_code=422, detail="Invalid version.")
    temp_dir = tempfile.mkdtemp(prefix="justapk-")
    try:
        try:
            result = downloader.download(
                package, output_dir=Path(temp_dir),
                source=payload.source, version=payload.version
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"All available APK sources failed: {str(exc)[:800]}")
        file_path = Path(result.path)
        if not file_path.is_file():
            raise HTTPException(status_code=502, detail="Downloader did not create an APK file.")
        return FileResponse(
            path=str(file_path),
            filename=file_path.name,
            media_type="application/vnd.android.package-archive",
            background=BackgroundTask(shutil.rmtree, temp_dir, ignore_errors=True),
        )
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
