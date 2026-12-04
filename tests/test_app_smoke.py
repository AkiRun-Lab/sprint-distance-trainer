"""
SDT スモークテスト（Streamlit AppTest）と planner 単体テスト

Gemini・Cookie は必ず偽物に差し替える（APIは呼ばない・実キーも読まない）。
実行: python -m pytest tests -q
"""
import os
import sys
from datetime import date, datetime

import google.genai
import pytest
import streamlit_cookies_controller
from streamlit.testing.v1 import AppTest

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, APP_DIR)

import src.config  # noqa: E402
import src.planner  # noqa: E402
from src.config import DISTANCE_OPTIONS  # noqa: E402
from src.ui import input_view  # noqa: E402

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
    at.segmented_control(key="distance_select").set_value(distance).run()
    default_best, default_target = TIMES[distance]
    at.text_input(key="nickname_input").set_value(nickname)
    at.text_input(key="current_best_input").set_value(default_best if best is None else best)
    at.text_input(key="target_time_input").set_value(default_target if target is None else target)
    button(at, "次へ（フォーム診断）").click()
    return at.run()


def subheaders(at):
    return [s.value for s in at.subheader]


def markdown_text(at):
    return "\n".join(m.value for m in at.markdown)


def on_step1(at):
    """STEP 1 は st.subheader を使わず、カード内のステップ見出しで判別する"""
    return at.session_state.step == 1 and "種目とタイム" in markdown_text(at)


def test_initial_shows_step1(env):
    at = start()
    assert not at.exception
    assert on_step1(at)
    assert "短距離・中距離" in markdown_text(at)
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
    assert on_step1(at)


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


# ---------------- 入力プレビュー・タイム解釈・HTML部品 ----------------

@pytest.fixture
def fixed_app_now(monkeypatch):
    """アプリ側（config）とplanner側のjst_nowを同じ固定日時にする"""
    monkeypatch.setattr(src.config, "jst_now", lambda: FixedNow.now())
    monkeypatch.setattr(src.planner, "jst_now", lambda: FixedNow.now())


def preview_numbers(at):
    """プレビューHTMLから (週数, 開始日表示, 縮めるタイム表示) を取り出す"""
    html_ = next(m.value for m in at.markdown if m.value.startswith('<div class="sdt-pv"'))
    import re
    nums = re.findall(r'<div class="num[^"]*">(.*?)</div>', html_)
    return [re.sub(r"<[^>]+>", "", n) for n in nums]


def test_preview_matches_calculate_plan_weeks(env, fixed_app_now):
    at = start()
    at.date_input[0].set_value(date(2027, 3, 1)).run()
    weeks, start_date = src.planner.calculate_plan_weeks("2027-03-01", "100m")
    shown = preview_numbers(at)
    assert (weeks, start_date) == (13, "2026年12月07日")
    md, _ = input_view.format_start_date(start_date)
    assert shown[0] == f"{weeks} 週"
    assert shown[1] == f"今週（{md}〜）" == "今週（12/7〜）"  # 開始日＝今週の月曜（固定日時は水曜12/9）
    assert shown[2] == "—"  # タイム未入力


def test_preview_changes_with_distance_and_times(env, fixed_app_now):
    at = start()
    at.date_input[0].set_value(date(2026, 12, 20)).run()
    shown_100 = preview_numbers(at)
    # 100mの最短8週・レース週(12/14)の7週前=10/26 → 週数は min_weeks
    assert shown_100[0] == "8 週" and shown_100[1] == "10/26（月）"
    at.segmented_control(key="distance_select").set_value("1500m").run()
    at.date_input[0].set_value(date(2026, 12, 20)).run()
    shown_1500 = preview_numbers(at)
    assert shown_1500[0] == "12 週" and shown_1500[1] == "9/28（月）"
    assert shown_1500 != shown_100
    expect = src.planner.calculate_plan_weeks("2026-12-20", "1500m")
    assert shown_1500[0] == f"{expect[0]} 週"
    # タイムを入れると縮めるタイムが出る
    at.text_input(key="current_best_input").set_value("4:30.5")
    at.text_input(key="target_time_input").set_value("4:20.0").run()
    assert preview_numbers(at)[2] == "\u221210.5 秒"


def test_step1_default_distance_is_first_option(env):
    at = start()
    assert at.session_state.distance_select == DISTANCE_OPTIONS[0]


@pytest.mark.parametrize("text,expected", [
    ("12.5", 12.5), ("2:10.5", 130.5), ("2:10", 130.0), (" 4:30.5 ", 270.5),
    ("１２．５", 12.5), ("0:59.9", 59.9),
    ("", None), ("abc", None), ("2:75", None), ("-5", None), ("0", None),
    ("1:2:3", None), ("2:", None), (":30", None), ("12.5.1", None), (None, None),
])
def test_parse_time_seconds(text, expected):
    assert input_view.parse_time_seconds(text) == expected


def test_diff_text():
    assert input_view.diff_text("2:10.5", "2:05.0") == "\u22125.5 秒"
    assert input_view.diff_text("12.5", "12.0") == "\u22120.5 秒"
    assert input_view.diff_text("", "12.0") == "—"
    assert input_view.diff_text("12.5", "x") == "—"
    assert input_view.diff_text("12.0", "12.5") == "—"  # 目標のほうが遅い場合は縮まない


def test_input_view_html_is_single_line_without_script():
    parts = [
        input_view.title_html(),
        input_view.step_html(1, "種目 & タイム<x>", "任意"),
        input_view.preview_html(13, "2026年12月07日", "\u22125.5 秒"),
        input_view.preview_html(8, "2026年10月26日", "—"),
        input_view.footer_html(2026),
    ]
    for h in parts:
        assert "\n" not in h and "<script" not in h.lower()
    assert "SPRINT &amp; DISTANCE TRAINER" in parts[0]
    assert "種目 &amp; タイム&lt;x&gt;" in parts[1]
    assert "13<small> 週</small>" in parts[2] and "12/7<small>（月）</small>" in parts[2]
    assert "—" in parts[3]


def test_start_html_this_week_label():
    from datetime import date
    sat = date(2026, 12, 5)
    assert input_view.start_html("2026年11月30日", sat) == "今週<small class=\"wk\">（11/30〜）</small>"
    assert input_view.start_html("2026年12月07日", sat) == "12/7<small>（月）</small>"
    assert input_view.start_html("2026年11月23日", sat) == "11/23<small>（月）</small>"  # 先週以前は日付のまま
    assert input_view.start_html("2026年11月30日") == "11/30<small>（月）</small>"  # today省略時は従来表示
