import hashlib
import time

from django.conf import settings
from django.db import IntegrityError, OperationalError, transaction
from django.core.mail import send_mail
from django.shortcuts import render
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseForbidden
from django.db.models import BooleanField, Case, Value, When
from accounts.decorators import permission_required
from accounts.email_context import email_context
from .models import Job
from django.core.paginator import Paginator
from django.db.models import Q

from django.shortcuts import (
    render,
    redirect,
    get_object_or_404
)
from ai_engine.services.skill_extractor import (
    extract_skills
)
from .forms import JobForm
from ai_engine.services.recruitment_pipeline import recruitment_pipeline
from ai_engine.services.job_pipeline import process_job

from .models import (
    Job,
    Candidate,
    Application,
    ApplicationDocument,
    ApplicationCvFile,
    HumanDecision
)
from . import statuses as S
from .notifications import application_detail_url
from .documents import validate_uploads, store_supporting_documents
from ai_engine.services.document_extraction.structure import (
    check_pdf_structure,
)

MAX_CV_FILE_SIZE_BYTES = 5 * 1024 * 1024  # 5MB

from django.shortcuts import render, get_object_or_404
from .models import Job

from ai_engine.services.llm_candidate_profile import (
    analyze_cv_to_dict
)

from ai_engine.services.llm_semantic_matcher import (
    semantic_match
)

from .models import (
    Candidate,
    Job
)

def _has_recruitment_permission(user):
    """
    Shared staff-permission check, reused by views that need to
    allow BOTH internal staff (via the Role/Permission system) AND,
    separately, a candidate viewing their own record -- the
    @permission_required decorator alone can't express "OR owns this
    object", so views needing that combination call this directly.
    """

    role_id = getattr(user, "role_id", None)

    if role_id is None:
        return False

    return user.role.permissions.filter(
        code="recruitment_manage"
    ).exists()


# Roles allowed to record the FINAL Human Review decision
# (Approve / Reject). Same two roles that already have user-management
# rights (see accounts/management/commands/seed_roles.py). Django
# superusers are also allowed. HR Officer / Reviewer / Interviewer can
# still view the application, but cannot record the final decision.
FINAL_DECISION_ROLES = ("Super Admin", "Administrator")


def _can_make_final_decision(user):

    if not getattr(user, "is_authenticated", False):
        return False

    if user.is_superuser:
        return True

    role = getattr(user, "role", None)

    return bool(role and role.name in FINAL_DECISION_ROLES)


def _send_candidate_outcome_email(application, agreed_with_ai=True):
    """
    FINAL FINISHING SESSION (2026-10-04, Section M). Sends via
    whichever EMAIL_BACKEND is configured (Brevo HTTPS API in
    production -- see accounts/email_backends.py; Django's console/
    locmem backend locally if BREVO_API_KEY is unset) -- same call
    shape accounts/views_auth.py already uses, no new email system.

    Candidate-safe by construction: only the job title, the final
    outcome (accepted/rejected), and the candidate-facing feedback
    text already shown on their own Candidate Detail page
    (application.ai_feedback) are included. Never the recruiter's own
    reason (HumanDecision.reason is internal-only), never RAG/legal
    evidence, never any other candidate's data.

    FEEDBACK/OUTCOME CONSISTENCY FIX (2026-10-05): application.ai_feedback
    is always the AI's OWN recommendation text (e.g. "Do not proceed
    with this candidate..."), written before any human review ever
    happens. When the administrator's final decision AGREES with the
    AI, that text is still an accurate explanation of the outcome, so
    it is included as before. When the administrator OVERRIDES the AI
    (agreed_with_ai=False -- e.g. AI said "Not Recommended" but the
    final decision is "accepted"), showing that same AI text next to
    an opposite outcome is self-contradictory and confusing for the
    candidate, so it is omitted in favor of a neutral line instead.
    The recruiter's actual reason (HumanDecision.reason) still stays
    internal-only -- this fix does not expose it.
    """

    candidate_email = (application.candidate.email or "").strip()

    if not candidate_email:
        raise ValueError("Candidate has no email address on file.")

    outcome_label = (
        "accepted" if application.status == "accepted" else "not selected"
    )

    subject = f"Update on your application: {application.job.title}"

    body_lines = [
        f"Dear {application.candidate.full_name},",
        "",
        f"Thank you for applying for the {application.job.title} "
        "position.",
        "",
        f"After review, your application has been {outcome_label}.",
    ]

    if application.ai_feedback and agreed_with_ai:
        body_lines += [
            "",
            "Feedback:",
            application.ai_feedback,
        ]
    elif not agreed_with_ai:
        body_lines += [
            "",
            "This outcome reflects the final decision of an "
            "authorized human recruitment officer after full review "
            "of your application.",
        ]

    body_lines += [
        "",
        "View the full AI recommendation details (log in with the "
        "account you applied with):",
        application_detail_url(application),
        "",
        "Thank you for your interest.",
    ]

    with email_context("final_decision", related_application_id=application.id):
        send_mail(
            subject=subject,
            message="\n".join(body_lines),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
            recipient_list=[candidate_email],
            fail_silently=False,
        )


