FROM python:3.12-slim
WORKDIR /app
COPY requirements-collector.txt ./
RUN python -m pip install --no-cache-dir -r requirements-collector.txt
COPY agent_collector ./agent_collector
USER 10001:10001
ENTRYPOINT ["python", "-m", "agent_collector"]
