import os
import re
import tempfile
import pandas as pd
from pdf2image import convert_from_path
from ocr_engine import ocr

# =========================================================
# HELPERS
# =========================================================

def clean_text(text):
    return re.sub(r"\s+", " ", str(text)).strip()


def clean_number(value):
    if value is None:
        return ""

    value = str(value).strip()
    value = value.replace(" ", "")
    value = value.replace(",", ".")

    try:
        return float(value)
    except:
        return value


def ocr_image(image_path):
    result = ocr.predict(image_path)
    words = []

    if not result:
        return words

    page = result[0]

    texts = page.get("rec_texts", [])
    scores = page.get("rec_scores", [])
    boxes = page.get("rec_boxes", [])

    for i, text in enumerate(texts):
        box = boxes[i]
        conf = scores[i] if i < len(scores) else 0

        x1, y1, x2, y2 = box

        words.append({
            "text": clean_text(text),
            "conf": conf,
            "x1": float(x1),
            "y1": float(y1),
            "x2": float(x2),
            "y2": float(y2),
            "cx": (float(x1) + float(x2)) / 2,
            "cy": (float(y1) + float(y2)) / 2,
        })

    return words

def get_full_text(words):
    words_sorted = sorted(words, key=lambda w: (w["y1"], w["x1"]))
    return "\n".join(w["text"] for w in words_sorted)


def find_field(pattern, text):
    match = re.search(pattern, text, re.IGNORECASE)
    return match.group(1).strip() if match else ""


def group_words_into_rows(words, y_tolerance=12):
    words = sorted(words, key=lambda w: (w["cy"], w["x1"]))

    rows = []

    for word in words:
        placed = False

        for row in rows:
            avg_y = sum(w["cy"] for w in row) / len(row)

            if abs(word["cy"] - avg_y) <= y_tolerance:
                row.append(word)
                placed = True
                break

        if not placed:
            rows.append([word])

    for row in rows:
        row.sort(key=lambda w: w["x1"])

    return rows


def row_text(row):
    return clean_text(" ".join(w["text"] for w in row))


def extract_invoice_header(words):
    text = get_full_text(words)

    factura_no = find_field(
        r"FACTURA\s*NO\.?\s*:?\s*([0-9]+)",
        text
    )

    fecha = find_field(
        r"FECHA\s*:?\s*([0-9]{1,2}[-/][0-9]{1,2}[-/][0-9]{2,4})",
        text
    )

    serie = find_field(
        r"Serie\s*:?\s*([A-Z0-9]+)",
        text
    )

    condiciones_pago = find_field(
        r"CONDICIONES\s+DE\s+PAGO\s*:?\s*(.*?)\s+MONEDA",
        text
    )

    moneda = find_field(
        r"MONEDA\s*:?\s*([A-Z]+)",
        text
    )

    forma_pago = find_field(
        r"FORMA\s+DE\s+PAGO\s*:?\s*([0-9A-Z]+)",
        text
    )

    ruta = find_field(
        r"RUTA\s*:?\s*([A-Z0-9]+)",
        text
    )

    zona = find_field(
        r"ZONA\s*:?\s*([A-Z0-9]+)",
        text
    )

    total_usd = find_field(
        r"Total\s+USD\s+([0-9\.,]+)",
        text
    )

    return {
        "factura_no": factura_no,
        "fecha": fecha,
        "serie": serie,
        "condiciones_pago": condiciones_pago,
        "moneda": moneda,
        "forma_pago": forma_pago,
        "ruta": ruta,
        "zona": zona,
        "total_usd": clean_number(total_usd),
    }


