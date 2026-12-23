"""Zero-dependency spreadsheet parser (.xlsx, XML .xls, .csv, .tsv, .txt, .json),
preview/column-mapping analyzer, and formula-safe .xlsx/.csv writer for ExamFlow."""

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from xml.sax.saxutils import escape

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_UPLOAD_ROWS = 20_000
ALLOWED_EXTENSIONS = {".xlsx", ".xls", ".csv", ".tsv", ".txt", ".json"}

_HEADER_ALIASES = {
    "id": "id",
    "studentid": "id",
    "student_id": "id",
    "rollno": "id",
    "roll_no": "id",
    "rollnumber": "id",
    "roll": "id",
    "regno": "id",
    "registrationno": "id",
    "prnno": "prn_no",
    "prn_no": "prn_no",
    "prn": "prn_no",
    "prnnumber": "prn_no",
    "enrollmentno": "prn_no",
    "enrolmentno": "prn_no",
    "name": "name",
    "studentname": "name",
    "student_name": "name",
    "fullname": "name",
    "full_name": "name",
    "candidatename": "name",
    "branch": "branch",
    "department": "branch",
    "dept": "branch",
    "stream": "branch",
    "course": "branch",
    "division": "division",
    "div": "division",
    "section": "division",
    "batch": "division",
    "semester": "semester",
    "sem": "semester",
    "subjectcode": "subject_code",
    "subject_code": "subject_code",
    "subject": "subject_code",
}


