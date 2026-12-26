from django.urls import path

from . import views

urlpatterns = [
    path("stock/<int:pk>/", views.stock),
    path("picks/", views.PickViewSet.as_view({"get": "list", "post": "start"})),
]
