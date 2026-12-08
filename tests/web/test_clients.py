"""The client page: template choice and navigation."""
from fastapi.testclient import TestClient

from tests.helpers import requires_database
from tests.web.helpers import make_template_bytes, signup

pytestmark = requires_database


def test_navigation_breadcrumbs_and_section_nav(http_client):
    """The Practice -> Clients -> Client -> Job breadcrumb chain, and the
    job page's sticky jump-link section nav - added after real user
    feedback that opening a client and going into a job left no way to
    move back up or jump between the many standalone-check sections
    without scrolling. Every level of the practice hierarchy should
    carry a breadcrumb back to its parent; the job page additionally
    gets a "Back to {client}" link and a jump-nav bar across every
    standalone section plus the source-documents upload area."""
    c = http_client
    practice_id = signup(c, admin_email="nav@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Nav Test Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.get(f"/practices/{practice_id}")
    assert resp.status_code == 200
    assert 'class="breadcrumb"' in resp.text

    resp = c.get(f"/practices/{practice_id}/clients")
    assert resp.status_code == 200
    assert 'class="breadcrumb"' in resp.text
    assert f'href="/practices/{practice_id}"' in resp.text

    resp = c.get(f"/clients/{client_id}")
    assert resp.status_code == 200
    html = resp.text
    assert 'class="breadcrumb"' in html
    assert f'href="/practices/{practice_id}"' in html
    assert f'href="/practices/{practice_id}/clients"' in html
    assert "Nav Test Client" in html

    resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    html = resp.text
    assert 'class="breadcrumb"' in html
    assert f'href="/practices/{practice_id}"' in html
    assert f'href="/practices/{practice_id}/clients"' in html
    assert f'href="/clients/{client_id}"' in html
    assert "Back to Nav Test Client" in html
    assert 'class="section-nav"' in html
    for anchor in ("#generate", "#vat-recon", "#paye-recon", "#control-accounts",
                   "#debtors-creditors", "#fixed-asset-register", "#bank-recon", "#source-documents"):
        assert f'href="{anchor}"' in html


def test_set_client_template_switches_to_and_from_system_default(http_client):
    c = http_client
    practice_id = signup(c, admin_email="clienttemplate@acme.test")
    resp = c.post(
        f"/practices/{practice_id}/templates",
        data={"name": "Bespoke Template"},
        files={"file": ("template.xlsx", make_template_bytes(),
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    from app import storage
    template_id = storage.list_templates(practice_id)[0]["id"]

    # a client created without picking a template falls back to the
    # practice's default (the only template that exists, set automatically)
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Template Switch Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    assert storage.get_client(client_id)["template_id"] == template_id

    # switch to the system's own default (no custom template)
    resp = c.post(f"/clients/{client_id}/template", data={"template_id": ""}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/clients/{client_id}"
    assert storage.get_client(client_id)["template_id"] is None

    page = c.get(f"/clients/{client_id}")
    assert "System default (no custom template)" in page.text

    # switch back to the bespoke template
    resp = c.post(f"/clients/{client_id}/template", data={"template_id": template_id}, follow_redirects=False)
    assert resp.status_code == 303
    assert storage.get_client(client_id)["template_id"] == template_id


def test_set_client_template_rejects_foreign_template(http_client):
    c = http_client
    practice_a_id = signup(c, admin_email="foreigntemplate-a@acme.test")
    resp = c.post(f"/practices/{practice_a_id}/clients", data={"name": "Client A"}, follow_redirects=False)
    client_a_id = resp.headers["location"].rsplit("/", 1)[-1]

    from app import storage
    from app.main import app as fastapi_app
    other = TestClient(fastapi_app)
    invite_b = storage.create_invite("foreigntemplate-b@firm-b.test")
    resp = other.post("/practices", data={
        "invite_token": invite_b["id"],
        "practice_name": "Firm B Templates", "admin_name": "B Partner",
        "admin_email": "foreigntemplate-b@firm-b.test", "admin_password": "firm-b-password",
    }, follow_redirects=False)
    practice_b_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = other.post(
        f"/practices/{practice_b_id}/templates",
        data={"name": "Firm B's Template"},
        files={"file": ("template.xlsx", make_template_bytes(),
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    from app import storage
    foreign_template_id = storage.list_templates(practice_b_id)[0]["id"]

    resp = c.post(f"/clients/{client_a_id}/template", data={"template_id": foreign_template_id}, follow_redirects=False)
    assert resp.status_code == 404
    assert storage.get_client(client_a_id)["template_id"] is None
