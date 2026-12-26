"""Текст из файлов Office и OpenDocument: части zip читаются с пределом размера, DTD и сущности запрещены."""
import io
import posixpath
import re
import zipfile
from datetime import datetime, timedelta
from xml.etree import ElementTree

from ..services import ServiceError


WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
DRAWING = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
PRESENTATION = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
RELATION = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
ODF_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
ODF_TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
ODF_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
MAX_ZIP_ENTRIES = 2000
MAX_PART = 20 * 1024 * 1024
MAX_PARTS_TOTAL = 64 * 1024 * 1024
MAIN_PART = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml", "odf": "content.xml"}


def invalid(message, code="DOCUMENT_INVALID", status=422):
    return ServiceError(status, code, message)


class SafeTreeBuilder(ElementTree.TreeBuilder):
    # Вызывается после определения кодировки XML и до раскрытия сущностей.
    def doctype(self, name, pubid, system):
        raise invalid("Documents with DTD or entities are not supported")


class Package:
    def __init__(self, data):
        try:
            self.archive = zipfile.ZipFile(io.BytesIO(data))
        except (zipfile.BadZipFile, ValueError) as error:
            raise invalid("Document is not a valid zip package") from error
        if len(self.archive.infolist()) > MAX_ZIP_ENTRIES:
            raise invalid("Document contains too many parts", "DOCUMENT_TOO_LARGE", 413)
        self.names = set(self.archive.namelist())
        self.total = 0
        self.skipped = []

    def xml(self, name):
        if name not in self.names:
            raise invalid(f"Document has no {name}")
        entry = self.archive.getinfo(name)
        if entry.flag_bits & 0x1:
            raise invalid("Document is encrypted", "DOCUMENT_ENCRYPTED")
        try:
            # Заявленный размер в zip может быть ложным: читаем не больше предела.
            with self.archive.open(entry) as stream:
                data = stream.read(MAX_PART + 1)
        except (zipfile.BadZipFile, NotImplementedError, OSError, EOFError, ValueError, RuntimeError) as error:
            raise invalid(f"Document part {name} cannot be read") from error
        self.reserve(len(data))
        try:
            return ElementTree.fromstring(data, parser=ElementTree.XMLParser(target=SafeTreeBuilder()))
        except (ElementTree.ParseError, ValueError, LookupError) as error:
            raise invalid(f"Document part {name} cannot be parsed") from error

    def reserve(self, size):
        # Учитываем и разворачивание повторов/пропусков таблицы до выделения памяти.
        self.total += size
        if size > MAX_PART or self.total > MAX_PARTS_TOTAL:
            raise invalid("Document text is too large", "DOCUMENT_TOO_LARGE", 413)

    def links(self, name):
        """Связи части: идентификатор или тип связи и путь внутри пакета."""
        folder, base = posixpath.split(name)
        path = f"{folder}/_rels/{base}.rels"
        if path not in self.names:
            return []
        return [(link.get("Id"), (link.get("Type") or "").rsplit("/", 1)[-1],
                 posixpath.normpath(posixpath.join("/", folder, link.get("Target") or "")).lstrip("/"))
                for link in self.xml(path) if link.get("TargetMode") != "External"]


def repeat_count(raw):
    if len(raw) > 9 or not raw.isdecimal() or int(raw) < 1:
        raise invalid("Invalid table repetition")
    return int(raw)


class TableRow:
    """Пустые ячейки задают положение следующей колонки. Завершающие пустоты опускаем."""
    def __init__(self, package):
        self.package = package
        self.cells, self.gap = [], 0

    def add(self, text, count=1):
        text = " ".join(text.split())
        if not text:
            self.gap += count
            return
        self.package.reserve(self.gap + count * (len(text) + 1))
        self.cells.append("\t" * self.gap + text + ("\t" + text) * (count - 1))
        self.gap = 1

    def append_to(self, lines, repeat=1):
        if self.cells:
            row = "".join(self.cells)
            self.package.reserve((len(row) + 1) * (repeat - 1))
            lines.append(row + ("\n" + row) * (repeat - 1))


def docx_walk(package, element, lines, current, row=None):
    for child in element:
        if child.tag == WORD + "tr":
            cells = TableRow(package)
            docx_walk(package, child, lines, [], cells)
            cells.append_to(lines)
        elif child.tag == WORD + "tc" and row is not None:
            inner = []
            docx_walk(package, child, inner, [])
            row.add(" ".join(inner))
            span = child.find(WORD + "tcPr/" + WORD + "gridSpan")
            if span is not None:
                row.add("", repeat_count(span.get(WORD + "val", "1")) - 1)
        elif child.tag == WORD + "p":
            paragraph = []
            docx_walk(package, child, lines, paragraph)
            lines.append("".join(paragraph))
        elif child.tag == WORD + "t":
            current.append(child.text or "")
        elif child.tag == WORD + "tab":
            current.append("\t")
        elif child.tag in (WORD + "br", WORD + "cr"):
            current.append("\n")
        else:
            # w:delText (удалённый в рецензировании текст) не является частью документа.
            docx_walk(package, child, lines, current, row)


