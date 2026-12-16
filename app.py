"""
Schrool Diagnostic Tests Backend - Final Clean Production Version v2
print("🔥 THIS IS THE ACTIVE APP.PY 🔥")
Features:
- Brevo email delivery
- Explicit CORS allowlist for Schrool frontend domains
- SQLite persistence for first/second test flow
- Tokenized continuation links for emailed second-test path
- /api/continue endpoint for restoring student/session identity
- First test email, combined results email, and follow-up email
"""
from flask import Flask, request, jsonify
from flask_cors import CORS, cross_origin
import os
from datetime import datetime, timedelta
import requests
import sqlite3
import secrets
import json
from html import escape
from urllib.parse import quote
from contextlib import closing
import psycopg2
from contextlib import contextmanager

def singapore_level_label(curriculum, grade):
    try:
        grade_num = int(str(grade).strip())
    except:
        return f"Year {grade}"

    if str(curriculum).strip().lower() == "singapore":
        if grade_num <= 6:
            return f"Primary {grade_num}"
        return f"Secondary {grade_num - 6}"

    return f"Year {grade_num}"
def singapore_file_label(filename, fallback_curriculum, fallback_grade):
    filename = str(filename or "").lower()
    curriculum = str(fallback_curriculum or "").strip().lower()

    if curriculum != "singapore":
        return singapore_level_label(fallback_curriculum, fallback_grade)

    if "singapore-primary" in filename:
        grade = filename.split("singapore-primary")[1].split("-")[0]
        return f"Primary {grade}"

    if "singapore-sec" in filename:
        grade = filename.split("singapore-sec")[1].split("-")[0]
        return f"Secondary {grade}"

    return singapore_level_label(fallback_curriculum, fallback_grade)

app = Flask(__name__)
# ============================================================================
# FLASK APP INITIALIZATION
# ============================================================================

from flask import Flask, request, jsonify
from flask_cors import CORS

app = Flask(__name__)

CORS(app, resources={
    r"/api/*": {
        "origins": [
            "https://test.schrool.net",
            "http://test.schrool.net",
            "https://schrool.net",
            "http://schrool.net",
            "http://localhost:3000",
            "http://127.0.0.1:5500"
        ],
        "allow_headers": ["Content-Type", "Authorization"],
        "methods": ["GET", "POST", "OPTIONS"],
        "supports_credentials": True
    }
})

# ============================================================================
# CONFIGURATION
# ============================================================================

BREVO_API_KEY = os.environ.get("BREVO_API_KEY")
BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"

SENDER_EMAIL = os.environ.get("SENDER_EMAIL", "diagnostics@schrool.com")
SENDER_NAME = os.environ.get("SENDER_NAME", "Schrool Diagnostics")

FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://test.schrool.net").rstrip("/")

DATABASE_PATH = os.environ.get("DATABASE_PATH", "/tmp/test_results.db")

# In-memory token store for continuation links
continuation_tokens = {}

# ============================================================================
# DATABASE MANAGEMENT
# ============================================================================

@contextmanager
def get_db():
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_database():
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS test_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_key TEXT UNIQUE NOT NULL,
                parent_email TEXT NOT NULL,
                parent_name TEXT,
                student_name TEXT NOT NULL,
                school_grade TEXT,
                test_curriculum TEXT,
                test1_name TEXT,
                test1_score INTEGER,
                test1_raw TEXT,
                test1_year INTEGER,
                expected_second_year INTEGER,
                test2_name TEXT,
                test2_score INTEGER,
                test2_raw TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_student_key
            ON test_results(student_key)
            """
        )



init_database()

# ============================================================================
# DATABASE OPERATIONS
# ============================================================================

def store_first_test(student_key, data, expected_second_year):
    now = datetime.now().isoformat()
    with get_db() as conn:
        inserted = conn.execute(
            """
            INSERT OR IGNORE INTO test_results (
                student_key, parent_email, parent_name, student_name,
                school_grade, test_curriculum,
                test1_name, test1_score, test1_raw, test1_year, expected_second_year,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                student_key,
                data["parent_email"],
                data.get("parent_name", "Parent"),
                data["student_name"],
                str(data.get("school_grade", "")),
                data["test_curriculum"],
                f"{data['test_curriculum']} Year {data['test_grade']}",
                int(data["percentage"]),
                f"{data['score']}/{data['total']}",
                int(data["test_grade"]),
                int(expected_second_year) if expected_second_year is not None else None,
                now,
                now,
            ),
        )

        if inserted.rowcount != 1:
            raise ValueError("A diagnostic set already exists for this child. Continue the unfinished set instead of restarting it.")


def get_first_test(student_key):
    with get_db() as conn:
        cursor = conn.execute(
            """
            SELECT *
            FROM test_results
            WHERE student_key = ?
            """,
            (student_key,),
        )
        row = cursor.fetchone()
        return dict(row) if row else None


def store_second_test(student_key, data):
    now = datetime.now().isoformat()
    with get_db() as conn:
        updated = conn.execute(
            """
            UPDATE test_results
            SET test2_name = ?,
                test2_score = ?,
                test2_raw = ?,
                updated_at = ?
            WHERE student_key = ? AND test2_name IS NULL
                AND expected_second_year = ? AND lower(test_curriculum) = lower(?)
            """,
            (
                f"{data['test_curriculum']} Year {data['test_grade']}",
                int(data["percentage"]),
                f"{data['score']}/{data['total']}",
                now,
                student_key,
                int(data["test_grade"]),
                data["test_curriculum"],
            ),
        )

        if updated.rowcount != 1:
            raise ValueError("This test cannot be submitted: the set is complete or the test does not match the remaining year.")


