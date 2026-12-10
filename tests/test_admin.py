from types import ModuleType

import pytest
from django import forms
from django.apps import apps
from django.contrib import admin
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import PermissionDenied
from django.contrib.auth.models import AnonymousUser, User
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.db import connection, models
from django.http import Http404
from django.test import RequestFactory, override_settings
from django.urls import path, reverse

from django_gdrive.admin import GDriveAdminMixin, GDriveWidgetWrapper
from django_gdrive.client import DriveItem

pytestmark = pytest.mark.django_db(transaction=True)


class DummyDocAdmin(GDriveAdminMixin, admin.ModelAdmin):
    pass


@pytest.fixture
def dummy_doc_model(drive_settings):
    class DummyDoc(models.Model):
        title = models.CharField(max_length=50, default="doc")
        direct_file = models.FileField(upload_to="direct/", storage=storages["gdrive"])
        cached_file = models.FileField(
            upload_to="cached/", storage=storages["cached_gdrive"], blank=True
        )

        class Meta:
            app_label = "contenttypes"

    with connection.schema_editor() as editor:
        editor.create_model(DummyDoc)

    yield DummyDoc

    with connection.schema_editor() as editor:
        editor.delete_model(DummyDoc)
    apps.all_models["contenttypes"].pop("dummydoc", None)
    apps.clear_cache()


@pytest.fixture
def admin_env(dummy_doc_model):
    site = AdminSite(name="test_admin")
    model_admin = DummyDocAdmin(dummy_doc_model, site)
    site.register(dummy_doc_model, DummyDocAdmin)
    urlconf = ModuleType("test_admin_urls")
    urlconf.urlpatterns = [path("admin/", site.urls)]
    with override_settings(ROOT_URLCONF=urlconf):
        yield site, model_admin, dummy_doc_model


def _make_request(
    path: str = "/",
    *,
    user: User | AnonymousUser | None = None,
    referer: str | None = None,
):
    rf = RequestFactory()
    headers = {"HTTP_REFERER": referer} if referer is not None else {}
    request = rf.get(path, **headers)
    request.user = user or AnonymousUser()
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


# --- GDriveWidgetWrapper tests ---


def test_widget_wrapper_direct_storage_injects_lazy_url(dummy_doc_model) -> None:
    wrapper = GDriveWidgetWrapper(
        forms.ClearableFileInput(),
        "/admin/app/model/gdrive-open/direct_file/",
        is_cached_storage=False,
    )

    field_val = dummy_doc_model(direct_file="direct/report.pdf").direct_file
    html = wrapper.render("direct_file", field_val)

    assert "/admin/app/model/gdrive-open/direct_file/?path=direct%2Freport.pdf" in html
    assert "Open in Google Drive" not in html


def test_widget_wrapper_cached_storage_appends_drive_help_link(
    dummy_doc_model,
) -> None:
    storages["local"].save("cached/local.pdf", ContentFile(b"pdf"))
    wrapper = GDriveWidgetWrapper(
        forms.ClearableFileInput(),
        "/admin/app/model/gdrive-open/cached_file/",
        is_cached_storage=True,
    )

    field_val = dummy_doc_model(cached_file="cached/local.pdf").cached_file
    html = wrapper.render("cached_file", field_val)

    assert "/admin/app/model/gdrive-open/cached_file/?path=cached%2Flocal.pdf" in html
    assert "Open in Google Drive" in html


def test_widget_wrapper_cached_storage_handles_missing_local_file() -> None:
    class MissingLocalWidget(forms.Widget):
        def render(self, name, value, attrs=None, renderer=None):
            if getattr(value, "url", None):
                raise FileNotFoundError("not hydrated yet")
            return f"<span>{value}</span>"

    class UnhydratedFieldFile:
        name = "cached/unhydrated.pdf"

        @property
        def url(self) -> str:
            raise FileNotFoundError("not hydrated yet")

    wrapper = GDriveWidgetWrapper(
        MissingLocalWidget(),
        "/admin/app/model/gdrive-open/cached_file/",
        is_cached_storage=True,
    )
    html = wrapper.render("cached_file", UnhydratedFieldFile())

    assert "<span>cached/unhydrated.pdf</span>" in html
    assert "Open in Google Drive" in html


def test_widget_wrapper_empty_value_renders_without_link() -> None:
    wrapper = GDriveWidgetWrapper(
        forms.ClearableFileInput(),
        "/admin/app/model/gdrive-open/cached_file/",
        is_cached_storage=True,
    )
    html = wrapper.render("cached_file", None)
    assert "Open in Google Drive" not in html


def test_widget_wrapper_delegates_attributes() -> None:
    base_widget = forms.ClearableFileInput(attrs={"class": "custom"})
    wrapper = GDriveWidgetWrapper(base_widget, "/open/")
    assert wrapper.is_hidden is False
    assert wrapper.id_for_label("id_file") == "id_file"
    assert wrapper.clear_checkbox_name("file") == "file-clear"


# --- GDriveAdminMixin & gdrive_open_view tests ---


