"""
SDT スモークテスト（Streamlit AppTest）と planner 単体テスト

Gemini・Cookie は必ず偽物に差し替える（APIは呼ばない・実キーも読まない）。
実行: python -m pytest tests -q
"""
import os
import sys
from datetime import datetime

import google.genai
import pytest
import streamlit_cookies_controller
from streamlit.testing.v1 import AppTest

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)

import src.planner  # noqa: E402
from src.config import DISTANCE_OPTIONS  # noqa: E402

PLAN_MD = "## 第1週　基礎期\n| 曜日 | 練習内容 |\n|---|---|\n| 6/15(月) | テスト用ジョグ |"

# 種目ごとの (現在のベスト, 目標) 入力
TIMES = {
    "100m": ("12.5", "12.0"),
    "200m": ("25.0", "24.0"),
    "400m": ("55.0", "53.0"),
    "800m": ("2:10.5", "2:05.0"),
    "1500m": ("4:30.5", "4:20.0"),
}


class FakeCookies:
    store = {}

    def get(self, name):
        return type(self).store.get(name)

    def set(self, name, value, **opts):
        type(self).store[name] = value


@pytest.fixture
def env(monkeypatch):
    calls = []
    FakeCookies.store = {}
    monkeypatch.chdir(APP_DIR)
    monkeypatch.setattr(google.genai, "Client", lambda **k: object())
    monkeypatch.setattr(streamlit_cookies_controller, "CookieController", FakeCookies)

    def fake_generate_plan(api_key, user_data, form_diagnosis, total_weeks, start_date,
                           result_container, error_container, progress_state, start_with_fallback=False):
        calls.append(("generate_plan", user_data, form_diagnosis))
        result_container.append(PLAN_MD)

    monkeypatch.setattr(src.planner, "generate_plan", fake_generate_plan)
    return calls


def start():
    at = AppTest.from_file(os.path.join(APP_DIR, "app.py"), default_timeout=30)
    at.secrets["GEMINI_API_KEY"] = "dummy"
    at.secrets["ADMIN_PASSWORD"] = "test-admin"
    return at.run()


def button(at, label):
    return next(b for b in at.button if b.label == label)


def submit_step1(at, distance, nickname="テスト", best=None, target=None):
    at.selectbox(key="distance_select").set_value(distance).run()
    default_best, default_target = TIMES[distance]
    at.text_input[0].set_value(nickname)
    at.text_input(key="current_best_input").set_value(default_best if best is None else best)
    at.text_input(key="target_time_input").set_value(default_target if target is None else target)
    button(at, "次へ → フォーム診断").click()
    return at.run()


def subheaders(at):
    return [s.value for s in at.subheader]


def test_initial_shows_step1(env):
    at = start()
    assert not at.exception
    assert any("STEP 1" in s for s in subheaders(at))
    assert not env


@pytest.mark.parametrize("distance", DISTANCE_OPTIONS)
def test_step1_to_step2_each_distance(env, distance):
    at = submit_step1(start(), distance)
    assert not at.exception and not at.error
    assert at.session_state.step == 2
    assert at.session_state.user_data["distance"] == distance
    assert any("STEP 2" in s for s in subheaders(at))


def test_step1_missing_required_stays(env):
    at = submit_step1(start(), "100m", nickname="", best="", target="")
    assert not at.exception
    assert at.session_state.step == 1
    assert len(at.error) == 3
    assert any("STEP 1" in s for s in subheaders(at))


def test_skip_diagnosis_generates_plan(env):
    at = submit_step1(start(), "800m")
    button(at, "スキップして計画を作成する").click()
    at.run()
    assert not at.exception and not at.error
    assert [c[0] for c in env] == ["generate_plan"]
    assert env[0][2] is None  # 診断なし
    assert at.session_state.step == 3
    assert any("STEP 3" in s for s in subheaders(at))
    assert "テスト用ジョグ" in "\n".join(m.value for m in at.markdown)
    assert at.download_button


# ---------------- planner 単体 ----------------

class FixedNow:
    """水曜 2026-12-09 15:30 固定"""
    @staticmethod
    def now():
        return datetime(2026, 12, 9, 15, 30)


@pytest.fixture
def fixed_now(monkeypatch):
    monkeypatch.setattr(src.planner, "jst_now", lambda: FixedNow.now())


def test_weeks_far_race_starts_this_monday(fixed_now):
    # 作成週の月曜(12/07)〜レース週の月曜(3/01)を含む13週
    assert src.planner.calculate_plan_weeks("2027-03-01", "800m") == (13, "2026年12月07日")
    # 日曜レースでも同じ週に属する
    assert src.planner.calculate_plan_weeks("2027-03-07", "800m") == (13, "2026年12月07日")


def test_weeks_near_race_goes_back_to_min_weeks(fixed_now):
    # レース週(12/14)が近い → 最短10週を確保するため過去に遡る（12/14の9週前=10/12）
    assert src.planner.calculate_plan_weeks("2026-12-20", "800m") == (10, "2026年10月12日")
    assert src.planner.calculate_plan_weeks("2026-12-14", "1500m") == (12, "2026年09月28日")


def test_weeks_start_is_always_monday(fixed_now):
    for dist in DISTANCE_OPTIONS:
        _, start_str = src.planner.calculate_plan_weeks("2027-02-14", dist)
        assert datetime.strptime(start_str, "%Y年%m月%d日").weekday() == 0


def _plan(days_w1, days_w2=None):
    weeks = [{"week": 1, "phase": "基礎期", "days": days_w1, "weekly_summary": "週まとめ1"}]
    if days_w2 is not None:
        weeks.append({"week": "2", "phase": "強化期", "days": days_w2})
    return {"introduction": "導入文", "weekly_schedules": weeks}


def test_markdown_redates_from_start_date():
    data = _plan(
        [
            {"date": "月", "menu": "ジョグ", "detail": "10km", "intensity": "低", "rest": "-", "advice": "楽に"},
            # AIが完全日付を返しても曜日だけ抜いて振り直す（ずれた日付は無視）
            {"date": "2026-06-18(木)", "menu": "インターバル", "detail": "200m×6"},
            {"date": "6月20日(土)", "menu": "流し"},
        ],
        [{"date": "日", "menu": "休養"}],  # week が文字列でもint化される
    )
    md = src.planner._plan_json_to_markdown(data, "2026年12月07日")
    assert md.startswith("導入文")
    assert "## 第1週　基礎期" in md and "## 第2週　強化期" in md
    assert "| 12/7(月) | ジョグ | 10km | 低 | - | 楽に |" in md
    assert "| 12/10(木) | インターバル | 200m×6 |" in md
    assert "| 12/12(土) | 流し |" in md
    assert "| 12/20(日) | 休養 |" in md  # 第2週の日曜 = 12/7 + 7 + 6
    assert "週まとめ1" in md
    assert "6/18" not in md and "6月20日" not in md


def test_markdown_without_start_date_keeps_raw_date():
    md = src.planner._plan_json_to_markdown(_plan([{"date": "月", "menu": "ジョグ"}]))
    assert "| 月 | ジョグ |" in md


def test_extract_weekday():
    f = src.planner._extract_weekday
    assert f("月") == "月"
    assert f("6/15(月)") == "月"
    assert f("6月15日(水)") == "水"
    assert f("なし") is None
