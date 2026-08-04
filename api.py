"""
api.py — Flask REST backend for the Meeting Intelligence frontend.
Place this file in your project root (same level as main.py).

Run:  python api.py
"""

from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from collections import defaultdict, deque
import threading
import time
import uuid
import os
import traceback
from dotenv import load_dotenv

load_dotenv()
from core import auth

app = Flask(__name__, static_folder="frontend", static_url_path="")
CORS(app)

# ── MongoDB-backed job store ───────────────────────────────────────────────
jobs: dict = {}
rag_chains: dict = {}
job_lock = threading.Lock()
jobs_coll = auth._get_db()["jobs"]

try:
    jobs_coll.create_index("job_id", unique=True)
except Exception:
    pass


def _load_jobs() -> dict:
    loaded = {}
    for doc in jobs_coll.find({}):
        loaded[doc["job_id"]] = {
            "job_id": doc["job_id"],
            "status": doc.get("status"),
            "step": doc.get("step"),
            "result": doc.get("result"),
            "error": doc.get("error"),
            "owner": doc.get("owner"),
        }
    return loaded


def _save_job(job: dict) -> None:
    jobs_coll.update_one({"job_id": job["job_id"]}, {"$set": job}, upsert=True)


def _update_job(job_id: str, **updates) -> dict | None:
    with job_lock:
        job = jobs.get(job_id)
        if not job:
            return None
        job.update(updates)
        _save_job(job)
        return job


jobs = _load_jobs()
for job_id, job in list(jobs.items()):
    if job.get("status") == "running":
        job["status"] = "error"
        job["error"] = "Server restarted during processing; please resubmit."
        _save_job(job)

# ── Lightweight rate limiting (prototype-safe, no extra dependency) ───────────
RATE_LIMIT_REQUESTS = int(os.getenv("VIDEO_AGENT_RATE_LIMIT", "10"))
RATE_LIMIT_WINDOW = int(os.getenv("VIDEO_AGENT_RATE_LIMIT_WINDOW", "60"))
request_history = defaultdict(deque)


def get_client_identity() -> str:
    user_id = request.headers.get("X-User-Id") or request.headers.get("X-User-ID")
    if user_id:
        return f"user:{user_id}"
    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        return f"ip:{forwarded_for.split(',')[0].strip()}"
    return f"ip:{request.remote_addr or 'unknown'}"


def enforce_rate_limit() -> tuple[bool, dict]:
    identity = get_client_identity()
    now = time.time()
    bucket = request_history[identity]

    while bucket and now - bucket[0] > RATE_LIMIT_WINDOW:
        bucket.popleft()

    if len(bucket) >= RATE_LIMIT_REQUESTS:
        return False, {
            "error": "Rate limit exceeded. Please wait a moment before trying again.",
            "limit": RATE_LIMIT_REQUESTS,
            "window_seconds": RATE_LIMIT_WINDOW,
        }

    bucket.append(now)
    return True, {"identity": identity, "limit": RATE_LIMIT_REQUESTS}


@app.before_request
def limit_expensive_endpoints():
    if request.path == "/api/process" or request.path.startswith("/api/ask/"):
        allowed, payload = enforce_rate_limit()
        if not allowed:
            response = jsonify(payload)
            response.status_code = 429
            return response


# ── Auth helpers ───────────────────────────────────────────────────────────
def get_current_username():
    """Read the bearer token from the Authorization header and resolve it
    to a logged-in username, or None if missing/invalid."""
    header = request.headers.get("Authorization", "")
    token = header[7:] if header.startswith("Bearer ") else None
    return auth.get_username_from_token(token)


def require_login():
    """Returns (username, error_response). error_response is None on success."""
    username = get_current_username()
    if not username:
        return None, (jsonify({"error": "Please log in to continue."}), 401)
    return username, None


# ── Serve the frontend ────────────────────────────────────────────────────────
@app.route("/")
def index():
    return send_from_directory("frontend", "index.html")


