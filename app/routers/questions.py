import json
import logging
from datetime import datetime, timezone

import pymupdf
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy import and_, func
from sqlalchemy import inspect as sa_inspect
from app import models, schemas
from app import image_service as imgs  # IMAGES
from app.database import get_db
from app import textbook_extract as tbx  # TEXTBOOK PDF -> JSON
from app.models import Question, QuestionTranslation
from app.schemas import QuestionTranslationIn, QuestionTranslationOut, QuestionOut, QuestionListOut
from app.routers.translate import translate_text  # <-- adjust path if translate.py lives elsewhere
from app.routers.question_images import (  # IMAGES
    add_imported_images,
    delete_question_images,
    folder_from_ids,
    move_question_images,
    question_folder,
)
import re
from pydantic import BaseModel

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/questions", tags=["Questions"]) 

# Level of a main question. In your tables chapters are level 1 and subchapters
# level 2, so change this to 3 if questions should continue that numbering.
MAIN_QUESTION_LEVEL = 1

# Languages filled in automatically when a question is created. Add more here.
AUTO_TRANSLATE_LANGUAGES = ("ta",)


def _set_level(db: Session, data: dict) -> None:
    """Main questions get MAIN_QUESTION_LEVEL; a sub-question is one level below its parent."""
    if data.get("parent_id"):
        parent = db.get(models.Question, data["parent_id"])
        if not parent:
            raise HTTPException(422, "Parent question not found")
        data["level_no"] = (parent.level_no or MAIN_QUESTION_LEVEL) + 1
    else:
        data["level_no"] = MAIN_QUESTION_LEVEL


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        reason = str(getattr(exc, "orig", exc))
        logger.error("Commit failed: %s", reason)
        raise HTTPException(422, f"Database rejected the save: {reason[:300]}")


def _clean_exercise(value) -> str | None:
    return (value or "").strip() or None


def _only_columns(data: dict) -> dict:
    """Keep only keys that are real columns on Question, so extra fields cannot crash a save."""
    cols = {a.key for a in sa_inspect(models.Question).mapper.column_attrs}
    return {k: v for k, v in data.items() if k in cols}


def _next_sort_order(db: Session, chapter_id, exercise_no, parent_id) -> int:
    """Next free position among questions with the same chapter, exercise and parent."""
    query = db.query(func.coalesce(func.max(models.Question.sort_order), 0)).filter(
        models.Question.chapter_id == chapter_id
    )
    query = query.filter(
        models.Question.exercise_no.is_(None) if exercise_no is None else models.Question.exercise_no == exercise_no
    )
     
    return (query.scalar() or 0) + 1


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).lower()

# ---------------------------------------------------------------- translations
# (helpers are defined before the routes that use them)

def db_list_question_translations(db: Session, question_id: int):
    return (
        db.query(QuestionTranslation)
        .filter(QuestionTranslation.question_id == question_id)
        .order_by(QuestionTranslation.lang_code)
        .all()
    )


def db_get_question_translation(db: Session, question_id: int, lang_code: str):
    return db.get(QuestionTranslation, (question_id, lang_code))


def db_upsert_question_translation(db, question_id, lang_code, text, user):
    now = datetime.now(timezone.utc)
    row = db_get_question_translation(db, question_id, lang_code)
    if row is None:
        row = QuestionTranslation(
            question_id=question_id,
            lang_code=lang_code,
            created_by=user,
            created_on=now,
        )
        db.add(row)
    row.question_text = text
    row.modified_by = user
    row.modified_on = now
    db.commit()
    db.refresh(row)
    return row


def db_delete_question_translation(db, question_id, lang_code) -> bool:
    row = db_get_question_translation(db, question_id, lang_code)
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


def _auto_translate(db: Session, question: models.Question) -> None:
    """Fill translations for a new question. Never fails the create."""
    for lang in AUTO_TRANSLATE_LANGUAGES:
        try:
            text, _ = translate_text(db, question.question_text, lang)
            db_upsert_question_translation(db, question.question_id, lang, text, "auto")
        except Exception as exc:
            db.rollback()
            logger.warning("auto-translate to %s failed for question %s: %s", lang, question.question_id, exc)


