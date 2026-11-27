"""Проверки исторической выборки, недельных сравнений и HTTP-границы."""

from copy import deepcopy
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.urls import reverse

from listings.models import Listing, ListingSearchQuery, MarketDailySnapshot, Scan, SearchQuery
from listings.services.market_trends import capture_market_snapshot, market_trends_context

pytestmark = pytest.mark.django_db
NOW = datetime(2026, 11, 8, 23, 55, tzinfo=ZoneInfo("Asia/Yekaterinburg"))
FILTERS = {"source": "cian", "weeks": 12}
QUALITY = {"search_count": 1, "successful_searches": 1, "failed_scans": 0,
           "running_scans": 0, "coverage": "unverified"}


def row(pk, *, price=5_000_000, active=True, **kwargs):
    return {"id": pk, "price": price, "area": 50, "rooms": 2, "district": "Кировский",
            "microdistrict": "Центр", "active": active,
            "first_seen_at": (NOW - timedelta(days=30)).isoformat(), **kwargs}


def history(before, after):
    for offset in range(8):
        instant = NOW - timedelta(days=offset)
        MarketDailySnapshot.objects.create(
            day=instant.date(), source="cian", captured_at=instant, scope_hash="scope-a",
            quality=deepcopy(QUALITY), listings=deepcopy(before if offset else after),
        )


def last_point(**filters):
    return market_trends_context({**FILTERS, **filters}, today=NOW.date())["points"][-1]


def test_capture_is_immutable_and_ignores_personal_visibility():
    search = SearchQuery.objects.create(name="Поиск", source="cian", url="https://example.test/search")
    listing = Listing.objects.create(source="cian", external_id="1", url="https://example.test/1",
                                     title="Квартира", price=5_000_000, area=50, is_visible=False,
                                     first_seen_at=NOW - timedelta(days=1))
    ListingSearchQuery.objects.create(listing=listing, search_query=search)
    Scan.objects.create(search_query=search, source="cian", mode="fast", status="success",
                        started_at=NOW - timedelta(hours=1), finished_at=NOW - timedelta(minutes=5))
    with patch("listings.services.market_trends.timezone.now", return_value=NOW):
        result = capture_market_snapshot()
        listing.price = 4_000_000
        listing.save()
        repeated = capture_market_snapshot()
        call_command("capture_market_snapshot", stdout=StringIO())
    snapshot = next(item for item in result if item.source == "cian")
    assert snapshot.day == NOW.date()
    assert snapshot.listings[0]["price"] == 5_000_000
    assert snapshot.listings[0]["active"] is True
    assert snapshot.quality == QUALITY
    assert [item.pk for item in result] == [item.pk for item in repeated]
    assert MarketDailySnapshot.objects.count() == 3
    assert "https://" not in str(snapshot.quality)


def test_capture_scope_changes_and_inactive_search_relation():
    search = SearchQuery.objects.create(name="Поиск", source="cian", url="https://example.test/a")
    listing = Listing.objects.create(source="cian", external_id="1", title="Квартира", price=1,
                                     first_seen_at=NOW - timedelta(days=1))
    ListingSearchQuery.objects.create(listing=listing, search_query=search, is_active=False)
    with patch("listings.services.market_trends.timezone.now", return_value=NOW):
        capture_market_snapshot()
    original = MarketDailySnapshot.objects.get(source="cian")
    assert original.listings[0]["active"] is False
    assert original.quality["successful_searches"] == 0
    search.url = "https://example.test/b"
    search.save()
    with patch("listings.services.market_trends.timezone.now", return_value=NOW + timedelta(days=1)):
        capture_market_snapshot()
    assert MarketDailySnapshot.objects.filter(source="cian").last().scope_hash != original.scope_hash


