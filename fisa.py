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


# =========================================================
# HEADER EXTRACTION
# =========================================================

def extract_invoice_header(words):
    text = get_full_text(words)

    factura_no = find_field(
        r"Factura\s*(?:Nro\.?|No\.?|Numero)?\s*:?\s*([0-9]+)",
        text
    )

    fecha = find_field(
        r"Fecha\s*:?\s*([0-9]{1,2}[-/][0-9]{1,2}[-/][0-9]{2,4})",
        text
    )

    codigo_cliente = find_field(
        r"C[oó]digo\s+Cliente\s*:?\s*([0-9A-Z]+)",
        text
    )

    zona = find_field(
        r"Zona\s*:?\s*([0-9A-Z\-]+)",
        text
    )

    rif_cliente = find_field(
        r"RIF\s*:?\s*([JVGEP0-9\-]+)",
        text
    )

    condicion_pago = find_field(
        r"Condiciones\s+de\s+venta\s*:?\s*([A-Z0-9 ]+)",
        text
    )

    descuento_aplicado = find_field(
        r"Dscto\.?\s*Aplicado\s*:?\s*([A-Z0-9% ]+)",
        text
    )

    total_usd = find_field(
        r"TOTAL\s+A\s+PAGAR.*?USD\s*([0-9\.,]+)",
        text
    )

    return {
        "factura_no": factura_no,
        "fecha": fecha,
        "codigo_cliente": codigo_cliente,
        "zona": zona,
        "rif_cliente": rif_cliente,
        "condicion_pago": condicion_pago,
        "descuento_aplicado": descuento_aplicado,
        "total_usd": clean_number(total_usd),
    }


# =========================================================
# TABLE EXTRACTION
# =========================================================

def extract_table_area(words):
    rows = group_words_into_rows(words)

    header_y = None
    total_y = None

    for row in rows:
        txt = row_text(row).upper()

        if (
            "PRODUCTO" in txt
            and ("DESCRIP" in txt or "DESCRIPCION" in txt)
            and "IMPORTE" in txt
        ):
            header_y = min(w["y1"] for w in row)
            break

    if header_y is None:
        for row in rows:
            txt = row_text(row)
            if re.match(r"^\d{3,6}\s+", txt):
                header_y = min(w["y1"] for w in row) - 10
                break

    if header_y is None:
        print("    Could not find table start.")
        return [], None

    for row in rows:
        txt = row_text(row).upper()

        if min(w["y1"] for w in row) <= header_y:
            continue

        if "TOTAL" in txt or "SUB-TOTAL" in txt or "SUBTOTAL" in txt:
            total_y = min(w["y1"] for w in row)
            break

    if total_y is None:
        total_y = max(w["y2"] for w in words)

    table_words = [w for w in words if w["cy"] > header_y and w["cy"] < total_y]
    return table_words, header_y


# =========================================================
# ITEM PARSER
# =========================================================

