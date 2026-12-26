import hashlib
import io
import time
import zipfile
from email.message import EmailMessage

import pytest
from fastapi.testclient import TestClient

from proveryalka.agent import dialogue
from proveryalka.api.app import create_app
from proveryalka.config import Settings
from proveryalka.services import ServiceError
from proveryalka.sources.documents import extract_document
from test_analyst_http import TEXT, Script
from test_check_api import FakeChecker, wait_run


WORD = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def packed(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return stream.getvalue()


def docx(body, extra=None, xml=None):
    document = xml if xml is not None else f'<?xml version="1.0"?><w:document {WORD}><w:body>{body}</w:body></w:document>'
    return packed({"[Content_Types].xml": "<Types/>", "word/document.xml": document, **(extra or {})})


def extracted(name, data, limit=100_000):
    return extract_document(name, data, 20 * 1024 * 1024, limit)


def test_ods_repeated_cells_preserve_who_can_authorize_refunds():
    template = """<o:document-content xmlns:o="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
        xmlns:b="urn:oasis:names:tc:opendocument:xmlns:table:1.0" xmlns:t="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
        <o:body><o:spreadsheet><b:table b:name="Роли"><b:table-row>
        <b:table-cell><t:p>Возврат</t:p></b:table-cell>{}
        <b:table-cell><t:p>Да</t:p></b:table-cell><b:table-cell b:number-columns-repeated="16380"/>
        </b:table-row></b:table></o:spreadsheet></o:body></o:document-content>"""
    for blanks in ('<b:table-cell b:number-columns-repeated="2"/>', '<b:table-cell/><b:table-cell/>'):
        data = packed({"mimetype": "application/vnd.oasis.opendocument.spreadsheet", "content.xml": template.format(blanks)})
        row = extracted("roles.ods", data)[0].splitlines()[-1]
        assert row.split("\t") == ["Возврат", "", "", "Да"]


def test_xlsx_elapsed_hours_calendar_date_and_uncalculated_formula_are_distinct():
    main = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    data = packed({
        "xl/workbook.xml": f'<workbook {main} xmlns:r="{rel}"><sheets><sheet name="Сроки" r:id="r1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships><Relationship Id="r1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/styles.xml": f"""<styleSheet {main}><numFmts><numFmt numFmtId="164" formatCode="[hhh]:mm:ss"/></numFmts>
            <cellXfs><xf numFmtId="0"/><xf numFmtId="46"/><xf numFmtId="164"/><xf numFmtId="14"/></cellXfs></styleSheet>""",
        "xl/worksheets/sheet1.xml": f"""<worksheet {main}><sheetData><row>
            <c r="A1" s="1"><v>1.5</v></c><c r="B1" s="2"><v>2</v></c><c r="C1" s="3"><v>45292</v></c>
            <c r="D1"><f>B1-A1</f><v/></c><c r="E1" t="str"><f>IF(A1=0,"Да","")</f><v/></c>
            <c r="F1" t="str"><f>IF(A1>0,"Да","")</f><v>Да</v></c></row></sheetData></worksheet>""",
    })
    assert extracted("limits.xlsx", data)[0].splitlines()[-1] == "36:00:00\t48:00:00\t2024-01-01\t=B1-A1\t\tДа"


def test_missing_header_is_reported_without_losing_docx_body():
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    data = docx(f'<w:p><w:r><w:t>Выдача заказа</w:t></w:r></w:p><w:sectPr>'
                f'<w:headerReference xmlns:r="{rel}" r:id="r1"/></w:sectPr>', {
        "word/_rels/document.xml.rels": f'<Relationships><Relationship Id="r1" Type="{rel}/header" Target="header1.xml"/></Relationships>',
    })
    text, info = extracted("contract.docx", data)
    assert text == "Выдача заказа"
    assert [item["path"] for item in info["skipped"]] == ["word/header1.xml"]


def test_mail_uses_nonempty_alternative_and_reports_attached_messages_instead_of_inlining_them():
    current, old = EmailMessage(), EmailMessage()
    current.set_content("")
    current.add_alternative("<p>Возврат в течение 10 дней</p>", subtype="html")
    old.set_content("Возврат в течение 90 дней")
    current.add_attachment(old, filename="Старая версия.eml")
    current.add_attachment("Прежний текст", subtype="plain")
    current.add_attachment(old, disposition="inline")
    current.add_attachment("Выписка", subtype="plain", disposition="inline", filename="old.txt")
    text, info = extracted("current.eml", current.as_bytes())
    assert text == "Возврат в течение 10 дней"
    assert [item["path"] for item in info["skipped"]] == ["Старая версия.eml", "Вложение 2", "Вложение 3", "old.txt"]


def test_mail_with_broken_alternative_uses_readable_body():
    for plain, html in [("Правило", "\x00"), ("\x00", "<p>Правило</p>")]:
        mail = EmailMessage()
        mail.set_content(plain)
        mail.add_alternative(html, subtype="html")
        assert extracted("rules.eml", mail.as_bytes())[0] == "Правило"


@pytest.mark.parametrize("encoding", ["cp1251", "koi8-r", "cp866"])
def test_uppercase_cyrillic_and_declared_mail_encoding(encoding):
    rule = "ОТМЕНА ЗАПРЕЩЕНА"
    assert extracted("rule.txt", rule.encode(encoding))[0] == rule
    message = EmailMessage()
    message.set_content("Я, Ю, Э", charset=encoding)
    assert extracted("rule.eml", message.as_bytes())[0] == "Я, Ю, Э"


def test_long_ascii_preamble_does_not_determine_cyrillic_encoding():
    rule = "Copyright © 2026\n" + "// -----\n" * 2200 + "Заказ после оплаты нельзя отменить."
    assert extracted("rule.txt", rule.encode("cp1251"))[0] == rule
    assert extracted("copyright.txt", b"Copyright \xa9 2026")[0] == "Copyright © 2026"
    assert extracted("answer.txt", "Да".encode("cp866"))[0] == "Да"


def test_failed_transport_charset_falls_back_to_html_declaration():
    page = '<meta charset="koi8-r"><p>Я, Ю, Э</p>'
    assert extract_document("rule.html", page.encode("koi8-r"), 1024, 1024, charset="utf-8")[0] == "Я, Ю, Э"


def test_archive_at_exact_text_limit_retains_code_and_pdf_reference():
    code = "if paid:\n    ship()\nnotify()"
    rule = "Документ начинается с %PDF-1.7 и заканчивается %%EOF."
    expected = f"Файл: code.html\n\n{code}\n\nФайл: rule.md\n\n{rule}"
    data = packed({"code.html": f"<pre><code>{code}</code></pre>", "rule.md": rule})
    text, info = extracted("contract.zip", data, len(expected))
    assert text == expected and not info["skipped"]


def test_document_charset_disambiguates_valid_utf8_when_creating_and_reopening_chat(tmp_path):
    settings = Settings(database_path=tmp_path / "db", artifacts_path=tmp_path / "artifacts")
    raw = "шаг".encode("cp866")  # Эти байты также образуют один допустимый символ UTF-8.
    with TestClient(create_app(settings)) as api:
        files = {"file": ("action.txt", raw, 'text/plain; charset=" CP866 "')}
        created = api.post("/api/sessions/from-document", files=files, data={"title": "Сценарий"},
                           headers={"Idempotency-Key": "new"}).json()
        path = "/api/sessions/" + created["session"]["id"]
        added = api.post(path + "/documents", files=files, headers={"Idempotency-Key": "add"}).json()
        assert created["source"]["text"] == added["source"]["text"] == "шаг"
        for route, key, data, original in [("/api/sessions/from-document", "new", {"title": "Сценарий"}, created),
                                           (path + "/documents", "add", None, added)]:
            for charset in ("cp866", "cp1251"):
                result = api.post(route, data=data, files={"file": ("action.txt", raw, "text/plain; charset=" + charset)},
                                  headers={"Idempotency-Key": key})
                if charset == "cp866":
                    assert result.json() == original
                else:
                    assert result.status_code == 409 and result.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
        assert [s["text"] for s in api.get(path).json()["sources"]] == ["шаг", "шаг"]


@pytest.fixture
def client(tmp_path):
    settings = Settings(database_path=tmp_path / "db", artifacts_path=tmp_path / "artifacts", max_document_bytes=200_000, max_input_chars=5_000)
    with TestClient(create_app(settings, checker=FakeChecker())) as client:
        client.sid = client.post("/api/sessions", json={"title": "Документы"}, headers={"Idempotency-Key": "s"}).json()["id"]
        yield client


def upload(client, name, data, key="d"):
    return client.post(f"/api/sessions/{client.sid}/documents", files={"file": (name, data, "application/octet-stream")}, headers={"Idempotency-Key": key})


def test_text_and_markdown_become_sources_with_provenance(client, tmp_path):
    data = "﻿Заявку можно отменить.\r\nОтменённую заявку нельзя исполнить.\r\n".encode("utf-8")
    response = upload(client, "../../etc/Правила.txt", data)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["source"]["text"] == "Заявку можно отменить.\nОтменённую заявку нельзя исполнить."
    assert body["document"] == {
        "source_id": body["source"]["id"], "filename": "Правила.txt", "format": "txt", "media_type": "text/plain",
        "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "characters": len(body["source"]["text"]), "skipped": [],
    }
    assert upload(client, "../../etc/Правила.txt", data).json() == body
    assert upload(client, "Другое.txt", b"x", "d").json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    markdown = upload(client, "notes.MD", "# Правила\n\n- пункт".encode(), "md").json()
    assert markdown["document"]["format"] == "md" and markdown["source"]["text"].startswith("# Правила")
    detail = client.get(f"/api/sessions/{client.sid}").json()
    assert [d["filename"] for d in detail["documents"]] == ["Правила.txt", "notes.MD"]
    assert {s["id"] for s in detail["sources"]} == {body["source"]["id"], markdown["source"]["id"]}
    assert not (tmp_path / "artifacts").exists()


def test_docx_text_extraction_ignores_deleted_text(client):
    body = (
        "<w:p><w:r><w:t>Заявка</w:t></w:r><w:r><w:tab/><w:t>создаётся</w:t></w:r></w:p>"
        "<w:p><w:del><w:r><w:delText>удалено</w:delText></w:r></w:del><w:r><w:t>Отмена</w:t><w:br/><w:t>возможна</w:t></w:r></w:p>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Ячейка</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    response = upload(client, "rules.docx", docx(body))
    assert response.status_code == 201, response.text
    assert response.json()["source"]["text"] == "Заявка\tсоздаётся\nОтмена\nвозможна\nЯчейка"
    assert response.json()["document"]["format"] == "docx"


@pytest.mark.parametrize("name,data,status,code", [
    ("broken.pdf", b"%PDF-1.7", 422, "DOCUMENT_INVALID"),
    ("nul.txt", b"a\x00b", 415, "UNSUPPORTED_DOCUMENT"),
    pytest.param("old.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600, 415, "DOCUMENT_LEGACY_OFFICE", id="legacy-doc"),
    pytest.param("locked.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600, 422, "DOCUMENT_ENCRYPTED", id="encrypted-docx"),
    ("rules.rar", b"Rar!\x1a\x07\x01\x00", 415, "DOCUMENT_ARCHIVE_UNSUPPORTED"),
    ("rules.7z", b"7z\xbc\xaf\x27\x1c\x00\x04", 415, "DOCUMENT_ARCHIVE_UNSUPPORTED"),
    ("photo.txt", b"\x89PNG\r\n\x1a\n", 415, "DOCUMENT_IS_IMAGE"),
    ("broken.zip", b"PK\x03\x04 not a zip", 422, "DOCUMENT_INVALID"),
    ("broken.gz", b"\x1f\x8b\x08broken", 422, "DOCUMENT_INVALID"),
    ("blank.md", b" \n\t", 422, "DOCUMENT_EMPTY"),
    pytest.param("long.txt", b"x" * 5_001, 422, "INPUT_LIMIT", id="text-length-limit"),
    pytest.param("big.txt", b"x" * 200_001, 413, "DOCUMENT_TOO_LARGE", id="document-size-limit"),
    pytest.param("empty.docx", docx("", xml=None).replace(b"word/document.xml", b"word/documenx.xml"), 422, "DOCUMENT_INVALID", id="missing-word-document"),
])
def test_rejected_documents(client, name, data, status, code):
    response = upload(client, name, data)
    assert response.status_code == status and response.json()["error"]["code"] == code
    assert client.get(f"/api/sessions/{client.sid}").json()["documents"] == []


def test_new_chat_and_validated_document_are_saved_together(client):
    def create(name, data):
        return client.post("/api/sessions/from-document", data={"title": name},
                           files={"file": (name, data)}, headers={"Idempotency-Key": "new-document"})

    assert create("empty.txt", b"").json()["error"]["code"] == "DOCUMENT_EMPTY"
    assert create("broken.docx", b"not a Word document").json()["error"]["code"] == "DOCUMENT_INVALID"
    assert [item["id"] for item in client.get("/api/sessions").json()] == [client.sid]
    provided = create("rules.md", b"Reusable rules")
    assert provided.status_code == 201, provided.text
    result = provided.json()
    session_id = result["session"]["id"]
    assert result["source"]["session_id"] == session_id
    assert create("rules.md", b"Reusable rules").json() == result
    assert create("rules.md", b"Other rules").status_code == 409
    detail = client.get(f"/api/sessions/{session_id}").json()
    assert detail["documents"] == [result["document"]]
    assert detail["sources"] == [result["source"]]


def test_docx_entities_and_zip_bomb_are_rejected_quickly(client):
    laughs = f'<?xml version="1.0"?><!DOCTYPE w:document [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><w:document {WORD}><w:body><w:p><w:r><w:t>&b;</w:t></w:r></w:p></w:body></w:document>'
    external = f'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]><w:document {WORD}><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body></w:document>'
    for xml in (laughs, external):
        response = upload(client, "entity.docx", docx("", xml=xml))
        assert response.status_code == 422 and "passwd" not in response.text
    bomb = docx("", xml="<w:document>" + " " * (25 * 1024 * 1024) + "</w:document>")
    assert len(bomb) < 200_000
    started = time.monotonic()
    response = upload(client, "bomb.docx", bomb)
    assert response.status_code == 413 and response.json()["error"]["code"] == "DOCUMENT_TOO_LARGE"
    assert time.monotonic() - started < 5


def test_oversized_body_is_refused_before_parsing(client):
    response = client.post(f"/api/sessions/{client.sid}/documents", content=b"x" * 300_000,
                           headers={"Idempotency-Key": "big", "Content-Type": "multipart/form-data; boundary=x"})
    assert response.status_code == 413
    assert client.post(f"/api/sessions/{client.sid}/documents", headers={"Idempotency-Key": "none"}).status_code in (411, 422)


def test_document_source_starts_the_dialogue(tmp_path, monkeypatch):
    script = Script()
    monkeypatch.setattr(dialogue, "generate_state", script)
    settings = Settings(database_path=tmp_path / "db", artifacts_path=tmp_path / "artifacts")
    with TestClient(create_app(settings, checker=FakeChecker())) as client:
        sid = client.post("/api/sessions", json={"title": "Документ"}, headers={"Idempotency-Key": "s"}).json()["id"]
        other = client.post("/api/sessions", json={"title": "Чужая"}, headers={"Idempotency-Key": "o"}).json()["id"]
        source = client.post(f"/api/sessions/{sid}/documents", files={"file": ("case.txt", TEXT.encode(), "text/plain")}, headers={"Idempotency-Key": "d"}).json()["source"]
        foreign = client.post(f"/api/sessions/{other}/messages", json={"source_id": source["id"]}, headers={"Idempotency-Key": "f"})
        assert foreign.status_code == 404
        assert client.post(f"/api/sessions/{sid}/messages", json={}, headers={"Idempotency-Key": "empty"}).status_code == 422
        run = client.post(f"/api/sessions/{sid}/messages", json={"source_id": source["id"]}, headers={"Idempotency-Key": "m"}).json()
        assert wait_run(client, run["run_id"])["state"] == "completed"
        assert script.payloads[0]["sources"] == [source]
        assert client.get(f"/api/sessions/{sid}/dialogue").json()["requirements"][0]["source_refs"][0]["source_id"] == source["id"]
        again = client.post(f"/api/sessions/{sid}/messages", json={"source_id": source["id"]}, headers={"Idempotency-Key": "m2"})
        assert again.status_code == 409 and again.json()["error"]["code"] == "SOURCE_ALREADY_ANALYZED"
        extra = client.post(f"/api/sessions/{sid}/documents", files={"file": ("followup.txt", b"More context", "text/plain")},
                            headers={"Idempotency-Key": "next-document"}).json()["source"]
        next_run = client.post(f"/api/sessions/{sid}/messages", json={"source_id": extra["id"]},
                               headers={"Idempotency-Key": "next-turn"}).json()
        assert wait_run(client, next_run["run_id"])["state"] == "completed"
        assert script.payloads[-1]["sources"] == [source, extra]
        assert script.payloads[-1]["turn_kind"] == "attachment"
        history = client.get(f"/api/sessions/{sid}/dialogue").json()
        assert [entry["source_id"] for entry in history["entries"] if entry["kind"] == "user"] == [source["id"], extra["id"]]


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_docx_dtd_rejected_after_encoding_detection(client, encoding):
    xml = f'<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE w:document [<!ENTITY x "ENTITY_EXPANDED">]><w:document {WORD}><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body></w:document>'
    response = upload(client, "entity.docx", docx("", xml=xml.encode(encoding)))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "DOCUMENT_INVALID"
    assert client.get(f"/api/sessions/{client.sid}").json()["sources"] == []


def test_normal_utf16_docx_remains_readable(client):
    xml = f'<?xml version="1.0" encoding="UTF-16"?><w:document {WORD}><w:body><w:p><w:r><w:t>Отмена заявки</w:t></w:r></w:p></w:body></w:document>'
    response = upload(client, "normal.docx", docx("", xml=xml.encode("utf-16")))
    assert response.status_code == 201, response.text
    assert response.json()["source"]["text"] == "Отмена заявки"


def test_first_document_write_failure_rolls_back_the_session_and_key(client, monkeypatch):
    store = client.app.state.backend.store
    insert_document = store._insert_document

    def create(data):
        return client.post("/api/sessions/from-document", data={"title": "Правила"}, files={"file": ("rules.txt", data)},
                           headers={"Idempotency-Key": "first-document"})

    before = client.get("/api/sessions").json()

    def fail_after_insert(*args):
        insert_document(*args)
        raise ServiceError(503, "STORAGE_UNAVAILABLE", "Test write failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_insert_document", fail_after_insert)
        assert create(b"original").status_code == 503
    assert client.get("/api/sessions").json() == before
    assert create(b"recovered").status_code == 201


def test_first_message_uses_only_explicit_attachments(tmp_path, monkeypatch):
    """Откреплённый документ не попадает в контекст первого сообщения."""
    script = Script()
    monkeypatch.setattr(dialogue, "generate_state", script)
    settings = Settings(database_path=tmp_path / "db", artifacts_path=tmp_path / "artifacts")
    with TestClient(create_app(settings, checker=FakeChecker())) as client:
        uploaded = client.post(
            "/api/sessions/from-document",
            data={"title": "Заявка"},
            files={"file": ("tz.txt", TEXT.encode(), "text/plain")},
            headers={"Idempotency-Key": "from-doc"},
        ).json()
        sid = uploaded["session"]["id"]
        doc_source = uploaded["source"]
        run = client.post(
            f"/api/sessions/{sid}/messages",
            json={"text": TEXT},
            headers={"Idempotency-Key": "m-sdelay"},
        ).json()
        assert wait_run(client, run["run_id"])["state"] == "completed"
        payload = script.payloads[0]
        assert not payload.get("attached_source_id")
        assert [x["text"] for x in payload["sources"]] == [TEXT]
        assert payload["sources"][0]["id"] != doc_source["id"]
        entries = client.get(f"/api/sessions/{sid}/dialogue").json()["entries"]
        user_entry = next(entry for entry in entries if entry["kind"] == "user")
        assert user_entry["text"] == TEXT
        assert not user_entry.get("attachment_source_id")
