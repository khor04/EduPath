from flask import Blueprint, render_template, request, jsonify
from flask_login import login_required, current_user
from models.transcript import Transcript
from models.semester import Semester
from models.course import Course
from models.target_cgpa import TargetCGPA
from extensions import db, limiter
from datetime import datetime
from zoneinfo import ZoneInfo
import json
from dotenv import load_dotenv
from google.api_core.exceptions import ResourceExhausted
from services.gemini_service import generate_academic_plan
from services.cgpa_services import calculate_cgpa_credits, simulate_cgpa, detect_trend, determine_feasibility, find_missing_semesters

analysis_bp = Blueprint("analysis", __name__)

load_dotenv()

@analysis_bp.route("/analysis")
@login_required
def analysis():

    semesters = (
        Semester.query
        .join(Transcript, Semester.transcript_id == Transcript.transcript_id)
        .filter(Transcript.user_id == current_user.user_id)
        .all()
    )

    semesters = sorted(
        semesters,
        key=lambda s:(
            s.academic_session,
            s.semester_no
        )
    )

    # GPA trend chart data
    graded_semesters = [s for s in semesters if s.semester_gpa is not None]
    gpa_labels = [
        f"Sem {s.semester_no} ({s.academic_session})"
        for s in graded_semesters
    ]
    gpa_values = [float(s.semester_gpa) for s in graded_semesters]
    performance_trend = detect_trend([
        {"gpa": float(s.semester_gpa)}
        for s in graded_semesters
    ])

    # Latest CGPA and completed credits
    cgpa_result = calculate_cgpa_credits(current_user.user_id)

    current_cgpa = cgpa_result["cgpa"]
    current_credits = cgpa_result["credits"]


    # Sent back verbatim as the AI planner's `history`, where
    # /generate-ai-plan writes each entry into the prompt as
    # "Sem {semester}: {gpa} ({credits} credits)". "semester" carries
    # the session too, since semester_no alone repeats every year
    # (Sem 1, Sem 2, Sem 1, ...), and "credits" was previously missing
    # altogether, so every past semester reached Gemini as "0 credits".
    semester_history = []

    for sem in graded_semesters:
        semester_history.append({
            "semester" : f"{sem.semester_no} ({sem.academic_session})",
            "gpa" : float(sem.semester_gpa or 0),
            "credits" : int(sum(float(c.credit_hour or 0) for c in sem.courses)),
        })

    return render_template(
        "analysis.html",
        active_page="analysis",
        semesters=semesters,   
        gpa_labels=gpa_labels,
        gpa_values=gpa_values,
        performance_trend=performance_trend,
        missing_semesters=find_missing_semesters(semesters),
        current_cgpa=current_cgpa,
        current_credits=current_credits,
        semester_history=json.dumps(semester_history)
    )

