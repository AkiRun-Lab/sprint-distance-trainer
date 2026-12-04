"""
ヘッダー・入力画面・フッターのHTML部品と、入力プレビュー用の純粋関数。
HTMLは1行の文字列で返す（改行や字下げを入れるとMarkdownのコードブロックになる）
"""
import html
import unicodedata
from datetime import datetime, timedelta

from ..config import APP_VERSION

BLOG_URL = "https://akirun.net/"
GUIDE_URL = "https://akirun.net/sdt-howto/"
WEEKDAYS = "月火水木金土日"
MINUS = "−"


def _e(v):
    return html.escape(str(v), quote=True)


def parse_time_seconds(text):
    """タイム入力を秒に変換する。"12.5"（秒）・"2:10.5"（分:秒）に対応。解釈できなければ None"""
    if not isinstance(text, str):
        return None
    t = unicodedata.normalize("NFKC", text).strip()
    try:
        if ":" in t:
            m, s = t.split(":")
            if not m.isdigit():
                return None
            sec = float(s)
            if not 0 <= sec < 60 or not s.replace(".", "", 1).isdigit():
                return None
            total = int(m) * 60 + sec
        else:
            if not t.replace(".", "", 1).isdigit():
                return None
            total = float(t)
    except ValueError:
        return None
    return total if total > 0 else None


def diff_text(best_text, target_text):
    """縮めるタイム（ベスト－目標）の表示文字列。例「−5.5 秒」。解釈不能・縮まない場合は「—」"""
    best, target = parse_time_seconds(best_text), parse_time_seconds(target_text)
    if best is None or target is None or best <= target:
        return "—"
    return f"{MINUS}{best - target:.1f} 秒"


def format_start_date(start_date):
    """planner.calculate_plan_weeks の開始日（YYYY年MM月DD日）を (「12/7」, 「（月）」) にする"""
    d = datetime.strptime(start_date, "%Y年%m月%d日")
    return f"{d.month}/{d.day}", f"（{WEEKDAYS[d.weekday()]}）"


def title_html():
    return ('<div class="sdt-title"><div class="k">SPRINT &amp; DISTANCE TRAINER</div>'
            '<div class="h" role="heading" aria-level="1">短距離・中距離<wbr>トレーニング計画</div>'
            '<div class="s">100m〜1500mの練習メニューを、AIが週ごとに作成</div>'
            f'<div class="v">v{_e(APP_VERSION)}</div></div>')


def step_html(number, title, note=""):
    n = f'<span class="sdt-label">{_e(note)}</span>' if note else ""
    return f'<div class="sdt-step"><span class="n">{int(number)}</span><span class="t" role="heading" aria-level="2">{_e(title)}</span>{n}</div>'


def start_html(start_date, today=None):
    """開始日の表示。開始日が今週の月曜なら「今週（11/30〜）」、それ以外は「12/7（月）」"""
    md, wd = format_start_date(start_date)
    if today is not None:
        d = datetime.strptime(start_date, "%Y年%m月%d日").date()
        t = today.date() if isinstance(today, datetime) else today
        if d == t - timedelta(days=t.weekday()):
            return f'今週<small class="wk">（{_e(md)}〜）</small>'
    return f'{_e(md)}<small>{_e(wd)}</small>'


def preview_html(weeks, start_date, diff, today=None):
    """計画の長さ・開始日・縮めるタイムの3つ。start_date は calculate_plan_weeks の戻り値"""
    num, _, unit = str(diff).partition(" ")
    unit_html = f"<small> {_e(unit)}</small>" if unit else ""
    return ('<div class="sdt-pv">'
            f'<div><div class="sdt-label">計画の長さ</div><div class="num a1">{int(weeks)}<small> 週</small></div></div>'
            f'<div><div class="sdt-label">開始日</div><div class="num">{start_html(start_date, today)}</div></div>'
            f'<div><div class="sdt-label">縮めるタイム</div><div class="num">{_e(num)}{unit_html}</div></div></div>')


def footer_html(year):
    return ('<div class="sdt-foot"><div class="bt">'
            f'<a class="sdt-link on" href="{BLOG_URL}" target="_blank" rel="noopener noreferrer">AkiRun｜走りを科学でアップデート ›</a>'
            f'<a class="sdt-link" href="{GUIDE_URL}" target="_blank" rel="noopener noreferrer">使い方ガイド ›</a></div>'
            f'<div class="sdt-label">開発者：あきら ｜ SDT v{_e(APP_VERSION)} ｜ © {int(year)} AkiRun</div></div>')


