"""Behavior the views inherit, so a route can lead to a method of another file."""
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response


class ExportMixin:
    @action(detail=False, methods=["get"], url_path="export/(?P<kind>[a-z]+)")
    def export(self, request, kind=None):
        return Response(kind)


class BaseViewSet(ExportMixin, viewsets.ViewSet):
    def list(self, request):
        return Response([])
