import os
import re
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from justapk import APKDownloader

app = FastAPI(
    title="JustAPK API",
    version="1.1.0",
    description="HTTP API for the JustAPK multi-source Android app search and download engine.",
)

origins = [x.strip() for x in os.getenv("CORS_ORIGINS", "*").split(",") if x.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if "*" in origins else origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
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
    return {
        "name": "JustAPK API",
        "status": "online",
        "version": app.version,
        "docs": "/docs",
        "endpoints": ["/health", "/sources", "/search?q=telegram", "/info/{package}", "/download"],
    }


@app.get("/health")
def health():
    return {"status": "ok", "sources": downloader.source_names}


@app.get("/sources", dependencies=[Depends(authorize)])
def sources():
    return {"sources": downloader.source_names}


@app.get("/search", dependencies=[Depends(authorize)])
def search(
    q: str = Query(default="", min_length=0, max_length=100),
    source: str | None = None,
):
    # Search boxes commonly call the API once with an empty query on page load.
    # Treat that as an empty state, not an HTTP 422 error.
    query = q.strip()
    if not query:
        return {"query": "", "count": 0, "results": [], "source_status": []}
    if len(query) < 2:
        raise HTTPException(status_code=422, detail="Search query must contain at least 2 characters.")

    available = downloader._sources
    if source:
        if source not in available:
            raise HTTPException(
                status_code=422,
                detail={"message": f"Unknown source: {source}", "available_sources": downloader.source_names},
            )
        selected = {source: available[source]}
    else:
        selected = available

    results = []
    source_status = []
    seen = set()

    # Query providers concurrently so one slow/blocked provider does not hold up
    # all the other sources. Partial results are still useful.
    with ThreadPoolExecutor(max_workers=max(1, len(selected))) as pool:
        jobs = {pool.submit(provider.search, query): name for name, provider in selected.items()}
        for job in as_completed(jobs):
            name = jobs[job]
            try:
                items = job.result()
                added = 0
                for item in items:
                    key = (item.package, item.source or name)
                    if key in seen:
                        continue
                    seen.add(key)
                    results.append(item.to_dict())
                    added += 1
                source_status.append({"source": name, "status": "ok", "count": added})
            except Exception as exc:
                source_status.append({
                    "source": name,
                    "status": "error",
                    "error": str(exc)[:240],
                })

    results.sort(key=lambda item: (item.get("name") or "").lower())
    source_status.sort(key=lambda item: item["source"])
    return {
        "query": query,
        "count": len(results),
        "results": results,
        "source_status": source_status,
    }


@app.get("/info/{package}", dependencies=[Depends(authorize)])
def info(package: str, source: str | None = None):
    package = check_package(package)
    try:
        result = downloader.info(package, source=source)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if result is None:
        raise HTTPException(status_code=404, detail="App information was not found on available sources.")
    return result.to_dict()


@app.post("/download", dependencies=[Depends(authorize)])
def download(payload: DownloadRequest):
    package = check_package(payload.package)
    if payload.source and payload.source not in downloader.source_names:
        raise HTTPException(
            status_code=422,
            detail={"message": f"Unknown source: {payload.source}", "available_sources": downloader.source_names},
        )
    if payload.version and not re.fullmatch(r"[A-Za-z0-9.+_-]{1,40}", payload.version):
        raise HTTPException(status_code=422, detail="Invalid version.")

    temp_dir = tempfile.mkdtemp(prefix="justapk-")
    try:
        try:
            result = downloader.download(
                package,
                output_dir=Path(temp_dir),
                source=payload.source,
                version=payload.version,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except Exception as exc:
            # Keep the response useful to the website without pretending that
            # a failed upstream download succeeded.
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "No configured provider could deliver this app.",
                    "package": package,
                    "requested_version": payload.version,
                    "source": payload.source,
                    "reason": str(exc)[:1200],
                    "suggestion": "Try the latest version (omit version) or another app/source. Some providers block automated requests or do not carry every app.",
                },
            )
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
