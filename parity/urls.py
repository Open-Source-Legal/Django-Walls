"""Two admin sites over the same models: one per library."""

from django.urls import path

from parity.admin_sites import SITES

urlpatterns = [path(f"{name}/", site.urls) for name, site in SITES.items()]
