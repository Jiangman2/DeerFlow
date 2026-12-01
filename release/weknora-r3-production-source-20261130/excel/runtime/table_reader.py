"""Excel-to-CSV reader for the bounded App integration candidate.

Callers own a private input copy/output directory and the process timeout/memory
limit. No formulas/macros are executed; formula values are cached values only.
"""
import csv
import datetime
import hashlib
import io
import json
import math
import os
from pathlib import Path
import stat
import sys
import zipfile

MAX_FILE = 64 * 1024 * 1024
MAX_UNPACKED = 256 * 1024 * 1024
MAX_SHEETS = 256
MAX_ROWS = 1000000
MAX_COLS = 2048
MAX_CELLS = 10000000
MAX_CELL_BYTES = 262144
MAX_OUTPUT = 256 * 1024 * 1024


class InputError(Exception):
    pass


def require(ok, code):
    if not ok:
        raise InputError(code)


def text(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, float):
        require(math.isfinite(value), 'NONFINITE_CELL_VALUE')
        if value.is_integer():
            return str(int(value))
    out = str(value)
    require('\x00' not in out, 'NUL_IN_CELL')
    require(len(out.encode('utf-8')) <= MAX_CELL_BYTES, 'CELL_SIZE_LIMIT')
    return out


def normalized_headers(row, width):
    used = {'__sheet_name'}
    headers = []
    for i in range(width):
        raw = row[i].strip() if i < len(row) else ''
        base = raw or 'column_%d' % (i + 1)
        name = base
        suffix = 1
        while name.casefold() in used:
            name = '%s_%d' % (base, suffix)
            suffix += 1
        used.add(name.casefold())
        headers.append(name)
    return headers


def validate_zip(file):
    end = zipfile._EndRecData(file)
    require(end is not None and end[zipfile._ECD_ENTRIES_TOTAL] <= 8192 and
            end[zipfile._ECD_SIZE] <= 2 * 1024 * 1024, 'INVALID_OR_OVERSIZED_ZIP_DIRECTORY')
    file.seek(0)
    with zipfile.ZipFile(file) as z:
        infos = z.infolist()
        require(len({i.filename for i in infos}) == len(infos), 'DUPLICATE_ZIP_MEMBER')
        require(sum(i.file_size for i in infos) <= MAX_UNPACKED, 'UNPACKED_SIZE_LIMIT')
        require(all(not(i.flag_bits & 1) for i in infos), 'ENCRYPTED_WORKBOOK_UNSUPPORTED')
        require('xl/workbook.xml' in z.namelist() and '[Content_Types].xml' in z.namelist(), 'XLSX_WORKBOOK_STRUCTURE_MISSING')
        # The reader opens XML members, never extracts them or follows external links.
        # Reject entity declarations before invoking the downstream XML parser.
        for info in infos:
            if info.filename.endswith(('.xml', '.rels')):
                with z.open(info) as f:
                    tail = b''
                    while True:
                        block = f.read(65536)
                        if not block:
                            break
                        scan = (tail + block).upper()
                        require(b'\x00' not in scan and b'<!DOCTYPE' not in scan and b'<!ENTITY' not in scan, 'UNSAFE_XML_DECLARATION')
                        tail = scan[-16:]
    file.seek(0)


def iter_xls(book, sheet):
    import xlrd
    require(sheet.nrows <= MAX_ROWS and sheet.ncols <= MAX_COLS, 'SHEET_SIZE_LIMIT')
    for row in sheet.get_rows():
        out = []
        for cell in row:
            if cell.ctype == xlrd.XL_CELL_DATE:
                value = xlrd.xldate_as_datetime(cell.value, book.datemode)
            elif cell.ctype == xlrd.XL_CELL_ERROR:
                value = xlrd.error_text_from_code.get(cell.value, '#ERROR')
            elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                value = bool(cell.value)
            else:
                value = cell.value
            out.append(value)
        yield out


