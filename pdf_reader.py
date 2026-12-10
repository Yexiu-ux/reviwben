"""Dependency-free PDF text reader.

Many PDFs store text with a custom font encoding and no standard extraction
library is installed, so PyPDF2-era code silently fell back to scraping raw
bytes and produced binary noise. This module reads the file directly:

* parses regular objects and PDF 1.5 object streams,
* follows the page tree,
* resolves each font's ToUnicode CMap,
* decodes the text-showing operators of every page content stream.

It is intentionally small and forgiving: if a PDF cannot be decoded it returns
an empty string and the caller can show the person a clear message.
"""

import re
import zlib

OBJ_RE = re.compile(rb"(\d+)\s+0\s+obj\b")
STREAM_RE = re.compile(rb"stream\r?\n")

# Circled answer markers, check marks and other decorations used by scanned-style
# reviewers. They carry no meaning inside a sentence.
DECORATION_RE = re.compile(
    "[\u2460-\u24ff\u25a0-\u25ff\u2713\u2714\u2717\u2718\u2776-\u2793\uf0b7]"
)
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _decompress(data):
    for attempt in (data, data.rstrip(b"\r\n"), data.rstrip()):
        try:
            return zlib.decompress(attempt)
        except Exception:
            continue
    try:
        return zlib.decompressobj().decompress(data)
    except Exception:
        return b""