# ---------------------------------------------------------------- questions

@router.post("/", response_model=schemas.QuestionOut, status_code=201)
def create_question(question: schemas.QuestionCreate, db: Session = Depends(get_db)):
    data = question.model_dump()
    # adminApi.create sends created_by; fall back to modified_by if it is missing
    data["created_by"] = data.get("created_by") or data.get("modified_by")
    _set_level(db, data)
    data["exercise_no"] = _clean_exercise(data.get("exercise_no"))
    if data.get("sort_order") is None:  # left blank: put it last in its exercise
        data["sort_order"] = _next_sort_order(
            db, data.get("chapter_id"), data["exercise_no"], data.get("parent_id")
        )
    db_question = models.Question(**_only_columns(data))
    db.add(db_question)
    _commit(db)
    db.refresh(db_question)

    # English is saved; now fill the Tamil (and other) translations.
    # If translation fails the question is still created and can be edited later.
    _auto_translate(db, db_question)
    return db_question


@router.get("/", response_model=list[schemas.QuestionOut])
def list_questions(
    subchapter_id: int | None = None,
    chapter_id: int | None = None,
    skip: int = 0,
    limit: int = Query(5000, le=10000),
    db: Session = Depends(get_db),
):
    query = db.query(models.Question)
    if subchapter_id is not None:
        query = query.filter(models.Question.subchapter_id == subchapter_id)
    if chapter_id is not None:
        query = query.filter(models.Question.chapter_id == chapter_id)
    return (
        query.order_by(
            models.Question.exercise_no,
            models.Question.sort_order,
            models.Question.question_id,
        )
        .offset(skip)
        .limit(limit)
        .all()
    )


# Question list for one subchapter, with the translated text for `lang`.
# It must stay ABOVE "/{question_id}" so "by-subchapter" is not read as an id.
@router.get("/by-subchapter", response_model=list[QuestionListOut])
def list_questions_by_subchapter(subchapter_id: int, lang: str = "en", db: Session = Depends(get_db)):
    rows = (
        db.query(Question, QuestionTranslation.question_text.label("t_text"))
        .outerjoin(
            QuestionTranslation,
            and_(
                QuestionTranslation.question_id == Question.question_id,
                QuestionTranslation.lang_code == lang,
            ),
        )
        .filter(Question.subchapter_id == subchapter_id)
        .order_by(Question.question_id)
        .all()
    )
    return [
        {
            "question_id": q.question_id,
            "question_text": q.question_text,            # English original
            "display_text": t_text or q.question_text,   # translated text if present
            "has_translation": t_text is not None,
        }
        for q, t_text in rows
    ]


