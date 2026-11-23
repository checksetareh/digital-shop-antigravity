from django.contrib import admin
from django.urls import path

admin.site.site_header = "مدیریت فروشگاه محصولات دیجیتال"
admin.site.site_title = "فروشگاه دیجیتال"
admin.site.index_title = "مدیریت فروشگاه"

urlpatterns = [path("admin/", admin.site.urls)]
