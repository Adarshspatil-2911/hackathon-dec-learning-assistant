import base64
import json
import mimetypes
import os
import re
import secrets
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlparse
from urllib.request import Request, urlopen

import mysql.connector
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, session, send_from_directory, stream_with_context
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
UPLOAD_DIR = ROOT / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
MAX_UPLOAD = int(os.getenv("MAX_UPLOAD_MB", "10")) * 1024 * 1024
ALLOWED = {"png", "jpg", "jpeg", "webp", "gif", "pdf", "txt", "md", "csv"}
LANGUAGES = {"English", "Hindi", "Kannada", "German", "French", "Chinese"}

app = Flask(__name__)
secret = os.getenv("FLASK_SECRET_KEY")
app.secret_key = secret or secrets.token_urlsafe(48)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "false").lower() == "true",
                  PERMANENT_SESSION_LIFETIME=timedelta(days=14), MAX_CONTENT_LENGTH=MAX_UPLOAD)

def db():
    raw = os.getenv("DATABASE_URL", "")
    if not raw:
        raise RuntimeError("Database is not configured. Set DATABASE_URL in .env.")
    u = urlparse(raw)
    return mysql.connector.connect(host=u.hostname or "localhost", port=u.port or 3306,
        user=unquote(u.username or ""), password=unquote(u.password or ""), database=u.path.lstrip("/"), charset="utf8mb4")

def query(sql, params=(), fetch=False):
    conn = db()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, params)
        result = cur.fetchall() if fetch else cur.lastrowid
        conn.commit()
        cur.close()
        return result
    finally:
        conn.close()

def init_db():
    statements = [
      "CREATE TABLE IF NOT EXISTS users (id BIGINT AUTO_INCREMENT PRIMARY KEY, email VARCHAR(254) NOT NULL UNIQUE, password_hash VARCHAR(255) NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4",
      "CREATE TABLE IF NOT EXISTS conversations (id CHAR(36) PRIMARY KEY, user_id BIGINT NOT NULL, title VARCHAR(180) NOT NULL DEFAULT 'New chat', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP, INDEX(user_id, updated_at), FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4",
      "CREATE TABLE IF NOT EXISTS messages (id BIGINT AUTO_INCREMENT PRIMARY KEY, conversation_id CHAR(36) NOT NULL, role ENUM('user','assistant') NOT NULL, content MEDIUMTEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, INDEX(conversation_id, id), FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4",
      "CREATE TABLE IF NOT EXISTS uploads (id CHAR(36) PRIMARY KEY, user_id BIGINT NOT NULL, conversation_id CHAR(36) NULL, original_name VARCHAR(255) NOT NULL, stored_name VARCHAR(255) NOT NULL, mime_type VARCHAR(127) NOT NULL, size_bytes BIGINT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, INDEX(user_id, created_at), FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE, FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE SET NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
    ]
    conn = db()
    try:
        cur = conn.cursor()
        for sql in statements: cur.execute(sql)
        conn.commit()
        cur.close()
    finally: conn.close()

def user_id(): return session.get("user_id")
def auth_required(fn):
    from functools import wraps
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not user_id(): return jsonify(error="Please sign in to continue."), 401
        return fn(*args, **kwargs)
    return wrapped

def owned_conversation(cid):
    rows = query("SELECT id,title FROM conversations WHERE id=%s AND user_id=%s", (cid,user_id()), True)
    return rows[0] if rows else None

@app.get("/api/health")
def health():
    state = {"app":"ok", "database":"not_checked", "ai_configured":bool(os.getenv("GEMINI_API_KEY")), "secret_configured":bool(os.getenv("FLASK_SECRET_KEY"))}
    try:
        conn=db(); conn.ping(); conn.close(); state["database"]="connected"
    except Exception: state["database"]="not_configured" if not os.getenv("DATABASE_URL") else "unavailable"
    return jsonify(state)

