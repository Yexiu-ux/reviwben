import os
import re
import json
import random
import sqlite3
import tempfile
import uuid
import subprocess
from datetime import datetime, date, timedelta
from flask import Flask, request, render_template, jsonify

import pdf_reader

# Configure Tesseract path
# On Windows: Check local path
# On Linux/Render: Use system tesseract
tesseract_path = os.environ.get('TESSERACT_PATH') or r'C:\Program Files\Tesseract-OCR\tesseract.exe'
if os.path.exists(tesseract_path):
    try:
        import pytesseract
        pytesseract.pytesseract.tesseract_cmd = tesseract_path
        HAS_TESSERACT = True
    except ImportError:
        HAS_TESSERACT = False
else:
    # Try system tesseract (Linux/Render)
    try:
        import shutil
        if shutil.which('tesseract'):
            HAS_TESSERACT = True
        else:
            HAS_TESSERACT = False
    except:
        HAS_TESSERACT = False

# Configure Poppler path
# On Windows: Check local path
# On Linux/Render: Use system pdftoppm
poppler_path = os.environ.get('POPPLER_PATH') or r'C:\Users\femro\Downloads\poppler-26.09.0\Library\bin\pdftoppm.exe'
if os.path.exists(poppler_path):
    HAS_POPPLER = True
else:
    # Try system pdftoppm (Linux/Render)
    try:
        import shutil
        if shutil.which('pdftoppm'):
            HAS_POPPLER = True
            poppler_path = 'pdftoppm'
        else:
            HAS_POPPLER = False
    except:
        HAS_POPPLER = False

# Optional imports for better extraction
try:
    import PyPDF2
    HAS_PYPDF2 = True
except ImportError:
    HAS_PYPDF2 = False

try:
    import docx
    HAS_DOCX = True
except ImportError:
    HAS_DOCX = False

app = Flask(__name__)
app.config['JSON_AS_ASCII'] = False  # Ensure UTF-8 encoding for JSON responses
app.config['JSONIFY_PRETTYPRINT_REGULAR'] = False
app.config['MAX_CONTENT_LENGTH'] = 25 * 1024 * 1024  # 25 MB per request

# SQLite Database
# Database path - use /tmp on Render for write access
if os.environ.get('RENDER'):
    DB_PATH = '/tmp/educato.db'
else:
    DB_PATH = os.path.join(os.path.dirname(__file__), 'educato.db')


def init_db():
    """Initialize the database with required tables."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                filename TEXT,
                text TEXT,
                questions TEXT,
                current_index INTEGER DEFAULT 0,
                score INTEGER DEFAULT 0,
                total INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS answers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                question_index INTEGER,
                question_type TEXT,
                question TEXT,
                user_answer TEXT,
                correct_answer TEXT,
                is_correct INTEGER,
                message TEXT,
                answered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (session_id) REFERENCES sessions (session_id)
            )
        ''')
        # Migration: topics for weak-area tracking (older DBs don't have this)
        try:
            conn.execute('ALTER TABLE answers ADD COLUMN topic TEXT')
        except sqlite3.OperationalError:
            pass
        conn.commit()


def save_session(session_id, session_data):
    """Save or update session in database."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute('''
            INSERT OR REPLACE INTO sessions
            (session_id, filename, text, questions, current_index, score, total)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (
            session_id,
            session_data['filename'],
            session_data['text'],
            json.dumps(session_data['questions']),
            session_data['current_index'],
            session_data['score'],
            session_data['total']
        ))
        conn.commit()


def load_session(session_id):
    """Load session from database."""
    if not session_id:
        return None
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute('SELECT * FROM sessions WHERE session_id = ?', (session_id,))
        row = cursor.fetchone()
        if row:
            return {
                'filename': row['filename'],
                'text': row['text'],
                'questions': json.loads(row['questions']),
                'current_index': row['current_index'],
                'score': row['score'],
                'total': row['total']
            }
    return None