def docx_text(package):
    body = package.xml(MAIN_PART["docx"]).find(WORD + "body")
    if body is None:
        raise invalid("DOCX has no document body")
    refs = {node.get(RELATION + "id") for node in body.iter()
            if node.tag in (WORD + "headerReference", WORD + "footerReference")}
    headers, lines, footers = [], [], []
    seen = set()
    for key, kind, path in package.links(MAIN_PART["docx"]):
        if key in refs and kind in ("header", "footer") and path not in seen:
            seen.add(path)
            if path not in package.names:
                package.skipped.append({"path": path, "reason": "В документе отсутствует колонтитул"})
                continue
            docx_walk(package, package.xml(path), headers if kind == "header" else footers, [])
    docx_walk(package, body, lines, [])
    return "\n".join(headers + lines + footers)


def date_styles(package):
    if "xl/styles.xml" not in package.names:
        return {}
    root = package.xml("xl/styles.xml")
    custom = {item.get("numFmtId"): item.get("formatCode") or "" for item in root.iter(SHEET + "numFmt")}
    formats = root.find(SHEET + "cellXfs")
    styles = {}
    for index, item in enumerate(formats if formats is not None else ()):
        number = item.get("numFmtId") or "0"
        code = re.sub(r'"[^"]*"|\\.', "", custom.get(number, ""))
        # [h], [m], [s] накапливают время и не сбрасываются через сутки.
        if number == "46" or re.search(r"\[(?:h+|m+|s+)\]", code, re.IGNORECASE):
            styles[str(index)] = "duration"
        elif (number.isdigit() and (14 <= int(number) <= 22 or 45 <= int(number) <= 47)
              or re.search(r"[ymdhs]", re.sub(r"\[[^\]]*\]", "", code), re.IGNORECASE)):
            styles[str(index)] = "date"
    return styles


def duration(seconds):
    hours, remainder = divmod(round(abs(seconds)), 3600)
    minutes, remainder = divmod(remainder, 60)
    return f"{'-' if seconds < 0 else ''}{hours:02}:{minutes:02}:{remainder:02}"


def excel_date(value, epoch, style):
    number = float(value)
    if style == "duration":
        return duration(number * 86400)
    if number < 1:
        return (datetime(2000, 1, 1) + timedelta(seconds=round(number * 86400))).strftime("%H:%M:%S")
    moment = epoch + timedelta(seconds=round(number * 86400))
    return moment.strftime("%Y-%m-%d" if moment.time() == datetime.min.time() else "%Y-%m-%d %H:%M:%S")


def xlsx_text(package):
    book = package.xml(MAIN_PART["xlsx"])
    links = {key: path for key, _, path in package.links(MAIN_PART["xlsx"])}
    shared = []
    if "xl/sharedStrings.xml" in package.names:
        # Фонетические подсказки (rPh) не входят в текст ячейки.
        shared = ["".join(part.text or "" for node in item for part in ([node] if node.tag == SHEET + "t" else node.findall(SHEET + "t")
                                                                        if node.tag == SHEET + "r" else []))
                  for item in package.xml("xl/sharedStrings.xml").iter(SHEET + "si")]
    dates = date_styles(package)
    properties = book.find(SHEET + "workbookPr")
    epoch = datetime(1904, 1, 1) if properties is not None and properties.get("date1904") in ("1", "true") else datetime(1899, 12, 30)

    def value(cell):
        kind = cell.get("t")
        if kind == "inlineStr":
            return "".join(node.text or "" for node in cell.iter(SHEET + "t"))
        text = cell.findtext(SHEET + "v")
        # У строковой формулы пустой <v/> — вычисленная пустая строка.
        if not text and (kind != "str" or text is None) and (formula := cell.findtext(SHEET + "f")):
            return "=" + formula
        text = text or ""
        if kind == "s":
            return shared[int(text)] if text.isdigit() and int(text) < len(shared) else ""
        if kind == "b":
            return "ИСТИНА" if text == "1" else "ЛОЖЬ"
        if kind in (None, "n") and text and (style := dates.get(cell.get("s", "0"))):
            try:
                return excel_date(text, epoch, style)
            except (ValueError, OverflowError):
                return text
        return text

    parts = []
    for sheet in book.iter(SHEET + "sheet"):
        path = links.get(sheet.get(RELATION + "id"))
        if path not in package.names or "worksheets/" not in path:
            continue
        rows = []
        for row in package.xml(path).iter(SHEET + "row"):
            # Пустые ячейки в XML опущены: позицию столбца даёт адрес ячейки.
            cells, last = TableRow(package), 0
            for cell in row.iter(SHEET + "c"):
                letters = re.match(r"[A-Z]{1,3}", cell.get("r") or "")
                column = last + 1
                if letters:
                    column = 0
                    for letter in letters[0]:
                        column = column * 26 + ord(letter) - 64
                if column > last + 1:
                    cells.add("", column - last - 1)
                cells.add(value(cell))
                last = column
            cells.append_to(rows)
        if rows:
            parts.append(f"Лист «{sheet.get('name')}»\n" + "\n".join(rows))
    return "\n\n".join(parts)