# ── Auth endpoints ─────────────────────────────────────────────────────────
@app.route("/api/signup", methods=["POST"])
def signup():
    data = request.get_json(force=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    try:
        token, uname = auth.signup(username, password)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    return jsonify({
        "token": token,
        "username": uname,
        "quota": auth.get_quota_status(uname),
    }), 201


@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json(force=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    try:
        token, uname = auth.login(username, password)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 401

    return jsonify({
        "token": token,
        "username": uname,
        "quota": auth.get_quota_status(uname),
    })


@app.route("/api/logout", methods=["POST"])
def logout():
    header = request.headers.get("Authorization", "")
    token = header[7:] if header.startswith("Bearer ") else None
    auth.logout(token)
    return jsonify({"ok": True})


@app.route("/api/me")
def me():
    username, err = require_login()
    if err:
        return err
    return jsonify({"username": username, "quota": auth.get_quota_status(username)})


# ── Start a processing job ────────────────────────────────────────────────────
@app.route("/api/process", methods=["POST"])
def start_process():
    username, err = require_login()
    if err:
        return err

    if not auth.can_process(username):
        quota = auth.get_quota_status(username)
        return jsonify({
            "error": f"Daily limit reached — you can transcribe {quota['limit']} videos per day. "
                     f"Please try again tomorrow.",
            "quota": quota,
        }), 429

    data = request.get_json(force=True)
    source   = (data.get("source") or "").strip()
    language = (data.get("language") or "english").strip()

    if not source:
        return jsonify({"error": "No source provided"}), 400

    job_id = str(uuid.uuid4())
    with job_lock:
        jobs[job_id] = {
            "status": "running",
            "step": "starting",
            "result": None,
            "error": None,
            "owner": username,
        }
        _save_jobs()

    # Reserve the quota slot immediately so concurrent submissions can't
    # slip past the daily limit before the job finishes.
    quota = auth.record_usage(username)

    thread = threading.Thread(target=_run_pipeline, args=(job_id, source, language), daemon=True)
    thread.start()

    return jsonify({"job_id": job_id, "quota": quota}), 202


def _run_pipeline(job_id: str, source: str, language: str):
    """Run the full pipeline in a background thread, updating job status."""
    temp_dir = None
    try:
        from utils.audio_processor import process_input, cleanup_temp_dir
        from core.transcriber import transcribe_all
        from core.summarizer import summarize, generate_title
        from core.extractor import extract_action_items, extract_key_decisions, extract_questions
        from core.rag_engine import build_rag_chain

        _update_job(job_id, step="downloading")
        chunks, temp_dir = process_input(source)

        _update_job(job_id, step="transcribing")
        transcript = transcribe_all(chunks, language=language)

        _update_job(job_id, step="analyzing")
        title    = generate_title(transcript)
        summary  = summarize(transcript)
        actions  = extract_action_items(transcript)
        decisions = extract_key_decisions(transcript)
        questions = extract_questions(transcript)

        _update_job(job_id, step="building_index")
        rag_chain = build_rag_chain(transcript, persist=False)
        rag_chains[job_id] = rag_chain

        _update_job(job_id,
                    status="done",
                    step="done",
                    result={
                        "title":          title,
                        "transcript":     transcript,
                        "summary":        summary,
                        "action_items":   actions,
                        "key_decisions":  decisions,
                        "open_questions": questions,
                    })

    except Exception as exc:
        _update_job(job_id, status="error", error=str(exc))
        traceback.print_exc()
    finally:
        if temp_dir:
            from utils.audio_processor import cleanup_temp_dir
            cleanup_temp_dir(temp_dir)


# ── Poll job status ───────────────────────────────────────────────────────────
@app.route("/api/status/<job_id>")
def get_status(job_id: str):
    username, err = require_login()
    if err:
        return err

    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job.get("owner") != username:
        return jsonify({"error": "Unauthorized"}), 403

    return jsonify({
        "status": job["status"],
        "step":   job["step"],
        "result": job["result"],
        "error":  job["error"],
    })


# ── Ask a question via RAG ────────────────────────────────────────────────────
@app.route("/api/ask/<job_id>", methods=["POST"])
def ask(job_id: str):
    username, err = require_login()
    if err:
        return err

    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job.get("owner") != username:
        return jsonify({"error": "Unauthorized"}), 403
    if job["status"] != "done":
        return jsonify({"error": "Processing not complete"}), 400

    rag_chain = rag_chains.get(job_id)
    if not rag_chain:
        transcript = job.get("result", {}).get("transcript", "")
        if not transcript:
            return jsonify({"error": "RAG chain not available"}), 500
        try:
            from core.rag_engine import build_rag_chain
            rag_chain = build_rag_chain(transcript, persist=False)
            rag_chains[job_id] = rag_chain
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500

    data     = request.get_json(force=True)
    question = (data.get("question") or "").strip()
    if not question:
        return jsonify({"error": "No question provided"}), 400

    try:
        from core.rag_engine import ask_question
        answer = ask_question(rag_chain, question)
        return jsonify({"answer": answer})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    debug = os.getenv("FLASK_DEBUG", "false").lower() in ("1", "true", "yes")
    app.run(host="0.0.0.0", port=port, debug=debug, use_reloader=False)