def test_formfield_for_dbfield_wraps_only_gdrive_fields(admin_env) -> None:
    _, model_admin, DummyDoc = admin_env
    staff = User.objects.create_user("staff", is_staff=True)
    request = _make_request(user=staff)

    title_ff = model_admin.formfield_for_dbfield(
        DummyDoc._meta.get_field("title"), request
    )
    direct_ff = model_admin.formfield_for_dbfield(
        DummyDoc._meta.get_field("direct_file"), request
    )
    cached_ff = model_admin.formfield_for_dbfield(
        DummyDoc._meta.get_field("cached_file"), request
    )

    assert not isinstance(title_ff.widget, GDriveWidgetWrapper)
    assert isinstance(direct_ff.widget, GDriveWidgetWrapper)
    assert direct_ff.widget.is_cached_storage is False
    assert isinstance(cached_ff.widget, GDriveWidgetWrapper)
    assert cached_ff.widget.is_cached_storage is True


def test_formfield_for_dbfield_skips_inline_admin(admin_env) -> None:
    site, _, DummyDoc = admin_env

    class DummyInline(GDriveAdminMixin, admin.TabularInline):
        model = DummyDoc

    inline = DummyInline(DummyDoc, site)
    request = _make_request()
    ff = inline.formfield_for_dbfield(DummyDoc._meta.get_field("direct_file"), request)
    assert not isinstance(ff.widget, GDriveWidgetWrapper)


def test_gdrive_open_view_requires_permission(admin_env) -> None:
    _, model_admin, _ = admin_env
    no_perm_user = User.objects.create_user("viewer", is_staff=True)
    request = _make_request(user=no_perm_user)

    with pytest.raises(PermissionDenied):
        model_admin.gdrive_open_view(request, "direct_file")


def test_gdrive_open_view_404_on_invalid_field_empty_path_or_unowned_row(
    admin_env,
) -> None:
    _, model_admin, _ = admin_env
    superuser = User.objects.create_superuser("admin", "a@example.com", "pw")

    with pytest.raises(Http404):
        model_admin.gdrive_open_view(
            _make_request("/?path=a.txt", user=superuser), "title"
        )

    with pytest.raises(Http404):
        model_admin.gdrive_open_view(_make_request("/", user=superuser), "direct_file")

    with pytest.raises(Http404):
        model_admin.gdrive_open_view(
            _make_request("/?path=direct/orphan.txt", user=superuser), "direct_file"
        )


def test_gdrive_open_view_redirects_to_drive_web_view_link(
    admin_env, monkeypatch
) -> None:
    _, model_admin, DummyDoc = admin_env
    superuser = User.objects.create_superuser("admin", "a@example.com", "pw")
    doc = DummyDoc.objects.create(direct_file="direct/contract.pdf")

    item = DriveItem(
        id="drive_abc",
        name="contract.pdf",
        mime_type="application/pdf",
        size=1024,
        parent_id="root",
    )
    monkeypatch.setattr(
        DummyDoc._meta.get_field("direct_file").storage.client,
        "find_by_path",
        lambda path: item if path == doc.direct_file.name else None,
    )

    request = _make_request(f"/?path={doc.direct_file.name}", user=superuser)
    response = model_admin.gdrive_open_view(request, "direct_file")

    assert response.status_code == 302
    assert response["Location"] == "https://drive.google.com/file/d/drive_abc/view"


def test_gdrive_open_view_pending_sync_warns_and_blocks_open_redirect(
    admin_env, monkeypatch
) -> None:
    _, model_admin, DummyDoc = admin_env
    superuser = User.objects.create_superuser("admin", "a@example.com", "pw")
    doc = DummyDoc.objects.create(cached_file="cached/pending.pdf")

    monkeypatch.setattr(
        DummyDoc._meta.get_field("cached_file").storage.client,
        "find_by_path",
        lambda path: None,
    )

    evil_req = _make_request(
        f"/?path={doc.cached_file.name}",
        user=superuser,
        referer="https://evil.example.com/phish",
    )
    resp = model_admin.gdrive_open_view(evil_req, "cached_file")
    assert resp.status_code == 302
    assert resp["Location"] == reverse("test_admin:contenttypes_dummydoc_changelist")
    assert any("not on Google Drive yet" in m.message for m in evil_req._messages)

    safe_referer = f"http://testserver/admin/contenttypes/dummydoc/{doc.pk}/change/"
    safe_req = _make_request(
        f"/?path={doc.cached_file.name}",
        user=superuser,
        referer=safe_referer,
    )
    resp2 = model_admin.gdrive_open_view(safe_req, "cached_file")
    assert resp2.status_code == 302
    assert resp2["Location"] == safe_referer


def test_gdrive_open_view_enforces_object_level_permission(admin_env) -> None:
    site, _, DummyDoc = admin_env

    class ObjectRestrictedAdmin(GDriveAdminMixin, admin.ModelAdmin):
        def has_view_permission(self, request, obj=None):
            return obj is None

    restricted_admin = ObjectRestrictedAdmin(DummyDoc, site)
    staff = User.objects.create_user("staff2", is_staff=True)
    doc = DummyDoc.objects.create(direct_file="direct/secret.pdf")

    request = _make_request(f"/?path={doc.direct_file.name}", user=staff)
    with pytest.raises(PermissionDenied):
        restricted_admin.gdrive_open_view(request, "direct_file")
