"""
SDT - トレーニング計画生成クライアント
Gemini API を使ってJSONトレーニング計画を生成し、Markdownに変換する。
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

from google import genai
from google.genai import types

from .config import (
    GEMINI_PLANNER_MODEL,
    GEMINI_ANALYZER_FALLBACK_MODEL,
    PLANNER_THINKING_LEVEL,
    DISTANCE_CATEGORIES,
    PLAN_TIMEOUT_SEC,
    PLAN_FALLBACK_MAX_ATTEMPTS,
    get_planner_max_tokens,
    jst_now,
)
from .prompts.plan_prompts import PLANNER_SYSTEM_INSTRUCTION, build_plan_prompt

MAX_RETRIES = 2
RETRY_BASE_DELAY = 2


def _finish_reason(response) -> str:
    """レスポンスから finish_reason 名を取り出す（取得できなければ空文字）"""
    try:
        return response.candidates[0].finish_reason.name
    except Exception:
        return ""


def calculate_plan_weeks(race_date_str: str, distance: str) -> tuple[int, str]:
    """レース日から計画週数と開始日を計算する（AMC方式）

    最短週数（min_weeks）だけを下限として固定し、レースまで十分な期間があれば
    「作成週の月曜日」から計画を始める。レースが最短週数より近い場合のみ、
    最短週数を確保するため過去（作成週より前）に遡って開始する。
    上限（default_weeks）による切り捨ては行わない。

    Returns:
        (total_weeks, start_date_str)
    """
    race_dt = datetime.strptime(race_date_str, "%Y-%m-%d")
    # 時刻を0:00に正規化する。時刻が残ると月曜同士の差が「k*7日 - 時刻」になり
    # timedelta.days の切り捨てで週数が1週不足（レース週が計画から落ちる）する
    today = jst_now().replace(hour=0, minute=0, second=0, microsecond=0)
    min_weeks = DISTANCE_CATEGORIES[distance]["min_weeks"]

    # 月曜日基準で計算（曜日による端数をなくす）
    race_week_monday = race_dt - timedelta(days=race_dt.weekday())
    today_monday = today - timedelta(days=today.weekday())

    # 作成週〜レース週を含む inclusive な週数
    span = max(0, (race_week_monday - today_monday).days // 7) + 1

    if span >= min_weeks:
        # 十分な期間がある → 作成週の月曜日から開始
        total_weeks = span
        start_dt = today_monday
    else:
        # レースが最短週数より近い → 最短週数を確保するため過去に遡る
        total_weeks = min_weeks
        start_dt = race_week_monday - timedelta(weeks=min_weeks - 1)

    return total_weeks, start_dt.strftime("%Y年%m月%d日")


def _repair_json(json_str: str) -> str:
    """Geminiが返す不正なJSONを修復する（AMCのロジックを踏襲）"""
    repaired = re.sub(
        r'("date"\s*:\s*"[^"]*")\s*,\s*"([^"]*?)"\s*,\s*"detail"',
        r'\1, "menu": "\2", "detail"',
        json_str,
    )
    return repaired


def _parse_plan_json(raw: str) -> dict:
    """APIレスポンスからJSONを抽出してパースする"""
    text = raw.strip()

    # コードブロック除去
    if "```json" in text:
        text = text.split("```json")[1].split("```")[0].strip()
    elif "```" in text:
        text = text.split("```")[1].split("```")[0].strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        repaired = _repair_json(text)
        return json.loads(repaired)


_DAY_MAP = {"月": 0, "火": 1, "水": 2, "木": 3, "金": 4, "土": 5, "日": 6}

_WEEKDAY_PAREN_RE = re.compile(r"[(（]([月火水木金土日])[)）]")


def _extract_weekday(date_field: str) -> Optional[str]:
    """AIが返すdate文字列から曜日文字（月〜日）を取り出す。

    AIはスキーマ（"date": "月"）を無視して "2026-06-15(月)" や "6/15(月)" の
    ような完全日付を返すことがある。日付計算はコード側の start_dt を正とするため、
    文字列に含まれる曜日文字だけを抽出して返す（見つからなければ None）。
    「6月15日(水)」のような和式日付では月の漢字「月」を曜日と誤認しないよう、
    括弧内の曜日を優先し、なければ末尾から走査する。
    """
    m = _WEEKDAY_PAREN_RE.search(date_field)
    if m:
        return m.group(1)
    for ch in reversed(date_field):
        if ch in _DAY_MAP:
            return ch
    return None


def _plan_json_to_markdown(plan_data: dict, start_date: str = "", practice_races: str = "") -> str:
    """JSONトレーニング計画をMarkdown文字列に変換する"""
    lines = []

    start_dt = None
    if start_date:
        try:
            clean = start_date.replace("年", "-").replace("月", "-").replace("日", "")
            start_dt = datetime.strptime(clean, "%Y-%m-%d")
        except ValueError:
            pass

    intro = plan_data.get("introduction", "")
    if intro:
        lines.append(intro)
        lines.append("")

    basic = plan_data.get("basic_info", {})
    if basic:
        lines.append("## 基本情報")
        if basic.get("nickname"):
            lines.append(f"- 選手名：{basic['nickname']}")
        if basic.get("age"):
            lines.append(f"- 年齢：{basic['age']}歳")
        if basic.get("gender"):
            lines.append(f"- 性別：{basic['gender']}")
        lines.append(f"- 目標距離：{basic.get('target_event', '')}")
        lines.append(f"- 現在のベスト：{basic.get('current_best', '')}")
        lines.append(f"- 目標タイム：{basic.get('target_time', '')}")
        if basic.get("race_date"):
            lines.append(f"- 目標レース日：{basic['race_date']}")
        lines.append(f"- 計画期間：{basic.get('total_weeks', '')}週間")
        if basic.get("training_days"):
            lines.append(f"- 週練習日数：{basic['training_days']}日")
        if basic.get("has_track"):
            lines.append(f"- トラック：{basic['has_track']}")
        if basic.get("has_gym"):
            lines.append(f"- ウェイトジム：{basic['has_gym']}")
        if basic.get("concerns"):
            lines.append(f"- 要望・注意事項：{basic['concerns']}")
        if basic.get("form_focus"):
            lines.append(f"- フォーム改善テーマ：{basic['form_focus']}")
        if practice_races:
            lines.append(f"- 練習レース・記録会：{practice_races}")
        lines.append("")

    phase_overview = plan_data.get("phase_overview", "")
    if phase_overview:
        lines.append("## フェーズ構成")
        lines.append(phase_overview)
        lines.append("")

    weekly_schedules = plan_data.get("weekly_schedules", [])
    for seq, week_data in enumerate(weekly_schedules, start=1):
        week_num = week_data.get("week", "")
        phase = week_data.get("phase", "")
        # AIが week を文字列（"1"）や欠落で返しても日付計算が壊れないようint化。
        # 変換不能なら配列順（1始まり）で代替する
        try:
            week_num_int = int(week_num)
        except (TypeError, ValueError):
            week_num_int = seq
        lines.append(f"## 第{week_num_int}週　{phase}")

        days = week_data.get("days", [])
        if days:
            lines.append("| 曜日 | 練習内容 | 詳細 | 強度 | 休憩 | ポイント |")
            lines.append("|------|---------|------|------|------|---------|")
            for day in days:
                day_raw = day.get("date", "")
                # AIがdate欄に何を入れても曜日文字を抽出し、start_dt から日付を再計算する。
                # これによりAIが計画の開始日をずらせなくなる（日付の正はコード側）。
                weekday = _extract_weekday(day_raw)
                if start_dt and weekday is not None:
                    target_dt = start_dt + timedelta(weeks=(week_num_int - 1), days=_DAY_MAP[weekday])
                    date_label = f"{target_dt.month}/{target_dt.day}({weekday})"
                else:
                    date_label = day_raw
                menu = day.get("menu", "")
                detail = day.get("detail", "")
                intensity = day.get("intensity", "")
                rest = day.get("rest", "")
                advice = day.get("advice", "")
                lines.append(f"| {date_label} | {menu} | {detail} | {intensity} | {rest} | {advice} |")

        summary = week_data.get("weekly_summary", "")
        if summary:
            lines.append(f"\n{summary}")
        lines.append("")

    precautions = plan_data.get("precautions", [])
    if precautions:
        lines.append("## 注意事項")
        for p in precautions:
            lines.append(f"- {p}")
        lines.append("")

    coach_message = plan_data.get("coach_message", "")
    if coach_message:
        lines.append("## コーチより")
        lines.append(coach_message)

    return "\n".join(lines)


def _attempt_generate_plan(
    client,
    model: str,
    prompt: str,
    total_weeks: int,
    start_date: str,
    practice_races: str,
    max_attempts: int,
    progress_state: Optional[dict],
    data_container: Optional[list] = None,
) -> tuple[Optional[str], Optional[str]]:
    """指定モデルで最大 max_attempts 回まで計画生成を試行する（内部ヘルパー）。

    プライマリ・フォールバックの両方から呼ばれる共通ループ。空レスポンスガード・
    MAX_TOKENS即断念・JSONパースの既存ロジックはどちらの呼び出しでも同一に適用される。

    Args:
        max_attempts:   このモデルでの最大試行回数
        progress_state: 呼び出し側と共有する進捗辞書（Noneも可）。リトライ時は触らない
                        （フォールバック切替の "fallback" フラグは呼び出し元 generate_plan が設定する）

    Returns:
        (markdown, None) 成功時
        (None, last_error) 失敗時（全試行を使い切った、またはMAX_TOKENS/タイムアウトで即断念した場合）
    """
    last_error = None
    for attempt in range(max_attempts):
        try:
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=PLANNER_SYSTEM_INSTRUCTION,
                    max_output_tokens=get_planner_max_tokens(total_weeks),
                    response_mime_type="application/json",
                    thinking_config=types.ThinkingConfig(
                        thinking_level=PLANNER_THINKING_LEVEL,
                    ),
                    http_options=types.HttpOptions(timeout=PLAN_TIMEOUT_SEC * 1000),
                ),
            )
            # 空レスポンスガード：本文NoneをパースするとAttributeErrorの生エラーが表示される
            text = response.text
            if not text or not text.strip():
                fr = _finish_reason(response)
                detail = f"（finish_reason: {fr}）" if fr else ""
                raise ValueError(f"EMPTY_RESPONSE: AIが計画テキストを返しませんでした{detail}")

            try:
                plan_data = _parse_plan_json(text)
            except json.JSONDecodeError:
                # 出力トークン切れによるJSON途中切れは、同条件で再試行しても同じ場所で
                # 切れるため、リトライせず即エラーにする（課金3倍を防ぐ）
                if _finish_reason(response) == "MAX_TOKENS":
                    raise ValueError("MAX_TOKENS: 計画が長すぎて出力が途中で切れました")
                raise
            markdown = _plan_json_to_markdown(plan_data, start_date, practice_races)
            # 表示用にAIが返したJSONをそのまま渡す（日付計算・Markdown変換には影響しない）
            if data_container is not None:
                data_container.append(plan_data)
            return markdown, None

        except Exception as e:
            err = str(e)
            last_error = err
            if "503" in err or "Service Unavailable" in err:
                last_error = "503_SERVICE_UNAVAILABLE"
            elif "429" in err or "Resource Exhausted" in err:
                last_error = "429_RATE_LIMITED"
            elif err.startswith("MAX_TOKENS"):
                # トークン切れは再試行しても改善しないため即断念
                break
            elif "timeout" in err.lower() or "timed out" in err.lower() or "deadline" in err.lower():
                # 10分待った後の自動再試行で更に10分待たせないよう、リトライせず即断念する
                last_error = "TIMEOUT_EXCEEDED"
                break

            if attempt < max_attempts - 1:
                time.sleep(RETRY_BASE_DELAY * (2 ** attempt))

    return None, last_error


def generate_plan(
    api_key: str,
    user_data: dict,
    form_diagnosis: Optional[str],
    total_weeks: int,
    start_date: str,
    result_container: list,
    error_container: list,
    progress_state: Optional[dict] = None,
    start_with_fallback: bool = False,
    data_container: Optional[list] = None,
) -> None:
    """トレーニング計画を生成してresult_containerに格納する（スレッド実行用）

    プライマリ（GEMINI_PLANNER_MODEL・MAX_RETRIES回まで指数バックオフ）が503で
    尽きた場合のみ、GEMINI_ANALYZER_FALLBACK_MODEL（Gemini 3系）に自動で切り替え、
    PLAN_FALLBACK_MAX_ATTEMPTS回まで試行する（progress_stateに"fallback": Trueをセット）。
    429・MAX_TOKENS・EMPTY_RESPONSE・JSON失敗・タイムアウトで尽きた場合はフォールバックしない。

    start_with_fallback=True の場合は試行順を逆転し、代替モデルから
    MAX_RETRIES+1回試行、それでも503が続く場合のみプライマリへ
    PLAN_FALLBACK_MAX_ATTEMPTS回まで切り替える。直前のフォーム診断で
    プライマリの503混雑が判明済みのケース向け（無駄なプライマリ3回リトライを避ける）。
    どちらの順序でも、実際に成功したモデルに応じてprogress_state["fallback"]が
    正しくセットされるため、呼び出し側の「代替モデルで生成しました」表示ロジックは
    そのまま使える。モデルはこの関数呼び出し単位で選ばれるため、次回の計画生成は
    呼び出し側が渡すstart_with_fallbackの値次第（既定はプライマリから）。
    ワーカースレッドから呼ばれるため、この関数内で streamlit（st.*）を呼ばないこと。

    Args:
        result_container: 成功時に [markdown_text] を格納するリスト
        error_container:  失敗時に [error_message] を格納するリスト
        progress_state:   呼び出し側と共有する進捗辞書。各ステージ開始時に
                          "fallback"（代替モデルで試行中か）をセットする。不要ならNone
        start_with_fallback: Trueなら代替モデルから開始し、503で尽きたらプライマリへ切り替える
        data_container:   指定時、JSONを解析できて成功したときだけ [plan_data(dict)] を格納する
                          （画面表示用。result_container への Markdown 追加は従来どおり）
    """
    client = genai.Client(api_key=api_key)
    prompt = build_plan_prompt(user_data, form_diagnosis, total_weeks, start_date)
    practice_races = user_data.get("practice_races", "")

    stages = [
        (GEMINI_PLANNER_MODEL, MAX_RETRIES + 1),
        (GEMINI_ANALYZER_FALLBACK_MODEL, PLAN_FALLBACK_MAX_ATTEMPTS),
    ]
    if start_with_fallback:
        # 直前のフォーム診断でプライマリの503混雑が判明済みのため、代替モデルから開始する。
        # 先頭に来た代替モデルには主試行回数（MAX_RETRIES+1）を、
        # 後段に回ったプライマリにはフォールバック試行回数（PLAN_FALLBACK_MAX_ATTEMPTS）を割り当てる。
        stages = [
            (GEMINI_ANALYZER_FALLBACK_MODEL, MAX_RETRIES + 1),
            (GEMINI_PLANNER_MODEL, PLAN_FALLBACK_MAX_ATTEMPTS),
        ]

    last_error = None
    for model, max_attempts in stages:
        if progress_state is not None:
            progress_state["fallback"] = (model == GEMINI_ANALYZER_FALLBACK_MODEL)
        markdown, last_error = _attempt_generate_plan(
            client, model, prompt, total_weeks, start_date, practice_races,
            max_attempts, progress_state, data_container,
        )
        if markdown is not None:
            result_container.append(markdown)
            return
        if last_error != "503_SERVICE_UNAVAILABLE":
            break

    error_container.append(last_error or "UNKNOWN_ERROR")
