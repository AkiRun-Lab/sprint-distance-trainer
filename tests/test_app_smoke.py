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


SKIP = "診断せずに計画を作る"
RUN = "フォームを診断する"
MAKE = "計画を作成する"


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
    assert "フォーム診断" in markdown_text(at) and not any("STEP 2" in s for s in subheaders(at))


def test_step1_missing_required_stays(env):
    at = submit_step1(start(), "100m", nickname="", best="", target="")
    assert not at.exception
    assert at.session_state.step == 1
    assert len(at.error) == 3
    assert on_step1(at)


def test_skip_diagnosis_generates_plan(env):
    at = submit_step1(start(), "800m")
    button(at, SKIP).click()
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


# ---------------- STEP 2：フォーム診断・診断中・計画作成中（job化） ----------------

import re  # noqa: E402

import src.analyzer  # noqa: E402
import src.screener  # noqa: E402
from src.job import DiagnosisJob, PlanJob  # noqa: E402

DIAG_TEXT = (
    "## 診断\n接地は良好です。\n"
    'SCORES_JSON: {"foot_strike": 7, "pelvis_core": 6, "arm_swing": 8, "hip_extension": 5, "vertical_osc": 8}\n'
    "WEAKNESS_TAG: glute_core\n"
)


class DiagEnv:
    def __init__(self, calls):
        self.calls, self.fallback, self.screen = calls, False, {"ok": True, "reason": ""}
        self.analyze_error = None

    def names(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def diag(env, monkeypatch):
    e = DiagEnv(env)

    def upload(client, data, name):
        e.calls.append(("upload", data, name))
        return object()

    def analyze(client, video, context, progress_state=None):
        e.calls.append(("analyze", context, None))
        progress_state["fallback"] = e.fallback
        if e.analyze_error:
            raise e.analyze_error
        return DIAG_TEXT

    def screen(client, video):
        e.calls.append(("screen", None, None))
        return e.screen

    monkeypatch.setattr(src.analyzer, "upload_video", upload)
    monkeypatch.setattr(src.analyzer, "analyze_form", analyze)
    monkeypatch.setattr(src.analyzer, "cleanup_video", lambda c, v: e.calls.append(("cleanup", None, None)))
    monkeypatch.setattr(src.screener, "screen_video", screen)
    return e


def diagnose(at, context="テスト練習"):
    at.file_uploader[0].set_value(("run.mp4", b"video-bytes", "video/mp4"))
    at.run()
    button(at, RUN).click()
    return at.run()


def plain(at):
    return re.sub(r"<[^>]+>", "", markdown_text(at) + "\n" + "\n".join(c.value for c in at.caption))


def test_diagnosis_path_to_step3(env, diag):
    at = submit_step1(start(), "800m")
    # 診断前：診断ボタンは動画が無いと押せず、スキップは出る・旧ステップ表示は出ない
    assert button(at, RUN).disabled and button(at, SKIP)
    assert "今日の残り：診断 1 回 ／ 計画 1 回" in plain(at)
    assert not any(m.value.startswith('<div class="step-indicator"') for m in at.markdown)
    at = diagnose(at)
    assert not at.exception and not at.error
    assert diag.names() == ["upload", "screen", "analyze", "cleanup"]
    # スコア横棒（最も低い項目だけ low）と弱点チップ
    html_ = markdown_text(at)
    assert html_.count('class="sdt-score') == 5 and html_.count('class="sdt-score low"') == 1
    assert 'class="sdt-score low"><span>股関節伸展' in html_
    assert "計画に反映する弱点：股関節伸展" in html_
    assert not at.get("plotly_chart")
    # 診断結果を保持している間はスキップを出さない／診断ボタンも出ない
    assert not [b for b in at.button if b.label in (SKIP, RUN)]
    assert at.session_state.diagnosis_count == 1 and FakeCookies.store["sdt_diag_count"] == "1"  # 次の描画の先頭でCookieに書かれる
    button(at, MAKE).click()
    at.run()
    assert not at.exception and not at.error
    assert [c[0] for c in diag.calls if c[0] == "generate_plan"] == ["generate_plan"]
    plan_call = next(c for c in diag.calls if c[0] == "generate_plan")
    assert "接地は良好です" in plan_call[2] and "SCORES_JSON" not in plan_call[2]
    assert at.session_state.step == 3 and at.session_state.plan_count == 1
    assert "テスト用ジョグ" in markdown_text(at)
    assert FakeCookies.store["sdt_diag_count"] == "1" and FakeCookies.store["sdt_plan_count"] == "1"


def test_job_not_started_twice_on_rerun(env, diag):
    at = diagnose(submit_step1(start(), "800m"))
    for _ in range(3):
        at.run()
    assert diag.names().count("analyze") == 1 and diag.names().count("upload") == 1
    button(at, MAKE).click()
    at.run()
    for _ in range(3):
        at.run()
    assert [c[0] for c in diag.calls].count("generate_plan") == 1


def test_fallback_notes_do_not_name_model(env, diag, monkeypatch):
    diag.fallback = True

    def fb_plan(api_key, user_data, form_diagnosis, total_weeks, start_date,
                result_container, error_container, progress_state, start_with_fallback=False):
        assert start_with_fallback  # 診断が代替モデルだったので計画も代替から始める
        progress_state["fallback"] = True
        result_container.append(PLAN_MD)

    monkeypatch.setattr(src.planner, "generate_plan", fb_plan)
    at = diagnose(submit_step1(start(), "800m"))
    assert "APIの混雑のため、代替モデルで診断しました。" in plain(at)
    button(at, MAKE).click()
    at.run()
    text_ = plain(at)
    assert "APIの混雑のため、代替モデルで計画を作成しました。" in text_
    assert "代替モデルで診断しました。" in text_  # STEP 3 の診断結果欄
    assert "Gemini 3" not in text_
    with open(os.path.join(APP_DIR, "app.py"), encoding="utf-8") as f:
        assert "Gemini 3" not in f.read()


def test_screening_ng_shows_reason_and_keeps_inputs(env, diag):
    diag.screen = {"ok": False, "reason": "人物が映っていません"}
    at = diagnose(submit_step1(start(), "800m"))
    assert "人物が映っていません" in "\n".join(x.value for x in at.error)
    assert "analyze" not in diag.names() and diag.names()[-1] == "cleanup"
    assert at.session_state.diagnosis_count == 0 and not at.session_state.form_diagnosis
    assert at.file_uploader and button(at, SKIP)


def test_diagnosis_error_allows_retry_without_count(env, diag):
    diag.analyze_error = RuntimeError("503_SERVICE_UNAVAILABLE")
    at = diagnose(submit_step1(start(), "800m"))
    assert "APIが一時的に利用できません" in "\n".join(x.value for x in at.error)
    assert at.session_state.diagnosis_count == 0
    assert not button(at, RUN).disabled  # 同じ動画で再試行できる
    diag.analyze_error = None
    button(at, RUN).click()
    at.run()
    assert diag.names().count("upload") == 2 and at.session_state.diagnosis_count == 1


def test_diagnosis_limit_disables_run(env, diag):
    at = submit_step1(start(), "800m")
    at.session_state.diagnosis_count, at.session_state.counts_loaded = 1, True
    at.run()
    assert "1日あたりのフォーム診断は1回までです" in "\n".join(w.value for w in at.warning)
    assert not at.file_uploader and not [b for b in at.button if b.label == RUN]
    assert button(at, SKIP) and "診断 0 回" in plain(at)


def test_plan_limit_goes_to_step3_without_generating(env):
    at = submit_step1(start(), "800m")
    at.session_state.plan_count, at.session_state.counts_loaded = 1, True
    at.run()
    button(at, SKIP).click()
    at.run()
    assert not env and at.session_state.step == 3
    assert "1日あたりの計画生成は1回までです" in "\n".join(w.value for w in at.warning)


def test_counts_reset_when_date_changes(env):
    at = submit_step1(start(), "800m")
    ss = at.session_state
    ss.diagnosis_count, ss.plan_count, ss.counts_loaded = 1, 1, True
    ss.counts_date = "2020-01-01"
    at.run()
    assert at.session_state.diagnosis_count == 0 and at.session_state.plan_count == 0
    assert "診断 1 回 ／ 計画 1 回" in plain(at)


def test_cookie_written_before_date_reset(env):
    at = start()
    ss = at.session_state
    ss.diagnosis_count, ss.cookie_write_pending, ss.counts_date, ss.counts_loaded = 1, True, "2020-01-01", True
    at.run()
    assert FakeCookies.store["sdt_diag_count"] == "1"


class Endless:
    """1回描画したあと止める（描画途中の画面を検査するため）"""
    def wait(self, timeout):
        if getattr(self, "_once", False):
            raise RuntimeError("stop here")
        self._once = True
        return False


class EndlessPlan(Endless, PlanJob):
    pass


class EndlessDiag(Endless, DiagnosisJob):
    pass


@pytest.mark.parametrize("with_form", [False, True])
def test_plan_running_screen_steps(env, with_form):
    at = submit_step1(start(), "800m")
    job = EndlessPlan("k", at.session_state.user_data, "診断本文" if with_form else None)
    at.session_state.plan_job = job
    at.run()
    shown = plain(at)
    assert f"{job.total_weeks}週分のメニューを作成" in shown and "日付を割り当てて仕上げ" in shown
    assert ("フォーム診断の結果を反映" in shown) is with_form
    assert "作成には1〜2分かかります。この画面を開いたままにしてください。" in shown
    assert not at.file_uploader and not at.text_area and not [b for b in at.button if b.label in (SKIP, RUN, MAKE)]


def test_diag_running_screen_steps(env):
    at = submit_step1(start(), "800m")
    at.session_state.diag_job = EndlessDiag(object(), b"v", "run.mp4", "")
    at.run()
    shown = plain(at)
    for name in ("動画をアップロード", "診断できる動画かチェック", "フォームを解析"):
        assert name in shown
    assert not at.file_uploader


def test_streamlit_config_has_max_upload_size():
    with open(os.path.join(APP_DIR, ".streamlit", "config.toml"), encoding="utf-8") as f:
        assert re.search(r"(?m)^maxUploadSize\s*=\s*200\s*$", f.read())
