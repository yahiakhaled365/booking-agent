FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d
RUN pip install --no-cache-dir uv==0.9.18
COPY requirements.txt /tmp/requirements.txt
RUN uv pip install --system --no-cache --torch-backend cpu -r /tmp/requirements.txt && uv pip check --system
WORKDIR /bench
