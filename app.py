"""
SDT（Sprint & Distance Trainer）
短距離〜中距離ランナー向けトレーニング計画生成ツール
"""
import hmac
import time
from datetime import timedelta

import streamlit as st
from google import genai
from streamlit_cookies_controller import CookieController

from src.config import (
    APP_NAME,
    DISTANCE_OPTIONS,
    DISTANCE_CATEGORIES,
    SUPPORTED_VIDEO_TYPES,
    MAX_VIDEO_SIZE_MB,
    MAX_DIAGNOSES_PER_SESSION,
    MAX_PLAN_GENERATIONS_PER_SESSION,
    ANALYZE_EXPECTED_SEC,
    RETRY_503_MAX_ATTEMPTS,
    jst_now,
)
from src.job import ANALYZE, DiagnosisJob, PlanJob
from src.planner import calculate_plan_weeks
from src.ui import result_view as rv
from src.ui.components import load_css, render_html, render_result
from src.ui.input_view import (
    diag_progress_html, diff_text, footer_html, plan_progress_html, preview_html,
    quota_html, scores_html, step_html, title_html,
)

DEFAULT_NICKNAME = "ランナー"  # ニックネーム未入力時（AIへの指示文に入る）

# =============================================
# ページ設定
# =============================================
st.set_page_config(page_title=APP_NAME, page_icon="⚡", layout="centered", initial_sidebar_state="collapsed")

# =============================================
# Cookie コントローラー
# =============================================
_cookie_controller = CookieController()


