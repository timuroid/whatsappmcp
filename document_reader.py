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
MAX_XML = 32 * 1024**2
DRAWING = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def extract_document(path, mime):
    if path is None:
        return {"status": "missing"}
    try:
        # Only the already validated blob is inherited. No API key, chat metadata or original filename.
        with path.open("rb") as source:
            if os.fstat(source.fileno()).st_size > MAX_BYTES:
                return {"status": "too_large"}
            child = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), mime or ""],
                stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={"PATH": os.defpath + os.pathsep + os.environ.get("PATH", ""),
                     "OMP_THREAD_LIMIT": "1", "LANG": "C.UTF-8"},
                timeout=300, check=True,
            )
        return json.loads(child.stdout)
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"status": "failed"}


def convert(args, source=None, timeout=40):
    # Limit decompressed output on disk as well as parser memory in the worker.
    with tempfile.TemporaryFile() as output:
        subprocess.run(args, stdin=source or subprocess.DEVNULL, stdout=output,
                       stderr=subprocess.DEVNULL, timeout=timeout, check=True)
        output.seek(0)
        return output.read(32 * 1024**2)


def pdf_pages(source, result):
    if shutil.which("pdftotext"):
        data = convert(["pdftotext", "-q", "-enc", "UTF-8", "-l", str(MAX_PAGES + 1), "-", "-"], source)
        pages = data.decode("utf-8").split("\f")
        if pages and not pages[-1]:
            pages.pop()
    else:
        # Portable fallback for installations without Poppler.
        from pypdf import PdfReader, apply_configuration
        from itertools import islice

        with apply_configuration(zlib_maximum_output_length=MAX_XML, page_tree_maximum_entries=MAX_PAGES + 1):
            pages = [page.extract_text() for page in islice(PdfReader(source).pages, MAX_PAGES + 1)]
    until = time.monotonic() + 225
    for number, page in enumerate(pages, 1):
        # A scan may have only a page number in its text layer.
        if len(page.strip()) < 12 and number <= MAX_PAGES:
            try:
                if time.monotonic() > until:
                    raise TimeoutError
                source.seek(0)
                data = convert(["pdftoppm", "-q", "-gray", "-scale-to", "2100", "-singlefile",
                                "-f", str(number), "-l", str(number), "-"], source, timeout=12)
                with tempfile.TemporaryFile() as image:
                    image.write(data)
                    image.seek(0)
                    ocr = convert(["tesseract", "stdin", "stdout", "-l", "rus+eng"], image, 15).decode()
                if len(ocr.strip()) > len(page.strip()):
                    page = ocr
                    result["ocr_pages"] += 1
            except (OSError, subprocess.SubprocessError, UnicodeError):
                if not page.strip() or page.strip().isdigit():
                    result["status"] = "partial"
        yield page


def office_pages(source, mime, result):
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
            result["status"] = "unsupported"


def read_pages(source, mime, result):
    prefix = source.read(1024)
    source.seek(0)
    if b"%PDF-" in prefix or mime == PDF:
        result["mime"] = PDF
        yield from pdf_pages(source, result)
    elif prefix.startswith(b"PK\x03\x04"):
        yield from office_pages(source, mime, result)
    elif mime in (DOC, XLS):
        command = ["antiword", "-m", "UTF-8.txt", "-"] if mime == DOC else ["xls2csv", "-d", "utf-8"]
        yield convert(command, source).decode("utf-8", "replace")
    elif mime in PLAIN or (prefix and b"\x00" not in prefix):
        result["mime"] = mime if mime in PLAIN else "text/plain"
        yield source.read(4 * MAX_CHARS + 4).decode("utf-8-sig")
    else:
        result["status"] = "unsupported"


def read_document(source, mime):
    result = {"status": "indexed", "mime": mime, "pages": [], "ocr_pages": 0}
    left = MAX_CHARS
    for page in read_pages(source, mime, result):
        if len(result["pages"]) >= MAX_PAGES or left <= 0:
            result["status"] = "partial"
            break
        text = page.replace("\x00", "").strip()
        result["pages"].append(text[:left])
        if len(text) > left:
            result["status"] = "partial"
            break
        left -= len(text) + 2
    if not any(result["pages"]):
        result["pages"] = []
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
        resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
        resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024**2, 32 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (60, 60))
        os.nice(10)
    json.dump(read_document(sys.stdin.buffer.raw, sys.argv[1]), sys.stdout, ensure_ascii=False)
