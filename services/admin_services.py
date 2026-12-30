from collections import Counter, defaultdict

from sqlalchemy.orm import joinedload

from extensions import db
from models.users import User
from models.semester import Semester
from models.transcript import Transcript
from models.contact import ContactMessage
from models.career_recommendation import CareerRecommendation
from models.target_cgpa import TargetCGPA
from models.tracked_course import TrackedCourse
from services.cgpa_services import detect_trend, FAIL_GRADES, GRADE_POINTS
from services.course_stats_services import compute_course_stats

INSUFFICIENT_DATA = "Insufficient Data"

# Display order, best -> worst, with the no-verdict bucket last.
TREND_DESCRIPTIONS = {
    "Improving": "GPA rose overall and at least 75% of changes were increases.",
    "Slightly Improving": "GPA rose by at least 0.05 points per semester on average, but fewer than 75% of changes were increases.",
    "Stable": "The average change was under 0.05 points in either direction and no stronger pattern applied.",
    "Volatile": "GPA rose and fell. The largest rise and largest drop together exceeded 0.50 points.",
    "Slightly Declining": "GPA fell by at least 0.05 points per semester on average, but fewer than 75% of changes were decreases.",
    "Declining": "GPA fell overall and at least 75% of changes were decreases.",
    INSUFFICIENT_DATA: "Only one semester GPA is available. A trend needs at least two.",
}
TREND_LABELS = list(TREND_DESCRIPTIONS)

# "Volatile" is intentionally not in here: an unstable GPA pattern isn't
# the same claim as a downward one.
DECLINING_LABELS = ("Slightly Declining", "Declining")


def get_contact_messages():
    return (
        ContactMessage.query
        .options(joinedload(ContactMessage.user))
        .order_by(ContactMessage.created_at.desc())
        .all()
    )


def get_platform_stats():
    # These stats describe student adoption of the system, so admin
    # accounts are excluded throughout -- an admin is provisioned with
    # placeholder faculty/programme/batch ("N/A", see
    # scripts/create_admin.py) since it never goes through /signup,
    # and would otherwise show up as a fake "N/A" faculty/programme
    # category or inflate the verified-user count.
    students = User.query.filter_by(is_admin=False)

    total_users = students.count()
    verified_users = students.filter_by(is_verified=True).count()
    unverified_users = total_users - verified_users
    transcript_users = (
        db.session.query(Transcript.user_id)
        .join(User, User.user_id == Transcript.user_id)
        .filter(User.is_admin == False)
        .distinct()
        .count()
    )

    career_users = (
        db.session.query(CareerRecommendation.user_id)
        .distinct()
        .count()
    )
    target_cgpa_users = (
        db.session.query(TargetCGPA.user_id)
        .join(User, User.user_id == TargetCGPA.user_id)
        .filter(User.is_admin == False)
        .distinct()
        .count()
    )
    grade_tracker_users = (
        db.session.query(TrackedCourse.user_id)
        .join(User, User.user_id == TrackedCourse.user_id)
        .filter(User.is_admin == False)
        .distinct()
        .count()
    )

    users_by_programme = dict(
        db.session.query(User.programme, db.func.count(User.user_id))
        .filter(User.is_admin == False)
        .group_by(User.programme)
        .order_by(db.func.count(User.user_id).desc())
        .all()
    )

    users_by_faculty = dict(
        db.session.query(User.faculty, db.func.count(User.user_id))
        .filter(User.is_admin == False)
        .group_by(User.faculty)
        .order_by(db.func.count(User.user_id).desc())
        .all()
    )

    # Tri-state, same as User.benchmark_consent itself -- "declined"
    # and "hasn't decided yet" are different signals for an admin
    # (e.g. a large "not yet decided" group suggests students aren't
    # discovering the consent prompt, not that they're rejecting it).
    benchmark_participation = {
        "Consented": students.filter_by(benchmark_consent=True).count(),
        "Declined": students.filter_by(benchmark_consent=False).count(),
        "Not yet decided": students.filter(User.benchmark_consent.is_(None)).count(),
    }

    return {
        "total_users": total_users,
        "verified_users": verified_users,
        "unverified_users": unverified_users,
        "transcript_users": transcript_users,
        "transcript_percent": (
            round(transcript_users / total_users * 100) if total_users else 0
        ),
        "career_users": career_users,
        "target_cgpa_users": target_cgpa_users,
        "target_cgpa_percent": (
            round(target_cgpa_users / total_users * 100) if total_users else 0
        ),
        "grade_tracker_users": grade_tracker_users,
        "grade_tracker_percent": (
            round(grade_tracker_users / total_users * 100) if total_users else 0
        ),
        "users_by_programme": users_by_programme,
        "users_by_faculty": users_by_faculty,
        "benchmark_participation": benchmark_participation,
    }


