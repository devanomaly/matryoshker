"""Routers: a variable not called `router`, a loop, a registry merged into another."""
from rest_framework.routers import DefaultRouter, SimpleRouter

from .views import (ArchiveViewSet, CouponViewSet, OrderViewSet, ProductViewSet,
                    ReadOnlyThingViewSet)

api_router = DefaultRouter()
api_router.register(r"orders", OrderViewSet, basename="order")
api_router.register(prefix="products", viewset=ProductViewSet, basename="product")

for name, viewset in (("coupons", CouponViewSet), ("things", ReadOnlyThingViewSet)):
    api_router.register(name, viewset, basename=name)

more = SimpleRouter()
more.register("archive", ArchiveViewSet, basename="archive")
api_router.registry.extend(more.registry)