# Trailing slash on purpose: adminApi.create('questions/bulk', ...) calls
# /admin/questions/bulk/ , so this avoids a 307 redirect.
@router.post("/bulk/", response_model=schemas.QuestionImportResult, status_code=201)
def import_questions(payload: schemas.QuestionImportRequest, db: Session = Depends(get_db)):
    who = payload.created_by or payload.modified_by
    created = 0
    updated = 0
    errors: list[dict] = []
    next_order: dict = {}

    # Existing main questions of this chapter, grouped by (exercise, text).
    # Each match is used once, so two identical rows in one file still
    # map to two different questions.
    existing: dict = {}
    for q in (
        db.query(models.Question)
        .filter(models.Question.chapter_id == payload.chapter_id,
                models.Question.parent_id.is_(None))
        .order_by(models.Question.sort_order)
        .all()
    ):
        existing.setdefault((_clean_exercise(q.exercise_no), _norm(q.question_text)), []).append(q)

    for position, row in enumerate(payload.items, start=2):
        row_no = row.row or position
        text = (row.question_text or "").strip()
        if not text:
            errors.append({"row": row_no, "reason": "Question is empty"})
            continue

        exercise = _clean_exercise(row.exercise_no)
        translation = (row.language_translation or "").strip() or None
        match_list = existing.get((exercise, _norm(text)))

        try:
            with db.begin_nested():
                if match_list:
                    # ---- UPDATE existing question ----
                    q = match_list.pop(0)
                    q.question_text = text
                    q.language_translation = translation
                    q.modified_by = payload.modified_by or who
                    db.flush()
                    updated += 1
                    # Images are not re-added on update, to avoid duplicates.
                    continue

                # ---- INSERT new question ----
                key = (payload.chapter_id, exercise)
                if key in next_order:
                    next_order[key] += 1
                else:
                    next_order[key] = _next_sort_order(db, payload.chapter_id, exercise, None)

                data = dict(
                    exercise_no=exercise,
                    sort_order=next_order[key],
                    class_id=payload.class_id,
                    subject_id=payload.subject_id,
                    medium_id=payload.medium_id,
                    chapter_id=payload.chapter_id,
                    question_text=text,
                    language_translation=translation,
                    created_by=who,
                    modified_by=payload.modified_by or who,
                )
                _set_level(db, data)
                new_question = models.Question(**_only_columns(data))
                db.add(new_question)
                db.flush()

                image_cell = getattr(row, "images", None)
                if image_cell:
                    folder = folder_from_ids(payload.class_id, payload.subject_id,
                                             payload.chapter_id, exercise)
                    for warning in add_imported_images(db, new_question.question_id, folder, image_cell):
                        errors.append({"row": row_no, "reason": f"Saved, {warning}"})
                created += 1
        except Exception as exc:
            if payload.debug:
                logger.exception("Import failed at row %s: %s", row_no, text[:80])
            errors.append({"row": row_no, "reason": str(getattr(exc, "orig", exc))[:300]})

    if payload.debug:
        logger.info("Import chapter=%s rows=%s created=%s updated=%s failed=%s",
                    payload.chapter_id, len(payload.items), created, updated, len(errors))

    _commit(db)
    return {"created": created, "updated": updated, "errors": errors}



# ------------------------------------------------------------------
# JSON import for questions (English + Tamil together).
# PASTE this block into app/routers/questions.py, right AFTER the
# existing import_questions() "/bulk/" route and BEFORE "/{question_id}".
# It must stay above "/{question_id}" so "import-json" is not read as an id.
#
# Also add this near the top of the file with the other imports:
#     from pydantic import BaseModel
# ------------------------------------------------------------------

class JsonQuestionIn(BaseModel):
    sort_order: int | None = None
    translations: dict[str, str]          # {"en": "...", "ta": "..."}


class JsonExerciseIn(BaseModel):
    exercise_no: str | None = None
    questions: list[JsonQuestionIn]


class JsonImportRequest(BaseModel):
    class_id: int
    subject_id: int
    medium_id: int
    chapter_id: int
    created_by: str | None = None
    exercises: list[JsonExerciseIn]

def _save_translations(db: Session, question_id: int, translations: dict, who, now) -> None:
    """Upsert non-English texts without committing (safe inside a savepoint)."""
    for lang, text in translations.items():
        text = (text or "").strip()
        if lang == "en" or not text:
            continue
        row = db.get(QuestionTranslation, (question_id, lang))
        if row is None:
            row = QuestionTranslation(question_id=question_id, lang_code=lang,
                                      created_by=who, created_on=now)
            db.add(row)
        row.question_text = text
        row.modified_by = who
        row.modified_on = now

