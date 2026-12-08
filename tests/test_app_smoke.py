"""
SDT スモークテスト（Streamlit AppTest）と planner 単体テスト

Gemini・Cookie は必ず偽物に差し替える（APIは呼ばない・実キーも読まない）。
実行: python -m pytest tests -q
"""
import json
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
                           result_container, error_container, progress_state, start_with_fallback=False,
                           data_container=None):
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
    assert len(at.error) == 2  # ベスト・目標タイム（ニックネームは任意）
    assert on_step1(at)


def test_step1_nickname_optional_defaults(env):
    at = submit_step1(start(), "800m", nickname="")
    assert not at.exception and not at.error
    assert at.session_state.step == 2
    assert at.session_state.user_data["nickname"] == "ランナー"


def test_skip_diagnosis_generates_plan(env):
    at = submit_step1(start(), "800m")
    button(at, SKIP).click()
    at.run()
    assert not at.exception and not at.error
    assert [c[0] for c in env] == ["generate_plan"]
    assert env[0][2] is None  # 診断なし
    assert at.session_state.step == 3
    assert not any("STEP 3" in s for s in subheaders(at))  # 旧見出しは廃止（フォールバックは「トレーニング計画」）
    assert "トレーニング計画" in subheaders(at)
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
                result_container, error_container, progress_state, start_with_fallback=False,
               data_container=None):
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


# ---------------- STEP 3：結果画面（週カード・期分け・CTA・保存） ----------------

import src.ui.result_view as rv  # noqa: E402

AFFILIATE = "Amazonアソシエイトを利用しています"


def sample_plan_data(weeks=3):
    """AIの表記揺れ込みのJSON。1週目：通常・完全日付・和式日付、2週目：week が文字列・強度の揺れ、3週目以降：欠落"""
    sched = [
        {"week": 1, "phase": "有酸素基盤", "weekly_summary": "週まとめ1", "days": [
            {"date": "月", "menu": "休養", "detail": "", "intensity": ""},
            {"date": "2026-06-18(木)", "menu": "インターバル", "detail": "400m×6", "intensity": "高強度",
             "rest": "3分", "advice": "腕振り（フォーム改善：腕振り）"},
            {"date": "6月20日(土)", "menu": "流し", "detail": "100m×6", "intensity": "70-80%"},
            {"date": "日", "menu": "ロングジョグ", "detail": "60分", "intensity": "低"},
        ]},
        {"week": "2", "phase": "有酸素基盤", "days": [
            {"date": "6/15(火)", "menu": "テンポ走", "detail": "3km", "intensity": "中強度"},
            {"date": "水", "menu": "補強", "detail": "ランジ", "intensity": "軽め"},
        ]},
    ]
    for n in range(3, weeks + 1):
        sched.append({"phase": "競技期", "days": [{"date": "土", "menu": f"第{n}週のレース練習", "intensity": "最大"}]})
    return {"introduction": "導入文", "phase_overview": "3フェーズ", "weekly_schedules": sched,
            "precautions": ["注意A"], "coach_message": "応援しています"}


@pytest.fixture
def with_data(env, monkeypatch):
    """計画生成の偽物が plan_data も返す。固定日時は 2026-12-09（水）。戻り値は呼び出し記録の dict"""
    monkeypatch.setattr(src.config, "jst_now", lambda: FixedNow.now())
    monkeypatch.setattr(src.planner, "jst_now", lambda: FixedNow.now())
    info = {"data": sample_plan_data(), "md": None}

    def fake(api_key, user_data, form_diagnosis, total_weeks, start_date, result_container, error_container,
             progress_state, start_with_fallback=False, data_container=None):
        try:
            info["md"] = src.planner._plan_json_to_markdown(info["data"], start_date, user_data.get("practice_races", ""))
        except Exception:
            info["md"] = PLAN_MD  # 壊れたJSONでも本物の planner は Markdown 変換できた体にする（表示側の確認用）
        if info.get("md_override"):
            info["md"] = info["md_override"]
        if info.get("fallback"):
            progress_state["fallback"] = True
        result_container.append(info["md"])
        if data_container is not None and info["data"] is not None:
            data_container.append(info["data"])

    monkeypatch.setattr(src.planner, "generate_plan", fake)
    return info