def extract_table_area(words):
    rows = group_words_into_rows(words)

    header_y = None
    total_y = None

    for row in rows:
        txt = row_text(row).upper()

        # More flexible header detection
        if (
            ("COD" in txt or "CÓD" in txt or "CODIGO" in txt)
            and ("DES" in txt or "DESCRIP" in txt)
        ):
            header_y = min(w["y1"] for w in row)
            break

    # Backup: start table at first row that begins with product code
    if header_y is None:
        for row in rows:
            txt = row_text(row)
            if re.match(r"^\d{5,}", txt):
                header_y = min(w["y1"] for w in row) - 10
                break

    if header_y is None:
        print("    Could not find table start.")
        return []

    for row in rows:
        txt = row_text(row).upper()
        if min(w["y1"] for w in row) <= header_y:
            continue

        if txt.startswith("TOTAL") or "SUBTOTAL" in txt:
            total_y = min(w["y1"] for w in row)
            break

    if total_y is None:
        total_y = max(w["y2"] for w in words)

    return [
        w for w in words
        if w["cy"] > header_y and w["cy"] < total_y
    ]
    


def assign_column(word):
    """
    Column positions are based on this invoice layout.
    Adjust slightly if needed.
    """

    x = word["cx"]

    if x < 300:
        return "codigo"
    elif x < 650:
        return "descripcion"
    elif x < 760:
        return "precio_unitario"
    elif x < 835:
        return "cantidad"
    elif x < 900:
        return "um"
    elif x < 1010:
        return "importe"
    elif x < 1110:
        return "otro_margen"
    elif x < 1210:
        return "descuento"
    elif x < 1350:
        return "neto"
    else:
        return "precio_liq_unitario"


def parse_item_line(txt):
    txt = clean_text(txt)

    # Normalize OCR issues
    txt = txt.replace("O,00", "0,00")
    txt = txt.replace("o,00", "0,00")
    txt = txt.replace("0.00", "0,00")
    txt = txt.replace("C0CONUT", "COCONUT")
    txt = re.sub(r"\s+", " ", txt)

    # Capture code first
    code_match = re.match(r"^([A-Z]?\d{3,}|\d{4,})\s+(.*)$", txt)
    
    if not code_match:
        return None

    codigo = code_match.group(1)
    rest = code_match.group(2)

    # Get all money/percent values from right side
    nums = re.findall(r"\d+[,.]\d{2}", rest)

    if len(nums) < 6:
        return None

    precio_unitario = nums[-6]
    importe = nums[-5]
    otro_margen = nums[-4]
    descuento = nums[-3]
    neto = nums[-2]
    precio_liq_unitario = nums[-1]

    # Description is everything before first price
    first_price_pos = rest.find(precio_unitario)
    descripcion = rest[:first_price_pos].strip()

    # Middle part contains quantity + UM
    after_price = rest[first_price_pos + len(precio_unitario):]
    importe_pos = after_price.find(importe)
    middle = after_price[:importe_pos].strip()

    # Try to recover quantity and UM
    parts = middle.split()

    cantidad = ""
    um = ""

    for part in parts:
        clean_part = part.strip().upper()

        if clean_part.isdigit() and cantidad == "":
            cantidad = clean_part
        elif clean_part in ["CJ", "c", "I", "C", "CL", "BT0", "BTO", "PZA", "PAQ"]:
            um = clean_part

    # Normalize common OCR mistakes
    if um in ["C", "c", "I", "CL"]:
        um = "CJ"

    if um == "BT0":
        um = "BTO"

    # If quantity was missing, estimate from importe / precio_unitario
    if cantidad == "":
        try:
            pu = float(precio_unitario.replace(",", "."))
            imp = float(importe.replace(",", "."))
            if pu > 0:
                cantidad = str(round(imp / pu))
        except:
            cantidad = ""

    return {
        "codigo": codigo,
        "descripcion": descripcion,
        "precio_unitario": clean_number(precio_unitario),
        "cantidad": clean_number(cantidad),
        "um": um,
        "importe": clean_number(importe),
        "otro_margen": clean_number(otro_margen),
        "descuento": clean_number(descuento),
        "neto": clean_number(neto),
        "precio_liq_unitario": clean_number(precio_liq_unitario),
        "raw_line": txt,
    }

