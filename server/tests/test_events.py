"""得分偵測、主隊排序、得分插隊。"""

import copy
import time
from dataclasses import replace

from scoreboard.aggregator import Aggregator
from scoreboard.config import Config
from scoreboard.demo import demo_games
from scoreboard.events import scoring_event

CFG = Config.load(None)


def _game(league):
    return copy.deepcopy(next(g for g in demo_games(CFG) if g.league == league))


def _scored(g, away=None, home=None, **kw):
    n = copy.deepcopy(g)
    if away is not None:
        n.away.score = away
    if home is not None:
        n.home.score = home
    for k, v in kw.items():
        setattr(n, k, v)
    return n


def test_baseball_every_run_counts():
    g = _game("MLB")  # 道奇 3-2 藍鳥
    assert scoring_event(g, _scored(g, home=3)) == "home"
    assert scoring_event(g, _scored(g, away=4)) == "away"
    assert scoring_event(g, g) is None
    assert scoring_event(None, g) is None  # 第一次看到這場：不算得分


def test_basketball_only_lead_change_or_crunch_time():
    g = _game("NBA")  # 勇士 88-91 湖人，Q3 05:21
    assert scoring_event(g, _scored(g, away=90)) is None  # 還是落後
    assert scoring_event(g, _scored(g, away=92)) == "away"  # 逆轉
    assert scoring_event(g, _scored(g, away=91)) is None  # 追平不算易主
    late = _scored(g, period=4, clock="1:45")
    assert scoring_event(late, _scored(late, home=93)) == "home"  # 第四節最後 2 分鐘
    assert scoring_event(late, _scored(late, home=93, clock="2:30")) is None


def test_f1_leader_change():
    g = _game("F1")
    n = copy.deepcopy(g)
    n.race.drivers[0], n.race.drivers[1] = n.race.drivers[1], n.race.drivers[0]
    assert scoring_event(g, n) == "lead"
    assert scoring_event(g, copy.deepcopy(g)) is None


def test_track_records_scores_and_final_time():
    agg = Aggregator(CFG)
    g = _game("MLB")
    agg._track([], [g])
    assert "scored" not in g.extra
    n = _scored(g, home=3)
    agg._track([g], [n])
    assert n.extra["scored"]["side"] == "home"
    f = _scored(n, state="final")
    agg._track([n], [f])
    assert time.time() - f.extra["final_at"] < 5


def test_favorites_sorted_first():
    cfg = Config({**CFG.raw, "favorites": ["味全"]})
    agg = Aggregator(cfg)
    agg.states[0].games = [g for g in demo_games(cfg) if g.league != "F1"]
    for s in agg.states[1:]:
        s.games = []
    out = agg.games()
    assert out[0].home.name == "味全"
    assert [g.start for g in out[1:]] == sorted(g.start for g in out[1:])  # 其餘照開打時間


def test_stale_levels_only_for_live_leagues():
    agg = Aggregator(CFG)
    games = [g for g in demo_games(CFG) if g.league == "MLB"]
    st = agg.states[1]
    assert st.league.key == "mlb"
    st.games = games
    for s in agg.states:
        if s is not st:
            s.games = []
    st.last_ok = time.time() - 10
    agg.games()
    assert "stale" not in games[0].extra
    st.last_ok = time.time() - 60
    agg.games()
    assert games[0].extra["stale"] == 1
    st.last_ok = time.time() - 400
    agg.games()
    assert games[0].extra["stale"] == 2
    games[0].state = "final"  # 沒在比賽：不提示
    agg.games()
    assert "stale" not in games[0].extra
