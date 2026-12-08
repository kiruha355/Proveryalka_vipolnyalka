"""Форматы загрузки: таблицы, презентации, PDF, письма, кодировки и архивы с пределами."""
import bz2
import gzip
import io
import lzma
import tarfile
import time
import zipfile

import pytest

from proveryalka.services import ServiceError
from proveryalka.sources import documents
from proveryalka.sources.documents import extract_document
from test_documents import docx


RULE = "Отменённую заявку нельзя исполнить."
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def extract(name, data, max_chars=100_000):
    return extract_document(name, data, 20 * 1024 * 1024, max_chars)


def pack(files, **options):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED, **options) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return stream.getvalue()


def tar(files):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    return stream.getvalue()


def links(*items):
    body = "".join(f'<Relationship Id="{key}" Type="{REL}/{kind}" Target="{target}"/>' for key, kind, target in items)
    return f'<Relationships xmlns="{PACKAGE_REL}">{body}</Relationships>'


def xlsx():
    main = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    return pack({
        "[Content_Types].xml": "<Types/>",
        "xl/workbook.xml": f'<workbook {main} xmlns:r="{REL}"><sheets><sheet name="Правила" sheetId="1" r:id="r2"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": links(("r2", "worksheet", "/xl/worksheets/sheet7.xml")),
        "xl/sharedStrings.xml": f"<sst {main}><si><t>Статус</t></si><si><r><t>Отме</t></r><r><t>нена</t></r></si></sst>",
        "xl/styles.xml": f'<styleSheet {main}><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>',
        "xl/worksheets/sheet7.xml": f'''<worksheet {main}><sheetData>
            <row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="s"><v>1</v></c></row>
            <row r="1048576"><c r="B1048576" s="1"><v>45292</v></c><c r="C1048576"><f>1+1</f><v>2</v></c><c r="D1048576" t="b"><v>1</v></c></row>
            </sheetData></worksheet>''',
    })


def pptx():
    space = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="urn:p"'
    slide = lambda text: f"<p:sld {space}><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:sld>"
    return pack({
        "[Content_Types].xml": "<Types/>",
        "ppt/presentation.xml": f'<p:presentation {space} xmlns:r="{REL}"><p:sldIdLst><p:sldId r:id="b"/><p:sldId r:id="a"/></p:sldIdLst></p:presentation>',
        "ppt/_rels/presentation.xml.rels": links(("a", "slide", "slides/slide1.xml"), ("b", "slide", "slides/slide2.xml")),
        "ppt/slides/slide1.xml": slide("Исполнение"), "ppt/slides/slide2.xml": slide("Отмена"),
        "ppt/slides/_rels/slide2.xml.rels": links(("n", "notesSlide", "../notesSlides/notesSlide1.xml")),
        "ppt/notesSlides/notesSlide1.xml": slide(RULE),
    })


def odt():
    return pack({
        "mimetype": "application/vnd.oasis.opendocument.text",
        "content.xml": f'''<o:document xmlns:o="urn:oasis:names:tc:opendocument:xmlns:office:1.0" xmlns:t="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
            xmlns:b="urn:oasis:names:tc:opendocument:xmlns:table:1.0"><o:body><o:text><t:tracked-changes><t:p>удалено</t:p></t:tracked-changes><t:h>Правила</t:h><t:p>{RULE}</t:p><b:table b:name="Роли"><b:table-row><b:table-cell><t:p>А</t:p></b:table-cell><b:table-cell><t:p>Б</t:p></b:table-cell></b:table-row></b:table></o:text></o:body></o:document>''',
    })


def pdf(text="Cancelled order is final", password=None):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
    writer = PdfWriter()
    for content in (text, ""):
        page = writer.add_blank_page(300, 300)
        if content:
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 12 Tf 20 200 Td ({content}) Tj ET".encode())
            page[NameObject("/Contents")] = writer._add_object(stream)
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    if password:
        writer.encrypt(password, algorithm="AES-256")
    stream = io.BytesIO()
    writer.write(stream)
    return stream.getvalue()


