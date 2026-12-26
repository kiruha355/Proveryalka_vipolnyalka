"""Текст источника из загруженного файла: документы Office и OpenDocument, PDF, RTF, HTML, письма,
любые текстовые файлы и архивы ZIP, TAR, GZ, BZ2, XZ.

Файл остаётся в памяти: приложение не пишет его на диск, не распаковывает архивы в папку и не открывает
пути из архива. Всё, что не вошло в текст, перечисляется в skipped с причиной.
"""
import bz2
import email
import email.policy
import gzip
import hashlib
import io
import lzma
import re
import tarfile
import time
import zipfile
import zlib
from html.parser import HTMLParser
from pathlib import PurePosixPath

from ..services import ServiceError
from .office import invalid, office_kind, office_text
from .repositories.policy import SECRET
from .repositories.selection import ANCILLARY, BEHAVIOR_WORDS, words


MEDIA_TYPES = {
    "txt": "text/plain", "md": "text/markdown", "html": "text/html", "rtf": "application/rtf", "pdf": "application/pdf",
    "eml": "message/rfc822", "csv": "text/csv", "json": "application/json", "xml": "application/xml", "yaml": "application/yaml",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "odt": "application/vnd.oasis.opendocument.text", "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odp": "application/vnd.oasis.opendocument.presentation",
    "zip": "application/zip", "tar": "application/x-tar",
}
ALIASES = {"markdown": "md", "htm": "html", "xhtml": "html", "yml": "yaml", "mht": "eml", "mhtml": "eml"}
OFFICE = {"docx": "docx", "docm": "docx", "dotx": "docx", "xlsx": "xlsx", "xlsm": "xlsx", "pptx": "pptx", "pptm": "pptx",
          "odt": "odf", "ods": "odf", "odp": "odf"}
DOCUMENTS = {"txt", "md", "rst", "adoc", "html", "rtf", "pdf", "eml", *OFFICE}
DIAGRAMS = {"bpmn", "puml", "plantuml", "mmd", "drawio", "dot", "tla", "feature"}
SERVICE_FOLDERS = {
    ".git", ".hg", ".svn", "node_modules", "bower_components", ".venv", "venv", "__pycache__", "site-packages", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".tox", ".nox", ".idea", ".vscode", ".next", ".nuxt", ".cache", "__macosx", ".ssh", ".aws",
}
SERVICE_FILES = {".ds_store", "thumbs.db", "desktop.ini", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock"}
IMAGES = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF8", b"BM", b"II*\x00", b"MM\x00*")
PACKERS = ((b"\x1f\x8b", gzip.open), (b"BZh", bz2.open), (b"\xfd7zXZ\x00", lzma.open))

MAX_ENTRIES = 50_000
MAX_FILES = 2_000
MAX_MEMBER = 20 * 1024 * 1024
MAX_UNPACKED = 100 * 1024 * 1024
MAX_DEPTH = 3
MAX_PAGES = 1_000
MAX_SECONDS = 60
MAX_SKIPPED = 200

REASONS = {
    "DOCUMENT_IS_IMAGE": "Изображение: приложите его отдельно", "DOCUMENT_ENCRYPTED": "Защищён паролем",
    "DOCUMENT_LEGACY_OFFICE": "Старый формат Office", "DOCUMENT_ARCHIVE_UNSUPPORTED": "Формат архива не читается",
    "DOCUMENT_NO_TEXT": "Нет текстового слоя", "DOCUMENT_EMPTY": "Нет текста", "DOCUMENT_TOO_LARGE": "Слишком большой",
    "UNSUPPORTED_DOCUMENT": "Двоичный файл", "DOCUMENT_INVALID": "Файл повреждён",
}


def clean_filename(filename):
    # Имя — только подпись источника; путь клиента отбрасывается.
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:200] or "document"


def extension(name):
    suffix = PurePosixPath(name).suffix[1:].lower()
    return ALIASES.get(suffix, suffix) if re.fullmatch(r"[a-z0-9+_-]{1,16}", suffix) else ""


def too_large(message):
    return invalid(message, "DOCUMENT_TOO_LARGE", 413)


def upload_charset(content_type):
    from python_multipart.multipart import parse_options_header

    _, options = parse_options_header(content_type)
    return options.get(b"charset", b"").decode("latin-1").strip().lower() or None