def _safe_count(value) -> int:
    """cookie値をintに変換する。破損・改ざん値は0扱い（読み込み不能で
    counts_loaded が永遠に立たなくなるのを防ぐ）"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _load_cookie_counts(controller: CookieController):
    """読み込み専用。書き込みは cookie_write_pending ブロックで行う。"""
    today = jst_now().strftime("%Y-%m-%d")
    cookie_date = controller.get("sdt_date") or ""
    if cookie_date != today:
        return 0, 0
    diag = _safe_count(controller.get("sdt_diag_count") or "0")
    plan = _safe_count(controller.get("sdt_plan_count") or "0")
    return diag, plan


GENERATION_ESTIMATED_SECONDS = 60
# 計画生成1回のAPI経路上限。プライマリ/フォールバックとも単発ハング時はPLAN_TIMEOUT_SEC（10分＝600秒）
# で即断念する設計（リトライしない）のため、実際の最悪ケースは「短時間の503連続失敗
# ＋フォールバック1回のハング」で約610秒。バックオフ待機分の余裕を見て700秒とする
GENERATION_TIMEOUT_SECONDS = 700

FORM_FALLBACK_NOTE = "※ APIの混雑のため、代替モデルで診断しました。"
PLAN_FALLBACK_NOTE = "※ APIの混雑のため、代替モデルで計画を作成しました。"


def _diag_limited() -> bool:
    return st.session_state.diagnosis_count >= MAX_DIAGNOSES_PER_SESSION and not st.session_state.is_admin


def _plan_limited() -> bool:
    return st.session_state.plan_count >= MAX_PLAN_GENERATIONS_PER_SESSION and not st.session_state.is_admin


def start_diag():
    """診断ボタンのコールバック。次の描画で入力欄を出さずに診断中画面へ移る（処理は job のスレッドが進める）"""
    ss = st.session_state
    video = ss.get(f"sdt_video_{ss.input_gen}") or (ss.job_video if ss.job_can_retry else None)
    if video is None or _diag_limited() or ss.diag_job is not None or ss.plan_job is not None:
        return
    ss.job_video, ss.job_context = video, ss.get(f"sdt_context_{ss.input_gen}") or ""
    ss.job_error, ss.job_can_retry, ss.plan_error = None, False, None
    ss.diag_job = DiagnosisJob(client, video.getvalue(), video.name, ss.job_context).start()
    ss.input_gen += 1


def start_plan(use_diagnosis):
    """計画作成ボタンのコールバック。診断結果を使わない（スキップ）場合は保持中の診断を破棄する"""
    ss = st.session_state
    if ss.plan_job is not None or ss.diag_job is not None:
        return
    if _plan_limited():
        ss.step = 3
        return
    ss.job_error, ss.plan_error = None, None
    if not use_diagnosis:
        ss.form_diagnosis = None
        ss.use_form_in_plan = False
    ss.plan_job = PlanJob(
        api_key, ss.user_data, ss.form_diagnosis, start_with_fallback=bool(ss.get("form_used_fallback")),
    ).start()
    ss.step = 2


def report_height():
    """WordPressの埋め込み枠を中身に合わせるため、画面の高さを外側へ送り続ける（受け側はdocs/wordpress-embed.html）

    内容を毎回同じにして、再実行で作り直されないようにする。届かなければ埋め込みは固定の高さのまま。
    """
    with st.container(key="sdt-height"):
        st.iframe(
            """<script>
            let last = 0, sent = 0;
            setInterval(() => { try {
              const el = window.parent.document.querySelector('[data-testid="stMainBlockContainer"]');
              const h = el ? Math.ceil(el.scrollHeight) : 0;
              if (!h || (Math.abs(h - last) < 8 && Date.now() - sent < 3000)) return;
              last = h; sent = Date.now();
              window.top.postMessage({type: 'sdt:height', height: h}, '*');
            } catch (e) {} }, 300);
            </script>""", height=1)


def scroll_to_top_once():
    """画面が切り替わったとき（入力→診断→診断中→結果など）、前の画面のスクロール位置が残らないようにする

    画面の種類が変わった描画でだけ1回送る。同じ画面の再実行では送らない。初回表示でも送らない。
    """
    ss = st.session_state
    screen = (ss.step, ss.diag_job is not None, ss.plan_job is not None)
    changed = ss.shown_screen is not None and ss.shown_screen != screen
    ss.shown_screen = screen
    # 要素の位置がずれると後続が作り直されるため、入れ物は毎回置く
    with st.container(key="sdt-scroll"):
        slot = st.empty()
    if not changed:
        return
    with slot:
        # 同じ内容のままだと再実行されないため、時刻を入れて毎回別の内容にする
        st.iframe(
            f"<!-- {time.time()} -->"
            """<script>
            const go = () => { try {
              const main = window.parent.document.querySelector('[data-testid="stMain"]');
              if (main) main.scrollTo(0, 0);
            } catch (e) {}
            // WordPressの埋め込みでは外側のページを動かせないため、合図だけ送る（受け側はdocs/wordpress-embed.html）
            try { window.top.postMessage({type: 'sdt:scroll-top'}, '*'); } catch (e) {} };
            go(); setTimeout(go, 200); setTimeout(go, 700);
            </script>""", height=1)


def render_diag_running(slot):
    """処理は DiagnosisJob のスレッドが進める。再描画・再接続されても同じ処理に付き直すだけで、二重に実行しない"""
    ss = st.session_state
    job = ss.diag_job
    while True:
        done = job.wait(0.5)
        now = time.monotonic()
        ratio = min((now - job.stage_started) / ANALYZE_EXPECTED_SEC, 0.95) if job.stage == ANALYZE else 0.0
        if job.stage < ANALYZE:
            message = "動画を準備しています"
        elif job.progress.get("fallback"):
            message = "混雑のため代替モデルで解析しています"
        elif job.progress["attempt"] > 1:
            message = f"API混雑のため自動再試行しています（{job.progress['attempt']}回目/最大{RETRY_503_MAX_ATTEMPTS}回）"
        else:
            message = "解析の目安は30秒〜2分です"
        slot.markdown(diag_progress_html(job.stage, now - job.started, ratio, message), unsafe_allow_html=True)
        if done:
            break
    slot.empty()

    ss.diag_job = None
    if job.result:
        r = job.result
        ss.form_diagnosis, ss.form_scores, ss.form_weakness = r["text"], r["scores"], r["weakness"]
        ss.form_used_fallback = r["used_fallback"]
        ss.use_form_in_plan = True
        ss.job_video, ss.job_context = None, ""
        ss.diagnosis_count += 1
        ss.cookie_write_pending = True
    else:
        ss.job_error, ss.job_can_retry = (f"⚠️ {job.error}" if job.can_retry else f"❌ {job.error}"), job.can_retry
        if not job.can_retry:
            ss.job_video = None
    # 動画の削除（cleanup）まで終わってからrerun → 次の描画サイクルの先頭でCookieを書く
    st.rerun()


def render_plan_running(slot):
    ss = st.session_state
    job = ss.plan_job
    timed_out = False
    while True:
        done = job.wait(0.5)
        elapsed = time.monotonic() - job.started
        if not done and elapsed >= GENERATION_TIMEOUT_SECONDS:
            # APIハングで画面が永遠に止まらないよう打ち切る（スレッドはdaemonのため放置してよい。成功してもカウントは増えない）
            timed_out = True
            break
        ratio = min(elapsed / GENERATION_ESTIMATED_SECONDS, 0.95)
        message = "混雑のため代替モデルで作成しています" if job.progress.get("fallback") else ""
        slot.markdown(
            plan_progress_html(elapsed, ratio, job.total_weeks, job.form_diagnosis is not None, message),
            unsafe_allow_html=True,
        )
        if done:
            break
    slot.empty()

    ss.plan_job = None
    if timed_out:
        ss.plan_error = "計画の生成に時間がかかりすぎています。時間をおいて再試行してください。"
    elif job.result:
        ss.training_plan = job.result
        ss.plan_data = job.result_data
        ss.pop("sdt_week", None)
        ss.plan_count += 1
        ss.plan_used_fallback = job.used_fallback
        ss.cookie_write_pending = True
        ss.step = 3
    else:
        ss.plan_error = job.error
    st.rerun()


def render_step2():
    ss = st.session_state
    if ss.plan_error:
        st.error(f"⚠️ {ss.plan_error}")
    if ss.job_error:
        st.error(ss.job_error)

    if ss.form_diagnosis:
        # 診断結果を保持中：再アップロード導線・回数制限警告・スキップは出さない
        # （スキップを出すと押した瞬間に取得済みの診断結果が破棄されるため）
        with st.container(key="sdt-card-score"):
            render_html(scores_html(ss.form_scores, note=False))
            if ss.get("form_used_fallback"):
                st.caption(FORM_FALLBACK_NOTE)
            # 診断直後に全文を読めるよう、開いた状態で出す（計画の画面では閉じた状態）
            with st.expander("診断の全文を読む", expanded=True):
                st.markdown(ss.form_diagnosis)
            st.button("計画を作成する", type="primary", key="sdt_plan_run",
                      on_click=start_plan, args=(True,), width="stretch")
    else:
        with st.container(key="sdt-card-diag"):
            render_html(step_html(4, "フォーム診断", "任意・1日1回"))
            render_html('<div class="sdt-sub">走っている動画があれば、フォームの弱点を計画に反映します。なくても計画は作れます。</div>')
            if not _diag_limited():
                uploaded = st.file_uploader(
                    f"{' / '.join(SUPPORTED_VIDEO_TYPES).upper()}・最大{MAX_VIDEO_SIZE_MB}MB",
                    type=SUPPORTED_VIDEO_TYPES, key=f"sdt_video_{ss.input_gen}",
                )
                if uploaded:
                    st.video(uploaded)
                elif ss.job_can_retry:
                    st.caption(f"前回の動画「{ss.job_video.name}」のまま再試行できます。別の動画にする場合は選び直してください。")
                st.text_area(
                    "距離・気になる点など（任意）", key=f"sdt_context_{ss.input_gen}", value=ss.job_context, height=120,
                    placeholder=(
                        "例1：1000m×5インターバルの5本目後半です。ペースは3分30秒/kmです。\n"
                        "例2：100m走のレース動画です。6コースの黄色いランシャツの選手のフォームを診断してください。"
                    ),
                )
                st.button("フォームを診断する", type="primary", key="sdt_diag_run", on_click=start_diag, width="stretch",
                          disabled=(uploaded is None and not ss.job_can_retry))
            else:
                st.warning(f"1日あたりのフォーム診断は{MAX_DIAGNOSES_PER_SESSION}回までです。明日またお試しください。")
            st.button("診断せずに計画を作る", key="sdt_skip", on_click=start_plan, args=(False,), width="stretch")

    with st.container(key="sdt-card-quota"):
        render_html(quota_html(ss.diagnosis_count, ss.plan_count, ss.is_admin,
                               MAX_DIAGNOSES_PER_SESSION, MAX_PLAN_GENERATIONS_PER_SESSION))

    if st.button("← 戻る", key="sdt_back"):
        ss.step = 1
        st.rerun()


# =============================================
# STEP 3: 結果（計画の表示）
# =============================================
def _select_week(pos):
    st.session_state.sdt_week = pos


def render_week_card(weeks, now_idx):
    """週番号・前後ボタンで週を選び、その週のメニューを日ごとに表示する"""
    ss = st.session_state
    last = len(weeks) - 1
    if not isinstance(ss.get("sdt_week"), int) or not 0 <= ss.sdt_week <= last:
        ss.sdt_week = now_idx if now_idx is not None else 0
    pos = ss.sdt_week
    with st.container(key="sdt-card-week"):
        render_html('<div class="sdt-head"><span class="sdt-h2" role="heading" aria-level="2">週ごとのメニュー</span>'
                    '<span class="sdt-label">番号を押すと、その週を表示します</span></div>')
        with st.container(key="sdt-weeks", horizontal=True):
            for i, w in enumerate(weeks):
                prefix = "sdt_wkc_" if i == now_idx else "sdt_wk_"
                st.button(str(w["no"]), key=f"{prefix}{i}", on_click=_select_week, args=(i,),
                          type="primary" if i == pos else "secondary")
        render_html(rv.week_head_html(weeks[pos]) + rv.week_body_html(weeks[pos]))
        col_prev, col_next = st.columns(2)
        with col_prev:
            st.button("‹ 前の週", key="sdt_prev_week", disabled=pos == 0, on_click=_select_week, args=(pos - 1,), width="stretch")
        with col_next:
            st.button("次の週 ›", key="sdt_next_week", disabled=pos == last, on_click=_select_week, args=(pos + 1,), width="stretch")


def render_step3():
    ss = st.session_state
    user_data = ss.user_data
    total_weeks, start_date = calculate_plan_weeks(user_data["race_date"], user_data["distance"])
    plan_limit_reached = ss.plan_count >= MAX_PLAN_GENERATIONS_PER_SESSION and not ss.is_admin

    if not ss.training_plan:
        if not plan_limit_reached:
            # 作成中画面は STEP 2 側に集約（ジョブを始めて STEP 2 の描画に任せる）
            st.button("トレーニング計画を生成する", type="primary", width="stretch",
                      on_click=start_plan, args=(True,))
        else:
            st.warning(f"1日あたりの計画生成は{MAX_PLAN_GENERATIONS_PER_SESSION}回までです。明日またお試しください。")
        if st.button("← 戻る"):
            ss.step = 2
            st.rerun()
        return

    # 週カードにできないとき（JSONなし・壊れている）は従来どおりMarkdown全文
    weeks = []
    if ss.get("plan_data"):
        try:
            weeks = rv.build_weeks(ss.plan_data, start_date)
        except Exception:
            weeks = []
    now_idx = rv.current_week_index(weeks, start_date, jst_now()) if weeks else None

    if weeks:
        with st.container(key="sdt-card-hero"):
            if weeks and (not isinstance(ss.get("sdt_week"), int) or not 0 <= ss.sdt_week < len(weeks)):
                ss.sdt_week = now_idx if now_idx is not None else 0
            render_html(rv.hero_html(user_data, weeks, total_weeks, start_date, now_idx,
                                     ss.sdt_week if weeks else None))

    if ss.form_diagnosis:
        with st.container(key="sdt-card-score"):
            render_html(scores_html(ss.get("form_scores"), note=False))
            if ss.get("form_used_fallback"):
                st.caption(FORM_FALLBACK_NOTE)
            with st.expander("診断の全文を読む", expanded=False):
                st.markdown(ss.form_diagnosis)

    if weeks:
        render_week_card(weeks, now_idx)
        races = rv.races_html(user_data.get("practice_races"))
        if races:
            with st.container(key="sdt-card-races"):
                render_html(races)
        extra = rv.supplement_blocks(ss.plan_data)
        if extra:
            with st.expander("計画の補足（ねらい・各期の内容・注意事項）", expanded=False):
                for title, body in extra:
                    st.markdown(f"###### {title}\n\n{body}")
    else:
        render_result(ss.training_plan)

    if ss.get("plan_used_fallback"):
        st.caption(PLAN_FALLBACK_NOTE)
    render_html(rv.cta_html(ss.get("form_weakness", "general") if ss.form_diagnosis else "no_diagnosis"))

    with st.container(key="sdt-card-save"):
        col_dl, col_new = st.columns(2)
        with col_dl:
            content = rv.build_download(
                ss.training_plan, PLAN_FALLBACK_NOTE, ss.get("plan_used_fallback"),
                ss.form_diagnosis, ss.get("form_scores"), FORM_FALLBACK_NOTE, ss.get("form_used_fallback"),
            )
            st.download_button(
                label=f"計画をダウンロード（全{total_weeks}週）",
                data=content.encode("utf-8-sig"),
                file_name=f"sdt_plan_{user_data['distance']}_{jst_now().strftime('%Y%m%d')}.md",
                mime="text/markdown",
                key="sdt_dl",
                width="stretch",
            )
        with col_new:
            if st.button("最初からやり直す", key="sdt_restart", width="stretch"):
                for key in [
                    "step", "user_data", "form_diagnosis", "form_scores", "form_weakness",
                    "form_used_fallback", "use_form_in_plan", "training_plan", "plan_data",
                    "plan_used_fallback", "sdt_week",
                ]:
                    if key in ss:
                        del ss[key]
                st.rerun()


# =============================================
# セッション状態の初期化
# =============================================
def _init_session_state():
    defaults = {
        "step": 1,
        "user_data": {},
        "form_diagnosis": None,
        "form_scores": None,
        "form_weakness": "general",
        "form_used_fallback": False,
        "use_form_in_plan": False,
        "training_plan": None,
        "plan_data": None,     # AIが返した計画JSON（結果画面の週カード用）。無ければ従来のMarkdown表示
        "plan_used_fallback": False,
        "diagnosis_count": 0,
        "plan_count": 0,
        "is_admin": False,
        "counts_loaded": False,
        "cookie_write_pending": False,
        "_first_render_done": False,
        "counts_date": None,
        "input_gen": 0,        # 入力欄のkeyの世代。診断を始めるたびに変え、前の動画や文面が残らないようにする
        "diag_job": None,
        "plan_job": None,
        "job_video": None,
        "job_context": "",
        "job_error": None,
        "job_can_retry": False,
        "plan_error": None,
        "shown_screen": None,  # 直前に描画した画面の種類（切り替わりの検出用・埋め込みの先頭スクロール）
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v

_init_session_state()

if not st.session_state.counts_loaded:
    if st.session_state._first_render_done:
        # Render 2+: コンポーネントがロード中 or 済み
        try:
            diag, plan = _load_cookie_counts(_cookie_controller)
            st.session_state.diagnosis_count = diag
            st.session_state.plan_count = plan
            st.session_state.counts_loaded = True
        except Exception:
            # null rerun による TypeError を捕捉、次の自動 rerun に委ねる
            pass
    else:
        # Render 1: コンポーネント未ロードのためスキップ
        st.session_state._first_render_done = True

# rerun直前にset()すると書き込みが失われるため、次の描画サイクル先頭でまとめて書く
if st.session_state.get("cookie_write_pending"):
    _cookie_opts = dict(
        same_site='none',
        secure=True,
        partitioned=True,
        expires=jst_now() + timedelta(days=2),
    )
    _cookie_controller.set("sdt_date", jst_now().strftime("%Y-%m-%d"), **_cookie_opts)
    _cookie_controller.set("sdt_diag_count", str(st.session_state.diagnosis_count), **_cookie_opts)
    _cookie_controller.set("sdt_plan_count", str(st.session_state.plan_count), **_cookie_opts)
    st.session_state.cookie_write_pending = False

# タブを開いたまま日付をまたいだら、回数を新しい日に合わせる（Cookieの書き込みより後に行う）
_today = jst_now().strftime("%Y-%m-%d")
if st.session_state.counts_date != _today:
    if st.session_state.counts_date is not None:
        st.session_state.diagnosis_count = 0
        st.session_state.plan_count = 0
    st.session_state.counts_date = _today

# =============================================
# API クライアント初期化
# =============================================
api_key = st.secrets.get("GEMINI_API_KEY", "")
if not api_key:
    st.error("⚠️ GEMINI_API_KEY が設定されていません。.streamlit/secrets.toml を確認してください。")
    st.stop()

client = genai.Client(api_key=api_key)

# =============================================
# サイドバー（管理者認証）
# =============================================
with st.sidebar:
    st.subheader("設定")
    if st.session_state.is_admin:
        st.success("管理者モード（回数制限なし）")
        if st.button("ログアウト"):
            st.session_state.is_admin = False
            st.rerun()
    else:
        admin_pw = st.text_input("管理者パスワード", type="password", key="admin_pw_input")
        if st.button("ログイン"):
            expected_pw = st.secrets.get("ADMIN_PASSWORD", "")
            # ADMIN_PASSWORD未設定時は空パスワードが一致してしまうため、未設定なら常に拒否
            if expected_pw and hmac.compare_digest(admin_pw, expected_pw):
                st.session_state.is_admin = True
                st.rerun()
            else:
                st.error("パスワードが違います")

# =============================================
# ヘッダー
# =============================================
load_css()
render_html(title_html())
report_height()
scroll_to_top_once()

# =============================================
# STEP 1: 基本情報入力
# =============================================
if st.session_state.step == 1:
    # 種目は未選択にならないよう先頭（100m）を既定にする（セグメントは再クリックで未選択になり得る）
    if st.session_state.get("distance_select") not in DISTANCE_OPTIONS:
        st.session_state["distance_select"] = DISTANCE_OPTIONS[0]

    with st.container(key="sdt-card-step1"):
        render_html(step_html(1, "種目とタイム"))
        # 種目・タイム・日付は form 外に置き、入力に応じてプレビューを即時更新する
        distance = st.segmented_control(
            "目標距離",
            options=DISTANCE_OPTIONS,
            selection_mode="single",
            key="distance_select",
            label_visibility="collapsed",
        ) or DISTANCE_OPTIONS[0]
        dist_info = DISTANCE_CATEGORIES[distance]

        time_placeholder = dist_info["time_format"].split("（")[1].rstrip("）")
        col3, col4 = st.columns(2)
        with col3:
            current_best = st.text_input(
                "現在のベスト",
                placeholder=time_placeholder,
                key="current_best_input",
            )
        with col4:
            target_time = st.text_input(
                "目標タイム",
                placeholder=time_placeholder,
                key="target_time_input",
            )

        race_date = st.date_input(
            "目標レース日",
            value=jst_now() + timedelta(weeks=dist_info["default_weeks"]),
            min_value=jst_now() + timedelta(days=1),
        )

        # 計画生成時と同じ関数で週数・開始日を出す（自前で再計算しない）
        preview_weeks, preview_start = calculate_plan_weeks(race_date.strftime("%Y-%m-%d"), distance)
        render_html(preview_html(preview_weeks, preview_start, diff_text(current_best, target_time), today=jst_now()))

    with st.container(key="sdt-card-step2"):
        render_html(step_html(2, "あなたについて"))
        col1, col2 = st.columns(2)
        with col1:
            nickname = st.text_input("ニックネーム（任意）", placeholder="例：あきら", key="nickname_input")
            gender = st.selectbox("性別", ["男性", "女性", "その他"])
        with col2:
            age = st.number_input("年齢", min_value=10, max_value=100, value=30)
            training_days = st.selectbox("週練習日数", list(range(2, 8)), index=3)
        has_track = st.toggle("トラック（競技場）が使える")
        has_gym = st.toggle("ウェイトジムが使える")

    with st.container(key="sdt-card-step3"):
        render_html(step_html(3, "練習レース・要望", "任意"))
        practice_races = st.text_area(
            "練習レース・記録会",
            placeholder="例: 6/1 春季記録会（400m）\n6/15 招待記録会（800m）",
            height=100,
        )
        concerns = st.text_area(
            "要望・注意事項",
            placeholder="例1：左膝に違和感がある、朝練ができない\n例2：400m、800mにも取り組みたい",
            height=120,
        )

    submitted = st.button("次へ（フォーム診断）", type="primary", key="sdt_next", width="stretch")

    if submitted:
        errors = []
        if not current_best.strip():
            errors.append("現在のベストタイムを入力してください")
        if not target_time.strip():
            errors.append("目標タイムを入力してください")

        if errors:
            for e in errors:
                st.error(f"❌ {e}")
        else:
            st.session_state.user_data = {
                "distance": st.session_state.get("distance_select", distance),
                "nickname": nickname.strip() or DEFAULT_NICKNAME,
                "age": age,
                "gender": gender,
                "training_days": training_days,
                "current_best": current_best.strip(),
                "target_time": target_time.strip(),
                "race_date": race_date.strftime("%Y-%m-%d"),
                "has_track": has_track,
                "has_gym": has_gym,
                "concerns": concerns.strip(),
                "practice_races": practice_races.strip(),
            }
            st.session_state.step = 2
            st.rerun()

# =============================================
# STEP 2: フォーム診断（オプション）
# =============================================
elif st.session_state.step == 2:
    # 画面全体を1つのst.emptyに入れる。処理中は中身ごと置き換わり、入力欄が薄く残らない
    _slot = st.empty()
    if st.session_state.plan_job is not None:
        render_plan_running(_slot)
    elif st.session_state.diag_job is not None:
        render_diag_running(_slot)
    else:
        with _slot.container():
            render_step2()

# =============================================
# STEP 3: 結果（関数は上で定義）
# =============================================
elif st.session_state.step == 3:
    render_step3()


# =============================================
# フッター
# =============================================
render_html(footer_html(jst_now().year))