def save_answer(session_id, question_index, question, user_answer, correct_answer,
                is_correct, message, question_type, topic=''):
    """Save answer attempt to database."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute('''
            INSERT INTO answers
            (session_id, question_index, question_type, question, user_answer,
             correct_answer, is_correct, message, topic)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            session_id, question_index, question_type, question,
            user_answer, correct_answer, 1 if is_correct else 0, message, topic
        ))
        conn.commit()


def get_session_history(session_id):
    """Get answer history for a session."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute('''
            SELECT * FROM answers WHERE session_id = ? ORDER BY question_index
        ''', (session_id,))
        return [dict(row) for row in cursor.fetchall()]


# Initialize database on startup
init_db()


def extract_text_from_pdf(file_path):
    """Extract text from a PDF, preferring whichever engine reads it best."""
    candidates = []

    # 1. PyPDF2, when installed.
    if HAS_PYPDF2:
        try:
            with open(file_path, 'rb') as f:
                reader = PyPDF2.PdfReader(f)
                chunks = [page.extract_text() or '' for page in reader.pages]
            candidates.append('\n'.join(chunks))
        except Exception:
            pass

    # 2. Built-in reader that follows fonts and ToUnicode tables.
    try:
        candidates.append(pdf_reader.extract_pdf_text(file_path))
    except Exception:
        pass

    # 3. Last resort: pull readable strings from the raw bytes with multiple encodings.
    try:
        with open(file_path, 'rb') as f:
            raw = f.read()
        chunks = re.findall(rb'\(([^)]{3,})\)', raw)

        # Try multiple encodings for raw byte extraction
        encodings = ['latin-1', 'utf-8', 'cp1252', 'iso-8859-1']
        for encoding in encodings:
            try:
                decoded = ' '.join(part.decode(encoding, errors='ignore') for part in chunks)
                if len(decoded) > 10 and any(c.isalpha() for c in decoded):
                    candidates.append(decoded)
                    break
            except Exception:
                continue
    except Exception:
        pass

    # 4. OCR fallback for scanned PDFs (if Tesseract and Poppler are installed)
    if HAS_TESSERACT and HAS_POPPLER:
        try:
            import pytesseract
            from PIL import Image

            # Create temporary directory for images
            temp_dir = tempfile.mkdtemp()
            try:
                # Convert PDF to images using pdftoppm with lower resolution for speed
                cmd = [poppler_path, '-png', '-r', '150', file_path, os.path.join(temp_dir, 'page')]
                subprocess.run(cmd, check=True, capture_output=True, timeout=60)

                # Run OCR on each image
                ocr_text = ""
                image_files = sorted([f for f in os.listdir(temp_dir) if f.endswith('.png')])
                # Limit to first 10 pages to prevent long loading
                for img_file in image_files[:10]:
                    img_path = os.path.join(temp_dir, img_file)
                    img = Image.open(img_path)
                    # Convert to grayscale for faster OCR
                    img = img.convert('L')
                    ocr_text += pytesseract.image_to_string(img, lang='eng+fil', config='--psm 6') + "\n"

                if ocr_text.strip():
                    candidates.append(ocr_text.strip())
            except Exception as e:
                # OCR failed, continue with other methods
                pass
            finally:
                # Clean up temporary directory
                try:
                    import shutil
                    shutil.rmtree(temp_dir)
                except:
                    pass
        except ImportError:
            # PIL not installed, skip OCR
            pass
        except Exception:
            # OCR failed for other reasons
            pass

    # Filter out candidates with too many garbled characters
    usable = []
    for text in candidates:
        text = text.strip()
        if not text:
            continue

        # Check text quality
        quality = pdf_reader.text_quality(text)

        # Check for excessive garbled characters
        garbled_count = sum(1 for c in text if ord(c) > 127 and not c.isprintable())
        garbled_ratio = garbled_count / len(text) if text else 0

        # OCR text may have lower quality, accept it if it's reasonable
        is_ocr = any('ocr' in str(type(candidates[i])).lower() for i in range(len(candidates)) if candidates[i] == text)
        threshold = 0.30 if is_ocr else 0.30  # Lowered to 0.30 to accept very poor quality PDFs

        # Only accept if quality is good and not too many garbled characters
        if quality >= threshold and garbled_ratio < 0.30:  # Increased garbled tolerance to 0.30
            usable.append(text)

    if not usable:
        return ""
    return max(usable, key=pdf_reader.text_quality)


def extract_text_from_docx(file_path):
    """Extract text from DOCX using python-docx with encoding fallback."""
    text = ""
    try:
        if HAS_DOCX:
            doc = docx.Document(file_path)
            for para in doc.paragraphs:
                text += para.text + "\n"
        else:
            # Fallback to zipfile method with multiple encoding attempts
            import zipfile
            encodings = ['utf-8', 'latin-1', 'cp1252', 'iso-8859-1']
            
            for encoding in encodings:
                try:
                    with zipfile.ZipFile(file_path) as z:
                        xml = z.read('word/document.xml').decode(encoding, errors='ignore')
                        xml = re.sub(r'</w:p>', '\n', xml)
                        parts = re.findall(r'<w:t[^>]*>(.*?)</w:t>', xml, re.DOTALL)
                        text = ' '.join(parts)
                        if len(text) > 10 and any(c.isalpha() for c in text):
                            break
                except Exception:
                    continue
    except Exception as exc:
        text = f"(DOCX text could not be extracted: {exc})"
    return text.strip()


def extract_text_from_txt(file_path):
    """Read plain text / notes file with multiple encoding attempts."""
    encodings = ['utf-8', 'utf-8-sig', 'latin-1', 'iso-8859-1', 'cp1252', 'cp437']
    
    for encoding in encodings:
        try:
            with open(file_path, 'r', encoding=encoding, errors='ignore') as f:
                text = f.read().strip()
                # Check if text is readable (not too many special characters)
                if len(text) > 10 and any(c.isalpha() for c in text):
                    return text
        except Exception:
            continue
    
    # Final fallback with errors='replace' to show what we can
    try:
        with open(file_path, 'r', encoding='utf-8', errors='replace') as f:
            return f.read().strip()
    except Exception as exc:
        return f"(TXT text could not be extracted: {exc})"


def extract_text(file_path):
    suffix = os.path.splitext(file_path)[1].lower()
    if suffix == '.pdf':
        return extract_text_from_pdf(file_path)
    elif suffix in ('.docx', '.doc'):
        return extract_text_from_docx(file_path)
    elif suffix in ('.txt', '.md'):
        return extract_text_from_txt(file_path)
    return ""


def clean_text(text):
    """Clean and normalize text, removing garbled characters."""
    if not text:
        return text

    # Replace multiple whitespace with single space
    text = re.sub(r'\s+', ' ', text)

    # Remove common garbled character patterns
    # Replace non-printable characters except common punctuation
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]', '', text)

    # Replace special boxes and replacement characters
    text = text.replace('�', ' ')
    text = text.replace('□', ' ')
    text = text.replace('▪', ' ')
    text = text.replace('▫', ' ')
    text = text.replace('■', ' ')
    text = text.replace('□', ' ')
    text = text.replace('◼', ' ')
    text = text.replace('※', ' ')

    # Remove control characters and invalid Unicode
    try:
        # Normalize Unicode to NFC form
        import unicodedata
        text = unicodedata.normalize('NFC', text)
    except ImportError:
        pass

    # Better cleaning: remove sequences of non-alphanumeric characters
    # But preserve meaningful patterns
    def is_meaningful_char(char):
        # Keep letters (including Unicode letters)
        if char.isalpha():
            return True
        # Keep numbers
        if char.isdigit():
            return True
        # Keep common punctuation
        if char in '.,;:!?\'"-()[]{}<>/\\@#$%^&*_+=|~':
            return True
        # Keep whitespace
        if char.isspace():
            return True
        # Keep basic Latin Extended characters
        if 0xC0 <= ord(char) <= 0x017F:
            return True
        # Keep Greek letters (common in academic texts)
        if 0x0370 <= ord(char) <= 0x03FF:
            return True
        # Keep Cyrillic letters
        if 0x0400 <= ord(char) <= 0x04FF:
            return True
        return False

    cleaned_chars = []
    consecutive_non_printable = 0
    for char in text:
        if is_meaningful_char(char):
            cleaned_chars.append(char)
            consecutive_non_printable = 0
        else:
            consecutive_non_printable += 1
            # Only add space if not too many consecutive non-printable chars
            if consecutive_non_printable <= 2:
                cleaned_chars.append(' ')
            # Skip if too many consecutive non-printable chars

    text = ''.join(cleaned_chars)

    # Clean up multiple spaces again
    text = re.sub(r'\s+', ' ', text)

    # Strip and return
    return text.strip()


def filter_garbled_questions(questions):
    """Filter out questions with too many garbled characters."""
    filtered = []
    for q in questions:
        question_text = q.get('question', '')
        answer_text = q.get('answer', '')

        # Check if question and answer have too many non-ASCII or replacement characters
        def has_too_many_garbled(text):
            if not text:
                return True
            # Count replacement characters and high Unicode that might be garbled
            garbled_count = text.count('�') + text.count('□') + text.count('▪')
            # Count characters that are not in common Unicode ranges
            high_unicode = sum(1 for c in text if ord(c) > 0xFFFF)
            total = len(text)
            if total == 0:
                return True
            # Reject if more than 25% garbled (increased from 10%)
            return (garbled_count + high_unicode) / total > 0.25

        if not has_too_many_garbled(question_text) and not has_too_many_garbled(answer_text):
            filtered.append(q)

    return filtered


# ---------------------------------------------------------------------------
# Question generation
# ---------------------------------------------------------------------------

STOPWORDS = {
    'ang', 'ng', 'mga', 'sa', 'na', 'at', 'ay', 'si', 'ni', 'kay', 'para',
    'dahil', 'kung', 'may', 'mayroon', 'ito', 'iyan', 'iyon', 'sila', 'siya',
    'tayo', 'kami', 'kayo', 'ako', 'ikaw', 'hindi', 'oo', 'din', 'rin', 'pa',
    'lang', 'lamang', 'nang', 'maging', 'isang', 'isa', 'doon', 'dito',
    'kapag', 'habang', 'bilang', 'upang', 'wala', 'walang', 'yung', 'yun',
    'po', 'opo', 'naman', 'kasi', 'pero', 'daw', 'raw', 'ngunit', 'subalit',
    'hanggang', 'tuwing', 'bawat', 'lahat', 'tulad', 'gaya', 'kaya', 'saan',
    'ano', 'sino', 'bakit', 'paano', 'kailan', 'ilan', 'alin', 'mahigit',
    'noong', 'nito', 'niya', 'nila', 'atin', 'amin', 'inyo', 'kanya', 'kanila',
    'ganito', 'ganoon', 'gayon', 'sapagkat', 'samantala', 'bukod', 'mula',
    'tungkol', 'pati', 'kahit', 'mismo', 'bagaman', 'datapwat', 'saka', 'ayon',
    'batay', 'hinggil', 'lalo', 'labis', 'sobra', 'napaka', 'masyado', 'talaga',
    'tiyak', 'siguro', 'baka', 'yata', 'muna', 'sana', 'ni', 'kina', 'kapag',
    'the', 'and', 'that', 'with', 'from', 'this', 'these', 'those', 'have',
    'has', 'was', 'were', 'are', 'for', 'but', 'not', 'you', 'they', 'their',
    'which', 'what', 'when', 'where', 'who', 'how', 'its', 'his', 'her',
    'our', 'your', 'also', 'such', 'than', 'then', 'there', 'into', 'about',
}

# Spelled-out numbers make confusing fill-in-the-blank answers.
NUMBER_WORDS = {
    'isa', 'dalawa', 'tatlo', 'apat', 'lima', 'anim', 'pito', 'walo', 'siyam',
    'sampu', 'labing', 'labindalawa', 'labinlima', 'labing-isa', 'labing-apat',
    'animnapu', 'pitumpu', 'walumpu', 'siyamnapu', 'daan', 'raan', 'libo',
    'milyon', 'una', 'ikalawa', 'ikatlo', 'pangalawa', 'pangatlo', 'kalahati',
}

# Tagalog verb prefixes. Verbs make awkward blanks, so they score lower.
VERB_PREFIXES = (
    'nag', 'nang', 'mag', 'naka', 'ipinag', 'ipina', 'isin', 'bin', 'sin',
    'tin', 'kum', 'tum', 'lum', 'sum', 'pin', 'umin', 'nai', 'maipa', 'napa',
    'in', 'um',
)

TOKEN_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ'’-]{2,}")
HEADING_RE = re.compile(r'^#{1,6}\s+(.*)$')
OPTION_LINE_RE = re.compile(r'^[A-Ea-e][.)]\s+\S')
STATEMENT_HINTS = (
    ' ay ', ' is ', ' are ', ' was ', ' were ', ' has ', ' have ', ' can ',
    ' will ', ' provides', ' uses', ' means', ' refers', ' describes', ' allows',
    ' stores', ' contains', 'ginagamit', 'ginawa', 'naging',
)
META_LINE_RE = re.compile(
    r'\bcircled\b|\banswer key\b|\bitems?\s*[.)]?\s*$'
    r'|^\s*(multiple choice|true or false|identification|enumeration)\b',
    re.IGNORECASE,
)
QUESTION_TYPES = ['multiple_choice']
GENERIC_DISTRACTORS = ['wala', 'iba', 'huwag', 'marami', 'hindi']

PROMPTS = {
    'cloze': 'Anong salita ang nawawala?',
    'multiple_choice': 'Piliin ang tamang sagot.',
    'true_false': 'Tama o Mali?',
    'short_answer': 'Anong salita ang nawawala?',
}



def _sentences_with_topics(text):
    """Split text into (sentence, topic) pairs, tracking headings as topics."""
    items = []
    seen = set()
    topic = 'Pangkalahatan'
    buffer = ''

    def flush():
        nonlocal buffer
        if not buffer:
            return
        for piece in re.split(r'(?<=[.!?])\s+', buffer):
            piece = piece.strip()
            if not _usable_sentence(piece):
                continue
            key = piece.lower()
            if key in seen:
                continue
            seen.add(key)
            items.append((piece, topic))
        buffer = ''

    for raw_line in text.split('\n'):
        line = raw_line.strip()
        if not line:
            flush()
            continue

        heading = HEADING_RE.match(line)
        if heading:
            flush()
            topic = heading.group(1).strip()[:60] or topic
            continue

        # Multiple-choice option rows are not sentences to quiz on.
        if OPTION_LINE_RE.match(line):
            flush()
            continue

        words = line.split()
        # Plain-text headings: short labels or short lines without a period.
        looks_like_label = (
            len(line) < 70 and len(words) <= 9
            and not re.search(r'[.!?]$', line)
        )
        if looks_like_label and (':' in line or line.isupper() or line.istitle()):
            flush()
            topic = line.rstrip(':').strip()[:60] or topic
            continue

        # Join wrapped lines so a sentence split by PDF line breaks stays whole.
        buffer = f'{buffer} {line}'.strip() if buffer else line
        if re.search(r'[.!?]$', line) and not line.endswith('...'):
            flush()

    flush()
    return items


def _usable_sentence(piece):
    """Reject fragments, answer lists and PDF decorations that read badly."""
    if len(piece) <= 10:
        return False
    if len(piece.split()) < 5:
        return False
    if piece[0].islower():
        return False  # continuation of a wrapped line, not a sentence
    if META_LINE_RE.search(piece):
        return False
    if not re.search(r'[A-Za-zÀ-ÖØ-öø-ÿ]', piece):
        return False
    # A string of lone letters ("A B C D") is an option row, not a sentence.
    tokens = piece.split()
    if sum(1 for token in tokens if len(token) <= 2) > len(tokens) * 0.6:
        return False
    # Short noun phrases are usually answer options, not study facts.
    if not re.search(r'[.!?]$', piece) and len(tokens) < 7 and not _is_statement(piece):
        return False
    # Reject sentences that start with "Which of the following" - these are usually questions already
    if piece.lower().startswith('which of the following'):
        return False
    # Reject sentences that are too short to have meaningful context after blanking
    if len(tokens) < 8:
        return False
    return True


def _is_statement(sentence):
    """True when the sentence has a verb, so Tama/Mali makes sense for it."""
    low = ' ' + sentence.lower() + ' '
    if any(hint in low for hint in STATEMENT_HINTS):
        return True
    for token in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]+", sentence.lower()):
        if token.startswith(VERB_PREFIXES):
            return True
    return False


def _is_number_word(word):
    low = word.lower()
    if low in NUMBER_WORDS:
        return True
    for suffix in ('ng', 'g'):
        if low.endswith(suffix) and low[:-len(suffix)] in NUMBER_WORDS:
            return True
    return False


def _key_terms(sentence):
    """Extract meaningful candidate terms from a sentence."""
    terms = []
    seen = set()
    for match in TOKEN_RE.finditer(sentence):
        word = match.group(0).strip("'’-")
        low = word.lower()
        if len(word) < 4 or low in STOPWORDS or low in seen:
            continue
        if word.isdigit() or _is_number_word(word):
            continue
        seen.add(low)
        terms.append(word)
    return terms


def _choose_term(sentence, rng, avoid=None, freq=None):
    """Pick the clearest term to ask about (prefers nouns over verbs)."""
    avoid = avoid or set()
    freq = freq or {}
    scored = []
    for idx, match in enumerate(TOKEN_RE.finditer(sentence)):
        word = match.group(0).strip("'’-")
        low = word.lower()
        if len(word) < 4 or low in STOPWORDS or _is_number_word(word):
            continue
        if word.isdigit() or idx == 0 or low in avoid:
            # Don't blank the opening word: the sentence stops making sense.
            continue
        if "'" in word or "’" in word:
            continue  # contractions are hard to type as answers

        score = min(len(word), 12) / 4.0
        if word[0].isupper():
            score += 2.5  # proper nouns are the best answers
        if low.startswith(VERB_PREFIXES):
            score -= 2.5  # verbs make awkward blanks
        if any(ch.isdigit() for ch in word):
            score -= 3.0
        # Words that repeat in the notes are usually the key concepts.
        score += min(freq.get(low, 1), 6) * 0.4
        score += rng.random() * 1.2
        scored.append((score, word))

    if not scored:
        return None
    return max(scored, key=lambda pair: pair[0])[1]


def _short_context(sentence, term, max_words=100):
    """Trim long sentences at a natural break so the question stays readable."""
    tokens = list(re.finditer(r'\S+', sentence))
    if len(tokens) <= max_words:
        return sentence

    target = None
    for i, token in enumerate(tokens):
        if term.lower() in token.group(0).lower():
            target = i
            break
    if target is None:
        return sentence

    # Don't blank out the first or last word - awkward position
    if target < 2 or target >= len(tokens) - 2:
        return None

    start = 0
    if target > 20:
        # Start right after a nearby comma so the snippet begins cleanly.
        for i in range(target, max(0, target - 21), -1):
            if tokens[i - 1].group(0).endswith(','):
                start = i
                break
        else:
            start = target - 20

    limit = min(len(tokens), start + max_words)
    end = limit
    for i in range(target + 1, limit):
        if tokens[i].group(0).endswith((',', ';')):
            end = i + 1
            break

    text = ' '.join(token.group(0) for token in tokens[start:end])
    if start > 0:
        text = '… ' + text
    if end < len(tokens):
        text = text.rstrip('.,;') + ' …'
    return text


def _blank_out(sentence, term, replacement='______'):
    pattern = re.compile(r'\b' + re.escape(term) + r'\b')
    return pattern.sub(replacement, sentence, count=1)


def _distractors(correct, pool, rng, count=3):
    """Wrong options that look like the correct one (same casing, similar length)."""
    seen = {correct.lower()}
    same_case = []
    other_case = []
    for word in pool:
        low = word.lower()
        if low in seen:
            continue
        seen.add(low)
        if low.startswith(VERB_PREFIXES):
            continue  # verbs read badly as answer options
        if word[:1].isupper() == correct[:1].isupper():
            same_case.append(word)
        else:
            other_case.append(word)

    same_case.sort(key=lambda w: abs(len(w) - len(correct)))
    other_case.sort(key=lambda w: abs(len(w) - len(correct)))

    picks = same_case[:count]
    if len(picks) < count:
        picks += other_case[:count - len(picks)]
    for filler in GENERIC_DISTRACTORS:
        if len(picks) >= min(count, 2):
            break
        if filler.lower() not in seen:
            picks.append(filler)
            seen.add(filler.lower())
    rng.shuffle(picks)
    return picks


def _make_question(q_type, sentence, term, pool, rng, topic):
    """Build one clear question dict for the given type."""
    prompt = PROMPTS[q_type]
    context = _short_context(sentence, term)

    # Skip if context is None (term in awkward position)
    if context is None:
        return None

    answer = term
    options = None
    explanation = f'Ito ang sinabi ng teksto: "{sentence}" Kaya ang sagot ay {term}.'

    if q_type == 'true_false':
        is_true = rng.random() < 0.5
        shown = None if is_true else _false_statement(context, term, pool, rng)
        if shown:
            context = shown
            answer = 'Mali'
            explanation = (f'Ito ang totoong sinabi ng teksto: "{sentence}" '
                           'Iba ang nasa pahayag, kaya Mali ang sagot.')
        else:
            answer = 'Tama'
            explanation = (f'Ito ang sinabi ng teksto: "{sentence}" '
                           'Pareho sila ng ibig sabihin, kaya Tama ang sagot.')
        question = f'Tama o Mali: "{context}"'
        hint = (f'Basahin muli ang pahayag at ihambing sa teksto. '
                f'Paksa: {topic}.')

    else:
        context = _blank_out(context, term)
        if q_type == 'multiple_choice':
            options = [term] + _distractors(term, pool, rng)
            rng.shuffle(options)
            hint = (f'Paksang "{topic}". Ang tamang sagot ay may '
                    f'{len(term)} letra. Tingnan ang bawat pagpipilian.')
        elif q_type == 'short_answer':
            hint = (f'Paksang "{topic}". Ang sagot ay nagsisimula sa '
                    f'"{term[0].upper()}" at may {len(term)} letra.')
        else:
            hint = (f'Paksang "{topic}". Ang nawawalang salita ay nagsisimula sa '
                    f'"{term[0].upper()}".')
        question = f'{prompt} "{context}"'

    return {
        'type': q_type,
        'prompt': prompt,
        'context': context,
        'question': question,
        'answer': answer,
        'options': options,
        'source': sentence,
        'topic': topic,
        'hint': hint,
        'explanation': explanation,
    }


def generate_questions(text, num_questions=5):
    """Generate a mix of review questions from the source text."""
    num_questions = max(1, min(int(num_questions or 5), 100))
    items = _sentences_with_topics(text)
    if not items:
        return [{
            'type': 'multiple_choice',
            'prompt': 'Piliin ang tamang sagot.',
            'context': 'Ano ang pinakamahalagang paksa ng dokumentong ito?',
            'question': 'Ano ang pinakamahalagang paksa ng dokumentong ito?',
            'answer': 'Wala pang sapat na teksto',
            'options': ['Wala pang sapat na teksto', 'Hindi mabasa', 'Masyadong maikli', 'Iba pa'],
            'source': text[:200],
            'topic': 'Pangkalahatan',
            'hint': 'Mag-upload ng mas mahabang file para makagawa ako ng maraming tanong.',
            'explanation': 'Masyadong maikli ang file na na-upload kaya hindi ako makagawa ng sapat na tanong.',
        }]

    rng = random
    pool = []
    seen_pool = set()
    freq = {}
    for sentence, _topic in items:
        for word in _key_terms(sentence):
            low = word.lower()
            freq[low] = freq.get(low, 0) + 1
            if low not in seen_pool:
                seen_pool.add(low)
                pool.append(word)

    target = min(len(items), num_questions)
    palette = (QUESTION_TYPES * (target // len(QUESTION_TYPES) + 1))[:target]
    rng.shuffle(palette)

    questions = []
    used_terms = set()
    for idx, (sentence, topic) in enumerate(items):
        if len(questions) >= target:
            break
        term = _choose_term(sentence, rng, used_terms, freq)
        if not term:
            # Allow a repeat only when the sentence has no unused term.
            term = _choose_term(sentence, rng, freq=freq)
        if not term:
            continue
        used_terms.add(term.lower())
        q_type = palette[idx % len(palette)]
        if q_type == 'true_false' and (sentence.rstrip().endswith('?') or not _is_statement(sentence)):
            q_type = 'cloze'  # questions and noun phrases cannot be judged Tama/Mali
        q = _make_question(q_type, sentence, term, pool, rng, topic)
        if q:  # Only add if question was successfully created
            questions.append(q)

    if not questions:
        return [{
            'type': 'short_answer',
            'prompt': 'Sagutin ang tanong.',
            'context': 'Ano ang pinakamahalagang paksa ng dokumentong ito?',
            'question': 'Ano ang pinakamahalagang paksa ng dokumentong ito?',
            'answer': '',
            'options': None,
            'source': text[:200],
            'topic': 'Pangkalahatan',
            'hint': 'Tingnan ang pamagat o unang bahagi ng dokumento.',
            'explanation': 'Walang sapat na teksto upang makabuo ng tanong. Subukan ang mas mahabang file.',
        }]

    return questions


TRY_AGAIN_MESSAGES = [
    "Ano ba 'yan?! Kakasabi ko lang kanina, hindi ka na naman nakinig! Tingnan mo nga 'yang sagot mo, malayong-malayo!",
    "Saan mo napulot 'yang ganyang computation, ha? Ulitin mo 'yan! Basahin mo ulit 'yung binigay kong formula at huwag kang magmadali!",
    "Ayusin mo! Paki-focus naman, nakaka-observe ka ba ng kinakausap mo? Mali 'yan!",
    "Grabe, ano'ng klaseng pag-aaral 'to? Bago lang sinabi tapos ganun pa rin! Mag-aral ka nang mabuti!",
    "Nakaka-frustrate ka talaga! Ano'ng ginagawa mo? Sige, basahin ulit at hindi mo na ako irereto!",
    "Hindi ka na ba natuto? Paki-seryoso naman! Mali ang sagot mo, hindi ka nakinig!",
    "Ano ba 'yan?! Nakaka-irita ka! Simple lang 'yan pero hindi mo pa rin alam! Focus ka!",
    "Ay susmaryosep! Bago lang 'tong tinuro sa iyo tapos ganon pa rin! Paki-try ulit nang seryoso!",
    "Nakaka-stress ka! Paki-observe naman, hindi ka ba nakikinig? Mali ang sagot mo!",
    "Grabe, nakaka-loka ka! Ano'ng klaseng answer 'yan? Paki-ayos nang maayos!",
    "Nakaka-annoy ka! Bago lang sinabi tapos hindi mo na alam! Mag-aral ka nang maayos!",
    "Hay naku, nakaka-headache ka! Paki-focus naman! Mali ang sagot mo!",
    "Ano ba?! Nakaka-frustrate ka talaga! Basahin mo ulit ang teksto at hindi mo na ako papahirapan!",
    "Grabe, ano'ng problema mo? Simple lang pero hindi mo pa rin gets! Mag-aral ka!",
    "Nakaka-irita ka! Paki-try ulit nang tama! Mali ang sagot mo!",
]

def add_emotional_markers(text, is_correct):
    """Add emotional punctuation and emphasis to text based on correctness."""
    if is_correct:
        return text  # Keep normal tone for correct answers

    import random

    # Add angry emotional markers for wrong answers - more variety
    angry_prefixes = [
        "Nakakabwisit! ",
        "Nakakaasar! ",
        "Grrr! ",
        "Aray! ",
        "Nakakainis! ",
        "Hay naku! ",
        "Putragis! ",
        "Punyeta! ",
        "Ano ba 'to! ",
        "Grabe! ",
        "Nakakabuang! ",
        "Nakaka-loka! ",
        "Sayang! ",
        "Bwisit! ",
        "Argh! ",
    ]

    angry_suffixes = [
        " Hindi mo ba maintindihan?!",
        " Simple lang 'yan!",
        " Bobo!",
        " Tanga!",
        " Ano ba 'yan?!",
        " Paki-aral muna!",
        " Bobo ka talaga!",
        " Tang* ka!",
        " Hindi ka talaga nag-aral!",
        " Walang kwenta!",
        " Nakakahiya!",
        " Sayang ang oras!",
        " Gago!",
        " Paki-try ulit!",
        " Hindi mo naman gets!",
        " Basahin muna!",
    ]

    angry_mid_insertions = [
        " bobo, ",
        " tanga, ",
        " gago, ",
        " hindi marunong, ",
        " walang alam, ",
        " bobo ka, ",
        " tanga ka, ",
    ]

    # Add random angry prefix and suffix
    prefix = random.choice(angry_prefixes)
    suffix = random.choice(angry_suffixes)

    # Sometimes add a mid-insertion for more variety
    if random.random() < 0.4:  # 40% chance to add mid-insertion
        insertion = random.choice(angry_mid_insertions)
        words = text.split()
        if len(words) > 3:
            mid_point = len(words) // 2
            words.insert(mid_point, insertion)
            text = ' '.join(words)

    # Add emphasis with exclamation marks (not too many)
    text = text.replace('.', '!')
    # Don't replace all commas, just some for variety
    if random.random() < 0.5:
        text = text.replace(',', '!')

    return prefix + text + suffix

def detect_topic_from_text(text):
    """Detect the main topic from the uploaded text using keyword matching."""
    text_lower = text.lower()
    
    # Topic keywords mapping
    topic_keywords = {
        'networking': ['network', 'ip', 'router', 'switch', 'protocol', 'subnet', 'osi', 'tcp', 'udp', 'lan', 'wan', 'wifi', 'ethernet'],
        'coding': ['code', 'programming', 'function', 'variable', 'loop', 'array', 'syntax', 'algorithm', 'debug', 'software', 'developer'],
        'math': ['math', 'equation', 'formula', 'calculate', 'number', 'fraction', 'algebra', 'geometry', 'calculus', 'statistics'],
        'science': ['science', 'biology', 'chemistry', 'physics', 'experiment', 'theory', 'molecule', 'atom', 'cell', 'gravity'],
        'history': ['history', 'war', 'century', 'ancient', 'medieval', 'revolution', 'empire', 'king', 'queen', 'colonial'],
        'english': ['english', 'grammar', 'vocabulary', 'sentence', 'paragraph', 'essay', 'literature', 'poem', 'novel'],
        'tagalog': ['tagalog', 'filipino', 'wika', 'balarila', 'panitikan', 'tulang', 'maikling', 'kwento'],
        'business': ['business', 'marketing', 'sales', 'finance', 'economy', 'management', 'profit', 'revenue', 'customer'],
        'medicine': ['medicine', 'doctor', 'nurse', 'patient', 'disease', 'treatment', 'symptom', 'diagnosis', 'hospital'],
        'law': ['law', 'legal', 'court', 'judge', 'attorney', 'case', 'constitution', 'rights', 'crime'],
        'cooking': ['cook', 'recipe', 'ingredient', 'chef', 'kitchen', 'food', 'bake', 'meal', 'dish'],
        'art': ['art', 'paint', 'draw', 'design', 'creative', 'artist', 'sculpture', 'color', 'sketch'],
        'music': ['music', 'song', 'instrument', 'melody', 'rhythm', 'chord', 'note', 'band', 'composer'],
        'sports': ['sport', 'game', 'player', 'team', 'score', 'coach', 'championship', 'league', 'tournament'],
    }
    
    # Count keyword matches for each topic
    topic_scores = {}
    for topic, keywords in topic_keywords.items():
        score = sum(1 for keyword in keywords if keyword in text_lower)
        if score > 0:
            topic_scores[topic] = score
    
    # Return the topic with the highest score, or 'general' if no match
    if topic_scores:
        return max(topic_scores, key=topic_scores.get)
    return 'general'

TOPIC_INSULTS = {
    'networking': [
        "Ano ba 'yan?! Networking 'to ah, hindi guessing game! Hindi mo alam ang IP addressing? Paki-study nang maayos!",
        "Grabe, network engineer ka ba? Hindi mo alam ang basic protocols! Mag-aral ka ng subnetting at routing!",
        "Nakaka-frustrate ka! Mali ang configuration mo! Hindi ka marunong mag-troubleshoot! Paki-review nang maayos!",
        "Ay susmaryosep! Networking basic pa lang ay bobo ka na! Tangkang mag-engineer ka pa!",
        "Nakaka-stress ka! Hindi mo alam ang basic networking concepts! Paki-observe naman, di ba?",
    ],
    'netech': [
        "Ano ba 'yan?! NETECH 'to ah, hindi laro! Exam na lang bobo ka pa rin! Paki-review nang seryoso!",
        "Grabe, NETECH basic pa lang ay bobo ka na! Hindi mo alam ang network technology! Mag-aral ka bago mag-exam!",
        "Nakaka-frustrate ka! Exam na lang ay bobo ka pa! Hindi ka talaga nag-effort! Paki-study nang maayos!",
        "Ay susmaryosep! Networking concepts hindi mo alam! Tangkang mag-network engineer ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-review! NETECH bobo ka talaga!",
    ],
    'exam': [
        "Ano ba 'yan?! Exam na lang bobo ka pa! Hindi ka talaga nag-aral! Paki-focus naman, nakaka-observe ka ba?",
        "Grabe, basic concepts lang hindi mo alam! Exam prep mo ay walang kwenta! Mag-aral ka nang maayos!",
        "Nakaka-frustrate ka! Hindi ka nag-effort! Simple lang pero hindi mo pa rin gets! Paki-try ulit nang seryoso!",
        "Ay susmaryosep! Sayang ang oras mo! Exam na lang ay bobo ka pa! Mag-aral ka nang mabuti!",
        "Nakaka-stress ka! Hindi ka marunong mag-memorize! Exam bobo ka talaga!",
    ],
    'coding': [
        "Ano ba 'yan?! Coding 'to ah, hindi pagsusulit ng modules! Hindi mo alam ang basic syntax! Paki-study nang maayos!",
        "Grabe, coding basic pa lang ay bobo ka na! Ang pangit ng logic mo! Mag-aral ka ng programming fundamentals!",
        "Nakaka-frustrate ka! Mali ang syntax mo! Hindi ka marunong mag-debug! Paki-review nang seryoso!",
        "Ay susmaryosep! Basic pa lang, hindi mo pa alam! Tangkang mag-programmer ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-code! Coding bobo ka talaga!",
    ],
    'programming': [
        "Ano ba 'yan?! Programming 'to ah, hindi laro! Ang pangit ng logic mo! Paki-study nang maayos!",
        "Grabe, programming basic pa lang ay bobo ka na! Hindi mo alam ang algorithm! Mag-aral ka nang maayos!",
        "Nakaka-frustrate ka! Mali ang logic mo! Hindi ka marunong mag-program! Paki-try ulit nang seryoso!",
        "Ay susmaryosep! Basic pa lang, hindi mo pa alam! Tangkang mag-software engineer ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-develop! Programming bobo ka talaga!",
    ],
    'math': [
        "Ano ba 'yan?! Math 'to ah, hindi guessing game! Hindi mo alam ang basic computation! Paki-study nang maayos!",
        "Grabe, Math basic pa lang ay bobo ka na! Mali ang calculation mo! Mag-aral ka ng algebra at geometry!",
        "Nakaka-frustrate ka! Hindi ka marunong mag-solve! Simple math lang hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Numbers lang hindi mo alam! Tangkang mag-mathematician ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-compute! Math bobo ka talaga!",
    ],
    'science': [
        "Ano ba 'yan?! Science 'to ah, hindi opinion! Hindi mo alam ang basic concepts! Paki-study nang maayos!",
        "Grabe, Science basic pa lang ay bobo ka na! Mali ang theory mo! Mag-aral ka ng scientific method!",
        "Nakaka-frustrate ka! Hindi ka marunong mag-analyze! Science concepts hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Basic pa lang, hindi mo pa alam! Tangkang mag-scientist ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-experiment! Science bobo ka talaga!",
    ],
    'history': [
        "Ano ba 'yan?! History 'to ah, hindi fiction! Hindi mo alam ang past events! Paki-study nang maayos!",
        "Grabe, History basic pa lang ay bobo ka na! Mali ang facts mo! Mag-aral ka ng important dates!",
        "Nakaka-frustrate ka! Hindi ka marunong mag-memorize! Historical events hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Dates lang hindi mo alam! Tangkang mag-historian ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-remember! History bobo ka talaga!",
    ],
    'english': [
        "Ano ba 'yan?! English 'to ah, hindi Taglish! Hindi mo alam ang basic grammar! Paki-study nang maayos!",
        "Grabe, English basic pa lang ay bobo ka na! Mali ang grammar mo! Mag-aral ka ng vocabulary!",
        "Nakaka-frustrate ka! Hindi ka marunong mag-compose! English concepts hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Simple English hindi mo alam! Tangkang mag-writer ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-speak! English bobo ka talaga!",
    ],
    'tagalog': [
        "Ano ba 'yan?! Tagalog 'to ah, sariling wika natin! Hindi mo alam ang balarila! Paki-study nang maayos!",
        "Grabe, Tagalog basic pa lang ay bobo ka na! Mali ang grammar mo! Mag-aral ka ng vocabulary!",
        "Nakaka-frustrate ka! Hindi ka marunong magsalita! Filipino concepts hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Sariling wika mo hindi mo alam! Anong klaseng Pinoy ka?",
        "Nakaka-stress ka! Hindi ka marunong mag-communicate! Tagalog bobo ka talaga!",
    ],
    'business': [
        "Ano ba 'yan?! Business 'to ah, hindi pagpapalaki ng pera lang! Hindi mo alam ang basic concepts! Paki-study nang maayos!",
        "Grabe, Business basic pa lang ay bobo ka na! Mali ang strategy mo! Mag-aral ka ng economics!",
        "Nakaka-frustrate ka! Hindi ka marunong mag-analyze! Business concepts hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Simple business hindi mo alam! Tangkang mag-entrepreneur ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-manage! Business bobo ka talaga!",
    ],
    'medicine': [
        "Ano ba 'yan?! Medicine 'to ah, hindi laro! Hindi mo alam ang basic anatomy! Paki-study nang maayos!",
        "Grabe, Medicine basic pa lang ay bobo ka na! Mali ang diagnosis mo! Mag-aral ka ng physiology!",
        "Nakaka-frustrate ka! Hindi ka marunong mag-analyze! Medical concepts hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Basic medicine hindi mo alam! Tangkang mag-doctor ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-diagnose! Medicine bobo ka talaga!",
    ],
    'law': [
        "Ano ba 'yan?! Law 'to ah, hindi abogado lang! Hindi mo alam ang basic legal concepts! Paki-study nang maayos!",
        "Grabe, Law basic pa lang ay bobo ka na! Mali ang legal reasoning mo! Mag-aral ka ng constitution!",
        "Nakaka-frustrate ka! Hindi ka marunong mag-analyze! Legal concepts hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Simple law hindi mo alam! Tangkang mag-lawyer ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-argue! Law bobo ka talaga!",
    ],
    'cooking': [
        "Ano ba 'yan?! Cooking 'to ah, hindi pagkain lang! Hindi mo alam ang basic recipes! Paki-study nang maayos!",
        "Grabe, Cooking basic pa lang ay bobo ka na! Mali ang preparation mo! Mag-aral ka ng culinary techniques!",
        "Nakaka-frustrate ka! Hindi ka marunong magluto! Cooking concepts hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Simple cooking hindi mo alam! Tangkang mag-chef ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-prepare! Cooking bobo ka talaga!",
    ],
    'art': [
        "Ano ba 'yan?! Art 'to ah, hindi drawing lang! Hindi mo alam ang basic techniques! Paki-study nang maayos!",
        "Grabe, Art basic pa lang ay bobo ka na! Mali ang design mo! Mag-aral ka ng colors at composition!",
        "Nakaka-frustrate ka! Hindi ka marunong mag-draw! Art concepts hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Simple art hindi mo alam! Tangkang mag-artist ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-create! Art bobo ka talaga!",
    ],
    'music': [
        "Ano ba 'yan?! Music 'to ah, hindi kantahan lang! Hindi mo alam ang basic notes! Paki-study nang maayos!",
        "Grabe, Music basic pa lang ay bobo ka na! Mali ang composition mo! Mag-aral ka ng scales!",
        "Nakaka-frustrate ka! Hindi ka marunong mag-tugtog! Music concepts hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Simple music hindi mo alam! Tangkang mag-musician ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-perform! Music bobo ka talaga!",
    ],
    'sports': [
        "Ano ba 'yan?! Sports 'to ah, hindi laro lang! Hindi mo alam ang basic rules! Paki-study nang maayos!",
        "Grabe, Sports basic pa lang ay bobo ka na! Mali ang tactics mo! Mag-aral ka ng techniques!",
        "Nakaka-frustrate ka! Hindi ka marunong maglaro! Sports concepts hindi mo alam! Paki-review nang seryoso!",
        "Ay susmaryosep! Simple sports hindi mo alam! Tangkang mag-athlete ka pa!",
        "Nakaka-stress ka! Hindi ka marunong mag-compete! Sports bobo ka talaga!",
    ],
    'general': [
        "Ano ba 'yan?! Paki-seryoso naman! Hindi ka nakinig! Paki-focus at paki-study nang maayos!",
        "Grabe, simple lang hindi mo alam! Nakaka-frustrate ka talaga! Mag-aral ka nang mabuti!",
        "Nakaka-stress ka! Hindi ka nag-effort! Paki-try ulit nang seryoso! Mali ang sagot mo!",
        "Ay susmaryosep! Walang kwenta ang sagot mo! Paki-review nang maayos!",
        "Nakaka-irita ka! Hindi ka na natuto! Paki-observe naman, di ba?",
    ],
}

PRAISE_MESSAGES = [
    "Ayan! Marunong ka naman pala eh, pinapainit mo pa ulo ko kanina. Tama 'yan, ganyan ang tamang proseso.",
    "Kita mo? Kapag nag-focus ka, nakukuha mo naman agad. Oh, huwag ka munang mag-celebrate, hindi pa tapos 'to. Next question tayo, bilis!",
    "Galing! Yan 'yung gusto ko, tama 'yan! Pero huwag mag-relax, may pa iba tayong tinatapos. Sige lang!",
    "Tama! Akala ko ba wala ka nang pag-asa? Pero nakita ko na, marunong ka pala kung gusto mo. Pero hindi pa tapos, next!",
    "Okay na 'yan, tama 'tong sagot mo. Pero huwag maging kampante, may pa iba tayong kailangang sagutin. Focus pa rin!",
]

FILLER_WORDS = ('ang', 'ng', 'mga', 'sa', 'si', 'ni', 'kay')

ANTONYMS = {
    'mahalaga': 'walang halaga', 'malaki': 'maliit', 'maliit': 'malaki',
    'bago': 'luma', 'luma': 'bago', 'mataas': 'mababa', 'mababa': 'mataas',
    'marami': 'kaunti', 'kaunti': 'marami', 'tagumpay': 'kabiguan',
    'kabiguan': 'tagumpay', 'tama': 'mali', 'mali': 'tama',
    'madali': 'mahirap', 'mahirap': 'madali', 'mabilis': 'mabagal',
    'mabagal': 'mabilis', 'mainit': 'malamig', 'malamig': 'mainit',
    'malakas': 'mahina', 'mahina': 'malakas', 'mahabang': 'maikling',
    'maikling': 'mahabang', 'lumalaki': 'lumiliit', 'tumataas': 'bumababa',
}


def _false_statement(sentence, term, pool, rng):
    """Turn a true sentence into a believable false one, or None if not clean."""
    # 1. Swap in an antonym when one exists.
    for word in _key_terms(sentence):
        replacement = ANTONYMS.get(word.lower())
        if replacement:
            return _blank_out(sentence, word, replacement)

    # 2. Change a number (clean and easy to understand).
    number = re.search(r'\d+', sentence)
    if number:
        original = number.group(0)
        return sentence[:number.start()] + str(int(original) + 1) + sentence[number.end():]

    # 3. Negate after "ay", or after "ang" when a verb follows.
    for connector in ('ay', 'ang'):
        match = re.search(
            r'\b' + connector + r'\s+([A-Za-zÀ-ÖØ-öø-ÿ]+)', sentence, re.IGNORECASE)
        if match:
            following = match.group(1)
            if connector == 'ay' or following.lower().startswith(VERB_PREFIXES):
                insert_at = match.start(1)
                return sentence[:insert_at] + 'hindi ' + sentence[insert_at:]

    # 4. Negate the chosen word if it is a verb.
    if term.lower().startswith(VERB_PREFIXES):
        return _blank_out(sentence, term, 'hindi ' + term[0].lower() + term[1:])

    return None


def _normalize_answer(value):
    value = (value or '').strip().lower()
    value = re.sub(r'[.,!?;:"“”\'’]', ' ', value)
    value = re.sub(r'\s+', ' ', value).strip()
    words = value.split()
    while words and words[0] in FILLER_WORDS:
        words.pop(0)
    return ' '.join(words)


def evaluate_answer(user_answer, correct_answer, source_text='', topic=''):
    if not user_answer or not correct_answer:
        return False, "Hindi ko makita ang sagot mo."

    user_clean = _normalize_answer(user_answer)
    correct_clean = _normalize_answer(correct_answer)

    if user_clean == correct_clean:
        return True, random.choice(PRAISE_MESSAGES)

    if correct_clean in user_clean or user_clean in correct_clean:
        return True, random.choice(PRAISE_MESSAGES)

    # Get topic-specific insult
    topic_lower = topic.lower() if topic else ''
    insults = TOPIC_INSULTS.get(topic_lower, TOPIC_INSULTS['general'])
    return False, random.choice(insults)


sessions = {}


def _new_session(filename, text, questions, label=None):
    session_id = uuid.uuid4().hex[:12]
    session_data = {
        'filename': filename,
        'text': text,
        'questions': questions,
        'current_index': 0,
        'score': 0,
        'total': len(questions),
        'label': label or filename,
    }
    sessions[session_id] = session_data
    save_session(session_id, session_data)
    return session_id, session_data


@app.route('/')
def index():
    return render_template('index.html')


def _unreadable_message(failed):
    """Explain, in plain Tagalog, why the upload could not be read."""
    if not failed:
        return 'Walang teksto na nabasa sa file mo. Subukan ang ibang file.'

    name = failed[0][0]
    suffix = failed[0][1]
    if suffix == '.pdf':
        head = (f'Hindi mabasa ang "{name}". Ang file ay maaaring scan na larawan '
                'o may garbled text na hindi ma-extract properly.')
        tip = ('Subukan: (1) I-convert sa PDF na may text, (2) I-save bilang DOCX/TXT, '
               '(3) O i-paste na lang ang notes mo sa "I-paste ang notes". '
               'Kung scan ito, mag-OCR muna bago i-upload.')
    elif suffix in ('.doc', '.docx'):
        head = f'Hindi mabasa ang "{name}". Baka luma o sira ang format nito.'
        tip = 'Buksan sa Word at i-save bilang .docx o .txt, tapos i-upload muli.'
    else:
        head = f'Hindi mabasa ang "{name}".'
        tip = 'Siguraduhing may sulat na teksto ang file, hindi lang larawan. Subukan i-paste ang text sa "I-paste ang notes".'
    return f'{head} {tip}'


@app.route('/upload', methods=['POST'])
def upload():
    files = [f for f in request.files.getlist('file') if f and f.filename]
    pasted = (request.form.get('text') or '').strip()

    if not files and not pasted:
        return jsonify({'error': 'Pumili ng file o i-paste ang notes mo.'}), 400

    try:
        num_questions = int(request.form.get('num_questions', 10))
    except (TypeError, ValueError):
        num_questions = 10

    try:
        texts = []
        names = []
        failed = []

        for file in files:
            suffix = os.path.splitext(file.filename)[1].lower()
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                file.save(tmp.name)
                tmp_path = tmp.name
            try:
                extracted = extract_text(tmp_path)
                extracted = clean_text(extracted)  # Clean garbled characters
            finally:
                try:
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    pass

            if not extracted or pdf_reader.text_quality(extracted) < 0.10:
                failed.append((file.filename, suffix))
                continue

            texts.append(f"# {os.path.splitext(file.filename)[0]}\n{extracted}")
            names.append(file.filename)

        if pasted:
            pasted = clean_text(pasted)  # Clean pasted text too
            texts.append(f"# Aking notes\n{pasted}")
            names.append('Aking notes')

        if not texts:
            return jsonify({'error': _unreadable_message(failed)}), 400

        raw_text = "\n\n".join(texts)
        detected_topic = detect_topic_from_text(raw_text)
        questions = generate_questions(raw_text, num_questions)

        # Filter out questions with too many garbled characters
        questions = filter_garbled_questions(questions)

        if not questions:
            return jsonify({'error': 'Nabasa ang file pero masyadong garbled ang text. Subukan ang ibang file o i-paste ang notes.'}), 400

        display_name = names[0] + (f" +{len(names) - 1}" if len(names) > 1 else '')
        label = ', '.join(names[:3]) + ('…' if len(names) > 3 else '')

        session_id, session_data = _new_session(
            display_name, clean_text(raw_text), questions, label=label
        )
        session_data['detected_topic'] = detected_topic

        return jsonify({
            'session_id': session_id,
            'filename': display_name,
            'questions': questions,
            'total': len(questions),
            'text_length': len(session_data['text']),
            'skipped': [name for name, _suffix in failed],
        })

    except Exception as exc:
        return jsonify({'error': f'Error sa pag-upload: {str(exc)}'}), 500


@app.route('/answer', methods=['POST'])
def answer():
    data = request.get_json(silent=True) or {}
    session_id = data.get('session_id')
    user_answer = str(data.get('answer', '')).strip()

    # Try memory first, then database
    session = sessions.get(session_id) or load_session(session_id)
    if not session:
        return jsonify({'error': 'Invalid session'}), 400

    if not user_answer:
        return jsonify({'error': 'Sagutan muna ang tanong.'}), 400

    idx = session['current_index']
    if idx >= session['total']:
        return jsonify({'error': 'Session already complete'}), 400

    current_q = session['questions'][idx]
    correct_answer = current_q.get('answer', '')
    question_type = current_q.get('type', 'short_answer')
    topic = current_q.get('topic', '')
    detected_topic = session.get('detected_topic', 'general')

    # Use question's own topic first, fall back to detected topic
    insult_topic = topic if topic else detected_topic
    is_correct, message = evaluate_answer(user_answer, correct_answer, session['text'], insult_topic)

    if is_correct:
        session['score'] += 1

    session['current_index'] += 1
    has_next = session['current_index'] < session['total']

    # Save answer to database
    save_answer(session_id, idx, current_q['question'], user_answer, correct_answer,
                is_correct, message, question_type, topic)
    # Update session in database
    save_session(session_id, session)
    # Keep in memory for quick access
    sessions[session_id] = session

    # Add emotional markers to explanation if wrong
    explanation = current_q.get('explanation', '')
    if not is_correct:
        explanation = add_emotional_markers(explanation, is_correct)

    result = {
        'correct': is_correct,
        'message': message,
        'correct_answer': correct_answer,
        'explanation': explanation,
        'topic': topic,
        'score': session['score'],
        'total': session['total'],
        'has_next': has_next,
    }

    if not has_next:
        result['final'] = True
        result['feedback'] = get_final_feedback(session['score'], session['total'])

    return jsonify(result)


@app.route('/retry', methods=['POST'])
def retry():
    """Create a new short session from the questions the student got wrong."""
    data = request.get_json(silent=True) or {}
    session = sessions.get(data.get('session_id')) or load_session(data.get('session_id'))
    if not session:
        return jsonify({'error': 'Invalid session'}), 400

    indices = data.get('indices') or []
    picked = []
    for value in indices:
        try:
            index = int(value)
        except (TypeError, ValueError):
            continue
        if 0 <= index < len(session['questions']):
            picked.append(session['questions'][index])

    if not picked:
        return jsonify({'error': 'Walang tanong na napili.'}), 400

    random.shuffle(picked)
    label = f"Smart review: {session.get('label') or session['filename']}"
    new_id, _session = _new_session(
        f"Smart review – {session['filename']}", session['text'], picked, label=label
    )

    return jsonify({
        'session_id': new_id,
        'filename': f"Smart review – {session['filename']}",
        'questions': picked,
        'total': len(picked),
    })


def get_final_feedback(score, total):
    pct = (score / total) * 100 if total > 0 else 0
    if pct >= 80:
        return "Magaling! Malinaw na kabisado mo ang notes mo."
    elif pct >= 50:
        return "Pwede pa! Konting review pa at tataas ang score mo."
    else:
        return "Kailangan mo pang mag-aral. Basahin muli ang notes at ulitin natin."


def _compute_streak(day_strings):
    """Number of consecutive study days ending today (or yesterday)."""
    days = set(day_strings)
    if not days:
        return 0
    cursor = date.today()
    if cursor.isoformat() not in days:
        cursor = cursor - timedelta(days=1)
        if cursor.isoformat() not in days:
            return 0
    streak = 0
    while cursor.isoformat() in days:
        streak += 1
        cursor = cursor - timedelta(days=1)
    return streak


@app.route('/progress')
def progress():
    """Aggregate study stats for the home and progress screens."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row

        overall = conn.execute('''
            SELECT COUNT(*) AS answered,
                   COALESCE(SUM(is_correct), 0) AS correct
            FROM answers
        ''').fetchone()

        today = conn.execute('''
            SELECT COUNT(*) AS answered, COALESCE(SUM(is_correct), 0) AS correct
            FROM answers
            WHERE date(answered_at, 'localtime') = date('now', 'localtime')
        ''').fetchone()

        by_type = conn.execute('''
            SELECT question_type,
                   COUNT(*) AS answered,
                   COALESCE(SUM(is_correct), 0) AS correct
            FROM answers
            GROUP BY question_type
            ORDER BY answered DESC
        ''').fetchall()

        by_topic = conn.execute('''
            SELECT topic, COUNT(*) AS answered, COALESCE(SUM(is_correct), 0) AS correct
            FROM answers
            WHERE topic IS NOT NULL AND topic != ''
            GROUP BY topic
            HAVING answered >= 1
            ORDER BY (CAST(correct AS FLOAT) / answered) ASC, answered DESC
            LIMIT 5
        ''').fetchall()

        day_rows = conn.execute('''
            SELECT DISTINCT date(answered_at, 'localtime') AS day FROM answers ORDER BY day DESC
        ''').fetchall()

        recent = conn.execute('''
            SELECT session_id, filename, score, total, created_at
            FROM sessions
            ORDER BY created_at DESC, rowid DESC
            LIMIT 8
        ''').fetchall()

        sessions_count = conn.execute('SELECT COUNT(*) AS c FROM sessions').fetchone()['c']

    answered = overall['answered'] or 0
    correct = overall['correct'] or 0

    def percent(correct_part, total_part):
        return round(correct_part / total_part * 100) if total_part else 0

    return jsonify({
        'sessions': sessions_count,
        'answered': answered,
        'correct': correct,
        'accuracy': percent(correct, answered),
        'today': {
            'answered': today['answered'] or 0,
            'correct': today['correct'] or 0,
            'accuracy': percent(today['correct'] or 0, today['answered'] or 0),
        },
        'streak': _compute_streak([row['day'] for row in day_rows]),
        'by_type': [
            {
                'type': row['question_type'],
                'answered': row['answered'],
                'correct': row['correct'] or 0,
                'accuracy': percent(row['correct'] or 0, row['answered']),
            }
            for row in by_type
        ],
        'weak_topics': [
            {
                'topic': row['topic'],
                'answered': row['answered'],
                'correct': row['correct'] or 0,
                'accuracy': percent(row['correct'] or 0, row['answered']),
            }
            for row in by_topic
        ],
        'recent': [
            {
                'session_id': row['session_id'],
                'filename': row['filename'],
                'score': row['score'],
                'total': row['total'],
                'created_at': row['created_at'],
            }
            for row in recent
        ],
    })


@app.route('/speak', methods=['POST'])
def speak():
    data = request.get_json(silent=True) or {}
    text = data.get('text', '')
    return jsonify({'message': f"Ibinigay sa text-to-speech: {text}", 'text': text})


if __name__ == '__main__':
    # Use environment variables for Render
    port = int(os.environ.get('PORT', 5000))
    host = os.environ.get('HOST', '127.0.0.1')
    debug = os.environ.get('DEBUG', 'False').lower() == 'true'
    app.run(host=host, port=port, debug=debug)
