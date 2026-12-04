"""common/: results, freshness, input checks and masking. Pure Python, no cloud."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from common import config, freshness, inputs, masking, results

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


# --- freshness -------------------------------------------------------------------------------

def test_every_feed_has_an_allowed_age():
    assert set(freshness.FEED_MAX_AGE_MINUTES) == {"orders", "inventory", "carrier_events",
                                                   "warehouse_events", "change_log"}


def test_fresh_within_the_limit_stale_beyond_it():
    limit = config.INVENTORY_MAX_AGE_MINUTES
    assert freshness.freshness("inventory", NOW - timedelta(minutes=limit), NOW) == "fresh"
    assert freshness.freshness("inventory", NOW - timedelta(minutes=limit + 1), NOW) == "stale"


def test_no_time_or_a_future_time_is_stale():
    assert freshness.freshness("orders", None, NOW) == "stale"
    assert freshness.freshness("orders", NOW + timedelta(minutes=10), NOW) == "stale"
    assert freshness.freshness("orders", NOW + timedelta(seconds=30), NOW) == "fresh"   # clock noise


def test_a_stopped_carrier_feed_is_stale():          # review finding 2: not only stock is checked
    five_days = NOW - timedelta(days=5)
    assert freshness.freshness("carrier_events", five_days, NOW) == "stale"


def test_unknown_feed_is_an_error_not_a_default():
    with pytest.raises(ValueError):
        freshness.freshness("weather", NOW, NOW)


def test_hours_and_naive_times_count_as_utc():
    assert freshness.hours_between(NOW - timedelta(hours=6), NOW) == 6.0
    assert freshness.hours_ago(NOW + timedelta(hours=72), NOW) == -72.0
    assert freshness.age_minutes(datetime(2026, 12, 4, 11, 0), NOW) == 60          # naive = UTC


# --- results ---------------------------------------------------------------------------------

def test_ok_result_has_the_contract_and_freshness_from_its_feed():
    snapshot = NOW - timedelta(minutes=10)
    r = results.ok("INV", "WH-BLR-01/SKU-74512", "bigquery:inventory", {"available": 7},
                   feed="inventory", source_time=snapshot, now=NOW)
    assert r["status"] == "ok" and r["freshness"] == "fresh" and r["age_minutes"] == 10
    assert r["source_time"] == "2026-12-04T11:50:00Z" and r["read_at"] == "2026-12-04T12:00:00Z"
    assert inputs.EVIDENCE_ID.fullmatch(r["evidence_id"])


def test_evidence_id_is_stable_and_changes_with_the_fact_or_its_time():
    t = NOW - timedelta(hours=1)
    a = results.evidence_id("ORD", "ORD-78421", t)
    assert a == results.evidence_id("ORD", "ORD-78421", t)
    assert a != results.evidence_id("ORD", "ORD-78421", NOW)
    assert a.startswith("EV-ORD-ORD-78421-")
    assert results.evidence_id("CAR", "carrier:Blue Dart").startswith("EV-CAR-carrier:Blue_Dart-")


def test_not_found_is_evidence_and_errors_say_if_retrying_helps():
    nf = results.not_found("ORD", "ORD-99999", "bigquery:orders", "No such order")
    assert nf["status"] == "not_found" and nf["evidence_id"].startswith("EV-ORD-ORD-99999-")
    err = results.error("bigquery:orders", "unavailable", "BigQuery down")
    assert err["retryable"] is True and err["evidence_id"] is None
    assert results.error("x", "made_up_type", "?")["error_type"] == "internal"
    assert results.no_evidence("search", "nothing relevant")["status"] == "no_evidence"


def test_collect_evidence_ids_finds_nested_ones_once():
    value = {"evidence_id": "EV-FUL-ORD-1-aaaaaa",
             "data": {"evidence_ids": ["EV-INV-X-bbbbbb", "EV-FUL-ORD-1-aaaaaa"],
                      "options": [{"evidence_id": "EV-INV-Y-cccccc"}]}}
    assert results.collect_evidence_ids(value) == ["EV-FUL-ORD-1-aaaaaa", "EV-INV-X-bbbbbb", "EV-INV-Y-cccccc"]


# --- inputs ----------------------------------------------------------------------------------

@pytest.mark.parametrize("kind, value, expected", [
    ("order_id", "ord-78421 ", "ORD-78421"),
    ("order_id", "78421", None),
    ("order_id", "ORD-78421; DROP TABLE orders", None),
    ("warehouse_id", "wh-blr-01", "WH-BLR-01"),
    ("sku", "SKU-74512", "SKU-74512"),
    ("change_id", "CHG-2311", "CHG-2311"),
    ("change_id", None, None),
])
def test_check_id(kind, value, expected):
    cleaned, message = inputs.check_id(kind, value)
    assert cleaned == expected
    assert (message is None) == (expected is not None)


def test_positive_int_accepts_whole_positive_numbers_only():
    assert inputs.positive_int("40") == inputs.positive_int(40.0) == 40
    assert inputs.positive_int(500, maximum=100) == 100
    for bad in (0, -1, 2.5, "forty", True, None):
        assert inputs.positive_int(bad) is None


# --- masking ---------------------------------------------------------------------------------

def test_masking_hides_customer_details_before_logging():
    masked = masking.mask({"customer_name": "Ananya Rao", "note": "call +91 98000 78401 or a@b.com",
                           "nested": [{"shipping_address": "Flat 302"}], "order_id": "ORD-78401"})
    assert masked["customer_name"] == "[masked]" and masked["nested"][0]["shipping_address"] == "[masked]"
    assert "98000" not in masked["note"] and "a@b.com" not in masked["note"]
    assert masked["order_id"] == "ORD-78401"


def test_masking_never_changes_ids_or_dates():        # review finding SE-16
    keep = ["EV-FUL-ORD-78470-975050", "EV-INV-WH-DEL-01/SKU-96140-123456", "ORD-78401", "SKU-74512",
            "DLV4410023801", "effective 2026-02-15 ", "2026-11-23T11:45:00Z", "call_1234567890"]
    for text in keep:
        assert masking.mask_text(text) == text, text
    assert masking.mask_text("phone 98000-78401 now") == "phone [phone] now"


def test_pseudonymize_is_stable_and_salted():
    assert masking.pseudonymize("A@B.com", "salt") == masking.pseudonymize("a@b.com ", "salt")
    assert masking.pseudonymize("a@b.com", "salt") != masking.pseudonymize("a@b.com", "other")