def result_page(at_distance="800m", race="2027-03-01"):
    at = start()
    at.segmented_control(key="distance_select").set_value(at_distance).run()
    at.date_input[0].set_value(date.fromisoformat(race)).run()
    at.text_input(key="nickname_input").set_value("テスト")
    at.text_input(key="current_best_input").set_value("2:10.5")
    at.text_input(key="target_time_input").set_value("2:05.0")
    button(at, "次へ（フォーム診断）").click()
    at.run()
    button(at, SKIP).click()
    return at.run()


def week_titles(at):
    return re.findall(r'class="t" role="heading" aria-level="3">(.*?)</span>', markdown_text(at))


def test_plan_data_shows_week_cards(with_data):
    at = result_page()
    assert not at.exception and not at.error
    html_ = markdown_text(at)
    assert at.session_state.plan_data == with_data["data"]
    assert "トレーニング計画" not in subheaders(at) and not any("STEP" in x for x in subheaders(at))  # 旧見出し・Markdown全文は出ない
    assert "有酸素基盤" in html_ and 'class="sdt-pb"' in html_  # 期分けの帯
    assert "800m 計画" in html_ and 'class="sdt-num big">2:05.0' in html_
    assert "13週 ｜ 12/7（月） 〜 3/1（月）" in html_
    assert 'class="sdt-lv hi">高' in html_
    assert "sdt-dy rest" in html_ and "sdt-dy pt" in html_
    assert week_titles(at) == ["第1週　有酸素基盤"]
    assert "週まとめ1" in html_ and "ポイント練習 1回" in html_ and "12/7〜12/13" in html_
    assert "休憩" in html_ and "3分" in html_ and "（フォーム改善：腕振り）" in html_
    assert not any("テスト用ジョグ" in m.value for m in at.markdown)  # Markdown全文表示ではない
    assert at.download_button


def test_intensity_chips_normalized(with_data):
    html_ = markdown_text(result_page())
    chips = re.findall(r'<span class="sdt-lv (lo|mid|hi)">(.)</span>', html_)
    assert chips == [("hi", "高"), ("mid", "中"), ("lo", "低")]  # 休養日は強度なし
    assert [rv.normalize_intensity(x) for x in ("高強度", "低強度", "中強度", "軽め", "レースペース", "中〜高", "95%", "70-80%", "60%", "", None, "不明")] == \
        ["高", "低", "中", "低", "高", "中", "高", "中", "低", "", "", ""]


def test_week_switch_by_number_and_prev_next(with_data):
    at = result_page()
    assert week_titles(at) == ["第1週　有酸素基盤"]
    assert [b.label for b in at.button if b.key and b.key.startswith("sdt_wk")][:3] == ["1", "2", "3"]
    assert button(at, "‹ 前の週").disabled
    button(at, "次の週 ›").click()
    at.run()
    assert week_titles(at) == ["第2週　有酸素基盤"] and "テンポ走" in markdown_text(at)
    button(at, "次の週 ›").click()
    at.run()
    assert week_titles(at) == ["第3週　競技期"] and button(at, "次の週 ›").disabled
    button(at, "‹ 前の週").click()
    at.run()
    assert week_titles(at) == ["第2週　有酸素基盤"]
    next(b for b in at.button if b.key and b.key.endswith("_0") and b.key.startswith("sdt_wk")).click()
    at.run()
    assert week_titles(at) == ["第1週　有酸素基盤"] and "インターバル" in markdown_text(at)


