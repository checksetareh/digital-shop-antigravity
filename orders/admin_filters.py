from django import forms
from django.contrib import admin
from django.contrib.admin.views.main import PAGE_VAR

from .selectors import due_reservations


class DueReservationFilter(admin.SimpleListFilter):
    title = "مهلت رزرو"
    parameter_name = "due"

    def lookups(self, request, model_admin):
        return (("1", "سررسیدشده"),)

    def queryset(self, request, queryset):
        if self.value() == "1":
            return queryset.filter(pk__in=due_reservations().values("pk"))
        return queryset


class OrderFilterForm(forms.Form):
    product = forms.CharField(label="نام محصول هنگام سفارش", max_length=200, required=False)
    date_from = forms.DateField(
        label="از تاریخ", required=False, input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    date_to = forms.DateField(
        label="تا تاریخ", required=False, input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )

    def clean(self):
        data = super().clean()
        start, end = data.get("date_from"), data.get("date_to")
        if start and end and start > end:
            self.add_error("date_to", "تاریخ پایان باید بعد از تاریخ شروع یا برابر آن باشد.")
        return data


class OrderPeriodProductFilter(admin.ListFilter):
    title = "محصول و بازهٔ زمانی"
    template = "admin/orders/order/period_filter.html"

    def __init__(self, request, params, model, model_admin):
        super().__init__(request, params, model, model_admin)
        for key in self.expected_parameters():
            if key in params:
                self.used_parameters[key] = params.pop(key)[-1]
        self.form = OrderFilterForm(self.used_parameters or None)
        self.preserved = [
            (key, value) for key, values in request.GET.lists()
            if key != PAGE_VAR and key not in self.expected_parameters() for value in values
        ]

    def expected_parameters(self):
        return list(OrderFilterForm.base_fields)

    def has_output(self):
        return True

    def choices(self, changelist):
        return ()

    def queryset(self, request, queryset):
        if not self.form.is_bound:
            return queryset
        if not self.form.is_valid():
            return queryset.none()
        data = self.form.cleaned_data
        if data["product"]:
            queryset = queryset.filter(product_name__icontains=data["product"])
        if data["date_from"]:
            queryset = queryset.filter(placed_at__date__gte=data["date_from"])
        if data["date_to"]:
            queryset = queryset.filter(placed_at__date__lte=data["date_to"])
        return queryset