def cleanup_test_data(student_key):
    with get_db() as conn:
        conn.execute(
            """
            DELETE FROM test_results
            WHERE student_key = ?
            """,
            (student_key,),
        )

# ============================================================================
# HELPERS
# ============================================================================

def normalize_student_key(parent_email, student_name):
    return f"{parent_email}_{student_name}".lower().replace(" ", "_")


def calculate_expected_second_year(student_year, first_test_year):
    difference = student_year - first_test_year
    if difference == 1:
        return student_year - 2
    if difference == 2:
        return student_year - 1
    return None


def get_interpretation(percentage):
    if percentage >= 90:
        return "Excellent! Your child demonstrates strong mastery of the concepts at this grade level."
    if percentage >= 75:
        return "Good performance! Your child has a solid understanding with some areas for improvement."
    if percentage >= 60:
        return "Fair performance. Your child understands basic concepts but needs support in several areas."
    if percentage >= 40:
        return "Your child is struggling with many concepts at this level and would benefit from targeted support."
    return "These results suggest that several concepts at this level may need another look. You can decide whether additional support would be useful."


def get_performance_level(percentage):
    if percentage >= 75:
        return {"level": "Strong", "color": "#059669", "description": "Excellent performance"}
    if percentage >= 60:
        return {"level": "Satisfactory", "color": "#2563eb", "description": "Good performance"}
    if percentage >= 40:
        return {"level": "Needs Improvement", "color": "#d97706", "description": "Needs more practice"}
    return {"level": "Requires Support", "color": "#dc2626", "description": "Requires immediate support"}

# ============================================================================
# HEALTH CHECK
# ============================================================================

@app.route("/")
def home():
    return jsonify({
        "status": "running",
        "service": "Schrool Diagnostic Tests API",
        "version": "3.0-TOKEN-FINAL",
        "email_service": "Brevo",
        "storage": "SQLite Database",
        "routes": [str(rule) for rule in app.url_map.iter_rules()],
        "timestamp": datetime.now().isoformat(),
    }), 200

# ============================================================================
# CONTINUATION TOKEN ENDPOINT
# ============================================================================

@app.route("/api/continue", methods=["GET"])
def continue_test():
    try:
        token = request.args.get("token")

        if not token or token not in continuation_tokens:
            return jsonify({"success": False, "error": "Invalid token"}), 400

        record = continuation_tokens[token]

        expires_at = datetime.fromisoformat(record["expires_at"])
        if datetime.now() > expires_at:
            del continuation_tokens[token]
            return jsonify({"success": False, "error": "Token expired"}), 400

        return jsonify({
            "success": True,
            "parent_email": record["parent_email"],
            "parent_name": record["parent_name"],
            "student_name": record["student_name"],
            "test_curriculum": record["test_curriculum"],
            "expected_second_year": record["expected_second_year"],
        }), 200

    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

# ============================================================================
# EMAIL DELIVERY
# ============================================================================

def send_brevo_email(to_email, to_name, subject, html_content):
    try:
        if not BREVO_API_KEY:
            return {
                "success": False,
                "error": "BREVO_API_KEY is not set in environment variables",
            }

        payload = {
            "sender": {
                "name": SENDER_NAME,
                "email": SENDER_EMAIL,
            },
            "to": [
                {
                    "email": to_email,
                    "name": to_name,
                }
            ],
            "subject": subject,
            "htmlContent": html_content,
        }

        headers = {
            "accept": "application/json",
            "api-key": BREVO_API_KEY,
            "content-type": "application/json",
        }

        fixie_url = os.environ.get("FIXIE_URL")
        brevo_proxies = {"http": fixie_url, "https": fixie_url} if fixie_url else None
        response = requests.post(
            BREVO_API_URL, json=payload, headers=headers, proxies=brevo_proxies, timeout=20
        )

        if response.status_code in [200, 201]:
            return {"success": True, "message": "Email sent successfully", "email": to_email}

        return {
            "success": False,
            "error": f"Brevo API error: {response.status_code} - {response.text}",
        }

    except Exception as e:
        return {"success": False, "error": f"Failed to send email: {str(e)}"}

# ============================================================================
# EMAIL TEMPLATES
# ============================================================================


def booking_contact_html():
    email = os.environ.get("BOOKING_SUPPORT_EMAIL", "5QHMPRO@gmail.com").strip()
    if not email:
        return ""

    return (
        '<p style="font-size:14px; color:#555; margin-top:16px;">'
        'If the booking link does not open, email '
        f'<a href="mailto:{quote(email, safe="@")}">{escape(email)}</a> '
        'for help arranging your free consultation.</p>'
    )

