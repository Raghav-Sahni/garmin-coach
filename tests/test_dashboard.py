import random
from datetime import date, timedelta

import pytest

from garmin_coach import dashboard as db
from garmin_coach.data import sync

TODAY = date(2026, 12, 31)


def act(i, d, km=5.0, pace=420, typ="running", name="Springfield Running", hr=155):
    return {"id": str(i), "start": f"{d} 18:00:00", "type": typ, "name": name, "distance_km": km,
            "duration_s": km * pace if km else 3000, "avg_hr": hr, "max_hr": 180, "pace_s_km": pace if km else None,
            "source": "api"}


def lap(km=1.0, s=420, hr=150, typ="ACTIVE"):
    return {"km": km, "s": s, "hr": hr, "max_hr": hr + 5, "type": typ}


@pytest.mark.parametrize("text,want", [
    ("generate shareable html", True), ("Generate shareable HTML (dashboard)\n", True), ("make a dashboard", True),
    ("Mon - Legs\n- Back squat 4 x 6", False), ("make a dashboard\nMon - Legs", False), ("", False)])
def test_is_request(text, want):
    assert db.is_request(text) is want


def test_names_do_not_reveal_places():
    assert db.session_name(act(1, TODAY, name="Springfield - Long run")) == "Long run"
    assert db.session_name(act(1, TODAY, name="Springfield Running")) == "Running"
    assert db.session_name(act(1, TODAY, name="Shelbyville HIIT", typ="hiit")) == "HIIT"


def test_best_distance_uses_consecutive_laps():
    laps = [lap(0.7, 420)] + [lap(s=s) for s in (350, 341, 342, 358, 350)]
    assert db.best_distance(laps, 5) == pytest.approx(1741)
    assert db.best_distance(laps[:4], 5) is None


def test_reps_need_recovery_between():
    rep, rec = lap(0.75, 240), lap(0.2, 180, typ="RECOVERY")
    assert len(db.reps_of([rep, rec, rep, rec, rep])) == 3
    assert db.reps_of([rec] + [lap()] * 5) == []


def test_drift_sign():
    assert db.drift([lap()] * 5 + [lap(s=460, hr=160)] * 4) < -0.05
    assert db.drift([lap()] * 9) == pytest.approx(0)


def test_page_has_everything_and_escapes():
    rnd = random.Random(1)
    acts = [act(i, TODAY - timedelta(days=3 * i), km=4 + rnd.random() * 6) for i in range(25)]
    acts += [act(90, TODAY - timedelta(days=2), km=0, typ="strength training", name="X - <script>bad</script>"),
             act(91, TODAY - timedelta(days=40), km=13, pace=1460, typ="trail running")]
    daily = [{"date": str(TODAY - timedelta(days=i)), "resting_hr": 60, "hrv_last_night": 40, "sleep_h": 7.0,
              "body_battery_max": 60, "vo2max": 42 - i / 30} for i in range(60)]
    details = {"1": {"laps": [lap()] * 8, "zones": [60, 900, 300, 60, 5]}}
    status = {"load_focus": [{"name": "High aerobic", "value": 600, "min": 800, "max": 1400}],
              "upcoming": [{"date": "2027-01-01", "title": "Long run", "type": "Running"}]}
    m = db.analyse(acts, daily, details, status, TODAY)
    assert max(w["km"] for w in m["weeks"]) < 40 and all(a["id"] != "91" for a in m["runs"])
    page = db.render(m, "Sam")
    assert "Springfield" not in page and "<script>bad" not in page and "nan" not in page
    assert "http" not in page  # nothing is loaded from the internet
    for t in ("Sleep per night", "Coming up", "High aerobic load is low", "VO2max is up"):
        assert t in page


def test_sparse_data_still_renders():
    page = db.render(db.analyse([act(1, TODAY)], [], {}, {}, TODAY))
    assert "Session log" in page
    with pytest.raises(ValueError):
        db.analyse([], [], {}, {}, TODAY)


def test_sync_only_new_skips_stored_days(monkeypatch):
    fetched = []
    monkeypatch.setattr("garmin_coach.data.daily_metrics",
                        lambda api, d: fetched.append(d) or {"date": d.isoformat()})
    monkeypatch.setattr("garmin_coach.data.thresholds", lambda *a, **k: None)
    stored = [{"date": str(date.today() - timedelta(days=i))} for i in range(8)]

    class P:
        client = staticmethod(lambda: type("Api", (), {"get_activities_by_date": lambda *a: []})())
        load = staticmethod(lambda f, default: stored if f == "daily.json" else default)
        save = staticmethod(lambda f, obj: None)
    sync(P, days=10, daily_days=10, only_new=True)
    assert [(date.today() - d).days for d in fetched] == [0, 1, 2, 3, 8, 9]