def extract_items(words):
    table_words = extract_table_area(words)

    if not table_words:
        return []

    rows = group_words_into_rows(table_words, y_tolerance=16)

    merged_lines = []
    i = 0

    while i < len(rows):
        txt = row_text(rows[i])

        # Skip table header row
        upper_txt = txt.upper()
        if "COD" in upper_txt and "DES" in upper_txt and "PRECIO" in upper_txt:
            i += 1
            continue

        # If OCR made the code its own row, merge with the next row
        if re.match(r"^[A-Z]?\d{3,}$", txt) and i + 1 < len(rows):
            next_txt = row_text(rows[i + 1])
            txt = txt + " " + next_txt
            i += 2

        # If OCR split product description and prices into separate rows,
        # merge current row with next row
        elif (
            re.match(r"^([A-Z]?\d{3,}|\d{4,})", txt)
            and i + 1 < len(rows)
            and re.match(r"^\d+[,.]\d{2}\s+\d+", row_text(rows[i + 1]))
        ):
            next_txt = row_text(rows[i + 1])
            txt = txt + " " + next_txt
            i += 2

        else:
            i += 1

        merged_lines.append(txt)

    items = []

    for txt in merged_lines:
        parsed = parse_item_line(txt)

        if parsed:
            parsed["needs_review"] = False
            items.append(parsed)
        else:
            print("    Needs review / could not parse row:")
            print("    " + txt)

            items.append({
                "codigo": "",
                "descripcion": "",
                "precio_unitario": "",
                "cantidad": "",
                "um": "",
                "importe": "",
                "otro_margen": "",
                "descuento": "",
                "neto": "",
                "precio_liq_unitario": "",
                "raw_line": txt,
                "needs_review": True,
            })
            
    return items
# =========================================================
# PUBLIC API
# =========================================================

def process_pdf(pdf_path, tmp_dir):
    """Process a single Polar invoice PDF. Returns (invoice_df, items_df)."""
    filename = os.path.basename(pdf_path)
    all_invoice_rows = []
    all_item_rows = []

    pages = convert_from_path(
        pdf_path, dpi=180, fmt="jpeg", grayscale=True, thread_count=1
    )

    for page_index, page in enumerate(pages, start=1):
        image_path = os.path.join(tmp_dir, f"page_{page_index}.jpg")
        page.save(image_path, "JPEG", quality=95)

        try:
            words = ocr_image(image_path)
            invoice_data = extract_invoice_header(words)
            invoice_data["documento_de"] = filename
            invoice_data["pagina"] = page_index

            factura_no = invoice_data.get("factura_no", "")
            print(f"  Page {page_index}: Invoice {factura_no or '(not found)'}")
            all_invoice_rows.append(invoice_data)

            items = extract_items(words)
            for item in items:
                item["factura_numero"] = factura_no
                item["documento_de"] = filename
                item["pagina"] = page_index
                all_item_rows.append(item)
        finally:
            if os.path.exists(image_path):
                os.remove(image_path)

    return pd.DataFrame(all_invoice_rows), pd.DataFrame(all_item_rows)


# =========================================================
# SCRIPT MODE
# =========================================================

if __name__ == "__main__":
    INPUT_FOLDER = "invoices"
    OUTPUT_FOLDER = "output"
    MASTER_EXCEL = os.path.join(OUTPUT_FOLDER, "master_invoices.xlsx")
    os.makedirs(OUTPUT_FOLDER, exist_ok=True)

    all_invoice_rows = []
    all_item_rows = []

    for filename in os.listdir(INPUT_FOLDER):
        if not filename.lower().endswith(".pdf"):
            continue
        print(f"\nProcessing: {filename}")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                inv_df, itm_df = process_pdf(os.path.join(INPUT_FOLDER, filename), tmp)
                all_invoice_rows.extend(inv_df.to_dict("records"))
                all_item_rows.extend(itm_df.to_dict("records"))
        except Exception as e:
            print(f"Error processing {filename}: {e}")

    invoice_df = pd.DataFrame(all_invoice_rows)
    items_df = pd.DataFrame(all_item_rows)

    with pd.ExcelWriter(MASTER_EXCEL, engine="openpyxl") as writer:
        invoice_df.to_excel(writer, sheet_name="Invoices", index=False)
        items_df.to_excel(writer, sheet_name="Items", index=False)

    print(f"\nDone. Excel saved to: {MASTER_EXCEL}")