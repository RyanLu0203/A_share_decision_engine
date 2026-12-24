"""Reconcile a second curve, archived facts, account grids and the foreground-only service."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from threading import Lock

import httpx
import pytest

from ashare_decision_engine.data.providers import public_rates
from ashare_decision_engine.data.providers import treasury_comparison as em
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.interfaces import diagnosis_live as live
from ashare_decision_engine.orchestration import diagnosis_curve_archive as archives
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.orchestration import diagnosis_rate_history as rates
from ashare_decision_engine.orchestration import diagnosis_workspace as ws
from ashare_decision_engine.orchestration import diagnosis_yield_check as yields
from ashare_decision_engine.orchestration import public_research
from ashare_decision_engine.reporting import diagnosis_dossier as scope
from ashare_decision_engine.reporting import diagnosis_opinions as opinions
from ashare_decision_engine.reporting import diagnosis_trials as trials
from ashare_decision_engine.reporting import diagnosis_workbench as desk
from ashare_decision_engine.reporting.diagnosis_evidence import read_report, save_receipt
from ashare_decision_engine.storage.public_research import save_research
from test_diagnosis_agent import AT, BUNDLE, SYM, fixture
from test_public_research import DAY, RESPONSES, SYMBOL, obs
from test_public_research import layout as layout

DAYS = ["2025-01-" + d for d in ("02", "03", "06", "07", "08", "09", "10")]
PANEL = dict(days=DAYS, cn="2.005", cnPrior="2.12")


def vendor(day):
    return dict(SOLAR_DATE=day + " 00:00:00", EMM00588704=1, EMM00166466=2, EMM01276014=1)


def test_secondary_yield_market_date_tenors_and_repeats(monkeypatch):
    original = httpx.Client
    rows = [vendor(DAYS[-1]), vendor(DAYS[-2]) | {"EMM00166466": None}, vendor("2025-01-11")]

    def handler(request):
        assert request.url.params["reportName"] == em.TABLE
        assert DAYS[0] in request.url.params["filter"]
        return httpx.Response(200, json=dict(success=True, result=dict(data=rows)))

    monkeypatch.setattr(
        httpx, "Client", lambda **k: original(transport=httpx.MockTransport(handler))
    )
    assert em.fetch(DAYS) == {DAYS[-1]: dict(two="1", ten="2", spread="1")}
    rows.append(rows[0])
    with pytest.raises(ValueError, match="ambiguous"):
        em.fetch(DAYS)
    rows.pop()
    rows[0]["EMM01276014"] = 1.4
    with pytest.raises(ValueError, match="spread"):
        em.fetch(DAYS)
    for v in (b"{}", b"x" * 524289, b'{"success":true,"result":{"data":[]}}'):
        with pytest.raises(ValueError):
            em.project(v, set(DAYS))


def test_curve_scope_history_drift_cannot_fill_or_promote(layout, monkeypatch):
    root = layout.reports
    root.mkdir(parents=True)
    monkeypatch.setattr(
        em, "fetch", lambda days: {d: dict(two="1", ten="2", spread="1") for d in days[1:]}
    )
    table = {DAYS[-1]: dict(cn_1y_pct="1", cn_10y_pct="2.005")}
    monkeypatch.setattr(public_rates, "chinabond_window", lambda *a: table)
    messages = []
    key = yields.capture(root, PANEL, messages.append)
    assert len(messages) == 2 and all(x["provisional"] for x in messages)
    assert yields.latest(root, PANEL) == key
    assert not yields.latest(root, dict(days=DAYS[1:]))
    view = yields.load(root, PANEL, None, key)
    assert view["weight"] == 0 and view["conflicts"] == [DAYS[1]]
    assert [r["status"] for r in view["rows"].values()] == [
        "MISSING",
        "CONFLICT",
        *(["VENDOR_ONLY"] * 4),
        "MATCH",
    ]
    history = dict(
        rateChecks=dict(observations={"chinabond@" + DAYS[-1]: dict(conflict=["a", "b"])})
    )
    assert set(yields.load(root, PANEL, history, key)["conflicts"]) == {DAYS[1], DAYS[-1]}
    record = read_report(root, yields.GROUP, key)
    record["vendor"]["table"] = "other"
    with pytest.raises(ValueError, match="secondary"):
        yields.load(root, PANEL, None, save_receipt(root, yields.GROUP, record).stem)
    with pytest.raises(ValueError, match="secondary"):
        yields.load(root, {"days": DAYS[1:]}, None, key)
    monkeypatch.setattr(em, "fetch", lambda days: (_ for _ in ()).throw(ValueError()))
    failed = yields.load(root, PANEL, None, yields.capture(root, PANEL, messages.append))
    assert (
        failed["vendor"]["error"] == "INVALID" and failed["rows"][DAYS[-1]]["status"] == "OFFICIAL"
    )


def test_archived_observation_replays_exact_clock_failure_and_conflict(layout, monkeypatch):
    root = layout.reports
    root.mkdir(parents=True)

    def race(*a, **k):
        for name, fields in RESPONSES.items():
            yield obs(name, fields)

    monkeypatch.setattr(public_research, "race_quotes", race)
    run = list(public_research.research_events(SYMBOL, DAY))
    key = save_research(layout, run[-1])
    wanted = {"chinabond@" + DAYS[0]}
    assert archives.find(root, set()) == []
    (recovered,) = archives.find(root, wanted)
    assert recovered["origin"] == key and recovered["values"][DAYS[0]] == RESPONSES["chinabond"]
    assert not archives.find(root, {"chinabond@" + DAYS[1]})
    note = dict(version=rates.VERSION, **recovered)
    sha = save_receipt(root, rates.GROUP, note).stem
    failure = dict(provider="chinabond", day=DAYS[0], error="TIMEOUT")
    assert not market._recover_rate(
        root, failure, datetime.fromisoformat(note["started"]) - timedelta(minutes=1)
    )
    result = market._recover_rate(root, failure, datetime.now(UTC))
    assert result["fallback"] == failure
    assert read_report(root, market.OBS, result["sha"])["rateWindow"] == sha
    changed = deepcopy(note)
    changed["values"][DAYS[0]]["cn_10y_pct"] = "2.5"
    del changed["origin"]
    save_receipt(root, rates.GROUP, changed)
    assert not market._recover_rate(root, failure, datetime.now(UTC))
    with pytest.raises(ValueError, match="replay"):
        rates.load(root, save_receipt(root, rates.GROUP, dict(changed, origin=key)).stem)


def test_opinion_retains_source_and_prior_veto(layout):
    data = fixture()
    data["stocks"][0]["annual"] = []
    data["workbench"] = dict(curve=dict(observed=AT, sha="f" * 64, conflicts=["day"]))
    c = data["center"]

    def build():
        return opinions._opinion(
            layout,
            data,
            bundle=BUNDLE,
            symbol=SYM,
            detail=None,
            context=None,
            model=None,
            observed=AT,
            documents=None,
        )

    review = build()
    assert review["yieldCheck"] == "f" * 64
    assert review["confirmedReport"]["state"] == "UNVERIFIED"
    assert c["reports"][SYM]["state"] == "PAPER"
    c["reports"][SYM].update(state="VETO", veto=["risk"])
    assert build()["confirmedReport"]["state"] == "VETO"
    assert "workbench" not in scope.bind_for_replay(layout.reports, data, {})
    data["workbench"]["continuity"] = dict(current="another")
    with pytest.raises(ValueError, match="history"):
        build()


def grid():
    experiments = dict.fromkeys(("C", "R6", "MATCH", "EV", "HYBRID"))
    manifest = dict(experiments=experiments, exploratory=["HYBRID"], capital=100)
    rows = [
        dict(rule=r, slots=str(s), cost=str(c)) for r in experiments for s in (5, 8) for c in (1, 2)
    ]
    summary = [
        {
            **r,
            **dict.fromkeys(trials.BASIC, "0"),
            "final_nav": "105",
            "peak_day": "a",
            "trough_day": "b",
            "recovery_day": "",
        }
        for r in rows
    ]
    pairs = [
        {**r, **dict.fromkeys(trials.DELTAS, "0"), "months": "1", "vs": "MATCH"}
        for r in rows
        if r["rule"] == "HYBRID"
    ]
    months = [dict(**r, month="2020-01", net_return="0.05") for r in rows]
    return manifest, dict(
        summary=summary, pairs=pairs, months=months, years=[], payout_precision=[]
    )


@pytest.mark.parametrize(
    ("name", "key", "value"),
    [
        ("months", "net_return", "0.12"),
        ("pairs", "annual_delta", "0.1"),
        ("summary", "sharpe", "inf"),
        ("pairs", "vs", "absent"),
        ("summary", "rule", "B"),
    ],
)
def test_frozen_grid_cannot_mix_sets_months_or_returns(name, key, value):
    manifest, tables = grid()
    result = trials._view(manifest, tables)
    assert len(result["accounts"]) == 20 and result["paired"] == 4
    assert all(len(a["series"]) == 1 for a in result["accounts"])
    tables[name][0][key] = value
    with pytest.raises(ValueError):
        trials._view(manifest, tables)


def test_clock_cooldown_no_duplicate_worker_and_failure_recovery(monkeypatch):
    now = datetime.now(UTC)
    day = market.last_cutoff(now)
    row = dict(
        through=day.isoformat(),
        period=live.diagnosis_month.target(day, now),
        fresh=True,
        continuity="covered",
        sha="old",
        day=day.isoformat(),
        nextCheck=None,
    )
    assert not live.due(row, now)
    for patch in (
        dict(through="stale"),
        dict(period="2000-01"),
        dict(fresh=False),
        dict(continuity=None),
    ):
        assert live.due({**row, **patch}, now)
    row["nextCheck"] = (now - timedelta(minutes=1)).isoformat()
    assert live.due(row, now)
    svc = live.Workbench.__new__(live.Workbench)
    events = []
    svc.emit = events.append
    svc.busy = False
    svc.lock = Lock()
    svc.activity = {}
    svc.failure = None
    svc.record = row
    svc.last = now - timedelta(minutes=2)
    queued = []

    class Worker:
        def __init__(self, target, args, daemon):
            assert daemon
            self.job = lambda: target(*args)

        def start(self):
            queued.append(self.job)

    monkeypatch.setattr(live, "Thread", Worker)
    svc._acquire = lambda manual: dict(fresh=False)
    assert svc.pulse()["busy"] and svc.pulse()["busy"] and len(queued) == 1
    queued.pop()()
    assert not svc.pulse()["busy"] and svc.pulse()["failure"] == "ValueError"
    assert svc.record == row and svc.pulse(True)["cooldown"]
    svc.last = now - timedelta(minutes=8)
    svc._acquire = lambda manual: dict(fresh=True, sha="new")
    svc._server = lambda key: ({**row, "sha": key}, "test")
    svc.pulse(True)
    queued.pop()()
    assert svc.record["sha"] == "new" and not svc.busy and svc.failure is None
    svc._notice(
        {"stage": "FETCH", "source": {"provider": "china", "hidden": "x"}, "values": "private"}
    )
    assert svc.pulse()["activity"] == {"stage": "FETCH", "provider": "china"}


def test_seed_matching_clock_and_no_account_export(layout):
    layout.reports.mkdir(parents=True)
    seed = "f" * 64
    row = dict(
        version=ws.VERSION,
        seed=seed,
        study=None,
        count=5,
        watch=SYMBOL,
        asOf=AT,
        started=AT,
        **PERMISSIONS,
    )
    sha = save_receipt(layout.reports, ws.GROUP + "/" + seed, row).stem
    assert ws.latest(layout, seed, None, 5, SYMBOL)["sha"] == sha
    assert not ws.latest(layout, seed, None, 5, None)
    assert ws.load(layout.reports, seed, sha) == {**row, "sha": sha}
    with pytest.raises(ValueError, match="clock"):
        ws.load(
            layout.reports,
            seed,
            save_receipt(
                layout.reports, ws.GROUP + "/" + seed, dict(row, started="2025-01-25T00:00:00Z")
            ).stem,
        )
    for payload in (dict(session="private"), dict(workbench={"account": {}})):
        with pytest.raises(ValueError, match="session"):
            desk.publish_view(layout, payload)


def test_workbench_discovery_and_foreground_refresh_are_scoped(layout, monkeypatch):
    from fastapi.testclient import TestClient

    from ashare_decision_engine.interfaces import diagnosis_service

    data = fixture()
    data["workbench"] = dict(version=desk.VERSION, seed=BUNDLE, sha="ab" * 32)
    monkeypatch.setattr(diagnosis_service, "render", lambda data, session: session.encode())
    pulses = []

    def pulse(manual):
        pulses.append(manual)
        return dict(busy=False)

    url = "http://127.0.0.1:8768"
    with TestClient(
        diagnosis_service.create_center(layout, BUNDLE, data, port=8768, network=True, pulse=pulse),
        base_url=url,
    ) as client:
        head = client.head("/")
        assert head.status_code == 200 and head.headers["X-Research-View"] == desk.VERSION
        assert head.headers["X-Research-Presentation"] == "2.2"
        assert head.headers["X-Research-Workspace"] == "ab" * 32
        token = client.get("/").text
        assert head.headers["X-Research-Seed"] == BUNDLE and token not in str(head.headers)
        assert client.head("/", headers={"host": "localhost"}).status_code == 403
        assert client.post("/local/refresh").status_code == 403 and not pulses
        headers = {"X-Research-Session": token, "Origin": url}
        assert client.post("/local/refresh", headers=headers).status_code == 200
        assert (
            client.post("/local/refresh", headers={**headers, "X-Repair": "1"}).status_code == 200
        )
        assert pulses == [False, True]


@pytest.mark.parametrize(
    "patch",
    [
        dict(fresh=False),
        dict(curve={"sha": "other"}),
        dict(enterprise={"sha": "new"}),
        dict(curve={"sha": "yield", "conflicts": ["day"]}),
        dict(continuity={"sha": "new"}),
    ],
)
def test_new_same_close_evidence_invalidates_saved_buy(layout, monkeypatch, patch):
    from ashare_decision_engine.features.paper_account import Refused
    from ashare_decision_engine.orchestration import diagnosis_paper as paper
    from ashare_decision_engine.reporting.paper_ledger import GENESIS

    layout.reports.mkdir(parents=True)
    data = fixture()
    data["center"]["through"] = market.last_cutoff(datetime.now(UTC)).isoformat()
    layer = dict(
        fresh=True, curve={"sha": "yield"}, enterprise={"sha": "ev"}, continuity={"sha": "history"}
    )
    data["workbench"] = {**layer, **patch}
    op = dict(
        bundle=BUNDLE,
        sha="b" * 64,
        yieldCheck="yield",
        yieldHistory="history",
        dossier={"enterprise": "ev"},
    )
    monkeypatch.setattr(opinions, "history", lambda *a: [op])
    monkeypatch.setattr(
        paper, "_instruction", lambda *a: pytest.fail("a stale buy reached the ledger")
    )
    cmd = dict(kind="BUY", symbol=SYM, qty=100, note="", opinion=op["sha"])
    with pytest.raises(Refused, match="保存"):
        paper.submit(layout, BUNDLE, BUNDLE, data, GENESIS, cmd)