def test_week_dates_match_markdown(with_data):
    """週カードの日付は _plan_json_to_markdown の日付と全日一致（表記揺れ・week文字列込み）"""
    data = sample_plan_data(weeks=5)
    start_date = "2026年12月07日"
    md = src.planner._plan_json_to_markdown(data, start_date)
    weeks = rv.build_weeks(data, start_date)
    assert len(weeks) == 5
    md_rows = re.findall(r"^## 第(\d+)週|^\| (\d+/\d+)\((.)\) \| (.*?) \|", md, re.M)
    expected, cur = [], None
    for wk, dt, wd, menu in md_rows:
        if wk:
            cur = int(wk)
        else:
            expected.append((cur, dt, wd, menu))
    shown = [(w["no"], d["date"], d["wd"], d["menu"]) for w in weeks for d in w["days"]]
    assert shown == expected and len(shown) == 9
    assert ("2", "12/15", "火") == (str(shown[4][0]), shown[4][1], shown[4][2])
    # 週の見出しの範囲は月曜〜日曜
    assert [w["range"] for w in weeks][:2] == ["12/7〜12/13", "12/14〜12/20"]


def test_plan_data_none_falls_back_to_markdown(with_data):
    with_data["data"] = None  # JSONを解析できなかった（data_containerに入らない）
    at = result_page()
    assert not at.exception
    assert at.session_state.plan_data is None
    assert "トレーニング計画" in subheaders(at)
    assert not at.session_state.plan_data and 'class="sdt-pb"' not in markdown_text(at)
    assert AFFILIATE in markdown_text(at) and at.download_button


def test_broken_plan_data_falls_back(with_data):
    with_data["data"] = {"weekly_schedules": "壊れている"}
    at = result_page()
    assert not at.exception and "トレーニング計画" in subheaders(at)
    with_data["data"] = {"weekly_schedules": [{"phase": "x", "days": []}, 5]}
    assert rv.build_weeks(with_data["data"], "2026年12月07日") == []
    assert rv.build_weeks(None, "2026年12月07日") == [] and rv.build_weeks([], "2026年12月07日") == []


@pytest.mark.parametrize("now,expected", [
    (datetime(2026, 12, 6, 23, 0), None),             # 開始(12/7)の前日
    (datetime(2026, 12, 7, 0, 0), 0),                 # 開始日の朝
    (datetime(2026, 12, 13, 23, 59), 0),
    (datetime(2026, 12, 14, 8, 0), 1),
    (datetime(2026, 12, 20, 12, 0), 1),
    (datetime(2026, 12, 21, 0, 0), 2),                # 3週計画の最終週
    (datetime(2026, 12, 27, 23, 0), 2),
    (datetime(2026, 12, 28, 0, 0), None),             # 計画期間のあと
])
def test_current_week_index(now, expected):
    weeks = rv.build_weeks(sample_plan_data(3), "2026年12月07日")
    assert rv.current_week_index(weeks, "2026年12月07日", now) == expected
    assert rv.current_week_index([], "2026年12月07日", now) is None


def test_now_week_shown_only_within_period(with_data, monkeypatch):
    at = result_page()  # 固定日時 12/9（水）＝開始週の中
    html_ = markdown_text(at)
    assert "いまは" in html_ and "第1週・有酸素基盤" in html_
    assert [b.key for b in at.button if b.key and b.key.startswith("sdt_wkc_")] == ["sdt_wkc_0"]
    # 期間前（レースが遠く計画が来週から…ではなく、今日を開始前に動かす）
    monkeypatch.setattr(src.config, "jst_now", lambda: datetime(2026, 12, 6, 12, 0))
    at.run()
    html_ = markdown_text(at)
    assert "いまは" not in html_ and not [b for b in at.button if b.key and b.key.startswith("sdt_wkc_")]
    assert week_titles(at) == ["第1週　有酸素基盤"]  # 既定は第1週（選択済みのため変わらない）


def test_default_week_is_current_week(with_data, monkeypatch):
    # 計画の2週目（12/14〜）の最中に結果を開くと、既定で第2週
    monkeypatch.setattr(src.config, "jst_now", lambda: datetime(2026, 12, 16, 12, 0))
    at = result_page()
    # 週数は planner 側の日時（固定 12/9）で決まるが、表示側の「いま」は 12/16
    assert "いまは" in markdown_text(at) and week_titles(at) == ["第2週　有酸素基盤"]