def get_trend_filter_options():
    """Programmes / batches that actually have students, for the filter dropdowns."""
    def distinct(column):
        rows = (
            db.session.query(column)
            .filter(User.is_admin == False)
            .distinct()
            .order_by(column)
            .all()
        )
        return [value for (value,) in rows]

    return {"programmes": distinct(User.programme), "batches": distinct(User.batch)}


def get_trend_summary(programme=None, batch=None):
    """Count each non-admin student with at least one semester GPA once."""
    query = (
        db.session.query(
            Transcript.user_id,
            Semester.academic_session,
            Semester.semester_no,
            Semester.semester_gpa,
        )
        .join(Transcript, Semester.transcript_id == Transcript.transcript_id)
        .join(User, Transcript.user_id == User.user_id)
        .filter(User.is_admin == False, Semester.semester_gpa != None)
    )
    if programme:
        query = query.filter(User.programme == programme)
    if batch:
        query = query.filter(User.batch == batch)

    histories = defaultdict(list)
    for user_id, session, semester_no, gpa in query.all():
        histories[user_id].append((session, semester_no, float(gpa)))

    counts = Counter({label: 0 for label in TREND_LABELS})
    for semesters in histories.values():
        semesters.sort(key=lambda s: (s[0], s[1]))
        counts[detect_trend([{"gpa": gpa} for _, _, gpa in semesters])] += 1

    largest = max(counts.values()) or 1
    return {
        "total_students": len(histories),
        "declining_display": str(sum(counts[label] for label in DECLINING_LABELS)),
        "rows": [
            {"label": label, "description": TREND_DESCRIPTIONS[label], "display": str(counts[label]),
             "bar_pct": round(counts[label] / largest * 100)}
            for label in TREND_LABELS
        ],
    }



# ---------------------------------------------------------------------------
# Course Difficulty
# ---------------------------------------------------------------------------

# Sort key for each choice in the dropdown. Ties always fall back to the
# course code so the order is stable between page loads.
COURSE_SORTS = {
    "fail_rate": ("Highest fail rate", lambda r: (-r["fail_rate"], r["course_code"])),
    "avg": ("Lowest average grade", lambda r: (r["avg_grade_point"], r["course_code"])),
    "students": ("Most students", lambda r: (-r["sample_size"], r["course_code"])),
    "code": ("Course code", lambda r: r["course_code"]),
}
DEFAULT_COURSE_SORT = "fail_rate"


def _build_grade_bands():
    """
    Segments of the grade-spread bar, best -> worst, built from
    GRADE_POINTS/FAIL_GRADES so the bar can't drift from the rules the
    rest of the app uses. Every grade in FAIL_GRADES goes in one "Fail"
    segment whatever its letter (C- is a fail here), which makes the red
    segment exactly the fail-rate figure. The other grades group by
    letter: A, B, C.
    """
    bands = {}
    for grade in GRADE_POINTS:
        key = "Fail" if grade in FAIL_GRADES else grade[0]
        bands.setdefault(key, []).append(grade)
    return [
        {"key": key, "grades": grades, "label": f"{key} ({', '.join(grades)})"}
        for key, grades in bands.items()
    ]


GRADE_BANDS = _build_grade_bands()


def get_course_filter_options():
    """
    Programmes and sessions that actually have student transcripts, for
    the Course Difficulty dropdowns (newest session first).
    """
    pool = (
        db.session.query(User.programme)
        .join(Transcript, Transcript.user_id == User.user_id)
        .join(Semester, Semester.transcript_id == Transcript.transcript_id)
        .filter(User.is_admin == False)
    )
    return {
        "programmes": [p for (p,) in pool.distinct().order_by(User.programme).all()],
        "sessions": [
            s for (s,) in pool.with_entities(Semester.academic_session)
            .distinct().order_by(Semester.academic_session.desc()).all()
        ],
        "sorts": {key: label for key, (label, _) in COURSE_SORTS.items()},
    }


def get_course_difficulty(programme=None, session=None, sort=DEFAULT_COURSE_SORT):
    """
    Per-course grade spread and fail rate for the staff Course
    Difficulty view (see compute_course_stats() for exactly what is
    counted and why the fail rate can only understate).
    """
    every_course = compute_course_stats(
        programme=programme, session=session, min_students=1, consenting_only=False
    )
    every_course.sort(key=COURSE_SORTS.get(sort, COURSE_SORTS[DEFAULT_COURSE_SORT])[1])

    rows = []
    for course in every_course:
        n = course["sample_size"]
        bands = []
        for band in GRADE_BANDS:
            count = sum(course["distribution"][g] for g in band["grades"])
            bands.append({
                "key": band["key"],
                "label": band["label"],
                "count": count,
                "pct": round(100 * count / n, 1),
            })
        rows.append({**course, "bands": bands})

    return {
        "rows": rows,
        "bands": GRADE_BANDS,
        "fail_grades": [g for g in GRADE_POINTS if g in FAIL_GRADES],
    }