def send_first_test_email(data):
    try:
        student_full_name = data["student_name"]
        student_first_name = student_full_name.split()[0] if student_full_name else "Student"

        deadline = datetime.now() + timedelta(hours=48)
        deadline_str = deadline.strftime("%A, %B %d at %I:%M %p")

        token = secrets.token_urlsafe(24)

        continuation_tokens[token] = {
            "student_key": normalize_student_key(data["parent_email"], data["student_name"]),
            "parent_email": data["parent_email"],
            "parent_name": data.get("parent_name", "Parent"),
            "student_name": data["student_name"],
            "test_curriculum": data["test_curriculum"],
            "first_test_year": int(data["test_grade"]),
            "expected_second_year": int(data["next_test_grade"]),
            "expires_at": (datetime.now() + timedelta(hours=48)).isoformat(),
        }

        curriculum_slug = data["test_curriculum"].strip().lower()
        next_test_grade = int(data["next_test_grade"])

        next_test_file = data.get("next_test_file")
        
        print("NEXT TEST FILE RECEIVED:", data.get("next_test_file"))
        print("NEXT TEST GRADE RECEIVED:", data.get("next_test_grade"))
        
        if next_test_file:
            second_test_link = (
                f"{FRONTEND_URL}/schrool-fresher/"
                f"{next_test_file}"
                f"?token={token}"
        )
        else:
            if curriculum_slug == "singapore":
                if next_test_grade <= 6:
                    fallback_file = f"singapore-primary{next_test_grade}-math-test.html"
                else:
                    fallback_file = f"singapore-sec{next_test_grade - 6}-math-test.html"
            else:
                fallback_file = f"{curriculum_slug}-year{next_test_grade}-math-test.html"

            second_test_link = (
                f"{FRONTEND_URL}/schrool-fresher/"
                f"{fallback_file}"
                f"?token={token}"
        )
            

        interpretation = get_interpretation(int(data["percentage"]))
        performance = get_performance_level(int(data["percentage"]))
        color = performance["color"]
        
        completed_test_label = singapore_level_label(data["test_curriculum"], data["test_grade"])
        next_test_label = singapore_file_label(
            data.get("next_test_file"),
            data["test_curriculum"],
            next_test_grade
        )
        
        html_content = f"""
        
        <!DOCTYPE html>
        <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; padding: 20px;">
            <div style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); padding: 30px; border-radius: 10px 10px 0 0; text-align: center;">
                <h1 style="color: white; margin: 0; font-size: 28px;">⏰ Test 1 Complete!</h1>
            </div>

            <div style="background-color: #f9fafb; padding: 30px; border-radius: 0 0 10px 10px;">
                <p style="font-size: 16px; margin-bottom: 20px;">Dear {data.get('parent_name', 'Parent')},</p>

                <p style="font-size: 16px; margin-bottom: 25px;">
                    <strong>{data['student_name']}</strong> has completed the first diagnostic test.
                </p>

                <div style="background-color: white; padding: 25px; border-radius: 8px; border-left: 4px solid {color}; margin-bottom: 25px;">
                    <h2 style="color: #1f2937; margin-top: 0; font-size: 20px;">First Test Results</h2>
                    <p><strong>Completed test:</strong> {data['test_curriculum']} {completed_test_label}</p>
                    <p><strong>Score:</strong> {data['score']} out of {data['total']} ({data['percentage']}%)</p>
                    <p><strong>Performance Assessment:</strong> {interpretation}</p>
                </div>

                <div style="background-color: #fef3c7; padding: 20px; border-radius: 8px; border-left: 4px solid #f59e0b; margin-bottom: 25px;">
                    <h3 style="color: #92400e; margin-top: 0; font-size: 18px;">Next Test to Complete</h3>
                    <p><strong>{data['test_curriculum']} {next_test_label}</strong></p>
                    <p>Please complete the second test within 48 hours so we can show both results together.</p>
                    <p><strong>Link expires:</strong> {deadline_str}</p>
                </div>

                <div style="text-align: center; margin: 30px 0;">
                    <a href="{second_test_link}"
                       style="display: inline-block; background-color: #2563eb; color: white; padding: 15px 40px; text-decoration: none; border-radius: 8px; font-size: 18px; font-weight: bold;">
                        Take {data['test_curriculum']} {next_test_label} Test Now
                    </a>
                </div>

                <p style="font-size: 14px; color: #666;">
                    Best regards,<br>
                    <strong>Richard & The Schrool Team</strong>
                </p>
            </div>
        </body>
        </html>
        """

        subject = f"⏰ {student_first_name}'s Results: Complete {data['test_curriculum']} {next_test_label} Within 48 Hours" 
        to_name = data.get("parent_name", "Parent")

        return send_brevo_email(data["parent_email"], to_name, subject, html_content)

    except Exception as e:
        return {"success": False, "error": str(e)}

def send_single_test_results_email(data):
    try:
        student_name = data.get("student_name", "Student")
        parent_name = data.get("parent_name", "Parent")
        curriculum = data.get("test_curriculum", "")
        test_grade = data.get("test_grade", "")
        percentage = data.get("percentage", 0)
        score = data.get("score", 0)
        total = data.get("total", 0)
        html_content = f"""
        <!DOCTYPE html>
        <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; padding: 20px;">
             <div style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); padding: 30px; border-radius: 10px 10px 0 0; text-align: center;">
                 <h1 style="color: white; margin: 0; font-size: 28px;">🎉 Congratulations!</h1>
            </div>
                <div style="background-color: #f9fafb; padding: 30px; border-radius: 0 0 10px 10px;">
            <p style="font-size: 16px; margin-bottom: 20px;">Dear {parent_name},</p>

            <p style="font-size: 16px; margin-bottom: 25px;">
                <strong>{student_name}</strong> has completed the diagnostic test.
            </p>

            <div style="background-color: #ecfdf5; padding: 25px; border-radius: 8px; border-left: 4px solid #059669; margin-bottom: 25px;">
                <h2 style="color: #065f46; margin-top: 0; font-size: 20px;">Complete Results Summary</h2>

                <p><strong>{curriculum} Year {test_grade}:</strong>
                <strong style="color: #059669;">{percentage}%</strong></p>

                <p style="font-size: 14px; color: #666; margin-left: 20px;">Raw Score: {score}/{total}</p>
            </div>
                <div style="background-color: #dbeafe; padding: 20px; border-radius: 8px; margin-bottom: 25px;">
                <h3 style="color: #1e40af; margin-top: 0; font-size: 18px;">What's next?</h3>
                <p>Your diagnostic is now complete.</p>
                <p style="color: #1e3a8a;">
                    If you would like to discuss your child's result, you can book a free consultation to consider possible next steps together.
                </p>
            </div>
            <hr style="margin: 30px 0; border: none; border-top: 1px solid #ddd;">
            <div style="text-align:center; margin: 30px 0;">
                <h2 style="color:#2c3e50; margin-bottom:15px;">
                    Ready for a deeper understanding of your child's math needs?
                </h2>

                <p style="font-size:16px; color:#555; max-width:600px; margin:0 auto 20px;">
                    If you would like to talk through your child's result, you can book a free consultation to consider what may be useful next.
                </p>

                <a href="https://test.schrool.net/schrool-fresher/booking.html?email={escape(quote(data['parent_email'], safe=''), quote=True)}"
                   style="display:inline-block; background:linear-gradient(135deg, #667eea 0%, #764ba2 100%); color:white; padding:16px 28px; border-radius:8px; text-decoration:none; font-weight:bold;">
                    Book My Free Consultation
                </a>
                {booking_contact_html()}
            </div>
                <p style="font-size: 14px; color: #666;">
                    Best regards,<br>
                    <strong>Richard & The Schrool Team</strong>
                </p>
            </div>
    </body>
    </html>
    """

        subject = f"🎉 Complete Diagnostic Results for {student_name}"
        return send_brevo_email(data["parent_email"], parent_name, subject, html_content)

    except Exception as e:
        return {"success": False, "error": str(e)}