# ---- STEP 2（フォーム診断）・診断中・計画作成中 ----

DIAG_PHASES = ("動画をアップロード", "診断できる動画かチェック", "フォームを解析")


def quota_html(diag_used, plan_used, is_admin, max_diag, max_plan):
    if is_admin:
        return '<div class="sdt-quota">管理者モード（回数制限なし）</div>'
    d, p = max(max_diag - diag_used, 0), max(max_plan - plan_used, 0)
    return (f'<div class="sdt-quota">今日の残り：診断 <b>{d}</b> 回 ／ 計画 <b>{p}</b> 回</div>')


def lowest_items(scores):
    """最もスコアが低い項目のラベル（同点は全て）。scores が無ければ空"""
    from ..config import SCORE_ITEMS
    if not scores:
        return []
    low = min(int(scores[k]) for k in SCORE_ITEMS)
    return [label for k, label in SCORE_ITEMS.items() if int(scores[k]) == low]


def scores_html(scores, note=True):
    """5項目スコアの横棒。最も低い項目は金色。scores が None なら完了表示のみ"""
    from ..config import SCORE_ITEMS
    head = '<span class="sdt-h2" role="heading" aria-level="2">フォーム診断</span>'
    if not scores:
        return f'<div class="sdt-head">{head}</div><div class="sdt-label">診断が完了しました。</div>'
    low = lowest_items(scores)
    chip = f'<span class="sdt-chip">計画に反映する弱点：{_e("・".join(low))}</span>' if low else ""
    bars = "".join(
        f'<div class="sdt-score{" low" if label in low else ""}"><span>{_e(label)}</span>'
        f'<div class="track"><i style="width:{int(scores[key]) * 10}%"></i></div><b>{int(scores[key])}</b></div>'
        for key, label in SCORE_ITEMS.items()
    )
    foot = '<div class="sdt-label">診断の全文は計画の画面で確認できます</div>' if note else ""
    return f'<div class="sdt-head">{head}{chip}</div>{bars}{foot}'


def _phase_rows(names, stage):
    rows = []
    for i, name in enumerate(names):
        if i < stage:
            mark, cls = "✓", "ok"
        else:
            mark, cls = i + 1, "on" if i == stage else ""
        rows.append(f'<div class="ph {cls}"><i>{mark}</i>{_e(name)}</div>')
    return "".join(rows)


def _clock(elapsed):
    m, s = divmod(int(elapsed), 60)
    return f"{m}:{s:02d}"


def diag_progress_html(stage, elapsed, ratio, message):
    return (f'<div class="sdt-card sdt-prog"><div class="sdt-head"><div class="sdt-h2" role="heading" aria-level="2">フォームを診断中</div>'
            f'<div class="clock">{_clock(elapsed)}</div></div>{_phase_rows(DIAG_PHASES, stage)}'
            f'<div class="track"><i style="width:{ratio * 100:.0f}%"></i></div><div class="msg">{_e(message)}</div>'
            '<div class="sdt-label">診断が終わるまで、この画面を開いたままにしてください。</div></div>')


def plan_progress_html(elapsed, ratio, weeks, with_form, message=""):
    """作成中の工程。入力の確認と診断結果の反映はプロンプトに渡し終えた状態で始まるため完了表示、
    メニュー作成だけが進行中、日付の割り当ては完了までは未了のまま（実態に合わせる）"""
    names = ["入力内容を確認"] + (["フォーム診断の結果を反映"] if with_form else []) + [f"{int(weeks)}週分のメニューを作成", "日付を割り当てて仕上げ"]
    stage = len(names) - 2
    msg = f'<div class="msg">{_e(message)}</div>' if message else ""
    return (f'<div class="sdt-card sdt-prog"><div class="sdt-head"><div class="sdt-h2" role="heading" aria-level="2">計画を作成中</div>'
            f'<div class="clock">{_clock(elapsed)}</div></div>{_phase_rows(names, stage)}'
            f'<div class="track"><i style="width:{ratio * 100:.0f}%"></i></div>{msg}'
            '<div class="sdt-label">作成には1〜2分かかります。この画面を開いたままにしてください。</div></div>')