def test_cta_shows_associate_note_and_weakness_list(diag, with_data, monkeypatch):
    at = start()
    at.segmented_control(key="distance_select").set_value("800m").run()
    at.text_input(key="nickname_input").set_value("テスト")
    at.text_input(key="current_best_input").set_value("2:10.5")
    at.text_input(key="target_time_input").set_value("2:05.0")
    button(at, "次へ（フォーム診断）").click()
    at.run()
    at = diagnose(at)
    button(at, MAKE).click()
    at.run()
    html_ = markdown_text(at)
    assert not at.exception
    assert AFFILIATE in html_ and 'rel="noopener noreferrer sponsored"' in html_
    assert src.config.WEAKNESS_CTA_VARIANTS["glute_core"]["url"] in html_  # 診断の弱点に対応するリスト
    assert "おすすめリストを見る（Amazon）›" in html_
    # 診断カード：スコアと全文（展開欄）、総合の導線文は出さない
    assert html_.count('class="sdt-score') == 5 and "診断の全文は計画の画面で確認できます" not in html_
    assert [e.label for e in at.expander] == ["診断の全文を読む", "計画の補足（ねらい・各期の内容・注意事項）"]
    assert "接地は良好です" in at.expander[0].markdown[0].value


def test_download_content_unchanged(diag, with_data):
    diag.fallback = True
    at = start()
    at.segmented_control(key="distance_select").set_value("800m").run()
    at.text_input(key="nickname_input").set_value("テスト")
    at.text_input(key="current_best_input").set_value("2:10.5")
    at.text_input(key="target_time_input").set_value("2:05.0")
    button(at, "次へ（フォーム診断）").click()
    at.run()
    at = diagnose(at)

    with_data["md_override"], with_data["fallback"] = PLAN_MD, True
    button(at, MAKE).click()
    at.run()
    assert not at.exception
    ss = at.session_state
    body = ss.form_diagnosis
    expected = (
        "> ※ APIの混雑のため、代替モデルで計画を作成しました。\n\n" + PLAN_MD
        + "\n\n---\n\n## フォーム診断結果\n"
        + "\n> ※ APIの混雑のため、代替モデルで診断しました。\n"
        + "\n## 診断スコア\n\n| 項目 | スコア |\n|---|---|\n"
        + "| 接地 | 7 |\n| 骨盤・体幹 | 6 |\n| 腕振り | 8 |\n| 股関節伸展 | 5 |\n| 上下動 | 8 |\n"
        + "| **総合スコア** | **6.8** |\n\n---\n"
        + "\n" + body
    )
    got = rv.build_download(ss.training_plan, "※ APIの混雑のため、代替モデルで計画を作成しました。", True, body, ss.form_scores,
                            "※ APIの混雑のため、代替モデルで診断しました。", True)
    assert got == expected
    assert ss.plan_used_fallback and ss.plan_data == with_data["data"]


def test_download_without_diagnosis_is_plan_only():
    assert rv.build_download(PLAN_MD, "n", False, None, None, "f", False) == PLAN_MD


def test_practice_races_shown_when_entered(with_data):
    at = start()
    at.segmented_control(key="distance_select").set_value("800m").run()
    at.text_input(key="nickname_input").set_value("テスト")
    at.text_input(key="current_best_input").set_value("2:10.5")
    at.text_input(key="target_time_input").set_value("2:05.0")
    at.text_area[0].set_value("6/1 春季記録会（800m）\n6/15 招待記録会")
    button(at, "次へ（フォーム診断）").click()
    at.run()
    button(at, SKIP).click()
    at.run()
    html_ = markdown_text(at)
    assert "練習レース・記録会" in html_ and "6/1 春季記録会（800m）<br>6/15 招待記録会" in html_
    assert "練習レース・記録会" not in markdown_text(result_page())


def test_restart_clears_plan_data(with_data):
    at = result_page()
    button(at, "最初からやり直す").click()
    at.run()
    assert not at.exception and at.session_state.step == 1
    assert at.session_state.plan_data is None and "sdt_week" not in at.session_state


