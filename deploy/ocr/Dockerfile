FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_CACHE_DIR=/root/.cache/pip \
    PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True \
    PADDLE_PDX_CACHE_HOME=/tmp/paddlex \
    HOME=/tmp \
    OMP_NUM_THREADS=2 \
    MKL_NUM_THREADS=2 \
    OPENBLAS_NUM_THREADS=2

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    apt-get -o Acquire::http::Timeout=20 -o Acquire::Retries=1 update \
    && apt-get -o Acquire::http::Timeout=20 -o Acquire::Retries=1 install -y --no-install-recommends libgomp1 libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /opt/ocr/requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --timeout=30 --retries=2 --no-deps paddlepaddle==3.2.0 \
    -i https://www.paddlepaddle.org.cn/packages/stable/cpu/
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN --mount=type=cache,target=/root/.cache/pip pip install --timeout=30 --retries=2 --index-url "$PIP_INDEX_URL" -r /opt/ocr/requirements.txt \
    && useradd --create-home --shell /usr/sbin/nologin ocr

COPY pipeline.yaml /opt/ocr/pipeline.yaml
USER ocr
EXPOSE 8080
CMD ["paddlex", "--serve", "--pipeline", "/opt/ocr/pipeline.yaml", "--host", "0.0.0.0", "--port", "8080", "--device", "cpu"]
