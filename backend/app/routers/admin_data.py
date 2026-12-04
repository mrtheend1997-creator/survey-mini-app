"""Admin: dashboard, responses viewer, results and Excel export."""

import hashlib
import hmac
import time as _time
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response as HttpResponse
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from ..auth import require_role
from ..config import get_settings
from ..db import get_db
from ..errors import ApiError
from ..models import Answer, Response, StoredFile, Survey, SurveyVersion, User
from ..services import audit, timing
from ..services.answers import readable
from ..services.excel import cached_workbook
from ..services.results import region_names, survey_results
from ..services import permissions as perms
from ..services.surveys import effective_status, get_survey_for, viewable_surveys_query

router = APIRouter(prefix="/api/admin", tags=["admin-data"])
staff = require_role("analyst")


def _tz() -> ZoneInfo:
    return ZoneInfo(get_settings().app_timezone)


def _day_start(d: date) -> datetime:
    # in UTC, so the bound also compares right where times are kept without a zone (SQLite)
    return datetime.combine(d, time.min, tzinfo=_tz()).astimezone(timezone.utc)


# A response counts as finished from its first submit on: `completed_at` is set then and kept,
# also while the respondent reopens it to change answers (its status is "in_progress" meanwhile).
DONE = Response.completed_at.is_not(None)
CHART_DAYS = 30


def _people(db: Session, ids: list[int], *conds) -> dict[int, int]:
    """Participants per survey: distinct people, not attempts.

    A signed-in respondent counts once however many times they started or repeated the survey.
    Anonymous responses keep no user, so each of them counts as one participant.
    """
    out: dict[int, int] = dict.fromkeys(ids, 0)
    if not ids:
        return out
    base = (Response.survey_id.in_(ids), *conds)
    named = select(Response.survey_id, func.count(func.distinct(Response.user_id))).where(*base, Response.user_id.is_not(None))
    anonymous = select(Response.survey_id, func.count(Response.id)).where(*base, Response.user_id.is_(None))
    for q in (named, anonymous):
        for sid, n in db.execute(q.group_by(Response.survey_id)):
            out[sid] += n
    return out


def _people_total(db: Session, ids: list[int], *conds) -> int:
    """Distinct people across the surveys: one person in three surveys is one participant."""
    if not ids:
        return 0
    base = (Response.survey_id.in_(ids), *conds)
    named = db.scalar(select(func.count(func.distinct(Response.user_id))).where(*base, Response.user_id.is_not(None))) or 0
    anonymous = db.scalar(select(func.count(Response.id)).where(*base, Response.user_id.is_(None))) or 0
    return named + anonymous


def _per_survey(db: Session, ids: list[int], *conds) -> dict[int, int]:
    out: dict[int, int] = dict.fromkeys(ids, 0)
    if ids:
        q = select(Response.survey_id, func.count(Response.id)).where(Response.survey_id.in_(ids), *conds)
        for sid, n in db.execute(q.group_by(Response.survey_id)):
            out[sid] = n
    return out


