from datetime import datetime, timedelta, timezone

from conftest import BERLIN
from padelpot.heatmap import availability_matrix, openings_data, render_availability, render_openings

UTC = timezone.utc
NOW = datetime(2026, 12, 15, 8, 0, tzinfo=UTC)  # Tue 09:00 Berlin


def test_first_scan_records_no_events_then_diffs(pot, client, store):
    assert pot.scan(NOW, 1) == []
    # r-in-2 gets booked at 18:00, and a new 18:00 slot opens on r-in-1 for 120 minutes
    client.raw[1]["slots"] = [s for s in client.raw[1]["slots"] if s["start_time"] != "17:00:00"]
    client.raw[0]["slots"].append({"start_time": "19:00:00", "duration": 90, "price": "54 EUR"})
    opened = pot.scan(NOW + timedelta(minutes=15), 1)
    assert [(o.resource_id, o.start.astimezone(BERLIN).hour) for o in opened] == [("r-in-1", 20)]
    assert len(store.events("taken")) == 1
    assert len(store.events("opened")) == 1


def test_heat_counts_free_hours(pot, store):
    pot.scan(NOW, 1)
    matrix, samples = availability_matrix(store)
    tue = matrix[1]
    assert samples > 0
    assert tue[18 - 7] == 1.0  # 18:00 had free courts
    assert tue[12 - 7] == 0.0  # noon had none
    assert render_availability(matrix, "t")[:4] == b"\x89PNG"
    grid, lead, seen, total = openings_data(store, BERLIN)
    assert render_openings(grid, lead, seen, "t")[:4] == b"\x89PNG"


def test_hot_candidates_only_new_slots_in_windows(pot, client, store):
    pot.scan(NOW, 1)
    client.raw[0]["slots"].append({"start_time": "19:00:00", "duration": 90, "price": "54 EUR"})
    client.raw[0]["slots"].append({"start_time": "11:00:00", "duration": 90, "price": "54 EUR"})  # 12:00, not in window
    opened = pot.scan(NOW + timedelta(minutes=15), 1)
    hot = pot.hot_candidates(opened, NOW + timedelta(minutes=15))
    assert [o.start.astimezone(BERLIN).hour for o in hot] == [20]
    store.mark_alerted(hot[0].tenant_id, hot[0].start, hot[0].duration, NOW)
    assert pot.hot_candidates(opened, NOW + timedelta(minutes=15)) == []


def _poll(pot, store, courts_free):
    options = pot.options(NOW, NOW + timedelta(days=1), now=NOW)
    opt = options[0]
    opt = type(opt)(opt.tenant_id, opt.club_name, opt.start, opt.duration, courts_free, opt.price)
    store.save_poll("p1", 1, "weekly", [opt], NOW)
    return opt


def test_four_votes_make_one_offer(pot, store):
    pot.scan(NOW, 1)
    _poll(pot, store, courts_free=1)
    for uid in (1, 2, 3):
        store.upsert_player(uid, f"P{uid}")
        store.set_votes("p1", uid, [0], NOW)
    assert pot.new_offers("p1") == []
    store.set_votes("p1", 4, [0], NOW + timedelta(seconds=1))
    store.set_votes("p1", 5, [0], NOW + timedelta(seconds=2))
    offers = pot.new_offers("p1")
    assert len(offers) == 1 and offers[0].players == [1, 2, 3, 4]


def test_eight_votes_and_two_courts_make_two_offers(pot, store):
    pot.scan(NOW, 1)
    opt = _poll(pot, store, courts_free=2)
    for uid in range(1, 9):
        store.set_votes("p1", uid, [0], NOW + timedelta(seconds=uid))
    offers = pot.new_offers("p1")
    assert [o.players for o in offers] == [[1, 2, 3, 4], [5, 6, 7, 8]]
    store.create_offer("p1", 0, opt, offers[0].players, offers[0].booker_id, NOW)
    assert [o.players for o in pot.new_offers("p1")] == [[5, 6, 7, 8]]


def test_unvoting_removes_vote(store):
    store.set_votes("p", 1, [0, 1], NOW)
    store.set_votes("p", 1, [1], NOW)
    assert store.voters("p", 0) == [] and store.voters("p", 1) == [1]