def send_combined_results_email(first_test, second_test):
    try:
        data = {
            "parent_name": second_test.get("parent_name") or first_test.get("parent_name", "Parent"),
            "parent_email": second_test.get("parent_email") or first_test.get("parent_email"),
            "student_name": second_test.get("student_name") or first_test.get("student_name"),

            # FIRST TEST: read old stored format first, then fall back to new format
            "test1_name": first_test.get("test1_name") or f"Year {first_test.get('grade') or first_test.get('test_grade') or first_test.get('test1_year', '')}",
            "test1_score": first_test.get("test1_score", first_test.get("percentage", "N/A")),
            "test1_raw": first_test.get("test1_raw") or f"{first_test.get('score', 0)}/{first_test.get('maxScore', first_test.get('total', 0))}",

            # SECOND TEST: use live second-test payload
            "test2_name": second_test.get("test2_name") or f"Year {second_test.get('grade') or second_test.get('test_grade', '')}",
            "test2_score": second_test.get("test2_score", second_test.get("percentage", "N/A")),
            "test2_raw": second_test.get("test2_raw") or f"{second_test.get('score', 0)}/{second_test.get('maxScore', second_test.get('total', 0))}",
        }
        curriculum = (
            data.get("test_curriculum")
            or first_test.get("test_curriculum")
            or second_test.get("test_curriculum")
            or "Singapore"
        )

        completed_test_label = singapore_level_label(
            curriculum,
            first_test.get("test_grade")
            or first_test.get("grade")
            or first_test.get("test1_year")
            or first_test.get("first_test_year")
        )

        second_grade = second_test.get("test_grade") or second_test.get("grade")

        if str(curriculum).strip().lower() == "singapore":
            first_grade = (
                first_test.get("test_grade")
                or first_test.get("grade")
                or first_test.get("test1_year")
                or first_test.get("first_test_year")
            )

            if str(second_grade).isdigit() and int(second_grade) <= 4 and str(first_grade).isdigit() and int(first_grade) >= 6:
                next_test_label = f"Secondary {second_grade}"
            else:
                next_test_label = singapore_file_label(
                    second_test.get("next_test_file")
                    or second_test.get("test_file")
                    or second_test.get("test_name"),
                    curriculum,
                    second_grade
                )
        else:
            next_test_label = singapore_level_label(curriculum, second_grade)

        html_content = f"""
        
        <!DOCTYPE html>
        <html>
        <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; padding: 20px;">
            <div style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); padding: 30px; border-radius: 10px 10px 0 0; text-align: center;">
                <h1 style="color: white; margin: 0; font-size: 28px;">🎉 Congratulations!</h1>
            </div>

            <div style="background-color: #f9fafb; padding: 30px; border-radius: 0 0 10px 10px;">
                <p style="font-size: 16px; margin-bottom: 20px;">Dear {data.get('parent_name', 'Parent')},</p>

                <p style="font-size: 16px; margin-bottom: 25px;">
                    <strong>{data['student_name']}</strong> has completed both diagnostic tests!
                </p>

                <div style="background-color: #ecfdf5; padding: 25px; border-radius: 8px; border-left: 4px solid #059669; margin-bottom: 25px;">
                    <h2 style="color: #065f46; margin-top: 0; font-size: 20px;">Complete Results Summary</h2>

                    <p><strong>Test 1:</strong> {curriculum} {completed_test_label} -
                    <strong style="color: #059669;">{data.get('test1_score')}%</strong></p>
                    <p style="font-size: 14px; color: #666; margin-left: 20px;">Raw Score: {data.get('test1_raw')}</p>

                    <p style="margin-top: 20px;"><strong>Test 2:</strong> {curriculum} {next_test_label} -
                    <strong style="color: #059669;">{data.get('test2_score')}%</strong></p>
                    <p style="font-size: 14px; color: #666; margin-left: 20px;">Raw Score: {data.get('test2_raw')}</p>
                </div>

                <div style="background-color: #dbeafe; padding: 20px; border-radius: 8px; margin-bottom: 25px;">
                    <h3 style="color: #1e40af; margin-top: 0; font-size: 18px;">What's next?</h3>
                          <p>Your diagnostic is now complete.</p>
                    <p style="color: #1e3a8a;">
                        If you would like to discuss your child's results, you can book a free consultation to consider possible next steps together.
                    </p>
                </div>
                <hr style="margin: 30px 0; border: none; border-top: 1px solid #ddd;">

                <div style="text-align:center; margin: 30px 0;">
                    <h2 style="color:#2c3e50; margin-bottom:15px;">
                        Ready for a deeper understanding of your child's math needs?
                    </h2>

                    <p style="font-size:16px; color:#555; max-width:600px; margin:0 auto 20px;">
                        If you would like to talk through your child's results, you can book a free consultation to consider what may be useful next.
                    </p>

                    <a href="https://test.schrool.net/schrool-fresher/booking.html?email={escape(quote(data['parent_email'], safe=''), quote=True)}"
                       style="display:inline-block; background:linear-gradient(135deg, #667eea 0%, #764ba2 100%); color:white; padding:16px 32px; text-decoration:none; border-radius:10px; font-size:18px; font-weight:bold;">
                       Book My Free Consultation
                    </a>
                    {booking_contact_html()}
                </div>
                <p style="font-size: 14px; color: #666;">
                    Best regards,<br>
                    <strong>Richard & The Schrool Team</strong>
                </p>
            </div>
        </body>
        </html>
        """

        subject = f"🎉 Complete Diagnostic Results for {data['student_name']}"
        to_name = data.get("parent_name", "Parent")
        return send_brevo_email(data["parent_email"], to_name, subject, html_content)

    except Exception as e:
        return {"success": False, "error": str(e)}