@router.get("/dashboard")
def dashboard(
    survey_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    user: User = Depends(staff),
    db: Session = Depends(get_db),
):
    """Dashboard numbers.

    Without dates the numbers are for all time (they must match the survey cards); the chart
    then shows the last 30 days. With dates: participants are the people who started or
    finished a response in the period, finished ones are those submitted in the period.
    """
    # only the surveys whose results this person may see
    surveys = [s for s in db.scalars(viewable_surveys_query(db, user)) if "results_view" in perms.survey_permissions(db, user, s)]
    if survey_id:
        if survey_id not in {s.id for s in surveys}:
            raise ApiError(403, "forbidden")
        surveys = [s for s in surveys if s.id == survey_id]
    ids = [s.id for s in surveys]

    # a timed response whose time ran out while the app was closed is finished (or closed) now
    for s in surveys:
        if s.time_limit_minutes:
            timing.expire_overdue(db, s)

    today = datetime.now(_tz()).date()
    all_time = date_from is None and date_to is None
    d_to = date_to or today
    d_from = date_from or (d_to - timedelta(days=CHART_DAYS - 1))
    if d_from > d_to:
        d_from, d_to = d_to, d_from
    lo, hi = _day_start(d_from), _day_start(d_to + timedelta(days=1))

    done_in_range = (DONE,) if all_time else (DONE, Response.completed_at >= lo, Response.completed_at < hi)
    active_in_range = () if all_time else (
        or_(and_(Response.started_at >= lo, Response.started_at < hi), and_(DONE, Response.completed_at >= lo, Response.completed_at < hi)),
    )

    # finished responses per day (computed in Python to stay database-agnostic and timezone-correct)
    series: dict[str, int] = {}
    d = d_from
    while d <= d_to:
        series[d.isoformat()] = 0
        d += timedelta(days=1)
    if ids:
        q = select(Response.completed_at).where(Response.survey_id.in_(ids), DONE, Response.completed_at >= lo, Response.completed_at < hi)
        for (dt,) in db.execute(q):
            key = timing.aware(dt).astimezone(_tz()).date().isoformat()
            if key in series:
                series[key] += 1

    status_counts: dict[str, int] = {"draft": 0, "active": 0, "paused": 0, "finished": 0}
    statuses = {s.id: effective_status(s) for s in surveys}
    for st in statuses.values():
        status_counts[st] = status_counts.get(st, 0) + 1

    participants = _people(db, ids, *active_in_range)
    finished_people = _people(db, ids, *done_in_range)
    finished = _per_survey(db, ids, *done_in_range)
    table = [
        {
            "id": s.id,
            "title_uz": s.title_uz,
            "title_ru": s.title_ru,
            "status": statuses[s.id],
            "participants": participants[s.id],
            "completed": finished[s.id],
            # share of the participants who finished: people, so repeated attempts can't pass 100 %
            "completion_rate": round(finished_people[s.id] * 100 / participants[s.id], 1) if participants[s.id] else 0.0,
        }
        for s in surveys
    ]
    table.sort(key=lambda r: (r["completed"], r["participants"]), reverse=True)

    return {
        "all_time": all_time,
        "date_from": d_from,
        "date_to": d_to,
        "kpi": {
            "total_surveys": len(ids),
            "active_surveys": sum(1 for st in statuses.values() if st == "active"),
            "participants": _people_total(db, ids, *active_in_range),
            "completed": sum(finished.values()),
            "today": sum(
                _per_survey(db, ids, DONE, Response.completed_at >= _day_start(today), Response.completed_at < _day_start(today + timedelta(days=1))).values()
            ),
        },
        "per_day": [{"day": k, "count": v} for k, v in series.items()],
        "status_counts": status_counts,
        "surveys": table,
    }


@router.get("/surveys/{survey_id}/results")
def results(survey_id: int, version_id: int | None = None, user: User = Depends(staff), db: Session = Depends(get_db)):
    s = get_survey_for(db, user, survey_id, "results_view")
    timing.expire_overdue(db, s)
    data = survey_results(db, s, version_id)
    data["versions"] = [
        {"id": v.id, "number": v.number, "created_at": v.created_at}
        for v in db.scalars(select(SurveyVersion).where(SurveyVersion.survey_id == s.id).order_by(SurveyVersion.number.desc()))
    ]
    data["title_uz"], data["title_ru"] = s.title_uz, s.title_ru
    return data


def _excel_response(db: Session, user: User, s: Survey, lang: str, version_id: int | None) -> HttpResponse:
    timing.expire_overdue(db, s)
    content = cached_workbook(db, s, lang, version_id)
    audit.log(db, user, "results.export", "survey", s.id, lang=lang)
    db.commit()
    filename = _file_name(s)
    return HttpResponse(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename={filename}; filename*=UTF-8''{quote(filename)}",
            # never keep an old copy anywhere on the way: each download must show today's data
            "Cache-Control": "no-store, max-age=0",
        },
    )


