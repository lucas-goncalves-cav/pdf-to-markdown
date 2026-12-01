"""FastAPI application exposing the converter."""

from __future__ import annotations

import logging
import os
import threading
import uuid
from typing import Literal

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from app import isolation
from app.api.validation import (
    UploadLimits,
    UploadRejected,
    file_too_large,
    safe_output_name,
    validate_upload,
)
from app.converters import ocr as ocr_engine
from app.converters import pipeline
from app.converters.extractor import PdfExtractionError
from app.converters.models import ConversionResult
from app.normalized import normalize
from app.web import INDEX_HTML

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

logger = logging.getLogger(__name__)

LIMITS = UploadLimits(
    max_bytes=int(os.getenv("MAX_UPLOAD_BYTES", 10 * 1024 * 1024)),
    max_pages=int(os.getenv("MAX_PAGES", 200)),
)


#: Room for the multipart boundaries and the form fields sent with the file.
FORM_OVERHEAD_BYTES = 64 * 1024


def _positive_int(name: str, default: int) -> int:
    value = int(os.getenv(name, default))

    if value < 1:
        raise ValueError(f"{name} must be a whole number, 1 or more, not {value}.")

    return value


#: Seconds a conversion may run before it is stopped and answered with a 504.
#: Shorter than the 300 seconds the Automation Core waits, so the caller hears
#: that the conversion was stopped instead of timing out while the work goes
#: on. The README explains the 240.
CONVERSION_TIMEOUT_SECONDS = _positive_int("CONVERSION_TIMEOUT_SECONDS", 240)

#: Conversions running at once. Each is a process holding the whole PDF, and
#: one list of candidates can take hundreds of megabytes, so past this a
#: request is turned away with a 503 rather than starting yet another.
MAX_CONCURRENT_CONVERSIONS = _positive_int("MAX_CONCURRENT_CONVERSIONS", 2)
_conversion_slots = threading.BoundedSemaphore(MAX_CONCURRENT_CONVERSIONS)


def _env_flag(name: str, default: bool) -> bool:
    value = os.getenv(name)

    if value is None:
        return default

    return value.strip().lower() in {"1", "true", "yes", "on"}


#: ``None`` when OCR is switched off. When it is on but tesseract is missing,
#: the settings are still passed along, so that a scanned page is reported as
#: needing OCR the server cannot provide rather than silently dropped.
OCR = (
    ocr_engine.OcrSettings(
        languages=os.getenv("OCR_LANG", "eng"),
        max_pages=int(os.getenv("OCR_MAX_PAGES", 30)),
    )
    if _env_flag("OCR_ENABLED", True)
    else None
)

if OCR is not None and (reason := ocr_engine.unavailable_reason(OCR)):
    logger.warning("OCR is enabled but cannot run: %s. Scanned pages will be skipped.", reason)


def _ocr_ready() -> bool:
    return OCR is not None and ocr_engine.unavailable_reason(OCR) is None


app = FastAPI(
    title="PDF to Markdown",
    version="1.0.0",
    description=(
        "Converts a PDF into Markdown, inferring headings from font sizes and "
        "recovering lists and tables. Scanned pages are read with OCR when "
        "tesseract is installed. Upload validation is strict: the file header "
        "is checked, not just the extension."
    ),
)

# Wide open by default so the demo works from anywhere. A real deployment sets
# ALLOWED_ORIGINS to the sites that should be able to call it.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in os.getenv("ALLOWED_ORIGINS", "*").split(",")],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


@app.middleware("http")
async def reject_oversized_bodies(request: Request, call_next):
    """Turn away an upload over the limit before its body is read.

    Starlette spools an upload of any size to /tmp before a route sees it, and
    in production /tmp is a 512 MB tmpfs, memory the container is charged for.
    """

    # shortcut: a chunked upload has no Content-Length, so only the capped read
    # in _read_and_validate stops it; put a proxy limit in front if that matters.
    length = request.headers.get("content-length", "")

    if length.isdigit() and int(length) > LIMITS.max_bytes + FORM_OVERHEAD_BYTES:
        error = file_too_large(LIMITS)
        logger.warning("Rejected an upload (%s): %s", error.code, error)

        return JSONResponse(
            status_code=400, content={"detail": {"code": error.code, "message": str(error)}}
        )

    return await call_next(request)