def send_followup_email(data):
    try:
        test1_score = int(data.get("test1_score", 0) or 0)
        test2_score = int(data.get("test2_score", 0) or 0)

        avg_score = (test1_score + test2_score) / 2 if test1_score and test2_score else 0

        html_content = f"""
        <html>
        <body style="font-family: Arial; max-width:600px; margin:auto; padding:20px;">
            <h2>📊 Personalized Analysis</h2>
            <p>Dear {data.get('parent_name', 'Parent')},</p>
            <p>We have reviewed {data['student_name']}'s diagnostic results.</p>

            <p><strong>Average Score:</strong> {avg_score:.0f}%</p>

            <p>We will send tailored recommendations within 72 hours.</p>

            <br>
            <p>Richard & The Schrool Team</p>
        </body>
        </html>
        """

        subject = f"📊 Analysis for {data['student_name']}"

        return send_brevo_email(
            data["parent_email"],
            data.get("parent_name", "Parent"),
            subject,
            html_content
        )

    except Exception as e:
        return {"success": False, "error": str(e)}

        subject = f"📊 Analysis for {data['student_name']}"

        return send_brevo_email(
            data["parent_email"],
            data.get("parent_name", "Parent"),
            subject,
            html_content
        )

    except Exception as e:
        return {"success": False, "error": str(e)}
        subject = f"🎉 Complete Diagnostic Results for {data['student_name']}"
        to_name = data.get("parent_name", "Parent")
        return send_brevo_email(data["parent_email"], to_name, subject, html_content)

    except Exception as e:
        return {"success": False, "error": str(e)}
# ============================================================================
# CONSULTATION BOOKING ENDPOINTS
# ============================================================================

def booking_connection():
    return psycopg2.connect(os.environ["DATABASE_URL"], sslmode="require")


