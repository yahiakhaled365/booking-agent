FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
ENV HF_HUB_DISABLE_XET=1
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('sentence-transformers/all-MiniLM-L6-v2', cache_dir='/models')"
ENV HF_HUB_OFFLINE=1
COPY app ./app
COPY tests ./tests
COPY simulation ./simulation
COPY evals/retrieval.py evals/retrieval_queries.yaml ./evals/
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