def parse_item_line(txt):
    txt = clean_text(txt)

    txt = txt.replace("O,", "0,")
    txt = txt.replace("o,", "0,")
    txt = txt.replace("O.", "0.")
    txt = txt.replace("o.", "0.")
    txt = txt.replace("|", "1")

    txt = re.sub(r"\s+", " ", txt)

    code_match = re.match(r"^(\d{3,6})\s+(.*)$", txt)

    if not code_match:
        return None

    producto = code_match.group(1)
    rest = code_match.group(2)

    # Collect all number tokens (integers and decimals), skipping non-numeric OCR noise
    # such as checkmark characters that may appear after the no_cajas value.
    matches = list(re.finditer(r"\d+[,.]\d{2}|\d+(?!\s*[A-Za-z])", rest))

    if len(matches) < 6:
        return None

    def _is_dec(v):
        return bool(re.match(r"^\d+[,.]\d{2}$", v))

    # Find the valid numeric tail: exactly 2 non-decimal integers (unid_desp, no_cajas)
    # followed by 4 or 5 decimal values (lista, pct, [val_desc], neto, importe).
    # Checking the last N matches and validating their types prevents trailing
    # description numbers from being absorbed into the column block.
    unid_desp = no_cajas = precio_unit_lista = porcentaje_descuento = ""
    valor_descuento = precio_unit_neto = importe = ""
    block_start = None

    for num_decs in [5, 4]:
        block_size = 2 + num_decs
        if len(matches) < block_size:
            continue
        block = matches[-block_size:]
        vals = [m.group() for m in block]
        if not _is_dec(vals[0]) and not _is_dec(vals[1]) and all(_is_dec(v) for v in vals[2:]):
            unid_desp = vals[0]
            no_cajas = vals[1]
            precio_unit_lista = vals[2]
            porcentaje_descuento = vals[3]
            if num_decs == 5:
                valor_descuento = vals[4]
                precio_unit_neto = vals[5]
                importe = vals[6]
            else:
                valor_descuento = ""
                precio_unit_neto = vals[4]
                importe = vals[5]
            block_start = block[0].start()
            break

    if block_start is None:
        return None

    descripcion = rest[:block_start].strip()

    return {
        "producto": producto,
        "descripcion": descripcion,
        "unid_desp": clean_number(unid_desp),
        "no_cajas": clean_number(no_cajas),
        "precio_unit_lista_hasta": clean_number(precio_unit_lista),
        "porcentaje_descuento": clean_number(porcentaje_descuento),
        "valor_descuento": clean_number(valor_descuento),
        "precio_unit_neto_hasta": clean_number(precio_unit_neto),
        "importe": clean_number(importe),
        "raw_line": txt,
    }


def detect_col_x(all_words, header_y):
    """
    Find the x1 start of each column by scanning header row words.
    Looks at all words within 25px of header_y.
    """
    if header_y is None:
        return {}

    header_words = [w for w in all_words if abs(w["cy"] - header_y) <= 25]
    col_x = {}
    precio_xs = []

    for w in sorted(header_words, key=lambda w: w["x1"]):
        t = re.sub(r"[^A-Za-z%]", "", w["text"]).upper()
        x = w["x1"]

        if t.startswith("UNID"):
            col_x.setdefault("unid_desp", x)
        elif t.startswith("NO") and "unid_desp" in col_x and "no_cajas" not in col_x:
            col_x["no_cajas"] = x
        elif (t.startswith("PREC") or t.startswith("PRI")) and "no_cajas" in col_x:
            precio_xs.append(x)
        elif "%" in w["text"] and "pct" not in col_x:
            col_x["pct"] = x
        elif t.startswith("VALOR") and "valor" not in col_x:
            col_x["valor"] = x
        elif t == "IMPORTE":
            col_x["importe"] = x

    if len(precio_xs) >= 2:
        precio_xs.sort()
        col_x["precio_lista"] = precio_xs[0]
        col_x["precio_neto"] = precio_xs[-1]
    elif len(precio_xs) == 1:
        col_x["precio_lista"] = precio_xs[0]

    return col_x


def extract_col_value(row_words, x_start, x_end, want_decimal=False):
    """Return the first valid numeric word whose x1 falls in [x_start, x_end)."""
    pattern = r"^\d+[,.]\d+$" if want_decimal else r"^\d+$"
    in_range = sorted(
        [w for w in row_words
         if w["x1"] >= x_start and (x_end is None or w["x1"] < x_end)],
        key=lambda w: w["x1"],
    )
    for w in in_range:
        if re.match(pattern, clean_text(w["text"])):
            return clean_text(w["text"])
    return ""