def test_spreadsheet_presentation_and_opendocument_text():
    text, info = extract("Правила.xlsx", xlsx())
    assert text == "Лист «Правила»\nСтатус\t\tОтменена\n\t2024-01-01\t2\tИСТИНА" and info["format"] == "xlsx"
    text, info = extract("Правила.pptx", pptx())
    assert text == f"Слайд 1\nОтмена\nЗаметки:\n{RULE}\n\nСлайд 2\nИсполнение" and info["format"] == "pptx"
    text, info = extract("Правила.odt", odt())
    assert text == f"Правила\n{RULE}\nТаблица «Роли»\nА\tБ" and info["format"] == "odt"


def test_pdf_text_and_pages_without_text_are_reported():
    text, info = extract("rules.pdf", pdf())
    assert text == "Cancelled order is final" and info["media_type"] == "application/pdf"
    assert info["skipped"] == [{"path": "Страница 2", "reason": "Нет текстового слоя"}]
    assert extract("rules.pdf", pdf(password=""))[0] == text
    for data, code in ((pdf(text=""), "DOCUMENT_NO_TEXT"), (pdf(password="secret"), "DOCUMENT_ENCRYPTED")):
        with pytest.raises(ServiceError) as error:
            extract("rules.pdf", data)
        assert error.value.code == code


@pytest.mark.parametrize("name", ["order.py", "flow.bpmn", "api.yaml", "schema.sql", "diagram.puml", "server.log", "Dockerfile", "rules.неизвестно"])
def test_any_text_file_is_accepted(name):
    text, info = extract(name, f"# {RULE}\n".encode())
    assert text == f"# {RULE}" and info["skipped"] == [] and info["format"] == (name.rsplit(".")[-1] if name.isascii() and "." in name else "txt")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-32", "cp1251", "koi8-r", "cp866"])
def test_russian_encodings_are_detected(encoding):
    text = "Заявку можно согласовать или отменить.\nСогласованную заявку исполняет менеджер."
    assert extract("rules.txt", text.encode(encoding))[0] == text


def test_rtf_html_and_mail():
    escaped = "".join(f"\\u{ord(char)}?" if ord(char) > 127 else char for char in RULE)
    assert extract("a.rtf", ("{\\rtf1\\ansi " + escaped + "\\par}").encode())[0] == RULE
    page = f"<html><head><title>Правила</title><style>p{{}}</style><script>x()</script></head><body><p>{RULE}</p><td>А&amp;Б</td></body></html>"
    assert extract("a.html", page.encode())[0] == f"Правила\n{RULE}\nА&Б"
    from email.message import EmailMessage
    message = EmailMessage()
    message["Subject"] = "Правила"
    message.set_content(page, subtype="html")
    message.add_attachment(b"1", maintype="application", subtype="pdf", filename="scan.pdf")
    # Confluence выгружает страницу в MHTML с расширением .doc.
    for name in ("letter.eml", "confluence.doc"):
        text, info = extract(name, message.as_bytes())
        assert text.startswith("Тема: Правила") and RULE in text and info["format"] == "eml"
        assert info["skipped"] == [{"path": "scan.pdf", "reason": "Вложение: приложите его отдельно"}]


def test_zip_joins_readable_files_and_lists_the_rest():
    data = pack({
        "Проект/Правила.docx": docx(f"<w:p><w:r><w:t>{RULE}</w:t></w:r></w:p>"), "Проект/src/order.py": "status = 'new'",
        "Проект/table.xlsx": xlsx(), "../../etc/passwd.txt": "путь наружу", "Проект/inner.zip": pack({"deep.md": "вложенный"}),
        "Проект/scheme.png": b"\x89PNG\r\n\x1a\n", "Проект/app.exe": b"MZ\x00\x01", "Проект/.env": "KEY=1",
        "Проект/config.py": "password = 'hunter2hunter2'", "Проект/node_modules/a/a.js": "1", "Проект/node_modules/b/b.js": "1",
    })
    text, info = extract("project.zip", data)
    assert [line[6:] for line in text.split("\n") if line.startswith("Файл: ")] == [
        "etc/passwd.txt", "Проект/inner.zip/deep.md", "Проект/src/order.py", "Проект/table.xlsx", "Проект/Правила.docx"]
    assert RULE in text and "hunter2" not in text and info["format"] == "zip"
    assert {item["path"]: item["reason"] for item in info["skipped"]} == {
        "Проект/scheme.png": "Изображение: приложите его отдельно", "Проект/app.exe": "Двоичный файл",
        "Проект/.env": "Может содержать секреты", "Проект/config.py": "Может содержать секреты", "Проект/node_modules/": "Служебная папка"}


