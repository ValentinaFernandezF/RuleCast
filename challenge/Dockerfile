# Example Dockerfile for the final test. It starts the service skeleton.
# Your repository needs a Dockerfile at its root that starts your own system on port 8000.
FROM python:3.12-slim

WORKDIR /app
COPY planner/requirements.txt planner/requirements.txt
RUN pip install --no-cache-dir -r planner/requirements.txt
COPY . .

# The final test sets these two variables and mounts the database folder.
ENV DB_PATH=/app/data/db.sqlite
ENV PORT=8000
EXPOSE 8000

CMD ["python", "service_skeleton/server.py"]