def _cv_available(application):
    if ApplicationCvFile.objects.filter(application=application).exists():
        return True
    cv = application.candidate.cv_file
    try:
        return bool(cv and cv.storage.exists(cv.name))
    except (OSError, ValueError):
        return False


def _pdf_response(data, name):
    """
    Serve stored bytes to a reviewer: inline if it really is a PDF,
    otherwise as a download (never rendered), private and not cached.
    """

    is_pdf = data[:5] == b"%PDF-"

    response = HttpResponse(
        data,
        content_type="application/pdf" if is_pdf else "application/octet-stream"
    )

    # ASCII-only, no quotes or control characters in the header value.
    safe_name = "".join(
        c if (c.isascii() and c.isalnum()) or c in "._- " else "_"
        for c in (name or "document.pdf")
    )[:100] or "document.pdf"

    response["Content-Disposition"] = (
        f'{"inline" if is_pdf else "attachment"}; filename="{safe_name}"'
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"

    return response


def _application_for_reviewer(request, application_id):
    """
    Same access rule as candidate_detail: recruitment staff, or the
    candidate who owns the application -- nobody else.
    Returns (application, None) or (None, forbidden_response).
    """

    application = get_object_or_404(
        Application.objects.select_related("candidate"),
        id=application_id
    )

    is_staff = _has_recruitment_permission(request.user)

    is_owner = (
        application.candidate.user_id is not None
        and application.candidate.user_id == request.user.id
    )

    if not (is_staff or is_owner):
        return None, HttpResponseForbidden(
            "You do not have permission to view this document."
        )

    return application, None


_NOT_STORED = (
    "The original file is not stored (it was uploaded before file "
    "storage was enabled)."
)


def _annotate_rag_status(applications):
    """MIGRASI RAG: menempelkan status RAG baru (hanya TAMPILAN) pada daftar aplikasi. Tidak mengubah
    urutan/skor. Mode legacy: tidak ada query. Mengembalikan mode aktif."""
    from rag_integration import config as _cfg, repository as _repo
    mode = _cfg.get_mode()
    if mode == "legacy":
        return mode
    apps = list(applications)
    status = _repo.status_map([a.id for a in apps], mode)
    for a in apps:
        a.rag_new_status = status.get(a.id, "NOT_RUN")
    return mode


@login_required
def supporting_document_file(request, application_id, document_id):
    """Open one uploaded supporting document (PDF) in the browser."""

    application, denied = _application_for_reviewer(request, application_id)
    if denied:
        return denied

    document = get_object_or_404(
        application.supporting_documents,
        id=document_id
    )

    data = bytes(document.pdf_bytes) if document.pdf_bytes else b""

    if not data:
        return HttpResponse(
            _NOT_STORED, status=404,
            content_type="text/plain; charset=utf-8"
        )

    return _pdf_response(data, document.original_name)


@login_required
def application_cv_file(request, application_id):
    """
    Open the CV of this application. Uses the copy saved at submission;
    for older applications falls back to the candidate's CV file on the
    web server's disk if it is still there.
    """

    application, denied = _application_for_reviewer(request, application_id)
    if denied:
        return denied

    copy = ApplicationCvFile.objects.filter(application=application).first()

    if copy is not None and copy.pdf_bytes:
        return _pdf_response(bytes(copy.pdf_bytes), copy.original_name)

    cv = application.candidate.cv_file

    try:
        if cv and cv.storage.exists(cv.name):
            with cv.open("rb") as handle:
                return _pdf_response(handle.read(), cv.name.rsplit("/", 1)[-1])
    except (OSError, ValueError):
        pass

    return HttpResponse(
        _NOT_STORED, status=404,
        content_type="text/plain; charset=utf-8"
    )


@login_required
def candidate_detail(request, application_id):

    application = get_object_or_404(
        Application.objects.select_related(
            "candidate",
            "job"
        ),
        id=application_id
    )

    is_staff = _has_recruitment_permission(request.user)

    is_owner = (
        application.candidate.user_id is not None
        and application.candidate.user_id == request.user.id
    )

    if not (is_staff or is_owner):
        return HttpResponseForbidden(
            "You do not have permission to view this application."
        )

    if request.method == "POST" and request.POST.get("form_type") == "human_decision":

        # Human Review is a staff-only action -- a candidate viewing
        # their own application (is_owner) must never be able to
        # approve/reject their own screening, even though they can
        # view the same page.
        # Restricted further to administrators only (final decision).
        if not (is_staff and _can_make_final_decision(request.user)):
            return HttpResponseForbidden(
                "Only an administrator can record the final review decision."
            )

        # LOCKED FINAL DECISION (2026-10-05): once an administrator has
        # recorded a Human Review decision for this application, it is
        # final and can no longer be changed from this page -- the
        # "Change the decision" buttons are no longer rendered once a
        # decision exists (see candidate_detail.html). This check is
        # the server-side backstop for that same rule, so it still
        # holds even if a POST is sent directly. Without this,
        # update_or_create() below would silently overwrite a decision
        # that already triggered Notification #2 (the final-decision
        # email), which could send that email to the candidate a
        # second time with a different outcome.
        if hasattr(application, "human_decision"):

            messages.error(
                request,
                "A final decision has already been recorded for this "
                "application and cannot be changed."
            )

            return redirect(
                "candidate_detail",
                application_id=application.id
            )

        decision = request.POST.get("decision")

        reason = (request.POST.get("reason") or "").strip()

        if decision not in ("approved", "rejected"):

            messages.error(
                request,
                "Please select Approve or Reject."
            )

        elif not reason:

            messages.error(
                request,
                "Please provide a reason for this decision — it's "
                "required for the audit trail."
            )

        else:

            ai_decision = (application.ai_decision or "").lower()

            ai_leans_positive = ai_decision in (
                "highly recommended", "recommended", "consider"
            )

            agreed_with_ai = (
                (decision == "approved" and ai_leans_positive)
                or (decision == "rejected" and not ai_leans_positive)
            )

            HumanDecision.objects.update_or_create(
                application=application,
                defaults={
                    "decided_by": (
                        request.user if request.user.is_authenticated
                        else None
                    ),
                    "decision": decision,
                    "reason": reason,
                    "agreed_with_ai": agreed_with_ai
                }
            )

            application.status = (
                "accepted" if decision == "approved" else "rejected"
            )

            application.save()

            # FINAL FINISHING SESSION (2026-10-04, Section M): candidate
            # feedback email, triggered only after the ADMIN's final
            # recommendation is recorded -- never before, and never
            # with the AI's own output standing in as the outcome.
            # Reuses the EXISTING Brevo-backed send_mail() (same one
            # accounts/views_auth.py already uses for verification
            # emails) -- no new email system. Content is limited to
            # what a candidate may see: job title, outcome, and the
            # candidate-safe recommendation text already shown to them
            # elsewhere (ai_feedback) -- never the recruiter's reason,
            # internal RAG/legal evidence, or any other internal
            # field. Never blocks the admin's own request -- a mail
            # failure is caught and surfaced as a warning, not a hard
            # error, and does NOT undo the recorded decision.
            try:
                _send_candidate_outcome_email(
                    application, agreed_with_ai=agreed_with_ai
                )
            except Exception as e:
                messages.warning(
                    request,
                    "Decision recorded, but the candidate notification "
                    f"email could not be sent right now ({e}). You may "
                    "need to follow up with the candidate directly."
                )

            messages.success(
                request,
                "Human decision recorded."
            )

        return redirect(
            "candidate_detail",
            application_id=application.id
        )

    context = {
        "application": application,
        "can_decide": is_staff and _can_make_final_decision(request.user),
        # Audit Trail and Developer JSON are internal provenance data:
        # visible to administrators only (same roles as final decision),
        # never to candidates or other staff roles.
        "can_view_audit": _can_make_final_decision(request.user),
        "is_staff_reviewer": is_staff,
        "cv_available": _cv_available(application),
        # defer(): the list must not load every PDF just to show a row;
        # has_file says whether the original can be opened.
        "supporting_documents": list(
            application.supporting_documents
            .defer("pdf_bytes")
            .annotate(has_file=Case(
                When(pdf_bytes__isnull=False, then=Value(True)),
                default=Value(False),
                output_field=BooleanField()))
        ),
        "document_review": (application.ai_rag_context or {}).get("document_review"),
        "requirement_matching": (application.unified_candidate or {}).get("requirement_matching"),
    }

    # MIGRASI RAG (2026-11-29): panel RAG baru -- hanya reviewer/staf (bukan kandidat pemilik), hanya
    # pada mode shadow/new. Mode legacy: tidak ada query dan tidak ada panel (perilaku lama persis).
    from rag_integration import config as _rag_cfg, repository as _rag_repo
    _rag_mode = _rag_cfg.get_mode()
    context["rag_mode"] = _rag_mode
    context["rag_new"] = None
    if is_staff and _rag_mode != "legacy":
        _rag_obj = _rag_repo.latest(application, _rag_mode)
        context["rag_new"] = _rag_obj.payload if _rag_obj else {"status": "NOT_RUN"}
    return render(
        request,
        "talent/candidate_detail.html",
        context
    )

def job_list(request):

    query = (request.GET.get("q") or "").strip()

    jobs = Job.objects.all().order_by("-id")

    if query:

        jobs = jobs.filter(
            Q(title__icontains=query)
            | Q(department__icontains=query)
            | Q(description__icontains=query)
        )

    paginator = Paginator(jobs, 9)

    page_obj = paginator.get_page(
        request.GET.get("page")
    )

    return render(
        request,
        'talent/job_list.html',
        {
            'jobs': page_obj,
            'page_obj': page_obj,
            'query': query
        }
    )

def job_detail(request, job_id):

    job = get_object_or_404(
        Job,
        id=job_id
    )

    context = {
        "job": job
    }

    # Candidate ranking/scores are internal, staff-only data — this
    # page itself is public so prospective candidates can view the
    # posting and apply, but anonymous visitors must not see who
    # else applied or their AI scores.
    if request.user.is_authenticated:

        context["applications"] = (
            Application.objects
            .filter(
                job=job
            )
            .select_related(
                "candidate"
            )
            .order_by(
                "-ai_score",
                "-applied_at"
            )
        )

    return render(
        request,
        "talent/job_detail.html",
        context
    )

class _AlreadyApplied(Exception):
    """Raised inside apply_job's transaction to abort it cleanly."""


@login_required
def apply_job(request, job_id):

    job = get_object_or_404(Job, id=job_id)

    existing_candidate = getattr(request.user, "candidate_profile", None)

    existing_application = None

    if existing_candidate is not None:
        existing_application = Application.objects.filter(
            candidate=existing_candidate, job=job
        ).first()

    # Block re-applying to the same job -- this guard was accidentally
    # dropped from a previous merge, leaving nothing but a raw DB
    # IntegrityError protecting against duplicate Application rows.
    # TASK I: the one exception is an application that stopped before
    # AI screening because its CV could not be read
    # (DOCUMENT_INVALID / EXTRACTION_FAILED): the candidate may upload
    # a replacement for the same job (see existing_application below).
    if (
        existing_application is not None
        and existing_application.ai_status
        not in S.RETRYABLE_DOCUMENT_STATUSES
    ):

        messages.warning(
            request,
            "You have already applied to this position."
        )

        return redirect("job_detail", job_id=job.id)

    if (
        existing_application is not None
        and request.method != "POST"
    ):
        messages.info(
            request,
            "Your previous CV for this position could not be read: "
            f"{existing_application.ai_feedback or 'unknown reason'} "
            "Please upload a replacement below."
        )

    if existing_candidate is not None and existing_candidate.full_name:
        applicant_full_name = existing_candidate.full_name
    else:
        applicant_full_name = (request.user.first_name or "").strip()

    if existing_candidate is not None and existing_candidate.email:
        applicant_email = existing_candidate.email
    else:
        applicant_email = (request.user.email or "").strip()

    if request.method == "POST":

        if not applicant_full_name or not applicant_email:

            messages.error(
                request,
                "Your account is missing a full name or email address. "
                "Please update your profile before applying."
            )

            return redirect(
                "apply_job",
                job_id=job.id
            )

        full_name = applicant_full_name
        email = applicant_email
        cv_file = request.FILES.get("cv_file")

        # =====================================
        # VALIDATE UPLOADED FILE
        # (extension + size, before it ever touches
        # disk/memory processing)
        # =====================================

        if not cv_file:

            messages.error(
                request,
                "Please attach your CV as a PDF file."
            )

            return redirect(
                "apply_job",
                job_id=job.id
            )

        if not cv_file.name.lower().endswith(".pdf"):

            messages.error(
                request,
                "Only PDF files are accepted for the CV upload."
            )

            return redirect(
                "apply_job",
                job_id=job.id
            )

        if cv_file.size > MAX_CV_FILE_SIZE_BYTES:

            messages.error(
                request,
                "That file is too large. Please upload a PDF under "
                f"{MAX_CV_FILE_SIZE_BYTES // (1024 * 1024)}MB."
            )

            return redirect(
                "apply_job",
                job_id=job.id
            )

        # =====================================
        # QUEUE FOR BACKGROUND EXTRACTION + AI SCREENING
        # =====================================
        # TASK I (2026-10-06): the web request does NO text extraction
        # or OCR any more. Everything heavy (reading the document,
        # OCR for scans, completeness checks, then the AI pipeline)
        # runs in the worker -- see process_pending_applications.
        # Here we only (1) reject a structurally unusable file
        # instantly, before anything is stored, and (2) save the
        # application plus the PDF bytes (the worker is a separate
        # container and cannot read this server's disk) and queue it.
        #
        # This also fixes a latent bug in the previous flow: it wrote
        # the Candidate first and, for an unreadable document, ran
        # candidate.delete() to roll back -- for an EXISTING candidate
        # profile that deleted the profile and, by CASCADE, all of
        # their other applications. Nothing is written until the file
        # has passed the structural check.
        # =====================================

        pdf_bytes = cv_file.read()
        cv_file.seek(0)

        structure = check_pdf_structure(pdf_bytes)

        if not structure.ok:

            messages.error(request, structure.reason)

            return redirect(
                "apply_job",
                job_id=job.id
            )

        # Diploma (required) and certificates (optional).
        # Same rule as the CV: a document that is not a usable PDF is
        # rejected now, before anything is stored; a document that is
        # valid but unreadable later is recorded and flagged, and never
        # blocks the application.
        supporting_items, supporting_error = validate_uploads(
            request.FILES.get("education_file"),
            request.FILES.getlist("certificate_files"),
        )

        if supporting_error:

            messages.error(request, supporting_error)

            return redirect(
                "apply_job",
                job_id=job.id
            )

        try:
            with transaction.atomic():

                # Re-check under a row lock: two submits at the same
                # time (double click, two tabs) must not both queue
                # the same application, and an application that is
                # already queued/in progress/finished must never be
                # replaced by a late second request.
                if existing_candidate is not None:
                    existing_application = (
                        Application.objects
                        .select_for_update()
                        .filter(candidate=existing_candidate, job=job)
                        .first()
                    )
                    if (
                        existing_application is not None
                        and existing_application.ai_status
                        not in S.RETRYABLE_DOCUMENT_STATUSES
                    ):
                        raise _AlreadyApplied()

                # A logged-in user's Candidate profile is reused across
                # applications to different jobs (this is what lets the
                # unique_together=("candidate","job") constraint on
                # Application actually prevent duplicate applications by
                # the same real person, and what "My Applications"
                # queries by).
                if existing_candidate is not None:

                    candidate = existing_candidate
                    candidate.full_name = full_name
                    candidate.email = email
                    candidate.cv_file = cv_file
                    candidate.save()

                else:

                    candidate = Candidate.objects.create(
                        user=request.user,
                        full_name=full_name,
                        email=email,
                        cv_file=cv_file
                    )

                if existing_application is not None:

                    # Re-upload after DOCUMENT_INVALID /
                    # EXTRACTION_FAILED: reuse the same row (unique per
                    # candidate+job) and start it over.
                    application = existing_application
                    application.ai_status = S.QUEUED
                    application.ai_feedback = ""
                    application.ai_error = ""
                    application.ai_processed_at = None
                    application.extraction_report = {}
                    application.save()

                else:

                    application = Application.objects.create(
                        candidate=candidate,
                        job=job,
                        ai_status=S.QUEUED
                    )

                ApplicationDocument.objects.update_or_create(
                    application=application,
                    defaults={
                        "pdf_bytes": pdf_bytes,
                        "original_filename": cv_file.name[:255],
                        "sha256": hashlib.sha256(pdf_bytes).hexdigest(),
                    }
                )

                ApplicationCvFile.objects.update_or_create(
                    application=application,
                    defaults={
                        "pdf_bytes": pdf_bytes,
                        "original_name": cv_file.name[:255],
                    }
                )

                store_supporting_documents(application, supporting_items)

        except (_AlreadyApplied, IntegrityError, OperationalError) as error:
            # IntegrityError: a concurrent request created the same
            # (candidate, job) application first.
            #
            # OperationalError ("database is locked") is what SQLite
            # (local development) raises for the SECOND of two
            # simultaneous submits, because it has no row locks.
            # Production Postgres serialises them instead. It is only
            # treated as a duplicate when the other request's
            # application really exists a moment later; any other
            # database error is a real fault and is raised as before.
            if isinstance(error, OperationalError):
                already_created = False
                for _ in range(10):
                    if Application.objects.filter(
                        candidate__user=request.user, job=job
                    ).exists():
                        already_created = True
                        break
                    time.sleep(0.3)
                if not already_created:
                    raise

            messages.warning(
                request,
                "You have already applied to this position."
            )
            return redirect("job_detail", job_id=job.id)

        messages.success(
            request,
            "Application submitted successfully. Your CV has been "
            "queued: it will be read and then screened by AI in the "
            "background (a scanned CV can take a few minutes). You do "
            "not need to keep this page open -- check My Applications "
            "for progress. If your CV cannot be read, you will be told "
            "and can upload a clearer one."
        )

        if supporting_items:
            messages.info(
                request,
                f"{len(supporting_items)} supporting document(s) were "
                "received and will be read together with your CV: "
                + ", ".join(i["name"] for i in supporting_items)
            )

        return redirect(
            "job_detail",
            job_id=job.id
        )

    return render(
    request,
    "talent/apply_job.html",
        {
            "job": job,
            "applicant_full_name": applicant_full_name,
            "applicant_email": applicant_email
        }
    )


@login_required
def candidate_cv_text(request, candidate_id):

    candidate = get_object_or_404(
        Candidate,
        id=candidate_id
    )

    return render(
        request,
        'talent/candidate_cv_text.html',
        {
            'candidate': candidate
        }
    )

@login_required
@permission_required("recruitment_manage")
def candidate_ranking(request):

    query = (request.GET.get("q") or "").strip()

    applications = (
        Application.objects
        .select_related(
            'candidate',
            'job'
        )
        .order_by(
            '-ai_score'
        )
    )

    if query:

        applications = applications.filter(
            Q(candidate__full_name__icontains=query)
            | Q(job__title__icontains=query)
            | Q(ai_decision__icontains=query)
        )

    paginator = Paginator(applications, 15)

    page_obj = paginator.get_page(
        request.GET.get("page")
    )

    page_obj.object_list = list(page_obj.object_list)
    _rag_mode = _annotate_rag_status(page_obj.object_list)

    return render(
        request,
        'talent/candidate_ranking.html',
        {
            'applications': page_obj,
            'page_obj': page_obj,
            'query': query,
            'rag_mode': _rag_mode
        }
    )

@login_required
@permission_required("recruitment_manage")
def ranking_jobs(request):

    query = (request.GET.get("q") or "").strip()

    jobs = Job.objects.all().order_by("-id")

    if query:

        jobs = jobs.filter(
            Q(title__icontains=query)
            | Q(department__icontains=query)
        )

    paginator = Paginator(jobs, 9)

    page_obj = paginator.get_page(
        request.GET.get("page")
    )

    return render(
        request,
        'talent/ranking_jobs.html',
        {
            'jobs': page_obj,
            'page_obj': page_obj,
            'query': query
        }
    )


@login_required
@permission_required("recruitment_manage")
def ranking_by_job(
    request,
    job_id
):

    job = get_object_or_404(
        Job,
        id=job_id
    )

    applications = (
        Application.objects
        .filter(
            job=job
        )
        .select_related(
            'candidate'
        )
        .order_by(
            '-ai_score'
        )
    )

    applications = list(applications)
    _rag_mode = _annotate_rag_status(applications)

    return render(
        request,
        'talent/ranking_by_job.html',
        {
            'job': job,
            'applications': applications,
            'rag_mode': _rag_mode
        }
    )


@login_required
@permission_required("recruitment_manage")
def test_semantic_matching(
    request
):

    candidate = Candidate.objects.get(
        id=15
    )


    job = Job.objects.first()

    candidate_profile = {

    "education":
    candidate.education,

    "skills":
    candidate.candidate_skills,

    "languages":
    candidate.languages,

    "years_experience":
    candidate.years_experience,

    "summary":
    candidate.professional_summary
}
    
    result = semantic_match(
    candidate_profile,
    job.ai_job_profile
)
    
    return render(
    request,
    "talent/test_semantic.html",
    {
        "candidate": candidate,
        "job": job,
        "result": result
    }
)

@login_required
@permission_required("recruitment_manage")
def create_job(request):

    if request.method == "POST":

        form = JobForm(request.POST)

        if form.is_valid():

            job = form.save()

            # MIGRASI RAG (2026-11-29): tautkan ke lowongan penelitian bila dipilih (mode shadow/new).
            from rag_integration.hooks import bind_job_if_requested
            _bound, _bind_err = bind_job_if_requested(
                job, form.cleaned_data.get("rag_vacancy_id"), user=request.user
            )
            if _bind_err:
                messages.warning(
                    request,
                    "Linking to a research vacancy (new legal RAG) failed: "
                    f"{_bind_err}. The job was still created; the new legal RAG will report UNAVAILABLE."
                )

            try:

                process_job(job)

                messages.success(
                    request,
                    "Job created and AI profiling complete."
                )

            except Exception:

                messages.warning(
                    request,
                    "Job was created, but AI profiling could not be "
                    "completed right now (the AI service may be "
                    "unavailable). Candidates can still apply, but "
                    "matching accuracy may be affected until this is "
                    "reprocessed."
                )

            return redirect(
                "job_detail",
                job.id
            )

    else:

        form = JobForm()

    return render(

        request,

        "talent/create_job.html",

        {

            "form": form

        }

    )

def home(request):

    return render(
        request,
        "talent/home.html"
    )


@login_required
def my_applications(request):

    candidate = getattr(request.user, "candidate_profile", None)

    applications = (
        Application.objects.filter(candidate=candidate)
        .select_related("job")
        .order_by("-applied_at")
        if candidate is not None
        else Application.objects.none()
    )

    applications = list(applications)

    # Label each application with its live status so the candidate can
    # watch it move QUEUED -> EXTRACTING -> EXTRACTED -> PROCESSING ->
    # SUCCESS/FAILED, and refresh the page automatically while anything
    # is still in progress.
    waiting = (S.QUEUED,) + tuple(S.IN_FLIGHT_STATUSES)

    for application in applications:
        application.progress_label = S.DISPLAY.get(
            application.ai_status, ""
        )
        application.in_progress = application.ai_status in waiting

    return render(
        request,
        "talent/my_applications.html",
        {
            "applications": applications,
            "any_in_progress": any(a.in_progress for a in applications),
        }
    )