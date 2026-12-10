FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY noma/ noma/
COPY web/ web/
COPY docs/programs.json docs/
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data
CMD ["python", "-m", "noma"]