@app.post("/api/auth/register")
def register():
    data=request.get_json(silent=True) or {}; email=str(data.get("email","")).strip().lower(); password=data.get("password","")
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",email): return jsonify(error="Enter a valid email address."),400
    if not isinstance(password,str) or len(password)<10: return jsonify(error="Use a password with at least 10 characters."),400
    try:
        uid=query("INSERT INTO users (email,password_hash) VALUES (%s,%s)",(email,generate_password_hash(password,method="scrypt")))
    except mysql.connector.IntegrityError: return jsonify(error="An account with that email already exists."),409
    session.clear(); session["user_id"]=uid; session.permanent=True
    return jsonify(user={"id":uid,"email":email}),201

@app.post("/api/auth/login")
def login():
    data=request.get_json(silent=True) or {}; email=str(data.get("email","")).strip().lower()
    rows=query("SELECT id,email,password_hash FROM users WHERE email=%s",(email,),True)
    if not rows or not check_password_hash(rows[0]["password_hash"],str(data.get("password",""))): return jsonify(error="Email or password is incorrect."),401
    session.clear(); session["user_id"]=rows[0]["id"]; session.permanent=True
    return jsonify(user={"id":rows[0]["id"],"email":rows[0]["email"]})

@app.post("/api/auth/logout")
def logout(): session.clear(); return jsonify(ok=True)

@app.get("/api/auth/me")
def me():
    if not user_id(): return jsonify(user=None)
    rows=query("SELECT id,email FROM users WHERE id=%s",(user_id(),),True)
    return jsonify(user=rows[0] if rows else None)

@app.get("/api/conversations")
@auth_required
def conversations():
    return jsonify(conversations=query("SELECT c.id,c.title,c.updated_at,COUNT(m.id) AS message_count FROM conversations c LEFT JOIN messages m ON m.conversation_id=c.id WHERE c.user_id=%s GROUP BY c.id ORDER BY c.updated_at DESC",(user_id(),),True))

@app.post("/api/conversations")
@auth_required
def new_conversation():
    cid=str(uuid.uuid4()); query("INSERT INTO conversations(id,user_id,title) VALUES(%s,%s,'New chat')",(cid,user_id()))
    return jsonify(id=cid,title="New chat",messages=[]),201

@app.get("/api/conversations/<cid>")
@auth_required
def conversation(cid):
    item=owned_conversation(cid)
    if not item: return jsonify(error="Conversation not found."),404
    item["messages"]=query("SELECT id,role,content,created_at FROM messages WHERE conversation_id=%s ORDER BY id",(cid,),True)
    return jsonify(item)

