"""Bounded text extraction in a separate process, without application credentials."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from zipfile import ZipFile

from attachment_formats import DOCX, XLSX, docx_lines, office_xml, xlsx_lines

PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
DOC, XLS = "application/msword", "application/vnd.ms-excel"
PDF = "application/pdf"
PLAIN = {"text/plain", "text/csv", "text/markdown", "text/tab-separated-values"}
EXTRA_TYPES = {DOC, XLS, PPTX} | PLAIN
MAX_BYTES = 512 * 1024**2
MAX_CHARS = 2_000_000
MAX_PAGES = 2_000
OCR_BATCH = 8
MAX_XML = 32 * 1024**2
DRAWING = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def parser_env():
    return {"PATH": os.defpath + os.pathsep + os.environ.get("PATH", ""),
            "OMP_THREAD_LIMIT": "1", "LANG": "C.UTF-8"}


def extract_document(path, mime, *, defer_ocr=False, page_start=0):
    if path is None:
        return {"status": "missing"}
    try:
        # Only the already validated blob is inherited. No API key, chat metadata or original filename.
        with path.open("rb") as source:
            if os.fstat(source.fileno()).st_size > MAX_BYTES:
                return {"status": "too_large"}
            # Most reports have a text layer. Run Poppler directly under the same limits
            # and process slow OCR jobs after the native text queue has drained.
            if (defer_ocr and mime == PDF and sys.platform == "linux"
                    and shutil.which("prlimit") and shutil.which("pdftotext")):
                options = {"user": 65534, "group": 65534, "extra_groups": ()} if os.getuid() == 0 else {}
                data = convert(["prlimit", "--as=1073741824", "--cpu=60", "--fsize=33554432",
                                "--core=0", "--", *pdf_command()], source, env=parser_env(), **options)
                pages = split_pages(data)
                if any(len(page.strip()) < 12 for page in pages[:MAX_PAGES]):
                    return {"status": "pending_ocr"}
                return collect_pages(pages, {"status": "indexed", "mime": PDF, "pages": []})
            child = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), mime or "", str(page_start)],
                stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=parser_env(),
                timeout=300, check=True,
            )
        return json.loads(child.stdout)
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"status": "failed"}


def convert(args, source=None, timeout=40, **options):
    # Limit decompressed output on disk as well as parser memory in the worker.
    with tempfile.TemporaryFile() as output:
        subprocess.run(args, stdin=source or subprocess.DEVNULL, stdout=output,
                       stderr=subprocess.DEVNULL, timeout=timeout, check=True, **options)
        output.seek(0)
        return output.read(32 * 1024**2)


def pdf_command(page_start=0):
    return ["pdftotext", "-q", "-enc", "UTF-8", "-f", str(page_start + 1),
            "-l", str(MAX_PAGES + 1), "-", "-"]


def split_pages(data):
    pages = data.decode("utf-8").split("\f")
    if pages and not pages[-1]:
        pages.pop()
    return pages


def recognize_page(source, number):
    source.seek(0)
    raster = convert(["pdftoppm", "-q", "-gray", "-scale-to", "2100", "-singlefile",
                      "-f", str(number), "-l", str(number), "-"], source, timeout=15)
    with tempfile.TemporaryFile() as image:
        image.write(raster)
        command = ["tesseract", "stdin", "stdout", "-l", "rus+eng"]
        image.seek(0)
        text = convert(command, image, timeout=25).decode().strip()
        if not text:
            image.seek(0)
            sparse = convert([*command, "--psm", "11"], image, timeout=25).decode().strip()
            if re.search(r"[а-яА-ЯёЁa-zA-Z]{3,}|[0-9]{4,}", sparse):
                text = sparse
        return text


def pdf_pages(source, result, page_start=0):
    if shutil.which("pdftotext"):
        pages = split_pages(convert(pdf_command(page_start), source))
    else:
        # Portable fallback for installations without Poppler.
        from pypdf import PdfReader, apply_configuration
        from itertools import islice

        with apply_configuration(zlib_maximum_output_length=MAX_XML, page_tree_maximum_entries=MAX_PAGES + 1):
            pages = [page.extract_text() for page in islice(PdfReader(source).pages, page_start, MAX_PAGES + 1)]
    until = time.monotonic() + 150
    attempted = 0
    for number, page in enumerate(pages, page_start + 1):
        if number > MAX_PAGES:
            result["status"] = "partial"
            break
        # A scan may have only a page number in its text layer.
        if len(page.strip()) < 12:
            if attempted >= OCR_BATCH or time.monotonic() > until:
                result["more"] = True
                break
            attempted += 1
            try:
                ocr = recognize_page(source, number)
                if len(ocr) > len(page.strip()):
                    page = ocr
                    result["ocr_pages"] += 1
            except (OSError, subprocess.SubprocessError, UnicodeError):
                if not page.strip() or page.strip().isdigit():
                    result["status"] = "partial"
        yield page


def archived_pdfs(bundle, result):
    # One level only. Never unpack arbitrary paths or recurse into other archives.
    members = [entry for entry in bundle.infolist() if not entry.is_dir()]
    pdfs = [entry for entry in members if entry.filename.lower().endswith(".pdf")]
    if not pdfs:
        result["status"] = "unsupported"
        return
    if len(pdfs) < len(members) or len(pdfs) > 20:
        result["status"] = "partial"
    for entry in pdfs[:20]:
        if entry.file_size > MAX_XML:
            result["status"] = "partial"
            continue
        name = Path(entry.filename).name[:200]
        child = {"status": "indexed", "ocr_pages": 0}
        try:
            with bundle.open(entry) as src, tempfile.TemporaryFile() as temp:
                shutil.copyfileobj(src, temp)
                temp.seek(0)
                for page, text in enumerate(pdf_pages(temp, child), 1):
                    if text.strip():
                        yield f"{name} · стр. {page}\n{text.strip()}"
            if child["status"] != "indexed" or child.get("more"):
                result["status"] = "partial"
            result["ocr_pages"] += child["ocr_pages"]
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
            result["status"] = "partial"


def office_pages(source, result):
    with ZipFile(source) as bundle:
        if sum(item.file_size for item in bundle.infolist()) > 128 * 1024**2:
            raise ValueError("Office expansion limit")
        if "word/document.xml" in bundle.NameToInfo:
            result["mime"] = DOCX
            yield "\n".join(docx_lines(bundle, MAX_XML))
        elif "xl/workbook.xml" in bundle.NameToInfo:
            result["mime"] = XLSX
            yield "\n".join(xlsx_lines(bundle, MAX_XML))
        elif "ppt/presentation.xml" in bundle.NameToInfo:
            result["mime"] = PPTX
            slides = sorted((int(m[1]), name) for name in bundle.NameToInfo
                            if (m := re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name)))
            for _, name in slides:
                yield "\n".join(t.text or "" for t in office_xml(bundle, name, MAX_XML).iter(DRAWING + "t"))
        else:
            yield from archived_pdfs(bundle, result)


def read_pages(source, mime, result, page_start):
    prefix = source.read(1024)
    source.seek(0)
    if mime == PDF or (not prefix.startswith(b"PK") and b"%PDF-" in prefix):
        result["mime"] = PDF
        yield from pdf_pages(source, result, page_start)
    elif prefix.startswith(b"PK\x03\x04"):
        yield from office_pages(source, result)
    elif mime == DOC:
        yield convert(["antiword", "-m", "UTF-8.txt", "-"], source).decode("utf-8", "replace")
    elif mime == XLS:
        # xls2csv requires a seekable named input even if stdin already points to a file.
        with tempfile.NamedTemporaryFile(suffix=".xls") as book:
            shutil.copyfileobj(source, book)
            book.flush()
            yield convert(["xls2csv", "-d", "utf-8", book.name]).decode("utf-8", "replace")
    elif mime in PLAIN or (prefix and b"\x00" not in prefix):
        result["mime"] = mime if mime in PLAIN else "text/plain"
        yield source.read(4 * MAX_CHARS + 4).decode("utf-8-sig")
    else:
        result["status"] = "unsupported"


def read_document(source, mime, page_start=0):
    result = {"status": "indexed", "mime": mime, "pages": [], "ocr_pages": 0}
    return collect_pages(read_pages(source, mime, result, page_start), result)


def collect_pages(pages, result):
    left = MAX_CHARS
    for page in pages:
        if len(result["pages"]) >= MAX_PAGES or left <= 0:
            result["status"] = "partial"
            break
        text = page.replace("\x00", "").strip()
        result["pages"].append(text[:left])
        if len(text) > left:
            result["status"] = "partial"
            break
        left -= len(text) + 2
    if not any(result["pages"]) and not result.get("more"):
        if result["status"] in ("partial", "indexed"):
            result["status"] = "no_text"
    return result


if __name__ == "__main__":
    if sys.platform == "linux":
        import resource

        if os.getuid() == 0:
            os.setgroups([])
            os.setgid(65534)
            os.setuid(65534)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
        resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024**2, 32 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (60, 60))
        os.nice(10)
    json.dump(read_document(sys.stdin.buffer.raw, sys.argv[1], int(sys.argv[2])), sys.stdout, ensure_ascii=False)