def write_sheet(rows, name, index, output, budget):
    """Spool once to bound memory; retain all populated rows across blank gaps."""
    spool = output / ('rows-%03d.jsonl' % index)
    populated = scanned = width = 0
    first = None
    with spool.open('x', encoding='utf-8', newline='\n') as f:
        for values in rows:
            scanned += 1
            require(scanned <= MAX_ROWS and len(values) <= MAX_COLS, 'SHEET_SIZE_LIMIT')
            converted = [text(v) for v in values]
            budget['cells'] += len(converted)
            require(budget['cells'] <= MAX_CELLS, 'WORKBOOK_CELL_LIMIT')
            while converted and converted[-1] == '':
                converted.pop()
            if not converted:
                continue
            line = json.dumps(converted, ensure_ascii=False, separators=(',', ':')) + '\n'
            budget['bytes'] += len(line.encode('utf-8'))
            require(budget['bytes'] <= MAX_OUTPUT, 'NORMALIZED_OUTPUT_LIMIT')
            f.write(line)
            populated += 1
            width = max(width, len(converted))
            if first is None:
                first = converted
    public = {'sheet_index': index, 'sheet_name_sha256': hashlib.sha256(name.encode()).hexdigest(),
              'scanned_rows': scanned, 'populated_rows': populated}
    if populated == 0:
        spool.unlink()
        public['status'] = 'EMPTY_SHEET' if populated == 0 else 'HEADER_ONLY_SHEET'
        return public
    headers = normalized_headers(first, width)
    filename = 'sheet-%03d.csv' % index
    with spool.open(encoding='utf-8') as source, (output / filename).open('x', encoding='utf-8', newline='') as target:
        writer = csv.writer(target, lineterminator='\n', quoting=csv.QUOTE_ALL)
        writer.writerow(headers + ['__sheet_name'])
        next(source)
        for line in source:
            row = json.loads(line)
            writer.writerow(row + [''] * (width - len(row)) + [name])
    budget['bytes'] += (output / filename).stat().st_size
    require(budget['bytes'] <= MAX_OUTPUT, 'NORMALIZED_OUTPUT_LIMIT')
    spool.unlink()
    public.update(status='NORMALIZED', csv=filename, data_rows=populated-1, columns=width)
    return public


def normalize(source, output):
    source, output = Path(source), Path(output)
    output.mkdir(mode=0o700, exist_ok=False)
    created = []
    book = None
    try:
        fd = os.open(str(source), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        with os.fdopen(fd, 'rb') as file:
            meta = os.fstat(file.fileno())
            require(stat.S_ISREG(meta.st_mode), 'REGULAR_FILE_REQUIRED')
            require(0 < meta.st_size <= MAX_FILE, 'EMPTY_FILE' if meta.st_size == 0 else 'INPUT_SIZE_LIMIT')
            head = file.read(8)
            file.seek(0)
            if head == bytes.fromhex('d0cf11e0a1b11ae1'):
                import xlrd
                # Bounded copy is owned by this child and cannot race path replacement.
                book = xlrd.open_workbook(file_contents=file.read(MAX_FILE+1), logfile=io.StringIO(),
                                          on_demand=True, ragged_rows=True)
                names = book.sheet_names()
                kind = 'XLS_OLE'
            elif head.startswith(b'PK\x03\x04'):
                validate_zip(file)
                import openpyxl
                book = openpyxl.load_workbook(file, read_only=True, data_only=True, keep_links=False)
                names = book.sheetnames
                kind = 'XLSX'
            else:
                raise InputError('UNRECOGNIZED_EXCEL_CONTENT')
            require(0 < len(names) <= MAX_SHEETS, 'WORKSHEET_COUNT_LIMIT')
            budget = {'cells': 0, 'bytes': 0}
            for index, name in enumerate(names):
                if kind == 'XLS_OLE':
                    sheet = book.sheet_by_index(index)
                    rows = iter_xls(book, sheet)
                else:
                    sheet = book[name]
                    # Dimension hints can be stale; the streaming XML is authoritative.
                    sheet.reset_dimensions()
                    rows = sheet.iter_rows(values_only=True)
                created.append(write_sheet(rows, name, index, output, budget))
                if kind == 'XLS_OLE':
                    book.unload_sheet(index)
            require(os.fstat(file.fileno()).st_mtime_ns == meta.st_mtime_ns and
                    os.fstat(file.fileno()).st_size == meta.st_size, 'INPUT_CHANGED_DURING_READ')
        require(any(r.get('data_rows', 0) > 0 for r in created), 'NO_TABULAR_DATA_ROWS')
        return {'schema': 'weknora-excel-normalization.v1', 'status': 'NORMALIZED', 'format': kind,
                'sheets': created, 'formula_values': 'CACHED_ONLY_NO_RECALCULATION', 'original_file_modified': False}
    finally:
        if book is not None:
            if hasattr(book, 'release_resources'):
                book.release_resources()
            if hasattr(book, 'close'):
                book.close()


def main():
    try:
        require(len(sys.argv) == 3, 'INPUT_AND_PRIVATE_OUTPUT_REQUIRED')
        result = normalize(sys.argv[1], sys.argv[2])
    except Exception as error:
        result = {'status': 'FAILED', 'error_code': str(error) if isinstance(error, InputError) else 'EXCEL_PARSER_REJECTED_INPUT',
                  'error_class': type(error).__name__, 'original_file_modified': False}
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return int(result['status'] != 'NORMALIZED')


if __name__ == '__main__':
    sys.exit(main())
