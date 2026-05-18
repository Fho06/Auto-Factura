import io
import os
import tempfile

import pandas as pd
from flask import Flask, render_template, request, send_file

import fisa
import polar

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50 MB

PROCESSORS = {
    "fisa": fisa.process_pdf,
    "polar": polar.process_pdf,
}


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/process/<supplier>", methods=["POST"])
def process(supplier):
    if supplier not in PROCESSORS:
        return "Proveedor desconocido", 400

    if "file" not in request.files or request.files["file"].filename == "":
        return "No se seleccionó ningún archivo", 400

    f = request.files["file"]
    if not f.filename.lower().endswith(".pdf"):
        return "Solo se aceptan archivos PDF", 400

    with tempfile.TemporaryDirectory() as tmp_dir:
        pdf_path = os.path.join(tmp_dir, f.filename)
        f.save(pdf_path)

        invoice_df, items_df = PROCESSORS[supplier](pdf_path, tmp_dir)

        output = io.BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            invoice_df.to_excel(writer, sheet_name="Invoices", index=False)
            items_df.to_excel(writer, sheet_name="Items", index=False)
        output.seek(0)

        stem = os.path.splitext(f.filename)[0]
        return send_file(
            output,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name=f"{supplier}_{stem}.xlsx",
        )


if __name__ == "__main__":
    app.run(debug=True, port=5000)
