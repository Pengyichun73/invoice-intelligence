"""Internal inference service for one mounted BGE model."""

import asyncio
import fcntl
import json
import logging
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

MODEL_KIND = os.environ.get("LOCAL_BGE_KIND", "")
MODEL_DEVICE = os.environ.get("LOCAL_BGE_DEVICE", "cpu")
MODEL_PATH = Path(os.environ.get("LOCAL_BGE_MODEL_PATH", ""))
GPU_LOCK_CONFIG = os.environ.get("LOCAL_BGE_GPU_LOCK_PATH", "")
GPU_LOCK_PATH = Path(GPU_LOCK_CONFIG)
GPU_MIN_FREE_MIB = int(os.environ.get("LOCAL_BGE_GPU_MIN_FREE_MIB", "2048"))
GPU_MIN_FREE_BYTES = GPU_MIN_FREE_MIB * 1024 * 1024
_TRACE_ID_PATTERN = re.compile(r"^[0-9a-f]{16,64}$")
_RUN_ID_PATTERN = re.compile(r"^run_[0-9a-f]{32}$")
_RETRIEVAL_TRACE_ID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_LOGGER = logging.getLogger("local_bge")
_HANDLER = logging.StreamHandler()
_HANDLER.setFormatter(logging.Formatter("%(message)s"))
_LOGGER.addHandler(_HANDLER)
_LOGGER.setLevel(logging.INFO)
_LOGGER.propagate = False
if (
    MODEL_KIND not in {"embedding", "rerank"}
    or MODEL_DEVICE not in {"cpu", "cuda"}
    or not MODEL_PATH.is_dir()
    or not 1536 <= GPU_MIN_FREE_MIB <= 4096
    or (MODEL_DEVICE == "cuda" and (
        not GPU_LOCK_CONFIG or not GPU_LOCK_PATH.parent.is_dir()
    ))
):
    raise RuntimeError("Local BGE model configuration is invalid")

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_lock = asyncio.Lock()
_model = None


def _log_event(
    event: str, *, trace_id: str | None = None, run_id: str | None = None,
    retrieval_trace_id: str | None = None, **fields: object,
) -> None:
    _LOGGER.info(json.dumps({
        "timestamp": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
        "event": event,
        "model_kind": MODEL_KIND,
        "trace_id": trace_id if trace_id and _TRACE_ID_PATTERN.fullmatch(trace_id) else None,
        "run_id": run_id if run_id and _RUN_ID_PATTERN.fullmatch(run_id) else None,
        "retrieval_trace_id": (
            retrieval_trace_id
            if retrieval_trace_id and _RETRIEVAL_TRACE_ID_PATTERN.fullmatch(retrieval_trace_id)
            else None
        ),
        **fields,
    }, separators=(",", ":")))


class EmbedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    texts: list[str] = Field(min_length=1, max_length=64)


class RerankRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=65_535)
    documents: list[str] = Field(min_length=1, max_length=64)


@app.get("/health")
async def health() -> dict[str, str]:
    try:
        async with _lock:
            await asyncio.to_thread(_load_model)
    except Exception as exc:
        raise HTTPException(503, "Local model unavailable") from exc
    return {"status": "ready"}


def _load_model():
    global _model
    if _model is None:
        started = time.perf_counter()
        import torch

        torch.set_num_threads(2)
        if MODEL_DEVICE == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("CUDA is unavailable to the local model service")
        if MODEL_KIND == "embedding":
            from sentence_transformers import SentenceTransformer

            _model = SentenceTransformer(
                str(MODEL_PATH), device="cpu", local_files_only=True,
            )
            _model.max_seq_length = 512
        else:
            from sentence_transformers import CrossEncoder
            from torch.nn import Sigmoid

            _model = CrossEncoder(
                str(MODEL_PATH), device="cpu", max_length=512,
                local_files_only=True, activation_fn=Sigmoid(),
            )
        _log_event("local_model_loaded", device="cpu", cuda_available=torch.cuda.is_available(),
                   load_ms=round((time.perf_counter() - started) * 1000, 2))
    return _model


