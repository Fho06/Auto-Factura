# Invoice OCR Extractor

## 1. Install Dependencies

```bash
pip install -r requirements.txt
```

## 2. Install Poppler

### Mac

```bash
brew install poppler
```

### Windows

Download:
https://github.com/oschwartz10612/poppler-windows/releases

Add Poppler `/bin` folder to PATH.

---

## 3. Add PDFs

Place scanned invoice PDFs inside:

```text
invoices/
```

---

## 4. Run

```bash
python extract.py
```

---

## 5. Outputs

Generated files:

```text
output/invoices.xlsx
output/*.txt
```

- Excel file contains extracted metadata
- TXT files contain full OCR text