def sanitize_spreadsheet_cell(value):
    """Neutralize spreadsheet formula injection (=, +, -, @, tab, CR) on export."""
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return value
    text = str(value)
    stripped = text.lstrip(" ")
    if stripped and stripped[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _norm_header(raw):
    key = re.sub(r"[^a-z0-9_]", "", str(raw or "").strip().lower())
    return _HEADER_ALIASES.get(key) or _HEADER_ALIASES.get(key.replace("_", ""))


def _col_letters_to_index(ref):
    letters = "".join(ch for ch in ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _index_to_col_letters(idx):
    n = idx + 1
    out = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def _read_xlsx_rows(raw_bytes):
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        shared_strings = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    parts = [t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"]
                    shared_strings.append("".join(parts))

        sheet_paths = sorted(
            name for name in zf.namelist()
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        )
        if not sheet_paths:
            raise ValueError("No worksheet found inside .xlsx file.")

        sheet_root = ET.fromstring(zf.read(sheet_paths[0]))
        rows = []
        for row_el in sheet_root.iter():
            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                continue
            row_vals = {}
            max_col = -1
            for c_el in row_el:
                if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                    continue
                ref = c_el.attrib.get("r", "")
                col_idx = _col_letters_to_index(ref) if ref else (max_col + 1)
                max_col = max(max_col, col_idx)
                cell_type = c_el.attrib.get("t", "")

                val = ""
                if cell_type == "inlineStr":
                    val = "".join(t.text or "" for t in c_el.iter() if t.tag.endswith("}t") or t.tag == "t")
                else:
                    v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                    if v_el is not None and v_el.text is not None:
                        if cell_type == "s":
                            s_idx = int(v_el.text)
                            val = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else ""
                        else:
                            val = v_el.text
                row_vals[col_idx] = str(val).strip()

            if max_col >= 0:
                row_list = [row_vals.get(i, "") for i in range(max_col + 1)]
                if any(cell != "" for cell in row_list):
                    rows.append(row_list)
                    if len(rows) > MAX_UPLOAD_ROWS + 1:
                        raise ValueError(f"Row limit exceeded: maximum {MAX_UPLOAD_ROWS:,} student rows allowed.")
        return rows


def _read_xml_xls_rows(raw_bytes):
    root = ET.fromstring(raw_bytes.decode("utf-8", errors="replace"))
    rows = []
    for row_el in root.iter():
        if not (row_el.tag.endswith("}Row") or row_el.tag == "Row"):
            continue
        vals = []
        for cell_el in row_el:
            if not (cell_el.tag.endswith("}Cell") or cell_el.tag == "Cell"):
                continue
            data_el = next((ch for ch in cell_el if ch.tag.endswith("}Data") or ch.tag == "Data"), None)
            vals.append((data_el.text or "").strip() if data_el is not None else "")
        if any(v != "" for v in vals):
            rows.append(vals)
            if len(rows) > MAX_UPLOAD_ROWS + 1:
                raise ValueError(f"Row limit exceeded: maximum {MAX_UPLOAD_ROWS:,} student rows allowed.")
    return rows


def _decode_text(raw_bytes):
    for enc in ("utf-8-sig", "utf-16", "utf-8", "cp1252", "latin-1"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _read_delimited_rows(raw_bytes, ext):
    text = _decode_text(raw_bytes)
    if ext == ".tsv":
        delimiter = "\t"
    else:
        sample = "\n".join(text.splitlines()[:10])
        delimiter = ","
        for cand in ("\t", ";", "|", ","):
            if cand in sample:
                try:
                    dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
                    delimiter = dialect.delimiter
                    break
                except csv.Error:
                    if cand == "\t" and "\t" in sample:
                        delimiter = "\t"
                        break
                    if cand == ";" and ";" in sample and "," not in sample:
                        delimiter = ";"
                        break
                    if cand == "|" and "|" in sample:
                        delimiter = "|"
                        break
    rows = []
    for row in csv.reader(io.StringIO(text), delimiter=delimiter):
        cleaned = [str(c).strip() for c in row]
        if any(cleaned):
            rows.append(cleaned)
            if len(rows) > MAX_UPLOAD_ROWS + 1:
                raise ValueError(f"Row limit exceeded: maximum {MAX_UPLOAD_ROWS:,} student rows allowed.")
    return rows


def _read_json_rows(raw_bytes):
    text = _decode_text(raw_bytes)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Corrupt JSON file: {exc}")

    if isinstance(parsed, dict) and isinstance(parsed.get("students"), list):
        items = parsed["students"]
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise ValueError("JSON file must be an array of student objects or {\"students\": [...]}.")

    if not items:
        raise ValueError("JSON file contains zero student records.")
    if len(items) > MAX_UPLOAD_ROWS:
        raise ValueError(f"Row limit exceeded: maximum {MAX_UPLOAD_ROWS:,} student rows allowed.")

    headers = []
    seen_h = set()
    for item in items[:50]:
        if not isinstance(item, dict):
            raise ValueError("Each item in the JSON array must be an object.")
        for k in item.keys():
            ks = str(k)
            if ks not in seen_h:
                seen_h.add(ks)
                headers.append(ks)
    rows = [headers]
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Each item in the JSON array must be an object.")
        rows.append([str(item.get(h, "") or "").strip() for h in headers])
    return rows


def extract_tabular_rows(filename, raw_bytes):
    """Validate file size/type and extract 2D string rows."""
    if raw_bytes is None or len(raw_bytes) == 0:
        raise ValueError("Uploaded file is empty.")
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise ValueError("File size exceeds the 10 MB limit.")

    lower = (filename or "").strip().lower()
    ext = "." + lower.rsplit(".", 1)[-1] if "." in lower else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(
            f"Unsupported file type '{ext or 'unknown'}'. Upload .xlsx, .xls, .csv, .tsv, .txt, or .json."
        )

    if ext == ".json":
        rows = _read_json_rows(raw_bytes)
    elif raw_bytes[:2] == b"PK" or ext == ".xlsx":
        try:
            rows = _read_xlsx_rows(raw_bytes)
        except (zipfile.BadZipFile, ET.ParseError) as exc:
            raise ValueError(f"Corrupt or invalid .xlsx file: {exc}")
    elif raw_bytes[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ValueError(
            "Binary legacy .xls files must be parsed via the browser SheetJS uploader or saved as .xlsx / .csv."
        )
    elif ext == ".xls" and (raw_bytes.lstrip().startswith(b"<?xml") or b"<Workbook" in raw_bytes[:512]):
        try:
            rows = _read_xml_xls_rows(raw_bytes)
        except ET.ParseError as exc:
            raise ValueError(f"Corrupt XML .xls file: {exc}")
    else:
        rows = _read_delimited_rows(raw_bytes, ext)

    if not rows:
        raise ValueError("Uploaded file contains no rows.")
    if len(rows) - 1 > MAX_UPLOAD_ROWS:
        raise ValueError(f"Row limit exceeded: maximum {MAX_UPLOAD_ROWS:,} student rows allowed.")
    return rows


def analyze_student_rows(rows, existing_ids, column_map=None, strict_columns=False):
    """Analyze tabular rows against existing student IDs and return preview + parsed records.

    Args:
        rows: list of string lists (row 0 is header unless column_map explicitly maps indices).
        existing_ids: set of uppercase existing student IDs in DB.
        column_map: optional dict like {"id": 0, "name": 1, "branch": 2, ...}.
        strict_columns: if True, requires recognized id, name, branch headers and matching column widths.
    """
    if not rows:
        raise ValueError("Uploaded file is empty.")

    headers = [str(h or "").strip() for h in rows[0]]
    auto_map = {}
    for idx, h in enumerate(headers):
        norm = _norm_header(h)
        if norm and norm not in auto_map:
            auto_map[norm] = idx

    effective_map = dict(auto_map)
    if isinstance(column_map, dict) and column_map:
        for field, col_idx in column_map.items():
            if col_idx is not None and str(col_idx) != "":
                try:
                    c_i = int(col_idx)
                    if 0 <= c_i < len(headers):
                        effective_map[str(field)] = c_i
                except (TypeError, ValueError):
                    pass

    missing_required = [req for req in ("id", "name", "branch") if req not in effective_map]

    if strict_columns and missing_required:
        raise ValueError(
            "Strict columns check failed: missing required headers for "
            + ", ".join(missing_required)
            + ". Found headers: "
            + ", ".join(headers)
        )

    if missing_required:
        return {
            "needs_mapping": True,
            "detected_headers": headers,
            "suggested_mapping": effective_map,
            "missing_fields": missing_required,
            "summary": {"total_rows": max(0, len(rows) - 1), "new_count": 0, "duplicate_count": 0, "invalid_count": 0},
            "new_rows": [],
            "duplicate_rows": [],
            "invalid_rows": [],
            "valid_students": [],
        }

    # Check if row 0 is actually a header row or data row (when user supplied mapping on headerless file)
    data_start = 1
    if not auto_map and column_map:
        data_start = 0

    seen_in_file = set()
    new_rows = []
    duplicate_rows = []
    invalid_rows = []
    valid_students = []

    def _cell(row, field):
        idx = effective_map.get(field)
        if idx is None or idx >= len(row):
            return ""
        return str(row[idx] or "").strip()

    for offset, row in enumerate(rows[data_start:], start=data_start + 1):
        if strict_columns and len(row) != len(headers):
            invalid_rows.append({
                "row_number": offset,
                "reason": f"Expected {len(headers)} columns, found {len(row)}.",
                "raw": row,
            })
            continue

        sid = _cell(row, "id")
        name = _cell(row, "name")
        branch = _cell(row, "branch").upper()
        prn_no = _cell(row, "prn_no")
        division = (_cell(row, "division") or "A").upper()
        semester = _cell(row, "semester") or "1"
        subject_code = _cell(row, "subject_code").upper()

        if not sid or not name or not branch:
            missing_parts = [lbl for lbl, val in (("ID", sid), ("Name", name), ("Branch", branch)) if not val]
            invalid_rows.append({
                "row_number": offset,
                "reason": f"Missing required value(s): {', '.join(missing_parts)}.",
                "raw": row,
            })
            continue

        sid_key = sid.upper()
        record = {
            "id": sid,  # Keep as exact text so leading zeros survive
            "prn_no": prn_no,
            "name": name,
            "branch": branch,
            "division": division,
            "semester": semester,
            "subject_code": subject_code,
            "extra_info": "",
        }

        if sid_key in seen_in_file:
            duplicate_rows.append({
                "row_number": offset,
                "id": sid,
                "name": name,
                "branch": branch,
                "source": "file",
                "record": record,
            })
            continue

        seen_in_file.add(sid_key)

        if sid_key in existing_ids:
            duplicate_rows.append({
                "row_number": offset,
                "id": sid,
                "name": name,
                "branch": branch,
                "source": "database",
                "record": record,
            })
        else:
            new_rows.append({
                "row_number": offset,
                "id": sid,
                "name": name,
                "branch": branch,
            })
            valid_students.append(record)

    return {
        "needs_mapping": False,
        "detected_headers": headers,
        "suggested_mapping": effective_map,
        "missing_fields": [],
        "summary": {
            "total_rows": max(0, len(rows) - data_start),
            "new_count": len(new_rows),
            "duplicate_count": len(duplicate_rows),
            "invalid_count": len(invalid_rows),
        },
        "new_rows": new_rows,
        "duplicate_rows": duplicate_rows,
        "invalid_rows": invalid_rows,
        "valid_students": valid_students,
    }


def build_xlsx_bytes(sheet_title, headers, rows):
    """Build a valid multi-row .xlsx spreadsheet in memory with formula-injection protection."""
    safe_title = re.sub(r"[\[\]:*?/\\]", "_", str(sheet_title or "Sheet1"))[:31] or "Sheet1"
    all_rows = [headers] + list(rows)

    sheet_rows_xml = []
    for r_idx, row in enumerate(all_rows, start=1):
        cells_xml = []
        for c_idx, val in enumerate(row):
            ref = f"{_index_to_col_letters(c_idx)}{r_idx}"
            if r_idx > 1 and isinstance(val, (int, float)) and not isinstance(val, bool):
                cells_xml.append(f'<c r="{ref}" s="0"><v>{val}</v></c>')
            else:
                safe_val = sanitize_spreadsheet_cell(val)
                text = escape(str(safe_val))
                style = ' s="1"' if r_idx == 1 else ' s="0"'
                cells_xml.append(f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{text}</t></is></c>')
        sheet_rows_xml.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    worksheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows_xml)}</sheetData>'
        "</worksheet>"
    )

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
        "</fonts>"
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF17264D"/></patternFill></fill>'
        "</fills>"
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
        "</cellXfs>"
        "</styleSheet>"
    )

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        "</Types>"
    )

    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{escape(safe_title)}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )

    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        "</Relationships>"
    )

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", worksheet_xml)
    return out.getvalue()
