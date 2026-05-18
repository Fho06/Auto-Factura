FROM python:3.10-slim

WORKDIR /app

# poppler-utils  → pdf2image
# libgl1 + libglib2.0-0 → OpenCV (used by PaddleOCR)
RUN apt-get update && apt-get install -y \
    poppler-utils \
    libgl1 \
    libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Bake the OCR models into the image so the first request is fast
COPY ocr_engine.py .
RUN python -c "import ocr_engine; print('Models ready')"

COPY . .

EXPOSE 8000

# 1 worker: OCR models are large; multiple workers would exhaust RAM
# 300s timeout: OCR + Excel generation can take 1–2 minutes per invoice
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--timeout", "300", "--workers", "1", "app:app"]
