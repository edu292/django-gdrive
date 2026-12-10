from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.core.exceptions import FieldDoesNotExist, PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect
from django.template import Context, Template, TemplateDoesNotExist
from django.template.loader import get_template
from django.urls import path, reverse
from django.utils.translation import gettext as _

from .storage import BaseGoogleDriveStorage, CachedGoogleDriveStorage

_DEFAULT_WRAPPER_TEMPLATE = Template(
    "{% load i18n %}"
    "{{ widget_html }}"
    '{% if drive_url %}<p class="help"><a href="{{ drive_url }}" target="_blank" rel="noopener noreferrer">{% translate "Open in Google Drive" %} ↗</a></p>{% endif %}'
)


class _LazyDriveFieldValue:
    def __init__(self, name: str, url: str) -> None:
        self.name = name
        self.url = url

    def __str__(self) -> str:
        return self.name


class GDriveWidgetWrapper(forms.Widget):
    template_name = "django_gdrive/widget_wrapper.html"

    def __init__(
        self,
        widget: forms.Widget,
        lazy_open_url: str,
        *,
        is_cached_storage: bool = False,
    ) -> None:
        self.widget = widget
        self.lazy_open_url = lazy_open_url
        self.is_cached_storage = is_cached_storage
        super().__init__(attrs=widget.attrs)

    @property
    def is_hidden(self) -> bool:
        return self.widget.is_hidden

    @property
    def media(self):
        return self.widget.media

    def id_for_label(self, id_: str) -> str:
        return self.widget.id_for_label(id_)

    def value_from_datadict(self, data, files, name):
        return self.widget.value_from_datadict(data, files, name)

    def value_omitted_from_data(self, data, files, name):
        return self.widget.value_omitted_from_data(data, files, name)

    def use_required_attribute(self, initial):
        return self.widget.use_required_attribute(initial)

    def _get_template(self):
        try:
            return get_template(self.template_name)
        except TemplateDoesNotExist:
            return _DEFAULT_WRAPPER_TEMPLATE

    def _build_lazy_url(self, file_name: str) -> str:
        if not file_name or not self.lazy_open_url:
            return ""
        return f"{self.lazy_open_url}?{urlencode({'path': file_name})}"

    def render(self, name, value, attrs=None, renderer=None):
        file_name = getattr(value, "name", "")
        lazy_url = self._build_lazy_url(file_name)

        if self.is_cached_storage:
            try:
                widget_html = self.widget.render(
                    name, value, attrs=attrs, renderer=renderer
                )
            except FileNotFoundError:
                widget_html = self.widget.render(
                    name,
                    _LazyDriveFieldValue(file_name, ""),
                    attrs=attrs,
                    renderer=renderer,
                )
            extra_drive_url = lazy_url
        else:
            render_value = (
                _LazyDriveFieldValue(file_name, lazy_url) if file_name else value
            )
            widget_html = self.widget.render(
                name, render_value, attrs=attrs, renderer=renderer
            )
            extra_drive_url = ""

        return self._get_template().render(
            Context({"widget_html": widget_html, "drive_url": extra_drive_url})
        )


class GDriveAdminMixin:
    gdrive_widget_wrapper = GDriveWidgetWrapper

    def _get_gdrive_field(self, field_name: str):
        try:
            db_field = self.model._meta.get_field(field_name)
        except FieldDoesNotExist:
            return None
        if isinstance(getattr(db_field, "storage", None), BaseGoogleDriveStorage):
            return db_field
        return None

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        storage = getattr(db_field, "storage", None)
        if formfield and isinstance(storage, BaseGoogleDriveStorage):
            opts = self.model._meta
            lazy_url = reverse(
                f"{self.admin_site.name}:{opts.app_label}_{opts.model_name}_gdrive_open",
                kwargs={"field_name": db_field.name},
            )
            formfield.widget = self.gdrive_widget_wrapper(
                formfield.widget,
                lazy_url,
                is_cached_storage=isinstance(storage, CachedGoogleDriveStorage),
            )
        return formfield

    def get_urls(self):
        opts = self.model._meta
        custom_urls = [
            path(
                "gdrive-open/<str:field_name>/",
                self.admin_site.admin_view(self.gdrive_open_view),
                name=f"{opts.app_label}_{opts.model_name}_gdrive_open",
            ),
        ]
        return custom_urls + super().get_urls()

    def gdrive_open_view(self, request: HttpRequest, field_name: str) -> HttpResponse:
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied

        db_field = self._get_gdrive_field(field_name)
        file_path = request.GET.get("path", "")
        if not db_field or not file_path:
            raise Http404

        qs = self.get_queryset(request).filter(**{db_field.name: file_path})
        if not qs.exists():
            raise Http404

        item = db_field.storage.client.find_by_path(file_path)
        if not item:
            self.message_user(
                request,
                _("'%(path)s' is not on Google Drive yet (sync may still be pending).")
                % {"path": file_path},
                level=messages.WARNING,
            )
            changelist_url = reverse(
                f"{self.admin_site.name}:{self.model._meta.app_label}_{self.model._meta.model_name}_changelist"
            )
            return HttpResponseRedirect(
                request.META.get("HTTP_REFERER") or changelist_url
            )

        return HttpResponseRedirect(item.web_view_link)