class PdfDocument:
    def __init__(self, raw):
        self.raw = raw
        self.objects = {}
        self._parse_objects()
        self._parse_object_streams()

    # -- object parsing ----------------------------------------------------
    def _parse_objects(self):
        for match in OBJ_RE.finditer(self.raw):
            num = int(match.group(1))
            end = self.raw.find(b"endobj", match.end())
            if end == -1:
                end = len(self.raw)
            self.objects[num] = self.raw[match.end():end]

    def _parse_object_streams(self):
        for body in list(self.objects.values()):
            if b"/ObjStm" not in body[:400]:
                continue
            data = self._stream_data(body)
            if not data:
                continue
            first = self._int_key(body, b"/First")
            count = self._int_key(body, b"/N")
            if first is None or count is None:
                continue
            numbers = [int(n) for n in re.findall(rb"\d+", data[:first])]
            pairs = list(zip(numbers[0::2], numbers[1::2]))[:count]
            offsets = [offset for _, offset in pairs]
            for obj_num, offset in pairs:
                if obj_num in self.objects:
                    continue
                start = first + offset
                later = [value for value in offsets if value > offset]
                end = first + min(later) if later else len(data)
                self.objects[obj_num] = data[start:end]

    @staticmethod
    def _int_key(body, key):
        match = re.search(re.escape(key) + rb"\s*(\d+)", body)
        return int(match.group(1)) if match else None

    def _stream_data(self, body):
        match = STREAM_RE.search(body)
        if not match:
            return b""
        start = match.end()
        end = body.find(b"endstream", start)
        if end == -1:
            end = len(body)
        data = body[start:end]
        if b"/FlateDecode" in body[: match.start()]:
            return _decompress(data)
        return data

    # -- dictionary helpers ------------------------------------------------
    def resolve(self, value):
        if value is None:
            return b""
        value = value.strip()
        match = re.fullmatch(rb"(\d+)\s+0\s+R", value)
        if match:
            return self.objects.get(int(match.group(1)), b"")
        return value

    def dict_value(self, body, key):
        """Return the raw value that follows /Key inside a dictionary body."""
        if not body:
            return None
        match = re.search(re.escape(key) + rb"\s*", body)
        if not match:
            return None
        rest = body[match.end():]
        if rest[:2] == b"<<":
            depth, i = 0, 0
            while i < len(rest) - 1:
                pair = rest[i: i + 2]
                if pair == b"<<":
                    depth += 1
                    i += 2
                elif pair == b">>":
                    depth -= 1
                    i += 2
                    if depth == 0:
                        return rest[:i]
                else:
                    i += 1
            return rest
        if rest[:1] == b"<":
            end = rest.find(b">")
            return rest[: end + 1] if end != -1 else None
        if rest[:1] == b"[":
            end = rest.find(b"]")
            return rest[: end + 1] if end != -1 else rest
        if rest[:1] == b"(":
            depth, i = 0, 0
            while i < len(rest):
                char = rest[i: i + 1]
                if char == b"\\":
                    i += 2
                    continue
                if char == b"(":
                    depth += 1
                elif char == b")":
                    depth -= 1
                    if depth == 0:
                        return rest[: i + 1]
                i += 1
            return rest
        ref = re.match(rb"\d+\s+0\s+R", rest)
        if ref:
            return ref.group(0)
        bare = re.match(rb"[^\s/>\]]+", rest)
        return bare.group(0) if bare else None

    # -- pages -------------------------------------------------------------
    def page_bodies(self):
        root = None
        for body in self.objects.values():
            if b"/Type" in body and b"/Catalog" in body:
                root = body
                break
        pages = []
        if root is not None:
            pages_ref = self.dict_value(root, b"/Pages")
            if pages_ref:
                pages = self._walk_pages(self.resolve(pages_ref))
        if not pages:
            for num in sorted(self.objects):
                body = self.objects[num]
                if re.search(rb"/Type\s*/Page\b", body):
                    pages.append(body)
        return pages

    def _walk_pages(self, body, depth=0):
        if depth > 20 or not body:
            return []
        if re.search(rb"/Type\s*/Pages\b", body):
            kids = self.dict_value(body, b"/Kids")
            if not kids:
                return []
            result = []
            for ref in re.findall(rb"(\d+)\s+0\s+R", kids):
                result.extend(self._walk_pages(self.objects.get(int(ref), b""), depth + 1))
            return result
        if re.search(rb"/Type\s*/Page\b", body):
            return [body]
        return []

    # -- fonts -------------------------------------------------------------
    def page_fonts(self, page):
        resources = self.dict_value(page, b"/Resources")
        if resources is None:
            return {}
        resources = self.resolve(resources)
        font_dict = self.dict_value(resources, b"/Font")
        if not font_dict:
            return {}
        font_dict = self.resolve(font_dict)

        fonts = {}
        for name, ref in re.findall(rb"/([A-Za-z0-9]+)\s+(\d+)\s+0\s+R", font_dict):
            font = self.objects.get(int(ref), b"")
            to_unicode = self.dict_value(font, b"/ToUnicode")
            cmap = {}
            if to_unicode:
                cmap = self._parse_cmap(self._stream_data(self.resolve(to_unicode)))
            fonts[name.decode()] = {
                "cmap": cmap,
                "composite": b"/Type0" in font,
            }
        return fonts

    @staticmethod
    def _parse_cmap(data):
        mapping = {}
        if not data:
            return mapping
        text = data.decode("latin-1", errors="ignore")
        for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.DOTALL):
            for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
                mapping[int(src, 16)] = _utf16(dst)
        for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.DOTALL):
            for lo, hi, dst in re.findall(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block
            ):
                start, end = int(lo, 16), int(hi, 16)
                base = int(dst, 16)
                for offset in range(min(end - start, 512) + 1):
                    mapping[start + offset] = chr(base + offset)
        return mapping

    # -- content -----------------------------------------------------------
    def page_text(self, page):
        fonts = self.page_fonts(page)
        contents = self.dict_value(page, b"/Contents")
        if not contents:
            return ""
        chunks = []
        for ref in re.findall(rb"(\d+)\s+0\s+R", contents):
            chunks.append(self._stream_data(self.objects.get(int(ref), b"")))
        data = b"\n".join(chunks)

        out = []
        current_font = None
        last_y = None
        text_y = None
        pending_break = None  # 'space' or 'newline' once a block ends

        pattern = re.compile(
            rb"/([A-Za-z0-9]+)\s+[\d.]+\s+Tf"
            rb"|\[(.*?)\]\s*TJ"
            rb"|<([0-9A-Fa-f\s]*)>\s*Tj"
            rb"|\((?:\\.|[^\\)])*\)\s*Tj"
            rb"|\bT\*|\bET\b"
            rb"|(-?[\d.]+)\s+(-?[\d.]+)\s+T[dD]"
            rb"|(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+Tm",
            re.DOTALL,
        )

        for match in pattern.finditer(data):
            token = match.group(0)

            if match.group(1) is not None:  # /F1 12 Tf
                current_font = match.group(1).decode()
                continue
            if match.group(4) is not None:  # x y Td
                try:
                    if abs(float(match.group(5))) > 1.5:
                        pending_break = "newline"
                except (TypeError, ValueError):
                    pass
                continue
            if match.group(6) is not None:  # Tm
                try:
                    last_y = float(match.group(11))
                except (TypeError, ValueError):
                    last_y = None
                continue
            if token in (b"ET", b"T*"):
                if pending_break is None:
                    pending_break = "space"
                continue

            pieces = []
            if match.group(2) is not None:  # TJ array
                for item in re.finditer(
                    rb"<([0-9A-Fa-f\s]*)>|\((?:\\.|[^\\)])*\)|(-?[\d.]+)",
                    match.group(2),
                ):
                    if item.group(1) is not None:
                        pieces.append(_decode_hex(item.group(1), fonts.get(current_font)))
                    elif item.group(3) is not None:
                        if float(item.group(3)) < -120:
                            pieces.append(" ")
                    else:
                        raw = item.group(0)[1:-1]
                        pieces.append(_decode_literal(raw, fonts.get(current_font)))
            elif match.group(3) is not None:  # hex Tj
                pieces.append(_decode_hex(match.group(3), fonts.get(current_font)))
            else:  # literal Tj
                start = token.find(b"(") + 1
                end = token.rfind(b")")
                pieces.append(_decode_literal(token[start:end], fonts.get(current_font)))

            text = "".join(pieces)
            if text:
                if out and pending_break:
                    moved_line = (
                        pending_break == "newline"
                        or (last_y is not None and text_y is not None
                            and abs(last_y - text_y) > 2)
                    )
                    out.append("\n" if moved_line else " ")
                pending_break = None
                out.append(text)
                text_y = last_y

        return "".join(out)