@contextmanager
def _inference_device(model, identifiers: dict[str, str | None]):
    if MODEL_DEVICE == "cpu":
        yield "cpu"
        return

    import torch

    wait_started = time.perf_counter()
    deadline = time.monotonic() + 120
    with GPU_LOCK_PATH.open("a+b") as lock_file:
        while True:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("GPU inference slot unavailable") from None
                time.sleep(0.05)
        try:
            torch.cuda.empty_cache()
            free_bytes, _ = torch.cuda.mem_get_info()
            if free_bytes < GPU_MIN_FREE_BYTES:
                _log_event("local_gpu_guard_rejected", **identifiers,
                           free_mib=free_bytes // (1024 * 1024),
                           required_mib=GPU_MIN_FREE_MIB,
                           lock_wait_ms=round((time.perf_counter() - wait_started) * 1000, 2))
                raise RuntimeError("Insufficient free GPU memory for local inference")
            transfer_started = time.perf_counter()
            outcome = "success"
            transfer_in_ms = 0.0
            inference_ms = 0.0
            transfer_out_ms = 0.0
            try:
                model.to("cuda")
                transfer_in_ms = (time.perf_counter() - transfer_started) * 1000
                torch.cuda.reset_peak_memory_stats()
                inference_started = time.perf_counter()
                yield "cuda"
            except BaseException:
                outcome = "failed"
                raise
            finally:
                try:
                    torch.cuda.synchronize()
                finally:
                    if transfer_in_ms:
                        inference_ms = (time.perf_counter() - inference_started) * 1000
                    peak_mib = torch.cuda.max_memory_allocated() // (1024 * 1024)
                    transfer_out_started = time.perf_counter()
                    try:
                        model.to("cpu")
                    finally:
                        torch.cuda.empty_cache()
                        transfer_out_ms = (time.perf_counter() - transfer_out_started) * 1000
                        _log_event(
                            "local_gpu_inference", **identifiers, outcome=outcome,
                            free_before_mib=free_bytes // (1024 * 1024),
                            peak_allocated_mib=peak_mib,
                            lock_wait_ms=round((transfer_started - wait_started) * 1000, 2),
                            transfer_in_ms=round(transfer_in_ms, 2),
                            inference_ms=round(inference_ms, 2),
                            transfer_out_ms=round(transfer_out_ms, 2),
                        )
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


@app.post("/embed")
async def embed(
    request: EmbedRequest, x_trace_id: str | None = Header(default=None),
    x_run_id: str | None = Header(default=None),
    x_retrieval_trace_id: str | None = Header(default=None),
) -> dict[str, list[list[float]]]:
    if MODEL_KIND != "embedding" or any(
        not text.strip() or len(text) > 65_535 or "base64," in text.casefold()
        for text in request.texts
    ):
        raise HTTPException(400, "Invalid embedding request")
    started = time.perf_counter()
    identifiers = {
        "trace_id": x_trace_id, "run_id": x_run_id,
        "retrieval_trace_id": x_retrieval_trace_id,
    }
    try:
        async with _lock:
            vectors = await asyncio.to_thread(_encode, request.texts, identifiers)
    except Exception as exc:
        _log_event("local_model_request", **identifiers, outcome="failed",
                   item_count=len(request.texts), device=MODEL_DEVICE,
                   duration_ms=round((time.perf_counter() - started) * 1000, 2),
                   error_type=type(exc).__name__)
        raise HTTPException(503, "Embedding inference unavailable") from exc
    _log_event("local_model_request", **identifiers, outcome="success",
               item_count=len(request.texts), device=MODEL_DEVICE,
               duration_ms=round((time.perf_counter() - started) * 1000, 2))
    return {"vectors": vectors}


def _encode(texts: list[str], identifiers: dict[str, str | None]) -> list[list[float]]:
    model = _load_model()
    with _inference_device(model, identifiers) as device:
        vectors = model.encode(
            texts, batch_size=1, normalize_embeddings=True,
            convert_to_numpy=True, show_progress_bar=False, device=device,
        )
    return [[float(value) for value in vector] for vector in vectors]


@app.post("/rerank")
async def rerank(
    request: RerankRequest, x_trace_id: str | None = Header(default=None),
    x_run_id: str | None = Header(default=None),
    x_retrieval_trace_id: str | None = Header(default=None),
) -> dict[str, list[float]]:
    if MODEL_KIND != "rerank" or any(
        not text.strip() or len(text) > 65_535 or "base64," in text.casefold()
        for text in request.documents
    ):
        raise HTTPException(400, "Invalid rerank request")
    started = time.perf_counter()
    identifiers = {
        "trace_id": x_trace_id, "run_id": x_run_id,
        "retrieval_trace_id": x_retrieval_trace_id,
    }
    try:
        async with _lock:
            scores = await asyncio.to_thread(
                _score, request.query, request.documents, identifiers,
            )
    except Exception as exc:
        _log_event("local_model_request", **identifiers, outcome="failed",
                   item_count=len(request.documents), device=MODEL_DEVICE,
                   duration_ms=round((time.perf_counter() - started) * 1000, 2),
                   error_type=type(exc).__name__)
        raise HTTPException(503, "Rerank inference unavailable") from exc
    _log_event("local_model_request", **identifiers, outcome="success",
               item_count=len(request.documents), device=MODEL_DEVICE,
               duration_ms=round((time.perf_counter() - started) * 1000, 2))
    return {"scores": scores}


def _score(
    query: str, documents: list[str], identifiers: dict[str, str | None],
) -> list[float]:
    model = _load_model()
    with _inference_device(model, identifiers) as device:
        batch_size = 1
        if device == "cuda":
            import torch

            if torch.cuda.mem_get_info()[0] >= 1024 * 1024 * 1024:
                batch_size = 2
        scores = model.predict(
            [(query, document) for document in documents],
            batch_size=batch_size, show_progress_bar=False, device=device,
        )
    return [float(score) for score in scores]