def gemini_stream(history, prompt, image_parts, language):
    key=os.getenv("GEMINI_API_KEY")
    if not key: raise RuntimeError("Gemini is not configured. Add GEMINI_API_KEY to .env and restart the server.")
    fast_model=os.getenv("GEMINI_MODEL","gemini-flash-lite-latest")
    reasoning_model=os.getenv("GEMINI_REASONING_MODEL","gemini-flash-latest")
    advanced=bool(re.search(r"\\|\b(prove|derive|integrat\w*|differentiat\w*|eigen\w*|proof|olympiad|multivariable|differential equation|induction)\b",prompt,re.I)) or len(prompt)>240
    model=reasoning_model if advanced else fast_model
    system=("You are a patient personal tutor. Teach clearly and supportively without flattery or canned banter. "+
      "Explain reasoning step by step, especially for mathematics. Adapt depth to the student's apparent level. Keep straightforward answers brief; show all useful steps for harder problems. "+
      "Answer the question directly and stop when it is answered. Do not add generic engagement questions, invitations to continue, or remarks about why the student asked. "+
      f"Reply in {language}. Be accurate, distinguish uncertainty, and format math with standard LaTeX delimiters. Use image content as the student's question when provided.")
    contents=[]
    for m in history[-10:]: contents.append({"role":"user" if m["role"]=="user" else "model","parts":[{"text":m["content"]}]})
    parts=[{"text":prompt}]+image_parts
    contents.append({"role":"user","parts":parts})
    payload={"systemInstruction":{"parts":[{"text":system}]},"contents":contents,"generationConfig":{"temperature":0.45,"maxOutputTokens":2048}}
    def stream_from(model_name,timeout):
        req=Request(f"https://generativelanguage.googleapis.com/v1beta/models/{quote(model_name,safe='')}:streamGenerateContent?alt=sse",data=json.dumps(payload).encode(),headers={"Content-Type":"application/json","x-goog-api-key":key},method="POST")
        with urlopen(req,timeout=timeout) as response:
            for raw_line in response:
                line=raw_line.decode("utf-8",errors="replace").strip()
                if not line.startswith("data:"): continue
                data=line[5:].strip()
                if not data or data=="[DONE]": continue
                try: chunk=json.loads(data)
                except json.JSONDecodeError: continue
                parts=(chunk.get("candidates") or [{}])[0].get("content",{}).get("parts",[])
                for part in parts:
                    if part.get("text"): yield part["text"]
    try:
        if model==fast_model:
            yield from stream_from(fast_model,60)
            return
        reasoning_stream=stream_from(model,8)
        try:
            first=next(reasoning_stream)
        except (HTTPError,URLError,TimeoutError,StopIteration):
            yield from stream_from(fast_model,60)
            return
        yield first
        yield from reasoning_stream
    except HTTPError as e:
        raise RuntimeError(f"Gemini request failed ({e.code}). Check the key, model, and API quota.") from None
    except (URLError,TimeoutError): raise RuntimeError("Could not reach Gemini. Check the server's internet connection and try again.") from None

