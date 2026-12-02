FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MPLBACKEND=Agg

WORKDIR /app

COPY portal/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY portal /app/portal
COPY web /app/web

ENV PYTHONPATH=/app \
    CARVERA_JOBS_DIR=/jobs \
    CARVERA_CONFIG_DIR=/config \
    CARVERA_JOB_STATE=/config/job-state.json \
    CARVERA_TOOL_LIBRARY=/config/tool_library.csv \
    CARVERA_CONTROLLER_BRIDGE=http://controller:8082 \
    CARVERA_TIMELAPSE_URL=http://timelapse:8081 \
    PORTAL_WEB_DIR=/app/web \
    PORTAL_PORT=8090

EXPOSE 8090
CMD ["uvicorn", "portal.app:app", "--host", "0.0.0.0", "--port", "8090"]