def slide_lines(root):
    # Удаляем только автонабранный номер слайда, включая его кэшированный текст.
    for shape in root.iter(PRESENTATION + "sp"):
        if any(node.get("type") == "sldNum" for node in shape.iter(PRESENTATION + "ph")):
            shape.clear()
    lines = ["".join("\n" if node.tag == DRAWING + "br" else node.text or ""
                     for node in paragraph.iter() if node.tag in (DRAWING + "t", DRAWING + "br"))
             for paragraph in root.iter(DRAWING + "p")]
    return [line for line in lines if line.strip()]


def pptx_text(package):
    links = {key: path for key, kind, path in package.links(MAIN_PART["pptx"]) if kind == "slide"}
    order = [links.get(item.get(RELATION + "id")) for item in package.xml(MAIN_PART["pptx"]).iter() if item.tag.endswith("}sldId")]
    parts = []
    for number, path in enumerate(order, 1):
        if path not in package.names:
            continue
        lines = slide_lines(package.xml(path))
        notes = [line for _, kind, target in package.links(path) if kind == "notesSlide" and target in package.names
                 for line in slide_lines(package.xml(target))]
        if notes:
            lines += ["Заметки:", *notes]
        if lines:
            parts.append(f"Слайд {number}\n" + "\n".join(lines))
    return "\n\n".join(parts)


def odf_inline(element):
    parts = [element.text or ""]
    for child in element:
        if child.tag == ODF_TEXT + "tab":
            parts.append("\t")
        elif child.tag == ODF_TEXT + "line-break":
            parts.append("\n")
        elif child.tag == ODF_TEXT + "s":
            count = child.get(ODF_TEXT + "c") or "1"
            parts.append(" " * min(int(count) if count.isdigit() else 1, 100))
        elif not child.tag.endswith("}annotation"):
            parts.append(odf_inline(child))
        parts.append(child.tail or "")
    return "".join(parts)


def odf_walk(element, lines, package):
    for child in element:
        if child.tag in (ODF_TEXT + "p", ODF_TEXT + "h"):
            lines.append(odf_inline(child))
        elif child.tag == ODF_TABLE + "table-row":
            row = TableRow(package)
            for cell in child:
                if cell.tag not in (ODF_TABLE + "table-cell", ODF_TABLE + "covered-table-cell"):
                    continue
                inner = []
                odf_walk(cell, inner, package)
                text = " ".join(inner)
                # В Calc «30:00» может означать как 30 часов, так и 30 минут.
                time = re.fullmatch(r"(-?)P(?:(\d{1,9})D)?T(\d{1,9})H(\d{1,9})M(\d{1,9}(?:\.\d+)?)S",
                                    cell.get(ODF_OFFICE + "time-value", ""))
                if time and re.fullmatch(r"-?[\d:]*", text):
                    sign, days, hours, minutes, seconds = time.groups()
                    total = (int(days or 0) * 24 + int(hours)) * 3600 + int(minutes) * 60 + float(seconds)
                    text = duration(-total if sign else total)
                row.add(text, repeat_count(cell.get(ODF_TABLE + "number-columns-repeated", "1")))
            row.append_to(lines, repeat_count(child.get(ODF_TABLE + "number-rows-repeated", "1")))
        elif child.tag != ODF_TEXT + "tracked-changes":
            if child.tag == ODF_TABLE + "table" and child.get(ODF_TABLE + "name"):
                lines.append(f"Таблица «{child.get(ODF_TABLE + 'name')}»")
            odf_walk(child, lines, package)


def odf_text(package):
    if "META-INF/manifest.xml" in package.names and any(
            node.tag.endswith("}encryption-data") for node in package.xml("META-INF/manifest.xml").iter()):
        raise invalid("Document is encrypted", "DOCUMENT_ENCRYPTED")
    lines = []
    for node in package.xml(MAIN_PART["odf"]).iter():
        if node.tag.endswith("}body"):
            odf_walk(node, lines, package)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


READERS = {"docx": docx_text, "xlsx": xlsx_text, "pptx": pptx_text, "odf": odf_text}


def office_kind(names):
    """Вид документа по содержимому zip; None для обычного архива."""
    names = set(names)
    if "content.xml" in names and "mimetype" in names:
        return "odf"
    return next((kind for kind in ("docx", "xlsx", "pptx") if MAIN_PART[kind] in names), None)


def office_text(kind, data):
    package = Package(data)
    with package.archive:
        try:
            return READERS[kind](package), package.skipped
        except RecursionError as error:
            raise invalid("Document structure is too deep") from error
