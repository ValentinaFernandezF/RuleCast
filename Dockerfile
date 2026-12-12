# The final test (challenge/INTERFACE.md): docker run -p <port>:8000 --cpus=4 --memory=6g
#   -e OPENAI_API_KEY=... -e DB_PATH=/data/db.sqlite -e PORT=8000 -v <folder>:/data team
# Keys come only from the environment; Langfuse tracing is on only when LANGFUSE_PUBLIC_KEY and
# LANGFUSE_SECRET_KEY are passed with -e.
FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

ENV DB_PATH=/app/challenge/data/db.sqlite \
    PORT=8000 \
    OPENAI_MODEL=gpt-6.1-terra \
    PYTHONUNBUFFERED=1
EXPOSE 8000

CMD ["python", "-m", "rulecast.server"]