# Trailing slash on purpose (same reason as "/bulk/").
@router.post("/import-json/", status_code=201)
def import_questions_json(payload: JsonImportRequest, db: Session = Depends(get_db)):
    """Create questions from the JSON made from the textbook pages.

    English goes into st_questions; every other language in `translations`
    (e.g. "ta") goes into the translations table, so nothing is machine
    translated. A question whose chapter + exercise + sort_order already
    exists is skipped, so importing the same file twice does not duplicate.
    """
    who = payload.created_by
    now = datetime.now(timezone.utc)
    created = 0
    updated = 0
    errors: list[dict] = []

    for ex in payload.exercises:
        exercise = _clean_exercise(ex.exercise_no)
        for position, q in enumerate(ex.questions, start=1):
            label = f"Exercise {exercise or '-'} Q{q.sort_order or position}"
            english = (q.translations.get("en") or "").strip()
            if not english:
                errors.append({"item": label, "reason": "English text is empty"})
                continue

            order = q.sort_order or position
            tamil = (q.translations.get("ta") or "").strip() or None
            existing = db.query(models.Question).filter(
                models.Question.chapter_id == payload.chapter_id,
                models.Question.sort_order == order,
                models.Question.exercise_no.is_(None) if exercise is None
                else models.Question.exercise_no == exercise,
            ).first()

            try:
                with db.begin_nested():
                    if existing:
                        # ---- same exercise + position: refresh the text ----
                        existing.question_text = english
                        existing.language_translation = tamil
                        existing.modified_by = who
                        db.flush()
                        _save_translations(db, existing.question_id, q.translations, who, now)
                        updated += 1
                        continue

                    # ---- new question ----
                    data = dict(
                        exercise_no=exercise,
                        sort_order=order,
                        class_id=payload.class_id,
                        subject_id=payload.subject_id,
                        medium_id=payload.medium_id,
                        chapter_id=payload.chapter_id,
                        question_text=english,
                        language_translation=tamil,
                        created_by=who,
                        modified_by=who,
                    )
                    _set_level(db, data)
                    new_question = models.Question(**_only_columns(data))
                    db.add(new_question)
                    db.flush()
                    _save_translations(db, new_question.question_id, q.translations, who, now)
                created += 1
            except Exception as exc:
                errors.append({"item": label, "reason": str(getattr(exc, "orig", exc))[:300]})

    _commit(db)
    return {"created": created, "updated": updated, "errors": errors}


# ------------------------------------------------------------------
# TEXTBOOK PDF -> JSON  (nothing is saved here)
# Reads the exercise questions from the English + Tamil textbook PDFs and
# returns them in the SAME format as /import-json/ above. The page then shows
# the preview and saves through /import-json/, or downloads the JSON.
# Needs:  pip install pymupdf python-multipart
# ------------------------------------------------------------------

def _open_pdf(upload: UploadFile, label: str) -> pymupdf.Document:
    try:
        return pymupdf.open(stream=upload.file.read(), filetype="pdf")
    except Exception:
        raise HTTPException(422, f"{label} file is not a readable PDF")


# Plain "def" (not async): FastAPI runs it in a worker thread, so a big PDF
# does not block other requests while it is being read.
@router.post("/extract-pdf/")
def extract_from_textbook(
    exercises: str = Form(..., description='JSON list: [{"exercise":"2.4","en_pages":"61","ta_pages":"62"}]'),
    split_parts: bool = Form(False),
    en_pdf: UploadFile = File(...),
    ta_pdf: UploadFile | None = File(None),
):
    try:
        jobs = json.loads(exercises)
        assert isinstance(jobs, list) and jobs
    except Exception:
        raise HTTPException(422, "exercises must be a non-empty JSON list")

    en_doc = _open_pdf(en_pdf, "English")
    ta_doc = _open_pdf(ta_pdf, "Tamil") if ta_pdf is not None and ta_pdf.filename else None

    questions, warnings = [], []
    try:
        for job in jobs:
            ex = str(job.get("exercise", "")).strip()
            try:
                questions.extend(tbx.run_one(ex, en_doc, job.get("en_pages"), ta_doc, job.get("ta_pages")))
            except tbx.ExtractError as exc:
                warnings.append(f"Exercise {ex or '?'}: {exc}")
            except Exception as exc:  # unexpected layout: report it, keep the other exercises
                logger.exception("textbook extract failed for exercise %s", ex)
                warnings.append(f"Exercise {ex or '?'}: could not read ({exc})")
    finally:
        en_doc.close()
        if ta_doc is not None:
            ta_doc.close()

    result = tbx.to_import_format(questions, split_parts)
    result["warnings"] = warnings
    return result