def extract_items(words):
    table_words, header_y = extract_table_area(words)

    if not table_words:
        return []

    rows = group_words_into_rows(table_words, y_tolerance=16)

    # Detect column x-boundaries from the header row
    col_x = detect_col_x(words, header_y)
    desc_end_x = col_x.get("unid_desp")

    # Build sorted column list so we can compute each column's right boundary
    sorted_cols = sorted(col_x.items(), key=lambda kv: kv[1])

    def col_end(col_name):
        for j, (name, _) in enumerate(sorted_cols):
            if name == col_name and j + 1 < len(sorted_cols):
                return sorted_cols[j + 1][1]
        return None

    def get_val(row_wds, col, dec=False):
        x = col_x.get(col)
        if x is None:
            return ""
        return extract_col_value(row_wds, x, col_end(col), want_decimal=dec)

    items = []
    i = 0

    while i < len(rows):
        row = rows[i]
        txt = row_text(row)
        upper = txt.upper()

        if "PRODUCTO" in upper and "DESCRIP" in upper:
            i += 1
            continue

        if "TOTAL" in upper or "SUB-TOTAL" in upper or "SUBTOTAL" in upper:
            break

        # Split row into description side and numeric side by x-coordinate
        if desc_end_x:
            desc_words = sorted([w for w in row if w["x1"] < desc_end_x], key=lambda w: w["x1"])
            num_words  = sorted([w for w in row if w["x1"] >= desc_end_x], key=lambda w: w["x1"])
        else:
            desc_words = sorted(row, key=lambda w: w["x1"])
            num_words  = []

        desc_text = row_text(desc_words).strip()

        if not re.match(r"^\d{3,6}", desc_text):
            i += 1
            continue

        code_m = re.match(r"^(\d{3,6})\s*(.*?)$", desc_text)
        if not code_m:
            i += 1
            continue

        producto   = code_m.group(1)
        descripcion = clean_text(code_m.group(2))

        # If the numeric columns are absent on this row, look at the next row
        # (OCR sometimes places description and numbers on separate rows)
        if not num_words and i + 1 < len(rows):
            nxt = rows[i + 1]
            if desc_end_x:
                nxt_desc_txt = row_text(sorted(
                    [w for w in nxt if w["x1"] < desc_end_x], key=lambda w: w["x1"]
                )).strip()
            else:
                nxt_desc_txt = ""
            if not re.match(r"^\d{3,6}", nxt_desc_txt):
                num_words = sorted(
                    [w for w in nxt if desc_end_x and w["x1"] >= desc_end_x],
                    key=lambda w: w["x1"],
                )
                i += 1

        # Extract each column value by its x-range — OCR noise (checkmarks etc.)
        # is filtered out because it won't match the required integer/decimal pattern
        unid     = get_val(num_words, "unid_desp",   dec=False)
        cajas    = get_val(num_words, "no_cajas",    dec=False)
        lista    = get_val(num_words, "precio_lista", dec=True)
        pct      = get_val(num_words, "pct",          dec=True)
        val_desc = get_val(num_words, "valor",        dec=True)
        neto     = get_val(num_words, "precio_neto",  dec=True)
        importe_v = get_val(num_words, "importe",     dec=True)

        ok  = bool(lista or importe_v)
        raw = f"{producto} {descripcion}"

        if not ok:
            print(f"    Needs review / could not parse: {raw}")

        items.append({
            "producto":               producto,
            "descripcion":            descripcion,
            "unid_desp":              clean_number(unid),
            "no_cajas":               clean_number(cajas),
            "precio_unit_lista_hasta": clean_number(lista),
            "porcentaje_descuento":   clean_number(pct),
            "valor_descuento":        clean_number(val_desc),
            "precio_unit_neto_hasta": clean_number(neto),
            "importe":                clean_number(importe_v),
            "raw_line":               raw,
            "needs_review":           not ok,
        })
#hi
        i += 1

    return items


# =========================================================
# PUBLIC API
# =========================================================

def process_pdf(pdf_path, tmp_dir):
    """Process a single FISA invoice PDF. Returns (invoice_df, items_df)."""
    filename = os.path.basename(pdf_path)
    all_invoice_rows = []
    all_item_rows = []

    pages = convert_from_path(
        pdf_path, dpi=180, fmt="jpeg", grayscale=True, thread_count=1
    )

    for page_index, page in enumerate(pages, start=1):
        if page_index != 1:
            continue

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

    invoice_df = pd.DataFrame(all_invoice_rows)
    items_df = pd.DataFrame(all_item_rows)

    first_cols = ["factura_numero", "producto", "unid_desp", "importe"]
    other_cols = [c for c in items_df.columns if c not in first_cols]
    if not items_df.empty:
        items_df = items_df[[c for c in first_cols + other_cols if c in items_df.columns]]

    return invoice_df, items_df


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

print("\nDone.")
print(f"Excel saved to: {MASTER_EXCEL}")