@pytest.mark.parametrize("name,compress", [("a.tar", bytes), ("a.tar.gz", gzip.compress), ("a.tgz", gzip.compress),
                                            ("a.tar.bz2", bz2.compress), ("a.tar.xz", lzma.compress)])
def test_tar_archives(name, compress):
    text, info = extract(name, compress(tar({"rules.md": RULE.encode()})))
    assert text == f"Файл: rules.md\n\n{RULE}" and info["format"] == "tar"
    assert extract("rules.md.gz", gzip.compress(RULE.encode()))[0] == RULE


def test_tar_links_are_never_followed():
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        link = tarfile.TarInfo("link.txt")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        archive.addfile(link)
    with pytest.raises(ServiceError) as error:
        extract("a.tar", stream.getvalue())
    assert error.value.code == "ARCHIVE_NO_TEXT"


def test_windows_zip_names_and_password():
    data = pack({"AAAAAAA.txt": RULE}).replace(b"AAAAAAA.txt", "Правила.txt".encode("cp866"))
    assert extract("a.zip", data)[0].startswith("Файл: Правила.txt")
    locked = bytearray(pack({"a.txt": RULE}))
    locked[6] |= 1
    locked[locked.index(b"PK\x01\x02") + 8] |= 1
    with pytest.raises(ServiceError) as error:
        extract("a.zip", bytes(locked))
    assert error.value.code == "DOCUMENT_ENCRYPTED"


def test_archive_over_text_limit_keeps_documents_and_names_omitted_files():
    data = pack({"a/code.py": "x = 1\n" * 100, "a/rules.md": RULE, "a/order_status.py": "state = 1\n" * 40, "a/test_order.py": "y = 1\n" * 100})
    text, info = extract("a.zip", data, max_chars=600)
    assert RULE in text and "order_status.py" in text and len(text) <= 600
    assert {item["path"] for item in info["skipped"]} == {"a/code.py", "a/test_order.py"}
    with pytest.raises(ServiceError) as error:
        extract("a.zip", pack({"a.md": "x" * 700}), max_chars=600)
    assert error.value.code == "INPUT_LIMIT"


def test_archive_bombs_are_bounded(monkeypatch):
    monkeypatch.setattr(documents, "MAX_UNPACKED", 1_000_000)
    monkeypatch.setattr(documents, "MAX_FILES", 10)
    zeros = b" " * 3_000_000
    nested = pack({"a.txt": RULE})
    for _ in range(6):
        nested = pack({"next.zip": nested})
    for data, code in ((pack({"a.txt": zeros}), "ARCHIVE_TOO_LARGE"), (gzip.compress(zeros), "ARCHIVE_TOO_LARGE"),
                       (pack({f"{i}.txt": "x" for i in range(11)}), "ARCHIVE_TOO_LARGE"), (nested, "ARCHIVE_NO_TEXT")):
        with pytest.raises(ServiceError) as error:
            extract("bomb", data)
        assert error.value.code == code


def test_spreadsheet_entities_are_rejected():
    bad = pack({"xl/workbook.xml": '<!DOCTYPE w [<!ENTITY x "y">]><w>&x;</w>'})
    with pytest.raises(ServiceError) as error:
        extract("a.xlsx", bad)
    assert error.value.code == "DOCUMENT_INVALID"


def test_long_encoded_lines_do_not_slow_down_the_secret_filter():
    started = time.monotonic()
    assert extract("a.zip", pack({"rules.md": RULE, "bundle.js": "var data = '" + "abc123" * 200_000 + "'"}))[1]["skipped"][0]["path"] == "bundle.js"
    assert time.monotonic() - started < 5