def _file_name(s: Survey) -> str:
    # seconds in the name, so a second download in the same minute isn't taken for the old file
    return f"fti-survey-{s.id}-{datetime.now(_tz()).strftime('%Y%m%d-%H%M%S')}.xlsx"


@router.get("/surveys/{survey_id}/export.xlsx")
def export_excel(
    survey_id: int,
    lang: str = Query("ru", pattern="^(uz|ru)$"),
    version_id: int | None = None,
    user: User = Depends(staff),
    db: Session = Depends(get_db),
):
    s = get_survey_for(db, user, survey_id, "export")
    return _excel_response(db, user, s, lang, version_id)


# Telegram's in-app download (WebApp.downloadFile) can't send our Authorization header,
# so the app first asks for a short-lived signed link.
LINK_TTL = 300
# a big survey on a sleeping free server can take a while, and Telegram first asks the user to confirm
EXPORT_LINK_TTL = 900


def _sign(payload: str) -> str:
    key = hashlib.sha256(("export:" + get_settings().bot_token).encode()).digest()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


@router.post("/surveys/{survey_id}/export-link")
def export_link(
    survey_id: int,
    lang: str = Query("ru", pattern="^(uz|ru)$"),
    version_id: int | None = None,
    user: User = Depends(staff),
    db: Session = Depends(get_db),
):
    s = get_survey_for(db, user, survey_id, "export")
    payload = f"{s.id}.{lang}.{version_id or 0}.{user.id}.{int(_time.time()) + EXPORT_LINK_TTL}"
    return {
        "url": f"/api/admin/export/{payload}.{_sign(payload)}",
        "file_name": _file_name(s),
    }


@router.get("/export/{token}")
def export_by_link(token: str, db: Session = Depends(get_db)):
    try:
        sid, lang, vid, uid, exp, sig = token.split(".")
        payload = ".".join((sid, lang, vid, uid, exp))
        ok = hmac.compare_digest(_sign(payload), sig) and int(exp) >= _time.time() and lang in ("uz", "ru")
    except ValueError:
        ok = False
    if not ok:
        raise ApiError(403, "forbidden")
    user = db.get(User, int(uid))
    if user is None or user.is_blocked:
        raise ApiError(403, "forbidden")
    s = get_survey_for(db, user, int(sid), "export")
    return _excel_response(db, user, s, lang, int(vid) or None)


