import json
from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from pypdf import PdfReader

from app.services import course_pdf
from app.services.pdf_document import build_pdf


def content():
    return {
        "course": {"title": "Assessment pagination"},
        "modules": [],
        "assessments": [
            {
                "id": f"test:{i}",
                "question": f"Question-{i:02d}: choose the appropriate action for this situation",
                "answers": [f"Option-{i:02d}-{j}: explanation of the action" for j in range(3)],
                "max_points": 1,
            }
            for i in range(12)
        ],
    }


def metadata(private=False):
    return {
        "revision": 1,
        "course_version_id": 40,
        "snapshot_sha256": "a" * 64,
        "includes_answer_keys": private,
        "files": [],
    }


def test_short_pdf_questions_keep_all_options_on_the_same_page():
    data = content()
    pdf = PdfReader(BytesIO(build_pdf(data, {}, metadata(), {})))
    pages = [page.extract_text() for page in pdf.pages]
    for i, question in enumerate(data["assessments"]):
        containing = [page for page in pages if f"Question-{i:02d}:" in page]
        assert len(containing) == 1
        for answer in question["answers"]:
            assert answer.split(":")[0] in containing[0]


def test_oversized_pdf_question_can_still_span_pages_without_truncation():
    data = content()
    data["assessments"] = data["assessments"][:1]
    data["assessments"][0]["description"] = "Long question explanation. " * 1000
    pdf = PdfReader(BytesIO(build_pdf(data, {}, metadata(), {})))
    assert len(pdf.pages) > 4
    text = "\n".join(page.extract_text() for page in pdf.pages)
    assert "Option-00-2:" in text


@pytest.mark.parametrize("with_ids", [True, False])
def test_public_pdf_options_are_varied_stable_and_leave_private_transfer_unchanged(
    monkeypatch, with_ids
):
    data = content()
    if not with_ids:
        for item in data["assessments"]:
            del item["id"]
    before = deepcopy(data)

    def archive(_db, _user, payload, **_kwargs):
        file = BytesIO()
        with ZipFile(file, "w") as bundle:
            bundle.writestr("course.json", json.dumps(data))
            bundle.writestr("manifest.json", json.dumps(metadata(payload.include_answer_keys)))
        file.seek(0)
        return file, "fixture.zip"

    monkeypatch.setattr(course_pdf.transfer, "prepare_bundle", archive)
    from app.routes.course_transfer import ExportInput

    payload = ExportInput(course_version_id=40, snapshot_sha256="a" * 64, confirm_transfer=True)
    first, *_ = course_pdf.bundle_content(None, SimpleNamespace(), payload, {})
    again, *_ = course_pdf.bundle_content(None, SimpleNamespace(), payload, {})
    assert first == again
    positions = []
    for original, printed in zip(data["assessments"], first["assessments"], strict=True):
        assert sorted(original["answers"]) == sorted(printed["answers"])
        positions.append(printed["answers"].index(original["answers"][0]))
    assert len(set(positions)) > 1
    private, *_ = course_pdf.bundle_content(
        None, SimpleNamespace(), payload.model_copy(update={"include_answer_keys": True}), {}
    )
    assert private == before and data == before