@router.get("/{question_id}", response_model=schemas.QuestionOut)
def get_question(question_id: int, db: Session = Depends(get_db)):
    question = db.get(models.Question, question_id)
    if not question:
        raise HTTPException(404, "Question not found")
    return question


@router.put("/{question_id}", response_model=schemas.QuestionOut)
def update_question(question_id: int, question: schemas.QuestionCreate, db: Session = Depends(get_db)):
    db_question = db.get(models.Question, question_id)
    if not db_question:
        raise HTTPException(404, "Question not found")
    data = question.model_dump(exclude={"created_by"})  # never change who created it
    data["exercise_no"] = _clean_exercise(data.get("exercise_no"))
    if data.get("sort_order") is None:
        data.pop("sort_order", None)  # blank: keep the current position
    if data.get("parent_id") == question_id:
        raise HTTPException(422, "A question cannot be its own parent")
    _set_level(db, data)

    old_folder = question_folder(db_question,db)  # IMAGES: folder before the edit
    for field, value in _only_columns(data).items():
        setattr(db_question, field, value)

    # IMAGES: class/subject/chapter/exercise changed -> move the image files too
    new_folder = question_folder(db_question,db)
    moved_old: list[str] = []
    moved_new: list[str] = []
    if new_folder != old_folder:
        try:
            moved_old, moved_new = move_question_images(db, question_id, new_folder)
        except HTTPException:
            db.rollback()  # the edit is cancelled, nothing was moved
            raise

    try:
        _commit(db)
    except HTTPException:
        if moved_new:  # DB save failed: put the files back where they were
            try:
                imgs.move_images(moved_new, old_folder)
            except imgs.ImageError:
                logger.error("could not move images back for question %s", question_id)
        raise
    db.refresh(db_question)
    return db_question


@router.delete("/{question_id}", status_code=204)
def delete_question(question_id: int, db: Session = Depends(get_db)):
    db_question = db.get(models.Question, question_id)
    if not db_question:
        raise HTTPException(404, "Question not found")
    try:
        # translations belong to the question, so remove them with it
        db.query(QuestionTranslation).filter(QuestionTranslation.question_id == question_id).delete()
        image_paths = delete_question_images(db, question_id)  # IMAGES: rows now, files after commit
        db.delete(db_question)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Delete its sub-questions and answers first")
    for path in image_paths:  # IMAGES
        imgs.delete_file(path)


# ---------------------------------------------------------------- translation routes

@router.get("/{question_id}/translations", response_model=list[QuestionTranslationOut])
def list_question_translations(question_id: int, db: Session = Depends(get_db)):
    return db_list_question_translations(db, question_id)


@router.get("/{question_id}/translations/{lang_code}", response_model=QuestionTranslationOut)
def get_question_translation(question_id: int, lang_code: str, db: Session = Depends(get_db)):
    row = db_get_question_translation(db, question_id, lang_code)
    if row is None:
        raise HTTPException(status_code=404, detail="Translation not found")
    return row


@router.put("/{question_id}/translations/{lang_code}", response_model=QuestionTranslationOut)
def upsert_question_translation(
    question_id: int,
    lang_code: str,
    payload: QuestionTranslationIn,
    db: Session = Depends(get_db),
):
    return db_upsert_question_translation(
        db, question_id, lang_code, payload.question_text, payload.modified_by
    )


@router.delete("/{question_id}/translations/{lang_code}", status_code=204)
def delete_question_translation(question_id: int, lang_code: str, db: Session = Depends(get_db)):
    if not db_delete_question_translation(db, question_id, lang_code):
        raise HTTPException(status_code=404, detail="Translation not found")