def test_prices_flows_and_composition_are_separate():
    before = [row(1), row(2), row(3)]
    after = [row(1, price=4_500_000), row(2), row(3, active=False),
             row(4, price=10_000_000, first_seen_at=(NOW - timedelta(days=1)).isoformat())]
    history(before, after)
    point = last_point()
    assert point["active"] == 3
    assert point["samples"] == 3
    assert (point["median"], point["q25"], point["q75"]) == (100_000, 95_000, 150_000)
    assert (point["new"], point["removed"]) == (1, 1)
    assert point["matched_count"] == 2
    assert point["reduced_pct"] == 50
    assert point["matched_change"] == -5


@pytest.mark.parametrize("problem", ["gap", "scope", "version", "no_scan", "no_search"])
def test_incomplete_or_incomparable_history_does_not_invent_changes(problem):
    history([row(1)], [row(1, price=4_000_000)])
    middle = MarketDailySnapshot.objects.get(day=(NOW - timedelta(days=3)).date())
    if problem == "gap":
        middle.delete()
    else:
        if problem == "scope":
            middle.scope_hash = "scope-b"
        elif problem == "version":
            middle.methodology_version = 2
        elif problem == "no_scan":
            middle.quality["successful_searches"] = 0
        else:
            middle.quality["search_count"] = 0
        middle.save()
    point = last_point()
    assert point["median"] == 80_000
    assert point["reduced_pct"] is None
    assert point["new"] is None
    assert point["removed"] is None


def test_historical_filters_and_changed_characteristics_exclude_false_price_change():
    history([row(1), row(2), row(3)],
            [row(1, price=4_000_000, area=60), row(2, price=4_000_000, district="Советский"), row(3, price=None)])
    point = last_point(district="Кировский", area_max=55)
    assert point["active"] == 1
    assert point["samples"] == 0
    assert point["median"] is None
    assert point["matched_count"] == 0
    assert point["reduced_pct"] is None
    assert point["removed"] == 0
    context = market_trends_context(FILTERS, today=NOW.date())
    assert context["options"]["district"] == ["Кировский", "Советский"]
    assert last_point(source="avito")["active"] is None


def test_missing_week_is_not_zero_and_current_week_has_latest_point():
    instant = NOW + timedelta(days=2)
    MarketDailySnapshot.objects.create(day=instant.date(), source="cian", captured_at=instant,
                                       scope_hash="x", quality=QUALITY, listings=[row(1)])
    context = market_trends_context(FILTERS, today=instant.date())
    assert context["points"][-1]["day"] == instant.date().isoformat()
    assert context["points"][-1]["active"] == 1
    assert context["points"][-2]["active"] is None
    assert context["points"][-1]["new"] is None


def test_view_requires_login_validates_filters_and_renders_history(client):
    url = reverse("market_trends")
    assert client.get(url).status_code == 302
    user = get_user_model().objects.create_user(username="market-reader")
    client.force_login(user)
    assert "История ещё не накоплена" in client.get(url).content.decode()
    history([row(1)], [row(1)])
    with patch("listings.services.market_trends.timezone.localdate", return_value=NOW.date()):
        response = client.get(url)
    assert response.status_code == 200
    assert 'id="market-points"' in response.content.decode()
    assert 'data-market-chart="matched"' in response.content.decode()
    assert "Сводка по районам за 7 дней" in response.content.decode()
    assert 'id="id_comparison_days"' not in response.content.decode()
    assert "Один период для всей страницы" in response.content.decode()
    assert response.context["district_summary"][0]["unchanged_pct"] == 100
    assert response.context["points"][-1]["median"] == 100_000
    for params in ({"source": "unknown"}, {"days": 999}, {"area_min": 70, "area_max": 50},
                   {"area_min": "nan"}, {"rooms": "<script>"}):
        invalid = client.get(url, params)
        assert invalid.status_code == 200
        assert invalid.context["form"].errors
        assert 'id="market-points"' not in invalid.content.decode()


