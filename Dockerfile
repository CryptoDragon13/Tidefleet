FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py sandbox.py schema.sql ./
COPY dist/ dist/
USER 10001
CMD ["python", "bot.py"]
