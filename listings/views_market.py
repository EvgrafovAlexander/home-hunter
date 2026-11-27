"""Страница исторической динамики рынка и проверка параметров запроса."""

from django import forms
from django.contrib.auth.decorators import login_required
from django.shortcuts import render

from .models import SearchQuery
from .services.market_trends import market_trends_context


class MarketFiltersForm(forms.Form):
    include_excluded = forms.BooleanField(label="Полный рынок, включая исключённые", required=False)
    source = forms.ChoiceField(label="Источник", choices=[("all", "Все")] + list(SearchQuery.Source.choices), initial="all")
    district = forms.CharField(label="Район", required=False, max_length=255)
    microdistrict = forms.CharField(label="Микрорайон", required=False, max_length=255)
    rooms = forms.IntegerField(label="Комнат", required=False, min_value=0, max_value=20)
    area_min = forms.FloatField(label="Площадь от, м²", required=False, min_value=0, max_value=10000)
    area_max = forms.FloatField(label="До, м²", required=False, min_value=0, max_value=10000)
    days = forms.TypedChoiceField(label="История на графиках", choices=(
        (7, "Неделя"), (30, "Месяц"), (90, "3 месяца"), (180, "Полгода"), (365, "Год")),
        coerce=int, initial=30)
    comparison_days = forms.TypedChoiceField(label="Сравнение цен", choices=(
        (7, "За 7 дней"), (30, "За 30 дней")), coerce=int, initial=7)

    def clean(self):
        data = super().clean()
        if data.get("area_min") is not None and data.get("area_max") is not None:
            if data["area_min"] > data["area_max"]:
                self.add_error("area_max", "Верхняя граница должна быть не меньше нижней.")
        return data


@login_required
def market_trends(request):
    """Показывает динамику выбранных площадок с явными ограничениями сравнения."""
    data = request.GET.copy()
    data.setdefault("source", "all")
    data.setdefault("days", "30")
    data.setdefault("comparison_days", "7")
    form = MarketFiltersForm(data)
    context = {"form": form}
    if form.is_valid():
        context.update(market_trends_context(form.cleaned_data))
    return render(request, "listings/market_trends.html", context)