class ConvertResponse(BaseModel):
    filename: str = Field(description="Suggested name for the converted file.")
    content: str = Field(description="The converted Markdown.")
    page_count: int = Field(alias="pageCount")
    block_count: int = Field(alias="blockCount")
    warnings: list[str] = Field(default_factory=list)

    model_config = {"populate_by_name": True}


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index() -> str:
    return INDEX_HTML


@app.get("/health", tags=["Health"], summary="Liveness probe")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/limits", tags=["Conversion"], summary="The limits this instance enforces")
async def limits() -> dict[str, int | bool]:
    return {
        "maxBytes": LIMITS.max_bytes,
        "maxPages": LIMITS.max_pages,
        "ocrEnabled": _ocr_ready(),
        "ocrMaxPages": OCR.max_pages if _ocr_ready() else 0,
        "conversionTimeoutSeconds": CONVERSION_TIMEOUT_SECONDS,
    }


@app.post(
    "/api/convert",
    response_model=ConvertResponse,
    tags=["Conversion"],
    summary="Converts a PDF to Markdown",
    responses={
        400: {"description": "The upload failed validation."},
        422: {"description": "The file is a PDF but could not be read."},
        500: {"description": "The conversion process ended without an answer."},
        504: {"description": "The conversion ran past the time limit and was stopped."},
    },
)
async def convert(
    file: UploadFile = File(description="The PDF to convert."),
    include_tables: bool = Form(True, alias="includeTables"),
    strip_headers: bool = Form(
        True,
        alias="stripHeaders",
        description="Remove running headers and footers repeated on every page.",
    ),
) -> ConvertResponse:
    data = await _read_and_validate(file)

    result = ConversionResult(
        **await _convert(
            pipeline.convert,
            data,
            include_tables=include_tables,
            max_pages=LIMITS.max_pages,
            strip_headers=strip_headers,
            ocr=OCR,
        )
    )

    logger.info(
        # %r: the name is the caller's, and a line break in it would forge a log line.
        "Converted %r: %d pages, %d blocks.",
        file.filename,
        result.page_count,
        result.block_count,
    )

    return ConvertResponse(
        filename=safe_output_name(file.filename or "document.pdf"),
        content=result.markdown,
        pageCount=result.page_count,
        blockCount=result.block_count,
        warnings=result.warnings,
    )


@app.post(
    "/api/normalized-document",
    tags=["Conversion"],
    summary="Converts a PDF into a NormalizedDocument v1",
    description=(
        "The machine contract: ordered blocks, tables and sections, each traceable to a "
        "page and a box, with a quality gate. Schema in "
        "`schemas/normalized-document.v1.schema.json`. The same PDF converted the same way "
        "always has the same `document_id`."
    ),
    responses={
        400: {"description": "The upload failed validation."},
        422: {"description": "The file is a PDF but could not be read."},
        500: {"description": "The conversion process ended without an answer."},
        504: {"description": "The conversion ran past the time limit and was stopped."},
    },
)
async def normalized_document(
    request: Request,
    file: UploadFile = File(description="The PDF to convert."),
    source_uri: str | None = Form(
        None,
        alias="sourceUri",
        max_length=2048,
        description="Where the PDF came from, kept as provenance. Not fetched.",
    ),
    include_tables: bool = Form(True, alias="includeTables"),
    strip_headers: bool = Form(True, alias="stripHeaders"),
) -> JSONResponse:
    # Callers pass their own id so a conversion can be found in both logs.
    correlation_id = _correlation_id(request.headers.get("X-Correlation-Id"))
    data = await _read_and_validate(file)

    if source_uri is not None and not source_uri.startswith(("https://", "http://")):
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_source_uri", "message": "sourceUri must be an http(s) URL."},
        )

    document = await _convert(
        normalize,
        data,
        correlation_id=correlation_id,
        source_uri=source_uri,
        filename=safe_output_name(file.filename or "document.pdf").removesuffix(".md") + ".pdf",
        include_tables=include_tables,
        strip_headers=strip_headers,
        max_pages=LIMITS.max_pages,
        ocr=OCR,
    )

    quality = document["quality"]
    logger.info(
        "Normalized %s as %s: %s, %d pages, %d blocks, coverage %s. correlation_id=%s",
        document["source"]["content_hash"],
        document["document_id"],
        quality["status"],
        quality["pages_converted"],
        quality["block_count"],
        quality["text_coverage"],
        correlation_id,
    )

    return JSONResponse(document, headers={"X-Correlation-Id": correlation_id})


def _correlation_id(value: str | None) -> str:
    """The caller's id when it is a sane token, a new one otherwise.

    It ends up in logs and a response header, so anything else is replaced
    rather than echoed.
    """

    if value and len(value) <= 128 and all(c.isalnum() or c in "-_.:" for c in value):
        return value

    return uuid.uuid4().hex