def legacy_text(data):
    # Для текста без указания кодировки сравниваем и регистры, и частые сочетания букв.
    # Длинные ASCII-вставки между заголовком и текстом не должны вытеснять слова из выборки.
    sample = bytearray()
    for word in re.finditer(rb"[\x80-\xff]{1,16384}", data):
        sample.extend(word[0])
        sample.append(32)
        if len(sample) >= 16384:
            break
    # Одиночные знаки вроде © ещё не означают, что весь текст записан в CP866.
    if not re.search(rb"[\x80-\xff]{2}", sample) and not any(c.isalpha() for c in sample.decode("cp1251", "replace")):
        return data.decode("cp1252", "replace")
    pairs = (
        "ст", "но", "то", "на", "ен", "ов", "ни", "ра", "во", "ко", "ро", "по", "пр", "не", "ть",
        "го", "ос", "от", "ка", "ан", "те", "ер", "ор", "ал", "ре", "ол", "ли", "од", "ат", "ла",
        "та", "ет", "ит", "ри", "ис", "за", "ве", "ий", "об", "ло", "ми", "пе", "ем", "со", "ав",
        "ил", "ог", "ед", "ас", "ак", "ый", "ва", "ом", "вр", "ма", "хо", "сх",
    )

    def score(encoding):
        value = sample.decode(encoding, "replace")
        lower = value.lower()
        common = sum(lower.count(letter) for letter in "оеаинтсрвлкмдпу")
        russian = len(re.findall("[а-яё]", lower))
        return russian + common + sum(lower.count(pair) for pair in pairs) - len(re.findall("[а-яё][А-ЯЁ]", value))

    encoding = max(("cp1251", "koi8-r", "cp866"), key=score)
    foreign = [char for char in sample.decode(encoding, "replace") if ord(char) > 127]
    if sum(char.isalpha() and "Ѐ" <= char <= "ӿ" for char in foreign) < len(foreign) / 2:
        encoding = "cp1252"
    return data.decode(encoding, "replace")


