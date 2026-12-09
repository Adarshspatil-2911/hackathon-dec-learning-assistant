# Hackathon Dec — AI Personal Learning Assistant

A small, account-based tutoring chat built with React, Flask, MySQL and Gemini. It keeps the interface focused on chat, conversation history and uploaded files. Gemini is called only by the Flask server; the app does not include a sample or fallback AI response.

## Requirements

- Python 3.10 or newer
- Node.js 20.19+ or 22.12+
- MySQL 8.0+
- A Gemini API key from [Google AI Studio](https://aistudio.google.com/)

## Configure MySQL

Create a database and a local application user. One option is to run the statements in `schema.sql` from a MySQL administrator account. Change the example password before using it. The Flask app creates its tables at startup.

If you already have a database user, create an empty database named `learnai` and put that user's connection URL into `.env` instead.

## Configure secrets

Copy `.env.example` to `.env`, then set:

- `FLASK_SECRET_KEY`: a long, random value. Generate one with `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
- `DATABASE_URL`: `mysql://learnai_user:your-password@127.0.0.1:3306/learnai`. URL-encode special characters in the password.
- `GEMINI_API_KEY`: your key from Google AI Studio. Keep it in `.env`; never put it in React code or commit it.
- `GEMINI_MODEL`: defaults to Google's faster `gemini-flash-lite-latest` alias for everyday questions.
- `GEMINI_REASONING_MODEL`: defaults to `gemini-flash-latest` for prompts that appear to need deeper mathematical reasoning; the backend falls back to the fast model if the reasoning model is temporarily overloaded.

For a public HTTPS deployment set `COOKIE_SECURE=true`. It remains `false` for local HTTP development.
If `FLASK_SECRET_KEY` is omitted, the server makes a temporary random key for that process; sessions will be signed out when it restarts. Set the environment value for stable sessions.

## Run locally (PowerShell)

From the project folder, start a terminal for Flask:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env with your actual database password, Flask secret, and Gemini key.
python backend\app.py
```

In another terminal:

```powershell
npm install
npm run dev
```

Open the local URL Vite prints (usually `http://localhost:5173`). Vite forwards `/api` requests to Flask on `127.0.0.1:5000`. The app can start while MySQL setup is pending, but account creation, sign-in and saved data need a working database. AI answers need a valid Gemini key, network access and available API quota.

## Production notes

Build the frontend with `npm run build`. Deploy Flask behind an HTTPS reverse proxy, set `COOKIE_SECURE=true`, disable Flask debug mode, use a dedicated MySQL user, restrict network access to the database, and back up both MySQL and the `uploads/` directory. This starter uses cookie sessions; add CSRF protection and rate limiting before exposing auth endpoints to the public internet.

## Features

- Registration and sign-in with Werkzeug scrypt password hashes and HTTP-only, SameSite session cookies
- MySQL persistence for accounts, conversations, messages and upload metadata
- User-scoped image, PDF, text, Markdown and CSV uploads (10 MB default maximum)
- Gemini tutoring prompts for clear stepwise explanations and English, Hindi, Kannada, German, French and Chinese responses
- Image and PDF question input; text files are included in the prompt
- Responsive charcoal interface with history and uploaded-file views

No API keys or production secrets are included in the repository.

