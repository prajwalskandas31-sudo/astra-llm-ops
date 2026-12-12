FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY agent.py .
EXPOSE 8080
RUN useradd -u 10001 -m agent
USER agent
CMD ["uvicorn", "agent:app", "--host", "0.0.0.0", "--port", "8080"]