@router.get("/surveys/{survey_id}/responses")
def list_responses(
    survey_id: int,
    status: str | None = Query(None, pattern="^(completed|in_progress|timed_out)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user: User = Depends(staff),
    db: Session = Depends(get_db),
):
    s = get_survey_for(db, user, survey_id, "results_view")
    timing.expire_overdue(db, s)
    q = select(Response).where(Response.survey_id == s.id)
    # a submitted response that is being changed right now still counts as finished
    if status == "completed":
        q = q.where(DONE)
    elif status:
        q = q.where(Response.status == status, Response.completed_at.is_(None))
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = list(db.scalars(q.order_by(Response.id.desc()).offset((page - 1) * page_size).limit(page_size)))
    versions = {v.id: v for v in db.scalars(select(SurveyVersion).where(SurveyVersion.survey_id == s.id))}
    anonymous = s.survey_type == "anonymous"
    out = []
    for r in rows:
        u = db.get(User, r.user_id) if (r.user_id and not anonymous) else None
        answered = db.scalar(select(func.count(Answer.id)).where(Answer.response_id == r.id)) or 0
        out.append(
            {
                "id": r.id,
                "status": "completed" if r.completed_at else r.status,
                "timed_out": r.timed_out,
                "started_at": r.started_at,
                "completed_at": r.completed_at,
                "version_number": versions[r.version_id].number if r.version_id in versions else None,
                "answered": answered,
                "question_count": len(versions[r.version_id].snapshot.get("questions", [])) if r.version_id in versions else 0,
                "respondent": None
                if anonymous
                else {
                    "name": (r.respondent_info or {}).get("full_name") or (u.full_name if u else ""),
                    "username": u.username if u else "",
                    "phone": (r.respondent_info or {}).get("phone", ""),
                },
            }
        )
    return {"total": total, "page": page, "page_size": page_size, "items": out, "anonymous": anonymous}


@router.get("/responses/{response_id}")
def response_detail(response_id: int, lang: str = Query("ru", pattern="^(uz|ru)$"), user: User = Depends(staff), db: Session = Depends(get_db)):
    r = db.get(Response, response_id)
    if r is None:
        raise ApiError(404, "not_found")
    s: Survey = get_survey_for(db, user, r.survey_id, "results_view")
    version = db.get(SurveyVersion, r.version_id)
    answers = {a.question_id: a.value for a in db.scalars(select(Answer).where(Answer.response_id == r.id))}
    anonymous = s.survey_type == "anonymous"
    u = db.get(User, r.user_id) if (r.user_id and not anonymous) else None
    questions = [q for q in version.snapshot.get("questions", []) if q["qtype"] not in ("info", "section")]
    regions = region_names(db) if any(q["qtype"] == "region" for q in questions) else {}
    return {
        "id": r.id,
        "survey_id": s.id,
        "status": r.status,
        "started_at": r.started_at,
        "completed_at": r.completed_at,
        "version_number": version.number,
        "respondent": None
        if anonymous
        else {
            "name": (r.respondent_info or {}).get("full_name") or (u.full_name if u else ""),
            "username": u.username if u else "",
            "phone": (r.respondent_info or {}).get("phone", ""),
        },
        "items": [
            {
                "question_id": q["id"],
                "text_uz": q["text_uz"],
                "text_ru": q["text_ru"],
                "answer": readable(q, answers.get(q["id"]), lang, regions),
                # answered / not_applicable (the route skipped it) / empty (optional, left blank)
                "status": "not_applicable"
                if q["id"] in (r.skipped or [])
                else ("answered" if answers.get(q["id"]) is not None else "empty"),
                "files": (answers.get(q["id"]) or {}).get("files", []) if q["qtype"] == "file" else [],
            }
            for q in questions
        ],
    }


# ---------------------------------------------------------------- files attached to answers


@router.post("/responses/{response_id}/file-link")
def answer_file_link(response_id: int, key: str = Query(..., max_length=128), user: User = Depends(staff), db: Session = Depends(get_db)):
    """Short-lived signed link to a file a respondent attached (opened by Telegram's downloader)."""
    r = db.get(Response, response_id)
    if r is None:
        raise ApiError(404, "not_found")
    get_survey_for(db, user, r.survey_id, "results_view")
    row = db.get(StoredFile, key)
    if row is None or not key.startswith(f"answer/{r.id}/"):
        raise ApiError(404, "not_found")
    payload = f"{r.id}.{key.rsplit('/', 1)[-1]}.{user.id}.{int(_time.time()) + LINK_TTL}"
    return {"url": f"/api/admin/answer-file/{payload}.{_sign(payload)}", "file_name": row.name or key.rsplit("/", 1)[-1]}


@router.get("/answer-file/{token}")
def answer_file(token: str, db: Session = Depends(get_db)):
    try:
        rid, name, ext, uid, exp, sig = token.split(".")
        payload = ".".join((rid, name, ext, uid, exp))
        ok = hmac.compare_digest(_sign(payload), sig) and int(exp) >= _time.time()
    except ValueError:
        ok = False
    if not ok:
        raise ApiError(403, "forbidden")
    user = db.get(User, int(uid))
    r = db.get(Response, int(rid))
    if user is None or user.is_blocked or r is None:
        raise ApiError(403, "forbidden")
    get_survey_for(db, user, r.survey_id, "results_view")
    row = db.get(StoredFile, f"answer/{r.id}/{name}.{ext}")
    if row is None:
        raise ApiError(404, "not_found")
    filename = row.name or f"{name}.{ext}"
    return HttpResponse(
        row.content,
        media_type=row.content_type,
        headers={
            "Content-Disposition": f"attachment; filename=file.{ext}; filename*=UTF-8''{quote(filename)}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )
