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
RELATION = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
ODF_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
ODF_TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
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
        self.total += len(data)
        if len(data) > MAX_PART or self.total > MAX_PARTS_TOTAL:
            raise invalid("Document text is too large", "DOCUMENT_TOO_LARGE", 413)
        try:
            return ElementTree.fromstring(data, parser=ElementTree.XMLParser(target=SafeTreeBuilder()))
        except (ElementTree.ParseError, ValueError, LookupError) as error:
            raise invalid(f"Document part {name} cannot be parsed") from error

    def links(self, name):
        """Связи части: идентификатор или тип связи и путь внутри пакета."""
        folder, base = posixpath.split(name)
        path = f"{folder}/_rels/{base}.rels"
        if path not in self.names:
            return []
        return [(link.get("Id"), (link.get("Type") or "").rsplit("/", 1)[-1],
                 posixpath.normpath(posixpath.join("/", folder, link.get("Target") or "")).lstrip("/"))
                for link in self.xml(path) if link.get("TargetMode") != "External"]


def docx_walk(element, lines, current):
    for child in element:
        if child.tag == WORD + "p":
            paragraph = []
            docx_walk(child, lines, paragraph)
            lines.append("".join(paragraph))
        elif child.tag == WORD + "t":
            current.append(child.text or "")
        elif child.tag == WORD + "tab":
            current.append("\t")
        elif child.tag in (WORD + "br", WORD + "cr"):
            current.append("\n")
        else:
            # w:delText (удалённый в рецензировании текст) не является частью документа.
            docx_walk(child, lines, current)


def docx_text(package):
    body = package.xml(MAIN_PART["docx"]).find(WORD + "body")
    if body is None:
        raise invalid("DOCX has no document body")
    lines = []
    docx_walk(body, lines, [])
    return "\n".join(lines)


def date_styles(package):
    if "xl/styles.xml" not in package.names:
        return set()
    root = package.xml("xl/styles.xml")
    custom = {item.get("numFmtId"): item.get("formatCode") or "" for item in root.iter(SHEET + "numFmt")}
    formats = root.find(SHEET + "cellXfs")
    styles = set()
    for index, item in enumerate(formats if formats is not None else ()):
        number = item.get("numFmtId") or "0"
        code = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", custom.get(number, ""))
        if number.isdigit() and (14 <= int(number) <= 22 or 45 <= int(number) <= 47) or re.search(r"[ymdhs]", code, re.I):
            styles.add(str(index))
    return styles


def excel_date(value, epoch):
    number = float(value)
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
        text = cell.findtext(SHEET + "v") or ""
        if kind == "s":
            return shared[int(text)] if text.isdigit() and int(text) < len(shared) else ""
        if kind == "b":
            return "ИСТИНА" if text == "1" else "ЛОЖЬ"
        if kind in (None, "n") and text and cell.get("s") in dates:
            try:
                return excel_date(text, epoch)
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
            cells, last = [], 0
            for cell in row.iter(SHEET + "c"):
                letters = re.match(r"[A-Z]{1,3}", cell.get("r") or "")
                column = last + 1
                if letters:
                    column = 0
                    for letter in letters[0]:
                        column = column * 26 + ord(letter) - 64
                text = " ".join(value(cell).split())
                if text:
                    cells.append("\t" * min(max(column - max(last, 1), 0), 50) + text)
                    last = column
            if cells:
                rows.append("".join(cells))
        if rows:
            parts.append(f"Лист «{sheet.get('name')}»\n" + "\n".join(rows))
    return "\n\n".join(parts)


def slide_lines(root):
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
                 for line in slide_lines(package.xml(target)) if not line.strip().isdigit()]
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


def odf_walk(element, lines):
    for child in element:
        if child.tag in (ODF_TEXT + "p", ODF_TEXT + "h"):
            lines.append(odf_inline(child))
        elif child.tag == ODF_TABLE + "table-row":
            cells = []
            for cell in child:
                inner = []
                odf_walk(cell, inner)
                cells.append(" ".join(inner))
            lines.append("\t".join(cells).rstrip("\t"))
        elif child.tag != ODF_TEXT + "tracked-changes":
            if child.tag == ODF_TABLE + "table" and child.get(ODF_TABLE + "name"):
                lines.append(f"Таблица «{child.get(ODF_TABLE + 'name')}»")
            odf_walk(child, lines)


def odf_text(package):
    if "META-INF/manifest.xml" in package.names and any(
            node.tag.endswith("}encryption-data") for node in package.xml("META-INF/manifest.xml").iter()):
        raise invalid("Document is encrypted", "DOCUMENT_ENCRYPTED")
    lines = []
    for node in package.xml(MAIN_PART["odf"]).iter():
        if node.tag.endswith("}body"):
            odf_walk(node, lines)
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
            return READERS[kind](package)
        except RecursionError as error:
            raise invalid("Document structure is too deep") from error