def decode_text(data, charset=None, *, html=False):
    for mark, encoding in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe\x00\x00", "utf-32"), (b"\x00\x00\xfe\xff", "utf-32"),
                           (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(mark):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
    else:
        declaration = re.match(rb"""\s*<\?xml\b[^>]*?\bencoding\s*=\s*['"]([\w.-]+)""", data[:4096], re.IGNORECASE)
        if html and not declaration:
            declaration = re.search(rb"""<meta\b[^>]*?\bcharset\s*=\s*['"]?\s*([\w.-]+)""", data[:4096], re.IGNORECASE)
        declared = declaration[1].decode("ascii") if declaration else None
        for encoding in (charset.strip() if charset else None, declared, "utf-8"):
            if not encoding or not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", encoding):
                continue
            try:
                text = data.decode(encoding)
                break
            except (UnicodeError, LookupError):
                continue
        else:
            text = legacy_text(data)
    if any(ord(char) < 32 and char not in "\t\n\r\f\x1b" for char in text) or text.count("�") > len(text) / 100:
        raise invalid("File is binary and has no readable text", "UNSUPPORTED_DOCUMENT", 415)
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n")


class HtmlText(HTMLParser):
    BLOCKS = {"p", "div", "br", "li", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "pre", "ul", "ol", "title"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], None
        self.blocks, self.pre = [], False

    def flush(self):
        text = "".join(self.parts)
        if self.pre:
            text = text.strip("\n")
        else:
            text = "\n".join(line.strip() for line in text.split("\n") if line.strip())
        if text:
            self.blocks.append(text)
        self.parts.clear()

    def handle_starttag(self, tag, attrs):
        if tag == "pre":
            self.flush()
            self.pre = True
            return
        if tag in ("script", "style") and self.hidden is None:
            self.hidden = tag
        self.parts.append("\n" if tag in self.BLOCKS else "\t" if tag in ("td", "th") else "")

    def handle_endtag(self, tag):
        if tag == "pre":
            self.flush()
            self.pre = False
            return
        if tag == self.hidden:
            self.hidden = None
        self.parts.append("\n" if tag in self.BLOCKS else "")

    def handle_data(self, data):
        if self.hidden is None:
            self.parts.append(data if self.pre else re.sub(r"\s+", " ", data))


def html_text(markup):
    parser = HtmlText()
    parser.feed(markup)
    parser.close()
    parser.flush()
    return "\n".join(parser.blocks)


def mail_text(data):
    """Письмо или веб-архив MHTML; в таком же виде Confluence выгружает страницы в .doc."""
    skipped = []

    def body(part):
        # Не спускаемся внутрь вложенного письма, даже когда у него есть текстовая часть.
        kind = part.get_content_type()
        if part is not message and (part.get_content_disposition() == "attachment" or kind == "message/rfc822"
                                    or kind in ("text/plain", "text/html") and part.get_filename()):
            name = part.get_filename() or f"Вложение {len(skipped) + 1}"
            skipped.append({"path": clean_filename(name), "reason": "Вложение: приложите его отдельно"})
            return ""
        if kind == "multipart/alternative":
            failure = None
            for child in sorted(part.iter_parts(), key=lambda item: item.get_content_type() != "text/plain"):
                try:
                    text = body(child)
                except ServiceError as error:
                    if error.code != "UNSUPPORTED_DOCUMENT":
                        raise
                    failure = error
                    continue
                if text.strip():
                    return text
            if failure:
                raise failure
            return ""
        if part.is_multipart():
            return "\n\n".join(text for child in part.iter_parts() if (text := body(child)).strip())
        if kind not in ("text/plain", "text/html"):
            return ""
        text = decode_text(part.get_payload(decode=True) or b"", part.get_content_charset(), html=kind == "text/html")
        return html_text(text) if kind == "text/html" else text

    try:
        message = email.message_from_bytes(data, policy=email.policy.default)
        parts = [f"{name}: {message[key]}" for name, key in (("Тема", "subject"), ("От", "from"), ("Дата", "date")) if message[key]]
        return "\n\n".join([*parts, body(message)]), skipped
    except RecursionError as error:
        raise invalid("Email structure is too deep") from error


def pdf_text(data, deadline):
    from pypdf import PdfReader
    from pypdf.errors import DependencyError, PyPdfError
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise invalid("PDF is protected with a password", "DOCUMENT_ENCRYPTED")
        if len(reader.pages) > MAX_PAGES:
            raise too_large(f"PDF has more than {MAX_PAGES} pages")
        pages, empty = [], []
        for number, page in enumerate(reader.pages, 1):
            deadline()
            text = (page.extract_text() or "").strip()
            if text:
                pages.append(text)
            else:
                empty.append(number)
    except ServiceError:
        raise
    except (PyPdfError, DependencyError, ValueError, KeyError, TypeError, AttributeError, IndexError, AssertionError,
            NotImplementedError, OSError, RecursionError, ArithmeticError, zlib.error) as error:
        raise invalid("PDF cannot be read") from error
    if not pages:
        raise invalid("PDF has no text layer", "DOCUMENT_NO_TEXT")
    text = "\n\n".join(pages).replace("\x00", "").encode("utf-8", "replace").decode()
    return text, [{"path": f"Страница {number}", "reason": "Нет текстового слоя"} for number in empty]


def rtf_text(data):
    from striprtf.striprtf import rtf_to_text
    try:
        return rtf_to_text(data.decode("latin-1"), errors="replace")
    except (ValueError, LookupError, IndexError, RecursionError) as error:
        raise invalid("RTF cannot be read") from error


def member_name(entry):
    if entry.flag_bits & 0x800 or entry.filename.isascii():
        return entry.filename
    try:
        # Архиватор Windows пишет русские имена в cp866 без отметки о кодировке.
        return entry.filename.encode("cp437").decode("cp866")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return entry.filename


class Extraction:
    """Общие пределы на один загруженный файл вместе со всем содержимым вложенных архивов."""

    def __init__(self):
        self.until = time.monotonic() + MAX_SECONDS
        self.unpacked = self.files = 0
        self.texts, self.skipped, self.folders = [], [], set()

    def deadline(self):
        if time.monotonic() > self.until:
            raise ServiceError(413, "DOCUMENT_TIME_LIMIT", f"Text extraction exceeded {MAX_SECONDS} seconds")

    def skip(self, path, reason):
        self.skipped.append({"path": path[:500], "reason": reason})

    def spend(self, size):
        self.unpacked += size
        if self.unpacked > MAX_UNPACKED:
            raise ServiceError(413, "ARCHIVE_TOO_LARGE", f"Archive unpacks to more than {MAX_UNPACKED} bytes")

    def unpack(self, opener, data):
        try:
            with opener(io.BytesIO(data)) as stream:
                result = stream.read(MAX_UNPACKED - self.unpacked + 1)
        except (OSError, EOFError, lzma.LZMAError, zlib.error) as error:
            raise invalid("Compressed file cannot be read") from error
        self.spend(len(result))
        return result

    def zip_members(self, archive):
        for entry in archive.infolist():
            if entry.is_dir():
                continue

            def read(entry=entry):
                if entry.flag_bits & 0x1:
                    raise invalid("Archive member is encrypted", "DOCUMENT_ENCRYPTED")
                with archive.open(entry) as stream:
                    return stream.read(MAX_MEMBER + 1)
            yield member_name(entry), read

    def tar_members(self, archive):
        for entry in archive:
            if entry.isdir():
                continue

            def read(entry=entry):
                stream = archive.extractfile(entry) if entry.isfile() else None
                if stream is None:
                    raise invalid("Archive member is a link", "UNSUPPORTED_DOCUMENT", 415)
                return stream.read(MAX_MEMBER + 1)
            yield entry.name, read

    def walk(self, members, prefix, depth):
        for count, (name, read) in enumerate(members, 1):
            self.deadline()
            if count > MAX_ENTRIES:
                raise ServiceError(413, "ARCHIVE_TOO_LARGE", f"Archive has more than {MAX_ENTRIES} entries")
            parts = [part for part in "".join(ch for ch in name.replace("\\", "/") if ch.isprintable()).split("/") if part not in ("", ".", "..")]
            if not parts:
                continue
            lowered = [part.lower() for part in parts]
            path = prefix + "/".join(parts)
            service = next((index for index, part in enumerate(lowered[:-1]) if part in SERVICE_FOLDERS), None)
            if service is not None:
                folder = prefix + "/".join(parts[:service + 1]) + "/"
                if folder not in self.folders:
                    self.folders.add(folder)
                    self.skip(folder, "Служебная папка")
                continue
            if lowered[-1] in SERVICE_FILES or lowered[-1].startswith("._"):
                self.skip(path, "Служебный файл")
                continue
            if (lowered[-1].startswith(".env") and not lowered[-1].endswith((".example", ".sample"))
                    or lowered[-1] in {".npmrc", ".pypirc", ".netrc", "id_rsa", "id_ed25519"}
                    or lowered[-1].endswith((".pem", ".key", ".p12", ".pfx", ".keystore"))):
                self.skip(path, "Может содержать секреты")
                continue
            self.files += 1
            if self.files > MAX_FILES:
                raise ServiceError(413, "ARCHIVE_TOO_LARGE", f"Archive has more than {MAX_FILES} files")
            try:
                data = read()
                self.spend(len(data))
                if len(data) > MAX_MEMBER:
                    raise too_large("Archive member is too large")
                before = len(self.texts)
                kind = self.read(path, data, depth)
                if kind not in ("zip", "tar") and kind not in DOCUMENTS and SECRET.search(self.texts[-1][1]):
                    del self.texts[before:]
                    self.skip(path, "Может содержать секреты")
            except ServiceError as error:
                if error.code in ("ARCHIVE_TOO_LARGE", "DOCUMENT_TIME_LIMIT"):
                    raise
                self.skip(path, REASONS.get(error.code, "Не удалось прочитать"))
            except (zipfile.BadZipFile, tarfile.TarError, NotImplementedError, RuntimeError, OSError, EOFError, zlib.error, lzma.LZMAError):
                self.skip(path, "Не удалось прочитать")

    def archive(self, kind, data, path, depth):
        if depth >= MAX_DEPTH:
            raise invalid("Archives are nested too deep", "DOCUMENT_ARCHIVE_UNSUPPORTED", 415)
        prefix = f"{path}/" if depth else ""
        try:
            if kind == "zip":
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    self.walk(self.zip_members(archive), prefix, depth + 1)
            else:
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
                    self.walk(self.tar_members(archive), prefix, depth + 1)
        except (zipfile.BadZipFile, tarfile.TarError, EOFError, OSError, ValueError) as error:
            raise invalid("Archive cannot be read") from error
        return kind

    def read(self, path, data, depth=0, *, charset=None):
        """Добавляет текст файла в texts и возвращает его вид."""
        kind = extension(path)
        if not data:
            raise invalid("File is empty", "DOCUMENT_EMPTY")
        if data.startswith(IMAGES[:3]) or data[:4] == b"RIFF" and data[8:12] == b"WEBP" or \
                kind in ("bmp", "tif", "tiff", "heic") and (data.startswith(IMAGES) or kind == "heic"):
            raise invalid("File is an image", "DOCUMENT_IS_IMAGE", 415)
        if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            # Тот же контейнер OLE у DOCX и XLSX с паролем.
            if kind in OFFICE:
                raise invalid("Document is encrypted", "DOCUMENT_ENCRYPTED")
            raise invalid("Legacy Office format", "DOCUMENT_LEGACY_OFFICE", 415)
        if data.startswith((b"Rar!\x1a\x07", b"7z\xbc\xaf\x27\x1c")):
            raise invalid("RAR and 7Z archives are not supported", "DOCUMENT_ARCHIVE_UNSUPPORTED", 415)
        for magic, opener in PACKERS:
            if data.startswith(magic):
                if depth >= MAX_DEPTH:
                    raise invalid("Archives are nested too deep", "DOCUMENT_ARCHIVE_UNSUPPORTED", 415)
                inner = self.unpack(opener, data)
                name = path[:-len(kind) - 1] if kind in ("gz", "bz2", "xz") else path
                if inner[257:262] == b"ustar":
                    return self.archive("tar", inner, path, depth)
                return self.read(name, inner, depth + 1)
        if data[257:262] == b"ustar":
            return self.archive("tar", data, path, depth)

        skipped = []
        if kind in OFFICE:
            text, skipped = office_text(OFFICE[kind], data)
            kind = OFFICE[kind] if OFFICE[kind] != "odf" else kind
        elif data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    names = archive.namelist()
            except (zipfile.BadZipFile, ValueError) as error:
                raise invalid("Archive cannot be read") from error
            office = office_kind(names)
            if office is None:
                if "[Content_Types].xml" in names:
                    raise invalid("Unknown Office format", "UNSUPPORTED_DOCUMENT", 415)
                return self.archive("zip", data, path, depth)
            text, skipped = office_text(office, data)
            kind = "odt" if office == "odf" else office
        elif kind == "pdf" or (data[:1024].lstrip().startswith(b"%PDF-") and b"%%EOF" in data[-1024:]):
            kind, (text, skipped) = "pdf", pdf_text(data, self.deadline)
        elif data.startswith(b"{\\rtf"):
            kind, text = "rtf", rtf_text(data)
        elif kind == "zip":
            raise invalid("Archive cannot be read")
        elif kind == "eml" or re.search(rb"^MIME-Version:", data[:4096], re.I | re.M) and kind in ("doc", ""):
            kind, (text, skipped) = "eml", mail_text(data)
        else:
            text = decode_text(data, charset, html=kind in ("html", "doc", "xls"))
            if kind == "html" or kind in ("doc", "xls") and re.search(r"<html|<!doctype html", text[:4096], re.I):
                kind, text = "html", html_text(text)
            kind = kind or "txt"
        text = text.strip("\n") if kind in ("html", "docx", "odt", "ods", "odp", "tsv") else text.strip()
        if not text.strip():
            raise invalid("File contains no text", "DOCUMENT_EMPTY")
        self.texts.append((path, text, kind))
        for item in skipped:
            self.skip(f"{path}: {item['path']}" if depth else item["path"], item["reason"])
        return kind


def fit(texts, skip, max_chars):
    """Файлы архива в пределах max_chars: сначала документы и схемы, затем код о состояниях, тесты в конце."""
    def rank(item):
        path, text, kind = item
        names = words(path)
        group = 0 if kind in DOCUMENTS else 1 if kind in DIAGRAMS else 2
        return bool(names & ANCILLARY), group, -len((names | words(text[:20_000])) & BEHAVIOR_WORDS), path

    chosen, used = [], 0
    for path, text, _ in sorted(texts, key=rank):
        block = f"Файл: {path}\n\n{text}"
        required = len(block) + (2 if chosen else 0)
        if used + required > max_chars:
            skip(path, "Не поместился в предел объёма текста")
            continue
        chosen.append((path, block))
        used += required
    if not chosen:
        raise invalid("No archive file fits the configured input limit", "INPUT_LIMIT")
    return "\n\n".join(block for _, block in sorted(chosen))


def extract_document(filename, data, max_bytes, max_chars, *, charset=None):
    name = clean_filename(filename)
    if not data:
        raise invalid("Document is empty", "DOCUMENT_EMPTY")
    if len(data) > max_bytes:
        raise too_large(f"Document exceeds {max_bytes} bytes")
    extraction = Extraction()
    kind = extraction.read(name, data, charset=charset)
    if kind in ("zip", "tar"):
        if not extraction.texts:
            reasons = {item["reason"] for item in extraction.skipped}
            if reasons == {REASONS["DOCUMENT_ENCRYPTED"]}:
                raise invalid("Archive is protected with a password", "DOCUMENT_ENCRYPTED")
            raise invalid("Archive has no files with readable text", "ARCHIVE_NO_TEXT")
        text = fit(extraction.texts, extraction.skip, max_chars)
    else:
        text = extraction.texts[0][1]
        if len(text) > max_chars:
            raise invalid("Document text exceeds configured input limit", "INPUT_LIMIT")
    skipped = extraction.skipped
    if len(skipped) > MAX_SKIPPED:
        skipped = [*skipped[:MAX_SKIPPED - 1], {"path": f"Ещё файлов: {len(skipped) - MAX_SKIPPED + 1}", "reason": "Не прочитаны"}]
    return text, {
        "filename": name, "format": kind, "media_type": MEDIA_TYPES.get(kind, "text/plain"), "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(), "characters": len(text), "skipped": skipped,
    }