@analysis_bp.route("/save-target-cgpa", methods=["POST"])
@login_required
def save_target_cgpa():

    data = request.get_json()

    if not data:
        return jsonify({
            "success": False,
            "message": "No target CGPA data received."
        })

    target_cgpa = float(data.get("target_cgpa") or 0)
    required_gpa = float(data.get("required_gpa") or 0)
    remaining_credits = int(data.get("remaining_credits") or 0)
    # Validation
    if target_cgpa <= 0:
        return jsonify({
            "success": False,
            "message": "Invalid target CGPA."
        })

    if remaining_credits <= 0:
        return jsonify({
            "success": False,
            "message": "Remaining credits must be greater than 0."
        })

    # Same shared feasibility rule used everywhere else (AI Planner,
    # chatbot, Report) -- derived from the student's real, stored CGPA
    # and credits rather than trusting client-submitted values, and
    # using the same 2dp-consistent comparison so this can never again
    # reject a save the Requirement Analysis panel just called
    # "Achievable". Trend doesn't affect the Impossible/Achievable
    # boundary (only the Challenging/Very Challenging bands beyond
    # it), so a neutral placeholder is fine here.
    cgpa_result = calculate_cgpa_credits(current_user.user_id)
    feasibility = determine_feasibility(
        current_cgpa=cgpa_result["cgpa"],
        current_credits=cgpa_result["credits"],
        target_cgpa=target_cgpa,
        remaining_sems_credits=[remaining_credits],
        trend="Stable",
        required_gpa=required_gpa,
    )

    if feasibility == "Impossible":
        return jsonify({
            "success": False,
            "message": "Target CGPA plan cannot be saved because the goal is not achievable."
        })

    try:

        # Capped the same way as prompt_required_gpa below, and for the
        # same reason: feasibility != "Impossible" is already guaranteed
        # at this point (see the early return above), so a raw
        # required_gpa above 4.00 here is only ever a rounding artifact,
        # never a real "impossible" case. Saving it uncapped is exactly
        # what leaked "requires an average GPA of 4.02" onto the
        # Dashboard's Performance Alert, the PDF/JSON report, and the AI
        # chatbot's context (services/cgpa_services.py,
        # services/report_services.py, services/chat_services.py all read
        # this same stored column directly) even while every one of those
        # surfaces treats the plan as achievable.
        stored_required_gpa = round(min(required_gpa, 4.0), 2)

        # ================================
        # UPDATE EXISTING TARGET PLAN
        # OR CREATE NEW TARGET PLAN
        # ================================
        existing_target = TargetCGPA.query.filter_by(
            user_id=current_user.user_id
        ).first()

        if existing_target:

            existing_target.target_cgpa = target_cgpa
            existing_target.required_gpa = stored_required_gpa
            existing_target.remaining_credits = remaining_credits
            existing_target.updated_at = datetime.now(ZoneInfo("Asia/Kuala_Lumpur"))

        else:

            target = TargetCGPA(
                user_id=current_user.user_id,
                target_cgpa=target_cgpa,
                required_gpa=stored_required_gpa,
                remaining_credits=remaining_credits,
                updated_at=datetime.now(ZoneInfo("Asia/Kuala_Lumpur"))
            )

            db.session.add(target)

        db.session.commit()

        return jsonify({
            "success": True,
            "message": "Target CGPA plan saved successfully."
        })

    except Exception as e:

        db.session.rollback()

        return jsonify({
            "success": False,
            "message": f"Failed to save target CGPA plan: {str(e)}"
        })


@analysis_bp.route("/api/my-courses")
@login_required
def my_courses():

    courses = (
        db.session.query(Course)
        .join(Semester, Course.semester_id == Semester.semester_id)
        .join(Transcript, Semester.transcript_id == Transcript.transcript_id)
        .filter(Transcript.user_id == current_user.user_id)
        .order_by(
            Semester.academic_session,
            Semester.semester_no,
            Course.course_code
        )
        .all()
    )

    return jsonify([
        {
            "course_id": c.course_id,
            "course_code": c.course_code,
            "course_name": c.course_name,
            "credit_hour": c.credit_hour,
            "grade": c.grade
        }
        for c in courses
    ])


@analysis_bp.route("/api/simulate-cgpa", methods=["POST"]) #handle per-course CGPA simulator requests 
def simulate_cgpa_route():

    data = request.get_json()

    if not data or "entries" not in data:
        return jsonify({
            "success": False,
            "message": "No simulation data received."
        })

    entries = data["entries"]

    if not entries:
        return jsonify({
            "success": False,
            "message": "Add at least one course to simulate."
        })

    try:
        current = calculate_cgpa_credits(current_user.user_id)
        projected = simulate_cgpa(current_user.user_id, entries)

        return jsonify({
            "success": True,
            "current_cgpa": current["cgpa"],
            "projected_cgpa": projected["cgpa"],
            "change": round(projected["cgpa"] - current["cgpa"], 2)
        })

    except ValueError as e:
        return jsonify({
            "success": False,
            "message": str(e)
        })

    except Exception as e:
        return jsonify({
            "success": False,
            "message": f"Failed to simulate CGPA: {str(e)}"
        })