def ensure_booking_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS consultation_bookings (
            id BIGSERIAL PRIMARY KEY,
            booking_date DATE NOT NULL,
            booking_time TEXT NOT NULL,
            parent_email TEXT NOT NULL UNIQUE,
            parent_name TEXT,
            student_name TEXT,
            UNIQUE (booking_date, booking_time)
        )
    """)

def intake_connection():
    return psycopg2.connect(os.environ["DATABASE_URL"], sslmode="require")


def ensure_intake_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS diagnostic_intake (
            parent_email TEXT PRIMARY KEY,
            answers_json TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)


@app.route("/api/diagnostic-intake", methods=["POST", "OPTIONS"])
def save_diagnostic_intake():
    if request.method == "OPTIONS":
        return cors_response(jsonify({"status": "ok"}), 200)

    data = request.get_json(silent=True) or {}
    email = str(data.get("parent_email") or "").strip().lower()
    answers = data.get("answers")
    if not email or "@" not in email or not isinstance(answers, dict) or any(
        not str(answers.get(str(i)) or "").strip() for i in range(1, 9)
    ):
        return cors_response(jsonify({"success": False, "error": "Incomplete diagnostic intake."}), 400)

    selected = {str(i): str(answers.get(str(i)) or "").strip()[:2000] for i in range(1, 10)}
    try:
        with closing(intake_connection()) as conn:
            with conn:
                with conn.cursor() as cursor:
                    ensure_intake_table(cursor)
                    cursor.execute("""
                        INSERT INTO diagnostic_intake (parent_email, answers_json)
                        VALUES (%s, %s)
                        ON CONFLICT (parent_email) DO UPDATE SET
                            answers_json = EXCLUDED.answers_json,
                            updated_at = NOW()
                    """, (email, json.dumps(selected, ensure_ascii=False)))
        return cors_response(jsonify({"success": True}), 200)
    except Exception as error:
        print("DIAGNOSTIC INTAKE DB ERROR:", type(error).__name__)
        return cors_response(jsonify({"success": False, "error": "Unable to save intake."}), 503)


CONSULTANT_EMAIL = "apidial@gmail.com"
CONSULTANT_NAME = "Richard"

def cors_response(response, status=200):
    response.headers.add("Access-Control-Allow-Origin", "https://test.schrool.net")
    response.headers.add("Access-Control-Allow-Headers", "Content-Type,Authorization")
    response.headers.add("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
    return response, status


@app.route("/api/booking-slots", methods=["GET", "OPTIONS"])
def booking_slots():
    if request.method == "OPTIONS":
        return cors_response(jsonify({"status": "ok"}), 200)

    try:
        with closing(booking_connection()) as conn:
            with conn:
                with conn.cursor() as cursor:
                    ensure_booking_table(cursor)
                    cursor.execute("""
                        SELECT booking_date, booking_time
                        FROM consultation_bookings
                        WHERE booking_date >= CURRENT_DATE
                        ORDER BY booking_date, booking_time
                    """)
                    booked_slots = [
                        {"booking_date": row[0].isoformat(), "booking_time": row[1]}
                        for row in cursor.fetchall()
                    ]
        return cors_response(jsonify({"success": True, "booked_slots": booked_slots}), 200)
    except Exception as error:
        print("BOOKING SLOTS DB ERROR:", type(error).__name__)
        return cors_response(jsonify({"success": False, "error": "Booking times are temporarily unavailable."}), 503)


@app.route("/api/book-slot", methods=["POST", "OPTIONS"])
def book_slot():
    if request.method == "OPTIONS":
        return cors_response(jsonify({"status": "ok"}), 200)

    try:
        data = request.get_json(silent=True) or {}

        required_fields = [
            "parent_name",
            "parent_email",
            "student_name",
            "school_grade",
            "booking_date",
            "booking_time"
        ]

        missing = [field for field in required_fields if not data.get(field)]

        if missing:
            return cors_response(jsonify({
                "success": False,
                "error": "Missing required fields",
                "missing": missing
            }), 400)

        booking_date = str(data.get("booking_date")).strip()
        booking_time = str(data.get("booking_time")).strip()
        parent_email = str(data.get("parent_email")).strip().lower()
        diagnostic = None

        try:
            with get_db() as conn:
                diagnostic = conn.execute(
                    """
                    SELECT
                        test1_name,
                        test1_score,
                        test1_raw,
                        test2_name,
                        test2_score,
                        test2_raw
                    FROM test_results
                    WHERE LOWER(parent_email) = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (parent_email,)
                ).fetchone()
        except Exception as e:
            print("Diagnostic results lookup error:", e)

        if diagnostic:
            test1_name = diagnostic["test1_name"] or "Test 1"
            test1_score = diagnostic["test1_score"] if diagnostic["test1_score"] is not None else "N/A"
            test1_raw = diagnostic["test1_raw"] or "N/A"

            test2_name = diagnostic["test2_name"] or "Test 2"
            test2_score = diagnostic["test2_score"] if diagnostic["test2_score"] is not None else "N/A"
            test2_raw = diagnostic["test2_raw"] or "N/A"

            try:
                interpretation_score = test2_score if diagnostic["test2_score"] is not None else test1_score
                interpretation_summary = get_interpretation(int(interpretation_score))
            except Exception:
                interpretation_summary = "Interpretation not available."
        else:
            test1_name = "Test 1"
            test1_score = "N/A"
            test1_raw = "N/A"
            test2_name = "Test 2"
            test2_score = "N/A"
            test2_raw = "N/A"
            interpretation_summary = "Diagnostic results were not found for this booking email."

        # Database constraints protect both rules across dynos and restarts.
        with closing(booking_connection()) as conn:
            with conn:
                with conn.cursor() as cursor:
                    ensure_booking_table(cursor)
                    cursor.execute("""
                        INSERT INTO consultation_bookings
                            (booking_date, booking_time, parent_email, parent_name, student_name)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT DO NOTHING
                        RETURNING id
                    """, (booking_date, booking_time, parent_email,
                          data.get("parent_name"), data.get("student_name")))
                    if cursor.fetchone() is None:
                        cursor.execute("""
                            SELECT 1 FROM consultation_bookings
                            WHERE parent_email = %s
                        """, (parent_email,))
                        if cursor.fetchone():
                            return cors_response(jsonify({
                                "success": False,
                                "error": "This email has already booked a consultation."
                            }), 409)
                        return cors_response(jsonify({
                            "success": False,
                            "error": "This slot is already booked."
                        }), 409)

        qualifying = data.get("qualifying_answers") or data.get("qualifyingAnswers") or {}
        initial_answers = data.get("initial_answers") if isinstance(data.get("initial_answers"), dict) else {}
        try:
            with closing(intake_connection()) as conn:
                with conn:
                    with conn.cursor() as cursor:
                        ensure_intake_table(cursor)
                        cursor.execute("SELECT answers_json FROM diagnostic_intake WHERE parent_email = %s", (parent_email,))
                        row = cursor.fetchone()
                        if row:
                            initial_answers = json.loads(row[0])
        except Exception as error:
            print("BOOKING INTAKE LOOKUP ERROR:", type(error).__name__)

        intake_labels = [
            "Current experience with math", "Hoped outcome", "Difficulty finding support",
            "Support tried before", "Desired diagnostic insight", "Time available each week",
            "What matters if considering support", "Possible starting time", "Additional context"
        ]
        intake_html = "".join(
            f"<li><strong>{escape(label)}:</strong> {escape(str(initial_answers.get(str(i), 'No answer provided')))}</li>"
            for i, label in enumerate(intake_labels, start=1)
        ) if initial_answers else "<li>Initial questionnaire unavailable for this email.</li>"


        parent_html = f"""
        <h2>Your Schrool Consultation Booking Is Confirmed</h2>
        <p>Dear {data.get("parent_name", "Parent")},</p>
        <p>Your consultation has been booked.</p>
        <p><strong>Date:</strong> {booking_date}</p>
        <p><strong>Time:</strong> {booking_time}</p>
        <p><strong>Student:</strong> {data.get("student_name", "")}</p>
        <p><strong>School Grade:</strong> {data.get("school_grade", "")}</p>
        <p>Kind regards,<br><strong>Schrool Team</strong></p>
        """

        consultant_html = f"""
        <h2>New Schrool Consultation Booking</h2>

        <h3>Parent Details</h3>
        <p><strong>Name:</strong> {data.get("parent_name", "")}</p>
        <p><strong>Email:</strong> {data.get("parent_email", "")}</p>
        <p><strong>Phone:</strong> {data.get("phone", "")}</p>

        <h3>Student Details</h3>
        <p><strong>Student:</strong> {data.get("student_name", "")}</p>
        <p><strong>School Grade:</strong> {data.get("school_grade", "")}</p>
        <p><strong>Curriculum:</strong> {data.get("test_curriculum", "")}</p>

        <h3>Booking</h3>
        <p><strong>Date:</strong> {booking_date}</p>
        <p><strong>Time:</strong> {booking_time}</p>
        <h3>Diagnostic Results Summary</h3>

        <p><strong>Test 1:</strong> {test1_name}</p>
        <p><strong>Test 1 Score:</strong> {test1_score}%</p>
        <p><strong>Test 1 Raw Score:</strong> {test1_raw}</p>

        <p><strong>Test 2:</strong> {test2_name}</p>
        <p><strong>Test 2 Score:</strong> {test2_score}%</p>
        <p><strong>Test 2 Raw Score:</strong> {test2_raw}</p>

        <p><strong>Interpretation Summary:</strong> {interpretation_summary}</p>

        <h3>Parent’s Initial Diagnostic Answers</h3>
        <ol>{intake_html}</ol>

        <h3>Parent Questionnaire</h3>
        <p><strong>1. Current situation:</strong> {data.get("performance", "")}</p>
        <p><strong>2. Goal:</strong> {data.get("goal", "")}</p>
        <p><strong>3. Main obstacle:</strong> {data.get("obstacle", "")}</p>
        <p><strong>4. Previous support:</strong> {data.get("attempts", "")}</p>
        <p><strong>5. Diagnostic focus:</strong> {data.get("child_level", "")}</p>
        <p><strong>6. Weekly time available:</strong> {data.get("time_commitment", "")}</p>
        <p><strong>7. Support consideration:</strong> {data.get("budget", "")}</p>
        <p><strong>8. Start timeframe:</strong> {data.get("urgency", "")}</p>
        <p><strong>9. Additional context:</strong> {data.get("additional_context", "")}</p>

        <h3>Additional Notes</h3>
        <p>{data.get("notes", "")}</p>
        """

        parent_email_result = send_brevo_email(
            data.get("parent_email"),
            data.get("parent_name", "Parent"),
            "Your Schrool Consultation Booking Is Confirmed",
            parent_html
        )

        consultant_email_result = send_brevo_email(
            CONSULTANT_EMAIL,
            CONSULTANT_NAME,
            "New Schrool Consultation Booking",
            consultant_html
        )

        return cors_response(jsonify({
            "success": True,
            "message": "Booking confirmed",
            "booking": {
                "booking_date": booking_date,
                "booking_time": booking_time
            },
            "parent_email_result": parent_email_result,
            "consultant_email_result": consultant_email_result
        }), 200)

    except Exception as e:
        print("BOOK SLOT ERROR:", str(e))
        return cors_response(jsonify({
            "success": False,
            "error": str(e)
        }), 500)
