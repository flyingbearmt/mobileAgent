FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt requirements-vertex.txt ./
RUN pip install --no-cache-dir -r requirements-vertex.txt
RUN useradd --uid 10001 --create-home gateway
COPY --chown=gateway:gateway main.py authentication.py ./
COPY --chown=gateway:gateway skills ./skills
COPY --chown=gateway:gateway skillpacks/builtin ./skillpacks/builtin

USER gateway
ENV PORT=8080 PYTHONDONTWRITEBYTECODE=1
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port \"$PORT\""]