@analysis_bp.route("/generate-ai-plan", methods=["POST"])
@login_required
# Each plan is one Gemini request, billed against a daily quota shared
# with the chatbot and every student's course classification -- so this
# needs its own limit rather than the (deliberately generous) default
# meant for page views. Regenerating a plan a few times while adjusting
# credits is normal; dozens an hour would quietly eat the quota that
# everyone else's Dashboard depends on.
@limiter.limit("5 per minute; 20 per hour", key_func=lambda: current_user.get_id())
def generate_ai_plan():

    try:

        data = request.get_json()
        history = data.get("history", [])
        remaining_semesters = data.get("remainingSemesters", [])
        target_cgpa = data.get("targetCGPA")
        required_gpa = float(data.get("requiredGPA") or 0)
        current_cgpa = data.get("currentCGPA")
        current_credits = data.get("currentCredits")

        trend = detect_trend(history)
        remaining_sems_credits = [s.get("credits", 0) for s in remaining_semesters]
        feasibility = determine_feasibility(
            current_cgpa=float(current_cgpa),
            current_credits=float(current_credits),
            target_cgpa=float(target_cgpa),
            remaining_sems_credits=remaining_sems_credits,
            trend=trend,
            required_gpa=required_gpa

        )

        # Capped for the prompt below once feasibility isn't
        # "Impossible" -- otherwise the prompt would tell Gemini
        # "Required average GPA: 4.02" right next to "Feasibility:
        # Achievable", which is the exact same contradiction this
        # whole fix is closing, just moved into the AI's input instead
        # of the student's screen.
        prompt_required_gpa = required_gpa if feasibility == "Impossible" else min(required_gpa, 4.0)

        trend_meanings = {
            "Insufficient Data": "At least two semester GPAs are needed to determine a performance trend.",
            "Improving":          "GPA has been consistently rising across most semesters.",
            "Slightly Improving": "GPA shows a small but consistent upward movement.",
            "Stable":             "GPA has remained relatively consistent with no clear direction.",
            "Volatile":           "GPA fluctuates significantly up and down between semesters.",
            "Slightly Declining": "GPA shows a small but consistent downward movement.",
            "Declining":          "GPA has been consistently dropping across most semesters.",
        }

        prompt = """You are an academic advisor AI helping a Malaysian university student
plan their remaining semesters realistically.

Student past performance:
"""

        for sem in history:
            prompt += (
                f"\n- Sem {sem.get('semester', '-')}: "
                f"{sem.get('gpa', 0)} ({sem.get('credits', 0)} credits)"
            )

        prompt += f"""

System Detected Trend: {trend}
Trend Meaning: {trend_meanings.get(trend, "")}
System Calculated Feasibility: {feasibility}

Current CGPA: {current_cgpa}
Current Credits: {current_credits}

Target CGPA: {target_cgpa}
Required average GPA for remaining credits: {prompt_required_gpa}

Remaining semesters:
"""

        for sem in remaining_semesters:
            prompt += (
                f"\n- Semester {sem.get('sem', '-')}: "
                f"{sem.get('credits', 0)}"
            )

        prompt += """

Rules:
1. Distribute GPA conservatively.
2. Distribute GPA targets according to semester credit weight and overall CGPA impact.
3. Avoid assigning disproportionately high GPA targets to lower-credit semesters solely to compensate for higher-credit semesters.
4. Maintain balanced and realistic GPA targets across all semesters.
5. Keep GPA targets realistic and achievable based on the student's trend.
6. No GPA target may exceed 4.00.
7. Do not generate trend or feasibility values. They are provided by the system.
8. The weighted average GPA across all remaining semesters must be approximately equal to the required GPA.

Advice rules — follow STRICTLY:
9. Write advice as EXACTLY 4 bullet points, each starting with "•".
10. Each bullet point must be ONE sentence only, no sub-points.
11. Follow this exact structure for the 4 points:
    • Point 1: State the student's trend and what it means for their goal.
    • Point 2: Mention the heaviest semester and why it matters most for CGPA.
    • Point 3: Give one specific study/performance tip relevant to their situation.
    • Point 4: End with an encouraging but realistic closing statement about feasibility.
12. Do NOT include calculations, raw numbers outside context, or extra paragraphs.

Return JSON only:

{
  "trend": "",
  "feasibility": "",
  "semesters": [
    {
      "sem": 0,
      "credits": 0,
      "minimumGPARequired": 0
    }
  ],
  "advice": ""
}
"""

        result = generate_academic_plan(prompt)
        result["trend"] = trend
        result["feasibility"] = feasibility

        return jsonify(result)

    # Standardized, user-facing messages -- the real exception (which
    # can contain Gemini's raw quota/error text, URLs, internal
    # metrics, etc.) is logged server-side only, never returned as-is.
    # renderAIResult() on the client already shows whatever "message"
    # comes back here via a plain alert() when there's no "semesters"
    # array in the response, so no frontend change is needed.
    except ResourceExhausted as e:
        print("AI plan generation rate-limited:", e)
        return jsonify({
            "success": False,
            "message": "The AI planner has hit its usage limit. Please try again in a minute."
        }), 429

    except Exception as e:
        print("AI plan generation error:", type(e).__name__, ":", e)
        return jsonify({
            "success": False,
            "message": "Failed to generate the AI plan. Please try again."
        }), 500