def test_planner_returns_plan_data_only_on_parse_success(monkeypatch):
    """generate_plan の data_container：JSONを解析できたときだけ dict が入る（日付計算・Markdownは従来どおり）"""
    class Resp:
        def __init__(self, text):
            self.text = text
    texts = iter([json.dumps(sample_plan_data(2)), "not json"])

    class Models:
        def generate_content(self, **kw):
            return Resp(next(texts))

    class Client:
        models = Models()

    monkeypatch.setattr(src.planner.genai, "Client", lambda **k: Client())
    monkeypatch.setattr(src.planner.time, "sleep", lambda s: None)
    ud = {"distance": "800m", "nickname": "t", "age": 30, "gender": "男性", "training_days": 5, "current_best": "2:10.5",
          "target_time": "2:05.0", "race_date": "2027-03-01", "has_track": True, "has_gym": False, "concerns": ""}
    res, err, data = [], [], []
    src.planner.generate_plan("k", ud, None, 2, "2026年12月07日", res, err, None, False, data)
    assert not err and data and data[0]["weekly_schedules"][0]["phase"] == "有酸素基盤"
    assert res[0] == src.planner._plan_json_to_markdown(data[0], "2026年12月07日", "")
    res, err, data = [], [], []
    src.planner.generate_plan("k", ud, None, 2, "2026年12月07日", res, err, None, False, data)
    assert err and not res and not data


def test_old_ui_parts_removed():
    import src.ui.components as c
    for name in ("render_score_radar", "render_header", "render_footer", "render_plan_summary", "render_step_indicator", "render_gear_cta"):
        assert not hasattr(c, name)
    with open(os.path.join(APP_DIR, "requirements.txt"), encoding="utf-8") as f:
        assert "plotly" not in f.read()


def test_supplement_titles_and_line_breaks():
    from src.ui import result_view as rv
    blocks = rv.supplement_blocks({"introduction": "ねらい", "phase_overview": "第1〜7週 基盤\n第8〜13週 スピード",
                                   "precautions": ["休養を入れる"], "coach_message": "がんばりましょう"})
    assert [t for t, _ in blocks] == ["この計画のねらい", "各期の内容", "注意事項", "コーチより"]
    assert blocks[1][1] == "第1〜7週 基盤  \n第8〜13週 スピード"


# ---------------------------------------------------------------
# 埋め込み連携（高さ通知・先頭へ戻す通知・WordPress受信スクリプト）
# ---------------------------------------------------------------
def _frame_html(at):
    """画面に出ているiframe（st.iframe）の埋め込みHTMLをすべて連結して返す"""
    return "\n".join(e.proto.srcdoc for e in at.get("iframe"))


def test_height_notice_always_present_and_scroll_notice_only_on_switch(env):
    at = start()
    html = _frame_html(at)
    assert "sdt:height" in html
    assert "sdt:scroll-top" not in html  # 初回表示では送らない
    at = submit_step1(at, "800m")
    assert at.session_state.step == 2
    assert _frame_html(at).count("sdt:scroll-top") == 1  # 入力→診断で1回
    at.run()  # 同じ画面の再実行
    assert "sdt:scroll-top" not in _frame_html(at)
    button(at, SKIP).click()
    at.run()
    html = _frame_html(at)
    assert at.session_state.step in (2, 3)
    assert html.count("sdt:scroll-top") <= 1


def test_embed_scripts_survive_wordpress():
    """WordPressは本文中の & や < を書き換えるため、埋め込みスクリプトでは使わない。originも固定する"""
    import re
    root = os.path.dirname(APP_DIR)
    cases = [
        (os.path.join(APP_DIR, "docs", "wordpress-embed.html"), "https://sprint-distance-trainer.streamlit.app"),
        (os.path.join(os.path.dirname(root), "docs", "sdt-ui-refresh", "embed-test.html"), "https://sdt-ui-test.streamlit.app"),
    ]
    for path, origin in cases:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        scripts = re.findall(r"<script>(.*?)</script>", text, re.S)
        assert scripts and all("&" not in s and "<" not in s for s in scripts), path
        assert f"const APP_ORIGIN = '{origin}';" in text, path
        assert "sdt:height" in text and "sdt:scroll-top" in text, path
        assert "rfd" not in "".join(scripts).lower(), path


