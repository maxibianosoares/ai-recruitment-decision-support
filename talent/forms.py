from django import forms

from .models import Job


class JobForm(forms.ModelForm):

    class Meta:

        model = Job

        fields = [
            "title",
            "department",
            "description",
            "requirements",
            "skills",
        ]

        # F-04 (Phase 28): {{ form.as_p }} in create_job.html was
        # rendering every field with Django's default (unstyled)
        # widget -- Textarea's default cols="40" is wider than a
        # mobile viewport and, unlike the rest of the app (see
        # apply_job.html), nothing here had Bootstrap's form-control
        # class, so fields didn't resize with the page. Adding the
        # same classes apply_job.html already uses is presentation
        # only: field list, model, validation and save() behavior
        # are unchanged.
        widgets = {

            "title": forms.TextInput(
                attrs={"class": "form-control"}
            ),

            "department": forms.TextInput(
                attrs={"class": "form-control"}
            ),

            "description": forms.Textarea(
                attrs={"rows":6, "class": "form-control"}
            ),

            "requirements": forms.Textarea(
                attrs={"rows":6, "class": "form-control"}
            ),

            "skills": forms.CheckboxSelectMultiple(
                attrs={"class": "form-check-input"}
            )

        }


    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # MIGRASI RAG (2026-11-29): pilihan lowongan penelitian ber-ID persyaratan terverifikasi.
        # Hanya muncul pada mode shadow/new; pada mode legacy form PERSIS seperti sebelumnya.
        from rag_integration import config as _cfg
        if _cfg.get_mode() != "legacy":
            try:
                from rag_integration.candidate_service import RequirementsRepository
                ids = RequirementsRepository().vacancy_ids()
            except Exception:
                ids = []
            from rag_integration.draft_registry import DRAFT_CHOICE
            self.fields["rag_vacancy_id"] = forms.ChoiceField(
                required=True,
                label="Research vacancy (new legal RAG)",
                initial=DRAFT_CHOICE,
                choices=[(DRAFT_CHOICE, "New vacancy — register a DRAFT from this job's requirements text (unverified, pending review)")]
                        + [(i, i + " (verified research vacancy)") for i in ids],
                help_text="Required. Choose a verified research vacancy only if this job is one of them. Otherwise keep the DRAFT option: "
                          "requirements are split from the text above with draft IDs, stay UNVERIFIED, and the new legal RAG will report "
                          "UNAVAILABLE and route to human review until they are reviewed.",
                widget=forms.Select(attrs={"class": "form-select"}),
            )