def test_district_summary_separates_price_changes_from_composition():
    history([row(1), row(2), row(3), row(4)],
            [row(1, price=4_500_000), row(2, price=5_500_000), row(3),
             row(4, active=False), row(5, price=10_000_000)])
    summary = market_trends_context(FILTERS, today=NOW.date())["district_summary"]
    assert len(summary) == 1
    point = summary[0]
    assert point["district"] == "Кировский"
    assert point["active"] == 4
    assert point["matched_count"] == 3
    assert point["reduced_pct"] == point["increased_pct"] == point["unchanged_pct"] == 33.3
    assert point["mean_change"] == 0
    assert point["typical_reduction"] == -10
    assert point["typical_increase"] == 10
    assert point["median_change"] == 5
    assert point["small_sample"] is True


def test_district_summary_respects_filters_and_unknown_district():
    history([row(1), row(2, district=None), row(3, district="Советский", rooms=3)],
            [row(1, price=4_000_000), row(2, district=None),
             row(3, district="Советский", rooms=3)])
    context = market_trends_context({**FILTERS, "rooms": 2}, today=NOW.date())
    assert {p["district"] for p in context["district_summary"]} == {"Кировский", "Район не указан"}
    unknown = next(p for p in context["district_summary"] if p["district"] == "Район не указан")
    assert unknown["matched_count"] == 1
    assert unknown["unchanged_pct"] == 100
    assert unknown["typical_reduction"] is None
    assert unknown["typical_increase"] is None
    selected = market_trends_context({**FILTERS, "district": "Кировский"}, today=NOW.date())
    assert len(selected["district_summary"]) == 1
    assert selected["district_summary"][0]["reduced_pct"] == 100


@pytest.mark.parametrize("problem", ["gap", "scope", "no_scan"])
def test_district_summary_does_not_compare_unreliable_history(problem):
    history([row(1)], [row(1, price=4_000_000)])
    middle = MarketDailySnapshot.objects.get(day=(NOW - timedelta(days=3)).date())
    if problem == "gap":
        middle.delete()
    else:
        if problem == "scope":
            middle.scope_hash = "other"
        else:
            middle.quality["successful_searches"] = 0
        middle.save()
    point = market_trends_context(FILTERS, today=NOW.date())["district_summary"][0]
    assert point["median"] == 80_000
    for key in ("median_change", "reduced_pct", "increased_pct", "unchanged_pct", "mean_change",
                "typical_reduction", "typical_increase", "matched_count"):
        assert point[key] is None



def test_all_sources_combines_rows_and_compares_within_listing():
    history([row(1)], [row(1, price=4_500_000)])
    for snapshot in list(MarketDailySnapshot.objects.all()):
        MarketDailySnapshot.objects.create(
            day=snapshot.day, source="avito", captured_at=snapshot.captured_at,
            scope_hash="avito", quality=deepcopy(QUALITY),
            listings=[row(2, price=6_000_000 if snapshot.day == NOW.date() else 5_000_000)],
        )
    context = market_trends_context({**FILTERS, "source": "all"}, today=NOW.date())
    point = context["district_summary"][0]
    assert point["active"] == 2
    assert point["matched_count"] == 2
    assert point["reduced_pct"] == point["increased_pct"] == 50
    assert point["mean_change"] == 5
    assert context["all_sources"] is True
    MarketDailySnapshot.objects.filter(source="avito").update(quality={**QUALITY, "successful_searches": 0})
    assert market_trends_context({**FILTERS, "source": "all"}, today=NOW.date())["district_summary"][0]["matched_count"] == 2
    MarketDailySnapshot.objects.filter(source="cian", day=NOW.date()).update(quality={**QUALITY, "successful_searches": 0})
    assert market_trends_context({**FILTERS, "source": "all"}, today=NOW.date())["district_summary"][0]["matched_count"] is None


