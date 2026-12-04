# 🧠 SaveIt – Your Digital Memory Box

SaveIt is a minimal, privacy-friendly bookmarking tool that helps you save and organize web content — articles, videos, highlights, notes, and more — all in one place. Capture directly from your browser using the extension, and manage your saved items from a beautiful, modern web dashboard.

---

## Architecture Overview

```
┌─────────────┐     ┌─────────────┐     ┌──────────────────┐
│  Browser    │────▶│   Backend   │────▶│  ML Enrichment   │
│  Extension  │     │   (Flask)   │     │  (Celery + NLP)  │
└─────────────┘     └─────────────┘     └──────────────────┘
                           │                      │
                           ▼                      ▼
                    ┌─────────────┐     ┌──────────────────┐
                    │  MongoDB    │     │  Extractive /    │
                    │  (links)    │     │  LLM Summarizer  │
                    └─────────────┘     └──────────────────┘
                           │
                           ▼
                    ┌─────────────┐
                    │  Frontend   │
                    │  (React)    │
                    └─────────────┘
```

---

## Features

### Core
- **Save from browser** — Full page, selected text, or manual notes
- **AI Summarization** — 2-3 sentence summaries via Gemini (optional) or local extractive fallback
- **Smart Tagging** — Automatic keyword extraction + domain tags
- **Collections** — Organize with folders/collections
- **Favorites** — Star important items
- **Search & Filter** — Full-text search, tag filtering, sort by date

### Privacy-First
- Works fully offline with local extractive summarizer (no API keys required)
- LLM enrichment only when explicitly configured (`GEMINI_API_KEY`)
- No telemetry, no third-party analytics

---

## Tech Stack

| Layer | Technology |
|-------|------------|
| **Frontend** | React 19, Vite, Tailwind CSS 4, TanStack Query, React Router 7 |
| **Extension** | React 18, Manifest V3, Chrome APIs |
| **Backend** | Flask, PyMongo, Celery + Redis |
| **Database** | MongoDB (Atlas or local) |
| **ML/NLP** | Custom TextRank+MMR (zero-dep), google-genai (optional) |
| **Auth** | Google OAuth 2.0 + JWT |
| **Content Extraction** | trafilatura, yt-dlp, BeautifulSoup4 |

---

## Quick Start

### Prerequisites
- Python 3.11+
- Node 20+
- MongoDB (local or Atlas)
- Redis (for Celery)

### Backend
```bash
cd backend
cp .env.example .env   # Configure MONGO_URI, CELERY_BROKER_URL, GEMINI_API_KEY (optional)
pip install -r requirements.txt
python app.py          # Runs on http://localhost:5000
# In another terminal:
celery -A celery_worker worker -Q saveit_links -l info
```

### Frontend
```bash
cd frontend
npm install
npm run dev            # Runs on http://localhost:5173
```

### Extension
```bash
cd saveit-extension
npm install
npm run build          # Outputs to dist/
# Load dist/ as unpacked extension in chrome://extensions
```

---

## ML/NLP Pipeline

See [ADR-001: ML/NLP Pipeline for Content Enrichment](docs/adr-001-ml-nlp-pipeline.md) for full architectural decision record.

### Summary
| Mode | Method | Quality | Dependencies |
|------|--------|---------|--------------|
| **Default** | Extractive (TextRank + MMR) | ROUGE-1: 0.31 | None (pure Python) |
| **Optional** | Gemini 2.0 Flash (LLM) | Abstractive, higher quality | `GEMINI_API_KEY` |

### Run Evaluation
```bash
cd backend
python evaluation/run_eval.py      # ROUGE scores vs human references
python evaluation/run_tag_eval.py  # Tag extraction Jaccard/Precision/Recall
```

### Current Baseline (Extractive)
```
ROUGE-1: 0.306   ROUGE-2: 0.099   ROUGE-L: 0.225
Tag Jaccard: 0.107
```

---

## Project Structure

```
save-it-all/
├── backend/
│   ├── app.py                 # Flask entry point
│   ├── celery_worker.py       # Celery config
│   ├── config.py              # Environment config
│   ├── nlp.py                 # Core NLP (TextRank, MMR, keywords)
│   ├── models/schema.py       # MongoDB document schemas
│   ├── api/                   # REST endpoints
│   ├── tasks/
│   │   ├── link_tasks.py      # Celery enrichment pipeline
│   │   ├── summarization.py   # LLM + fallback summarizer
│   │   └── content_extract.py # Web/video content extraction
│   ├── evaluation/            # ROUGE baselines + test samples
│   └── tests/                 # Unit tests (25 passing)
├── frontend/                  # React dashboard
│   ├── src/
│   │   ├── pages/             # Home, Detail, Profile
│   │   ├── components/        # Cards, Forms, UI primitives
│   │   ├── hooks/             # React Query hooks
│   │   └── contexts/          # Auth context
│   └── ...
├── saveit-extension/          # Chrome extension (Manifest V3)
│   ├── src/pages/             # Initial, Login, Success, Error, Warning
│   ├── public/                # content.js, background.js
│   └── ...
└── docs/
    └── adr-001-ml-nlp-pipeline.md
```

---

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/save` | Save link/note from extension |
| `GET` | `/api/links` | List links (query: `tags`, `search`) |
| `GET` | `/api/links/:id` | Get single link |
| `PATCH` | `/api/links/:id` | Update title, url, tags, note, favorite |
| `DELETE` | `/api/links/:id` | Delete link |
| `POST` | `/api/analyze/:id` | Trigger AI enrichment |
| `POST` | `/api/summarise/:id` | Alias for analyze |
| `POST` | `/api/save-note` | Create note |
| `PATCH` | `/api/fav/:id` | Toggle favorite |
| `PATCH` | `/api/link/:id/assign-folder` | Assign to collection |

---

## Environment Variables

### Backend (`.env`)
```bash
# MongoDB
MONGO_URI=mongodb://localhost:27017/db
# or Atlas: mongodb+srv://user:pass@cluster.mongodb.net/db

# Celery / Redis
CELERY_BROKER_URL=redis://localhost:6379/0
CELERY_RESULT_BACKEND=redis://localhost:6379/0

# Google OAuth
GOOGLE_CLIENT_ID=xxx
GOOGLE_CLIENT_SECRET=xxx
GOOGLE_REDIRECT_URI=http://localhost:5000/api/auth/google/callback

# JWT
JWT_SECRET_KEY=change-in-production

# Optional: LLM Summarization
GEMINI_API_KEY=xxx
GEMINI_MODEL=gemini-2.0-flash

# Frontend URL for CORS
FRONTEND_URL=http://localhost:5173
```

---

## Testing

```bash
# Backend unit tests
cd backend && python -m pytest tests/ -v

# Lint
cd frontend && npm run lint
cd saveit-extension && npm run lint
```

---

## License

MIT