@app.post("/api/conversations/<cid>/messages")
@auth_required
def send_message(cid):
    if not owned_conversation(cid): return jsonify(error="Conversation not found."),404
    data=request.get_json(silent=True) or {}; text=str(data.get("content","")).strip(); lang=str(data.get("language","English"))
    if lang not in LANGUAGES: lang="English"
    attachment_ids=data.get("attachments",[])
    if not isinstance(attachment_ids,list): attachment_ids=[]
    if not text and not attachment_ids: return jsonify(error="Write a question or attach a file."),400
    files=[]; image_parts=[]
    if attachment_ids:
        placeholders=",".join(["%s"]*len(attachment_ids))
        files=query(f"SELECT * FROM uploads WHERE user_id=%s AND conversation_id=%s AND id IN ({placeholders})",(user_id(),cid,*attachment_ids),True)
        if len(files)!=len(set(attachment_ids)): return jsonify(error="One or more attached files were not found."),400
        for f in files:
            path=UPLOAD_DIR/f["stored_name"]
            if f["mime_type"].startswith("image/"):
                image_parts.append({"inlineData":{"mimeType":f["mime_type"],"data":base64.b64encode(path.read_bytes()).decode()}})
            elif f["mime_type"]=="text/plain" or f["original_name"].lower().endswith((".md",".csv")):
                if path.stat().st_size<MAX_UPLOAD: text += f"\n\nAttached file {f['original_name']}:\n"+path.read_text(errors="replace")[:12000]
            elif f["mime_type"]=="application/pdf":
                image_parts.append({"inlineData":{"mimeType":"application/pdf","data":base64.b64encode(path.read_bytes()).decode()}})
    if not text: text="Please explain the question in the attached file or image."
    old=query("SELECT role,content FROM messages WHERE conversation_id=%s ORDER BY id",(cid,),True)
    def event_stream():
        answer_parts=[]
        try:
            for chunk in gemini_stream(old,text,image_parts,lang):
                answer_parts.append(chunk)
                yield "data: "+json.dumps({"text":chunk},ensure_ascii=False)+"\n\n"
            answer="".join(answer_parts).strip()
            if not answer: raise RuntimeError("Gemini returned an empty response. Try rephrasing the question.")
            query("INSERT INTO messages(conversation_id,role,content) VALUES(%s,'user',%s)",(cid,text))
            query("INSERT INTO messages(conversation_id,role,content) VALUES(%s,'assistant',%s)",(cid,answer))
            if not old:
                title=(text[:70].rsplit(" ",1)[0] if len(text)>70 else text) or "Image question"
                query("UPDATE conversations SET title=%s WHERE id=%s",(title,cid))
            yield "event: done\ndata: {}\n\n"
        except RuntimeError as e:
            yield "event: error\ndata: "+json.dumps({"error":str(e)},ensure_ascii=False)+"\n\n"
    return Response(stream_with_context(event_stream()),mimetype="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

@app.get("/api/uploads")
@auth_required
def list_uploads():
    return jsonify(files=query("SELECT id,conversation_id,original_name,mime_type,size_bytes,created_at FROM uploads WHERE user_id=%s ORDER BY created_at DESC",(user_id(),),True))

@app.post("/api/uploads")
@auth_required
def upload():
    f=request.files.get("file"); cid=request.form.get("conversation_id") or None
    if not f or not f.filename: return jsonify(error="Choose a file to upload."),400
    if cid and not owned_conversation(cid): return jsonify(error="Conversation not found."),404
    original=secure_filename(f.filename)
    if not original or "." not in original or original.rsplit(".",1)[1].lower() not in ALLOWED: return jsonify(error="Use an image, PDF, text, Markdown or CSV file."),400
    mime=f.mimetype or mimetypes.guess_type(original)[0] or "application/octet-stream"
    if not (mime.startswith("image/") or mime in {"application/pdf","text/plain","text/csv","text/markdown","application/vnd.ms-excel"}): return jsonify(error="That file type is not supported."),400
    file_id=str(uuid.uuid4()); stored=file_id+"."+original.rsplit(".",1)[1].lower(); path=UPLOAD_DIR/stored
    f.save(path); size=path.stat().st_size
    if size>MAX_UPLOAD: path.unlink(missing_ok=True); return jsonify(error=f"File is too large. Maximum size is {MAX_UPLOAD//(1024*1024)} MB."),413
    query("INSERT INTO uploads(id,user_id,conversation_id,original_name,stored_name,mime_type,size_bytes) VALUES(%s,%s,%s,%s,%s,%s,%s)",(file_id,user_id(),cid,original,stored,mime,size))
    return jsonify(id=file_id,original_name=original,mime_type=mime,size_bytes=size),201

@app.get("/api/uploads/<file_id>/content")
@auth_required
def upload_content(file_id):
    rows=query("SELECT stored_name FROM uploads WHERE id=%s AND user_id=%s",(file_id,user_id()),True)
    if not rows: return jsonify(error="File not found."),404
    return send_from_directory(UPLOAD_DIR,rows[0]["stored_name"],as_attachment=False)

@app.post("/api/uploads/<file_id>/attach")
@auth_required
def attach_upload(file_id):
    data=request.get_json(silent=True) or {}; cid=data.get("conversation_id")
    if not cid or not owned_conversation(cid): return jsonify(error="Conversation not found."),404
    rows=query("SELECT id FROM uploads WHERE id=%s AND user_id=%s",(file_id,user_id()),True)
    if not rows: return jsonify(error="File not found."),404
    query("UPDATE uploads SET conversation_id=%s WHERE id=%s",(cid,file_id))
    return jsonify(ok=True)

@app.errorhandler(413)
def too_large(_): return jsonify(error=f"File is too large. Maximum size is {MAX_UPLOAD//(1024*1024)} MB."),413

if __name__ == "__main__":
    try: init_db(); print("MySQL tables are ready.")
    except Exception as e: print(f"Database setup pending: {e}")
    app.run(host="127.0.0.1",port=5000,debug=os.getenv("FLASK_DEBUG","false").lower()=="true")