# ============================================================================
# MAIN API ENDPOINT
# ============================================================================

@app.route('/api/submit-test', methods=['POST', 'OPTIONS'])
def submit_test():
    if request.method == 'OPTIONS':
       
        response = jsonify({'status': 'ok'})
        response.headers.add("Access-Control-Allow-Origin", "https://test.schrool.net")
        response.headers.add("Access-Control-Allow-Headers", "Content-Type,Authorization")
        response.headers.add("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        return response, 200

    try:
        data = request.get_json(silent=True) or {}
        is_first_test = bool(data.get("is_first_test", False))
        token = data.get("token")
        school_grade_raw = data.get("school_grade")
        send_email_only = bool(data.get("send_email_only", False))
        required_fields = [
            "parent_email",
            "student_name",
            "test_curriculum",
            "test_grade",
            "score",
            "total",
            "percentage",
        ]

        for field in required_fields:
            if field not in data or data[field] in (None, ""):
                return jsonify({"success": False, "error": f"Missing required field: {field}"}), 400

        parent_email = data["parent_email"]
        student_name = data["student_name"]
        student_key = normalize_student_key(parent_email, student_name)

        is_first_test = bool(data.get("is_first_test", False))
        school_grade_raw = data.get("school_grade", "")
        token = data.get("token")

        # Token override for continuation flow
        if token:
            if token not in continuation_tokens:
                return jsonify({"success": False, "error": "Invalid continuation token"}), 400

            token_record = continuation_tokens[token]
            expires_at = datetime.fromisoformat(token_record["expires_at"])
            if datetime.now() > expires_at:
                del continuation_tokens[token]
                return jsonify({"success": False, "error": "Continuation token expired"}), 400

            expected_second_year = int(token_record["expected_second_year"])
            submitted_year = int(data["test_grade"])

            if submitted_year != expected_second_year:
                return jsonify({
                    "success": False,
                    "error": f"Incorrect second test submitted. Expected Year {expected_second_year}, but received Year {submitted_year}."
                }), 400

        # only override when token is present (continuation flow)
        if token:
            is_first_test = False
            data["parent_email"] = token_record["parent_email"]
            data["parent_name"] = token_record["parent_name"]
            data["student_name"] = token_record["student_name"]
            data["test_curriculum"] = token_record["test_curriculum"]
            student_key = token_record["student_key"]

        # SEND FIRST EMAIL ONLY, used when parent clicks "Do Test Later"
        if send_email_only:
            expected_second_year = int(data.get("next_test_grade", 0) or 0)

            if not expected_second_year:
                return jsonify({
                    "success": False,
                    "error": "Missing next_test_grade for email-only flow"
                }), 400

            data["next_test_grade"] = expected_second_year

            # Email the stored first result without replacing the diagnostic set.
            record = get_first_test(student_key)
            if not record:
                return jsonify({"success": False, "error": "First test record not found"}), 404
            if record["test2_name"] or record["expected_second_year"] is None:
                return jsonify({"success": False, "error": "This diagnostic set is already complete."}), 409
            if (int(data["test_grade"]) != record["test1_year"]
                    or expected_second_year != record["expected_second_year"]
                    or str(data["test_curriculum"]).lower() != str(record["test_curriculum"]).lower()):
                return jsonify({"success": False, "error": "The continuation request does not match the stored diagnostic set."}), 400
            raw_score, raw_total = record["test1_raw"].split("/")
            data.update(parent_email=record["parent_email"], parent_name=record["parent_name"],
                        student_name=record["student_name"], test_curriculum=record["test_curriculum"],
                        test_grade=record["test1_year"], percentage=record["test1_score"],
                        score=raw_score, total=raw_total, school_grade=record["school_grade"])

            result = send_first_test_email(data)

            if result.get("success"):
                return jsonify({
                    "success": True,
                    "message": "First test email sent successfully",
                    "email": data["parent_email"],
                    "test_number": 1,
                    "email_only": True
                }), 200

            return jsonify({
                "success": False,
                "error": result.get("error", "Failed to send email"),
            }), 500

        # ACTUAL FIRST TEST SUBMISSION
        if is_first_test:
        
            if not school_grade_raw:
                return jsonify({
                    "success": False,
                    "error": "Missing required field: school_grade"
                }), 400
        
            grade_text = str(school_grade_raw).strip()
            if grade_text.casefold().startswith("year "):
                grade_text = grade_text[5:].strip()
            try:
                student_year = int(grade_text)
            except ValueError:
                return jsonify({
                    "success": False,
                    "error": "Enter the student's current year as a number, for example 6 or Year 6.",
                }), 400
            data["school_grade"] = str(student_year)

            # YEAR 5 SINGLE-TEST DIAGNOSTIC
            if student_year == 5 and int(data["test_grade"]) == 4:
                store_first_test(student_key, data, None)
                result = send_single_test_results_email(data)

                if result.get("success"):
                    return jsonify({
                    "success": True,
                    "message": "Single-test diagnostic completed successfully",
                    "email": data["parent_email"],
                    "test_number": 1,
                    "diagnostic_complete": True
                }), 200

                return jsonify({
                "success": False,
                "error": result.get("error", "Failed to send single-test results email")
            }), 500


            first_test_year = int(data["test_grade"])
            expected_second_year = calculate_expected_second_year(student_year, first_test_year)

            if expected_second_year is None:
                return jsonify({
                    "success": False,
                    "error": (
                        f"Invalid test year selected. Student year is {student_year}, "
                        f"test year is {first_test_year}. Expected {student_year - 1} or {student_year - 2}."
                    ),
                }), 400

            data["next_test_grade"] = expected_second_year

            # always store first test here
            store_first_test(student_key, data, expected_second_year)

            # same-session flow: store only, do not send email yet
            if bool(data.get("store_only", False)):
                return jsonify({
                    "success": True,
                    "message": "First test stored successfully without email",
                    "email": data["parent_email"],
                    "test_number": 1,
                    "stored_only": True,
                }), 200

            # delayed flow from backend, if ever used directly
            result = send_first_test_email(data)

            if result.get("success"):
                return jsonify({
                    "success": True,
                    "message": "First test email sent successfully",
                    "email": data["parent_email"],
                    "test_number": 1
                }), 200

            return jsonify({
                "success": False,
                "error": result.get("error", "Failed to send email"),
            }), 500

        # SECOND TEST
        first_test = get_first_test(student_key)
        if not first_test:
            return jsonify({
                "success": False,
                "error": "First test record not found"
            }), 404

        if first_test["test2_name"] or first_test["expected_second_year"] is None:
            return jsonify({"success": False, "error": "This diagnostic set is already complete. Its results have been preserved."}), 409
        expected_year = int(first_test["expected_second_year"])
        if int(data["test_grade"]) != expected_year:
            return jsonify({"success": False, "error": f"Incorrect second test. Please complete Year {expected_year}."}), 400
        if str(data["test_curriculum"]).lower() != str(first_test["test_curriculum"]).lower():
            return jsonify({"success": False, "error": "The second test must use the same curriculum as the first test."}), 400

        second_test = {
            "grade": data["test_grade"],
            "test_grade": data["test_grade"],
            "score": data["score"],
            "maxScore": data["total"],
            "total": data["total"],
            "percentage": data["percentage"],
            "test_curriculum": data["test_curriculum"],
            "student_name": data["student_name"],
            "parent_email": data["parent_email"],
            "parent_name": data.get("parent_name", "Parent")
        }
        
        print("FIRST TEST DATA:", first_test)
        print("SECOND TEST DATA:", second_test)
        store_second_test(student_key, data)
        result = send_combined_results_email(first_test, second_test)
        
        if result.get("success"):
            return jsonify({
                "success": True,
                "message": "Combined results email sent successfully",
                "email": data["parent_email"],
                "test_number": 2
            }), 200

        return jsonify({
            "success": False,
            "error": result.get("error", "Failed to send combined results email"),
        }), 500

    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 409
    except Exception as e:
        print(f"Error in submit_test: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 500

# ============================================================================
# ERROR HANDLERS
# ============================================================================

@app.errorhandler(404)
def not_found(error):
    return jsonify({"success": False, "error": "Endpoint not found"}), 404


@app.errorhandler(500)
def internal_error(error):
    return jsonify({"success": False, "error": "Internal server error"}), 500

# ============================================================================
# APPLICATION ENTRY POINT
# ============================================================================

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
