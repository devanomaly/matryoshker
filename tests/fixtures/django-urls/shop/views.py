from rest_framework import mixins, viewsets
from rest_framework.decorators import action, api_view
from rest_framework.generics import ListAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from shop.base import BaseViewSet


class OrderViewSet(BaseViewSet):
    lookup_field = "code"

    def create(self, request):
        return Response()

    @action(detail=True, methods=["post", "delete"], url_path="hold")
    def put_on_hold(self, request, code=None):
        return Response()

    @action(detail=True)
    def lines(self, request, code=None):
        return Response()

    @lines.mapping.post
    def add_line(self, request, code=None):
        return Response()


class ProductViewSet(viewsets.ModelViewSet):
    http_method_names = ["get", "patch"]


class CouponViewSet(mixins.ListModelMixin, mixins.DestroyModelMixin, viewsets.GenericViewSet):
    pass


class ReadOnlyThingViewSet(viewsets.ReadOnlyModelViewSet):
    pass


class ArchiveViewSet(BaseViewSet):
    pass


class PickViewSet(BaseViewSet):
    def start(self, request):
        return Response()


class CartView(APIView):
    def get(self, request):
        return Response()

    def post(self, request):
        return Response()


class OrderSearch(ListAPIView):
    pass


@api_view(["GET", "PUT"])
def stock(request, pk=None):
    return Response()


def ping(request):
    return Response()


def report(request, year):
    return Response()