def test_all_sources_missing_day_does_not_create_false_comparison():
    history([row(1)], [row(1)])
    MarketDailySnapshot.objects.create(day=NOW.date(), source="avito", captured_at=NOW,
                                       scope_hash="avito", quality=QUALITY, listings=[row(2)])
    point = market_trends_context({**FILTERS, "source": "all"}, today=NOW.date())["district_summary"][0]
    assert point["active"] == 2
    assert point["matched_count"] is None


def test_monthly_comparison_requires_31_days_and_uses_30_day_baseline():
    for offset in range(31):
        instant = NOW - timedelta(days=offset)
        MarketDailySnapshot.objects.create(
            day=instant.date(), source="cian", captured_at=instant, scope_hash="scope",
            quality=QUALITY, listings=[row(1, price=5_000_000 if offset else 4_000_000)])
    filters = {"source": "cian", "days": 30, "comparison_days": 30}
    context = market_trends_context(filters, today=NOW.date())
    assert context["district_summary"][0]["mean_change"] == -20
    assert context["comparison_start"] == NOW.date() - timedelta(days=30)
    MarketDailySnapshot.objects.filter(day=NOW.date() - timedelta(days=20)).delete()
    assert market_trends_context(filters, today=NOW.date())["district_summary"][0]["mean_change"] is None


def test_market_filter_choices_are_readable_and_validate_intervals():
    from listings.views_market import MarketFiltersForm

    for days in (7, 30, 90, 180):
        form = MarketFiltersForm({"source": "all", "days": days, "comparison_days": 30})
        assert form.is_valid()
    assert not MarketFiltersForm({"source": "all", "days": 365}).is_valid()
    assert "comparison_days" not in MarketFiltersForm().fields



def test_one_period_aligns_daily_charts_and_district_summary():
    history([row(1)], [row(1, price=4_000_000)])
    context = market_trends_context({"source": "cian", "days": 7, "comparison_days": 30}, today=NOW.date())
    points = context["points"]
    assert len(points) == 8
    assert points[0]["day"] == context["comparison_start"].isoformat()
    assert points[-1]["day"] == context["period_end"].isoformat()
    assert points[0]["mean_change"] == 0
    assert points[1]["matched_count"] == 1
    assert points[-1]["mean_change"] == context["district_summary"][0]["mean_change"] == -20
    assert context["comparison_days"] == 7


def test_period_is_anchored_to_last_observation_not_current_date():
    history([row(1)], [row(1, price=4_000_000)])
    context = market_trends_context({"source": "cian", "days": 7}, today=NOW.date() + timedelta(days=3))
    assert context["period_end"] == NOW.date()
    assert context["comparison_start"] == NOW.date() - timedelta(days=7)
    assert context["district_summary"][0]["mean_change"] == -20



def test_avito_comparison_uses_snapshots_without_successful_scans():
    history([row(1)], [row(1, price=4_000_000)])
    MarketDailySnapshot.objects.all().update(source="avito", quality={**QUALITY, "successful_searches": 0, "failed_scans": 4})
    point = market_trends_context({"source": "avito", "days": 7}, today=NOW.date())["district_summary"][0]
    assert point["matched_count"] == 1
    assert point["mean_change"] == -20
    middle = MarketDailySnapshot.objects.get(day=NOW.date() - timedelta(days=3))
    middle.delete()
    assert market_trends_context({"source": "avito", "days": 7}, today=NOW.date())["district_summary"][0]["mean_change"] is None


def test_domclick_is_excluded_from_all_sources_and_choices():
    from listings.views_market import MarketFiltersForm

    history([row(1)], [row(1, price=4_000_000)])
    MarketDailySnapshot.objects.create(day=NOW.date(), source="domclick", captured_at=NOW,
                                       scope_hash="domclick", quality={}, listings=[row(2, price=1)])
    context = market_trends_context({"source": "all", "days": 7}, today=NOW.date())
    assert context["district_summary"][0]["active"] == 1
    assert context["district_summary"][0]["mean_change"] == -20
    assert not MarketFiltersForm({"source": "domclick", "days": 7}).is_valid()