async def _convert(function, data: bytes, *, correlation_id: str | None = None, **options):
    """Run a conversion in a process of its own, under the time limit.

    Conversion is CPU bound and OCR can take minutes, so it runs off the event
    loop, which keeps /health and other requests answering, and in a child
    process, which unlike a thread can be stopped. When the limit passes, the
    child and every tesseract it started are killed rather than left running
    for a caller that has given up. See :mod:`app.isolation`.
    """

    headers = {"X-Correlation-Id": correlation_id} if correlation_id else None

    if not _conversion_slots.acquire(blocking=False):
        logger.warning(
            "Turned a conversion away: %d already running. correlation_id=%s",
            MAX_CONCURRENT_CONVERSIONS,
            correlation_id,
        )

        # 503 rather than a queue: a caller that retries later, as the Core does
        # with any 5xx, costs nothing while it waits.
        raise HTTPException(
            status_code=503,
            detail={
                "code": "server_busy",
                "message": f"{MAX_CONCURRENT_CONVERSIONS} conversions are already running. "
                "Try again shortly.",
            },
            headers={**(headers or {}), "Retry-After": "30"},
        )

    try:
        return await run_in_threadpool(
            isolation.run,
            function,
            data,
            timeout=CONVERSION_TIMEOUT_SECONDS,
            correlation_id=correlation_id,
            **options,
        )
    except PdfExtractionError as error:
        # The file passed validation, so it is a PDF, but something inside it
        # could not be read. That is 422 rather than 400: the request was
        # well formed, the content was not processable.
        raise HTTPException(status_code=422, detail=str(error), headers=headers) from error
    except isolation.ConversionTimeout as error:
        logger.warning(
            "Stopped a conversion at the %ss limit, process group %d killed. correlation_id=%s",
            error.seconds,
            error.pid,
            correlation_id,
        )

        # 504 rather than 422: the same file can finish on a less loaded
        # server, so a caller should try it again later rather than give up.
        raise HTTPException(
            status_code=504,
            detail={
                "code": "conversion_timeout",
                "message": str(error),
                "timeoutSeconds": error.seconds,
            },
            headers=headers,
        ) from error
    except isolation.ConversionFailed as error:
        logger.error("%s correlation_id=%s", error, correlation_id)

        raise HTTPException(
            status_code=500,
            detail={"code": "conversion_failed", "message": str(error)},
            headers=headers,
        ) from error
    finally:
        _conversion_slots.release()


@app.post(
    "/api/convert/download",
    response_class=PlainTextResponse,
    tags=["Conversion"],
    summary="Converts a PDF and returns it as a file download",
)
async def convert_download(file: UploadFile = File(...)) -> PlainTextResponse:
    data = await _read_and_validate(file)
    result = ConversionResult(
        **await _convert(pipeline.convert, data, max_pages=LIMITS.max_pages, ocr=OCR)
    )

    name = safe_output_name(file.filename or "document.pdf")

    return PlainTextResponse(
        content=result.markdown,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@app.post(
    "/api/convert/{output_format}",
    tags=["Conversion"],
    summary="Converts a PDF to another format",
    description="Supports `txt` for plain text and `json` for the block structure.",
)
async def convert_to_format(
    output_format: Literal["txt", "json"],
    file: UploadFile = File(...),
):
    data = await _read_and_validate(file)

    if output_format == "txt":
        text = await _convert(pipeline.convert_to_text, data, max_pages=LIMITS.max_pages, ocr=OCR)

        return PlainTextResponse(content=text, media_type="text/plain; charset=utf-8")

    return await _convert(pipeline.convert_to_json, data, max_pages=LIMITS.max_pages, ocr=OCR)


async def _read_and_validate(file: UploadFile) -> bytes:
    """Read the upload into memory and run every validation check.

    Reading the whole file is acceptable at a limit of tens of megabytes. One
    byte past the limit is enough to know it is too large, so no more is read.
    """

    data = await file.read(LIMITS.max_bytes + 1)

    try:
        validate_upload(
            filename=file.filename,
            content_type=file.content_type,
            data=data,
            limits=LIMITS,
        )
    except UploadRejected as error:
        logger.warning("Rejected an upload (%s): %s", error.code, error)

        raise HTTPException(
            status_code=400,
            detail={"code": error.code, "message": str(error)},
        ) from error

    return data