def _utf16(hexstr):
    value = bytes.fromhex(hexstr)
    try:
        return value.decode("utf-16-be")
    except UnicodeDecodeError:
        return ""


def _decode_hex(hexdata, font):
    cleaned = re.sub(rb"\s+", b"", hexdata)
    if len(cleaned) % 2:
        cleaned += b"0"
    try:
        data = bytes.fromhex(cleaned.decode("ascii"))
    except ValueError:
        return ""
    return _decode_bytes(data, font)


def _decode_literal(raw, font):
    out = bytearray()
    i = 0
    while i < len(raw):
        char = raw[i: i + 1]
        if char == b"\\" and i + 1 < len(raw):
            nxt = raw[i + 1: i + 2]
            escapes = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}
            if nxt in escapes:
                out += escapes[nxt]
                i += 2
            elif nxt.isdigit():
                octal = re.match(rb"[0-7]{1,3}", raw[i + 1: i + 4])
                if octal:
                    out.append(int(octal.group(0), 8) & 0xFF)
                    i += 1 + len(octal.group(0))
                else:
                    i += 2
            else:
                out += nxt
                i += 2
        else:
            out += char
            i += 1
    return _decode_bytes(bytes(out), font)


def _decode_bytes(data, font):
    if not font or not font["cmap"]:
        text = data.decode("latin-1", errors="ignore")
        return "".join(ch if ch.isprintable() or ch in "\n\t" else " " for ch in text)

    cmap = font["cmap"]
    if font["composite"]:
        codes = [(data[i] << 8) | data[i + 1] for i in range(0, len(data) - 1, 2)]
    else:
        codes = list(data)
    return "".join(cmap.get(code, "") for code in codes)


def clean_extracted_text(text):
    """Drop decorations and control junk so sentences stay readable."""
    text = DECORATION_RE.sub("", text or "")
    text = CONTROL_RE.sub(" ", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_pdf_text(path):
    """Return readable text from a PDF, or an empty string."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return ""
    if not raw.lstrip().startswith(b"%PDF"):
        return ""
    try:
        doc = PdfDocument(raw)
        pages = []
        for page in doc.page_bodies():
            text = doc.page_text(page)
            if text.strip():
                pages.append(text)
    except Exception:
        return ""
    return clean_extracted_text("\n".join(pages))


def text_quality(text):
    """0..1 score for how much a block of text looks like real sentences."""
    text = (text or "").strip()
    if len(text) < 20:
        return 0.0
    sample = text[:4000]
    good = 0
    for char in sample:
        if char.isalnum() or char in " .,;:!?-'\"()/%\n\t":
            good += 1
    ratio = good / len(sample)
    words = re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ'’-]{2,}", sample)
    if not words:
        return 0.0
    word_ratio = min(len(words) / (len(sample.split()) or 1), 1.0)
    long_words = sum(1 for word in words if len(word) > 2) / len(words)
    junk = len(re.findall(r"(endstream|endobj|FlateDecode|ObjStm|/Filter|%PDF)", sample))
    if junk:
        ratio *= 0.5
    return round(ratio * 0.6 + word_ratio * 0.25 + long_words * 0.15, 3)
