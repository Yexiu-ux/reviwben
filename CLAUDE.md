# Reviwben AI Reviewer - Tagalog

AI-powered Tagalog study reviewer web app inspired by the Reviwben app. Upload study
materials (PDF, DOCX, TXT, MD), answer generated questions, and get an AI-tutor style
explanation for every answer. Includes a 3D tutor mascot, speech recognition, and
text-to-speech.

## Project Structure

```
3rd automation/
├── app.py                 # Flask backend + SQLite storage + question generator
├── templates/index.html   # App shell (Home / Review / Results / Progress) + Three.js mascot
├── requirements.txt       # Python dependencies
├── educato.db             # SQLite database (sessions, answers)
├── generate_character.py  # Blender script for 3D model (not used in web)
├── test_app.py            # Test suite (python test_app.py)
├── test_upload.txt        # Sample test file
└── .claude/settings.local.json
```

## Features

- **App-like UI**: phone-style shell with bottom navigation, warm cream/gold Reviwben palette
- **File upload**: PDF, DOCX, TXT, MD (multiple files allowed, 25 MB limit)
- **Text extraction**: PyPDF2 / python-docx with regex fallback
- **Question generation**: 4 types — cloze, multiple choice, true/false, short answer
- **AI tutor**: short explanation for every answer, plus a hint button per question
- **3D mascot**: Three.js tutor with expressions (happy/angry/thinking/listening/neutral)
- **Speech recognition**: Web Speech API (Tagalog/fil-PH)
- **Text-to-speech**: Web Speech Synthesis (Tagalog/fil-PH), with mute toggle
- **Progress tracking**: accuracy, daily goal, streak, per-type accuracy, weak topics
- **Smart review**: retry only the questions answered incorrectly
- **Persistence**: sessions and answers saved in SQLite (`educato.db`)

## Setup

```bash
pip install -r requirements.txt
python app.py
# Open http://localhost:5000
```

## API Endpoints

- `GET /` – Main app
- `POST /upload` – Upload one or more files (`file`, `num_questions`), returns questions
- `POST /answer` – Submit an answer (session-driven index), returns score + explanation
- `POST /retry` – Create a new session from selected question indices (smart review)
- `GET /progress` – Aggregate stats: accuracy, streak, per-type, weak topics, recent sessions
- `POST /speak` – TTS endpoint (stub; the browser does the real speaking)

## Question shape

```json
{
  "type": "multiple_choice",
  "question": "Piliin ang tamang sagot: \"...\"",
  "answer": "Pilipinas",
  "options": ["Pilipinas", "Maynila", "Asya", "wika"],
  "source": "...",
  "topic": "Kultura",
  "hint": "Paksa: Kultura. ...",
  "explanation": "Ayon sa teksto: \"...\""
}
```

## Notes / Known Issues

1. Sessions are cached in memory and mirrored to SQLite; a server restart keeps them
   in the database, but the frontend keeps quiz progress only for the current page load.
2. `generate_character.py` is for Blender, not used in the web app.
3. PyPDF2/python-docx are optional; extraction falls back to regex without them.
4. The Three.js mascot loads from a CDN; if it fails, an emoji avatar is shown instead.
5. The 3D tutor uses WebGL and the app needs internet only for the Three.js/Google Fonts CDN.

## Future Improvements

- True spaced-repetition scheduling
- Resume a session from the database (not just the current page)
- Better PDF extraction with pdfplumber
- User accounts & cross-device sync