def test_phase_bands_group_by_phase_number():
    from src.ui import result_view as rv
    names = ["Phase 1: 有酸素基盤期（GPP）"] * 3 + ["Phase 1: 有酸素基盤期（GPP）・回復週"] + \
            ["Phase 2: スピード持久力期（SPP）"] * 2 + ["Phase 3: 競技期"] + ["テーパー"]
    bands = rv.phase_bands([{"phase": n} for n in names])
    assert bands == [("有酸素基盤期", 4, 0, 3), ("スピード持久力期（SPP）", 2, 4, 5), ("競技期", 1, 6, 6), ("テーパー", 1, 7, 7)]
    assert rv.phase_bands([{"phase": "第1期 基盤"}, {"phase": "第1期：基盤（強化）"}])[0][1] == 2


def test_phase_bands_group_by_base_name_real_ai_example():
    """2026-12-05 テスト用アプリで実際にAIが返した期名（帯が縦長に崩れた例）"""
    from src.ui import result_view as rv
    names = ["GPP（一般的体力準備期）"] * 5 + ["SPP（専門的体力準備期）"] * 6 + \
            ["競技期（レース特化・テーパリング初期）", "競技期（テーパリング中期）", "競技期（テーパリング後期・ピーキング）", "競技期（レース週・本番）"]
    weeks = [{"phase": n, "no": i + 1} for i, n in enumerate(names)]
    assert rv.phase_bands(weeks) == [("GPP（一般的体力準備期）", 5, 0, 4), ("SPP（専門的体力準備期）", 6, 5, 10), ("競技期", 4, 11, 14)]
    html_ = rv.hero_html({"distance": "400m", "current_best": "64", "target_time": "60", "race_date": "2027-03-14"},
                         weeks, 15, "2026年11月30日", 0)
    assert "第1〜5週" in html_ and "第12〜15週" in html_ and "競技期" in html_


def test_hero_follows_selected_week():
    from src.ui import result_view as rv
    names = ["GPP（一般的体力準備期）"] * 5 + ["SPP（専門的体力準備期）"] * 6 + ["競技期（本番）"] * 4
    weeks = [{"phase": n, "no": i + 1} for i, n in enumerate(names)]
    ud = {"distance": "400m", "current_best": "64", "target_time": "60", "race_date": "2027-03-14"}
    same = rv.hero_html(ud, weeks, 15, "2026年11月30日", 0, 0)
    assert "いまは <b" in same and "第1週・GPP" in same
    other = rv.hero_html(ud, weeks, 15, "2026年11月30日", 0, 8)
    assert "表示中 <b" in other and "第9週・SPP" in other and "いまは第1週" in other
    assert '<div class="r on"><span class="w">第6〜11週</span>' in other  # 選んだ週の期を強調
    assert 'class="mk" style="left:56.67%"' in other  # (8+0.5)/15


def test_phase_bands_group_by_name_before_nakaguro():
    """2026-12-08 本物のAIの出力：「競技期・テーパリング」「競技期・レース週（…）」が2行に分かれた"""
    from src.ui import result_view as rv
    names = ["GPP（一般的準備期・有酸素基盤期）"] * 6 + ["SPP"] * 7 + ["競技期・テーパリング"] * 3 + ["競技期・レース週（本番および回復期）"]
    weeks = [{"phase": n, "no": i + 1} for i, n in enumerate(names)]
    assert rv.phase_bands(weeks) == [("GPP（一般的準備期・有酸素基盤期）", 6, 0, 5), ("SPP", 7, 6, 12), ("競技期", 4, 13, 16)]


def test_cta_without_diagnosis_uses_own_copy(env):
    at = submit_step1(start(), "800m")
    button(at, SKIP).click()
    at.run()
    html_ = markdown_text(at)
    assert "計画に出てくる補強トレーニング" in html_ and "上の診断で" not in html_
