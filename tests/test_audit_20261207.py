from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from app.models.learning import LearningRoleGrant
from app.services import learning_service as learning
from tests.test_course_transfer import BASE, selection
from tests.test_learning_runtime import headers, publish, world


def test_learner_options_are_stable_varied_and_leave_publication_and_export_unchanged(monkeypatch):
    original = {
        "modules": [],
        "assessments": [
            {
                "id": "test:42",
                "question_type": "single",
                "question": "Choose",
                "answers": ["Correct", "Second", "Third", "Fourth"],
                "correct_answers": ["Correct"],
            }
        ],
    }
    before = deepcopy(original)
    monkeypatch.setattr(learning, "snapshot_for", lambda *_: original)
    orders = set()
    for learner in range(1, 25):
        assignment = SimpleNamespace(id=learner, course_version_id=9)
        data = learning.public_snapshot(None, assignment)
        item = data["assessments"][0]
        assert "correct_answers" not in item
        assert set(item["answers"]) == set(before["assessments"][0]["answers"])
        assert data == learning.public_snapshot(None, assignment)
        orders.add(tuple(item["answers"]))
    assert len(orders) > 4
    assert original == before
    exported = learning.public_snapshot(None, SimpleNamespace(course_version_id=9))
    assert exported["assessments"][0]["answers"] == original["assessments"][0]["answers"]


def test_manager_pdf_uses_author_scope_and_cannot_export_keys_or_zip(client, db_session, world):
    course, _, _, _, _, version = publish(client, db_session, world["author"])
    payload = selection(client, world, version.id)
    manager = world["manager"]
    db_session.add(
        LearningRoleGrant(
            user_id=manager.id,
            organization_id=manager.organization_id,
            role="author",
            scope_type="course",
            scope_id=course.id,
            created_by=world["owner"].id,
        )
    )
    db_session.commit()
    h = headers(manager)
    response = client.get(BASE + "?format=pdf", headers=h)
    assert response.status_code == 200, response.text
    assert [v["course_id"] for v in response.json()["items"]] == [course.id]
    plan = client.post(BASE + "/pdf-plan", headers=h, json=payload)
    assert plan.status_code == 200, plan.text
    response = client.post(BASE + "/export.pdf", headers=h, json=payload)
    assert response.status_code == 200, response.text
    assert response.content.startswith(b"%PDF-")
    text = "\n".join(p.extract_text() for p in PdfReader(BytesIO(response.content)).pages)
    assert "Onboarding" in text and "Instructor answer key" not in text
    assert client.post(BASE + "/export", headers=h, json=payload).status_code == 403
    assert (
        client.post(
            BASE + "/export.pdf",
            headers=h,
            json={**payload, "include_answer_keys": True, "confirm_private_materials": True},
        ).status_code
        == 403
    )
    for actor in [world["learner"], world["foreign"]]:
        assert client.get(BASE + "?format=pdf", headers=headers(actor)).status_code == 403
    other, *_, other_version = publish(client, db_session, world["foreign"])
    assert (
        client.post(
            BASE + "/pdf-plan", headers=h, json={**payload, "course_version_id": other_version.id}
        ).status_code
        == 404
    )
    db_session.query(LearningRoleGrant).filter_by(user_id=manager.id).delete()
    db_session.commit()
    assert client.get(BASE + "?format=pdf", headers=h).json()["items"] == []
    assert client.post(BASE + "/export.pdf", headers=h, json=payload).status_code == 404


def test_manager_pdf_rechecks_role_after_render(client, db_session, world, monkeypatch):
    world["org"].kind = "business"
    db_session.commit()
    _, *_, version = publish(client, db_session, world["manager"])
    payload = selection(client, world, version.id)
    from app.services import course_pdf

    original = course_pdf.build_pdf
    rendered = []

    def revoke(*args, **kwargs):
        result = original(*args, **kwargs)
        rendered.append(True)
        world["manager"].organization_role = "member"
        db_session.flush()
        return result

    monkeypatch.setattr(course_pdf, "build_pdf", revoke)
    assert (
        client.post(
            BASE + "/export.pdf", headers=headers(world["manager"]), json=payload
        ).status_code
        == 403
    )
    assert rendered == [True]


def test_pdf_downgraded_owner_cannot_receive_private_keys(client, db_session, world, monkeypatch):
    world["org"].kind = "business"
    db_session.commit()
    _, *_, version = publish(client, db_session, world["owner"])
    payload = {
        **selection(client, world, version.id),
        "include_answer_keys": True,
        "confirm_private_materials": True,
    }
    from app.services import course_pdf

    original = course_pdf.build_pdf
    rendered = []

    def downgrade(*args, **kwargs):
        result = original(*args, **kwargs)
        world["owner"].organization_role = "manager"
        db_session.flush()
        rendered.append(True)
        return result

    monkeypatch.setattr(course_pdf, "build_pdf", downgrade)
    assert (
        client.post(BASE + "/export.pdf", headers=headers(world["owner"]), json=payload).status_code
        == 403
    )
    assert rendered == [True]
