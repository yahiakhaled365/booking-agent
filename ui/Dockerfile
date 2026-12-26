FROM python:3.11-slim
WORKDIR /portal
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
USER 10001
CMD ["streamlit", "run", "home.py", "--server.address=0.0.0.0", "--server.headless=true", "--browser.gatherUsageStats=false"]
