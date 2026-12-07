"""
結果画面（STEP 3）のHTML部品と、AIが返した計画JSON（plan_data）を週カード用に整える純粋関数。
HTMLは1行の文字列で返す（改行や字下げを入れるとMarkdownのコードブロックになる）。

日付は planner の既存の部品（_extract_weekday・_DAY_MAP）と開始日から求める。
_plan_json_to_markdown と同じ式で、AIが日付欄に何を書いても曜日だけを使う。
"""
import re
from datetime import datetime, timedelta

from ..config import SCORE_ITEMS, WEAKNESS_CTA_VARIANTS
from ..planner import _DAY_MAP, _extract_weekday
from .input_view import WEEKDAYS, _e, format_start_date

AFFILIATE_NOTE = "Amazonアソシエイトを利用しています"
_REST_WORDS = ("休養", "休み", "オフ", "完全休")
_BLANK = ("", "-", "ー", "—", "－", "なし")


def _text(v):
    return "" if v is None else str(v).strip()


def normalize_intensity(raw):
    """強度の表記揺れを 低／中／高 にそろえる。判定できなければ空文字。

    「高強度」「中〜高」「70-80%」「レースペース」等を扱う。複数が混ざる表記（低〜中・中〜高・低〜高）は
    ポイント練習の赤線を誤って付けないよう「中」に寄せる。パーセントは最大値で、90以上＝高、75以上＝中、それ未満＝低。
    """
    s = _text(raw)
    if not s:
        return ""
    has_h = any(w in s for w in ("高", "最大", "全力", "レースペース", "MAX", "max"))
    has_m = "中" in s
    has_l = any(w in s for w in ("低", "軽", "楽", "回復"))
    if has_h and not (has_m or has_l):
        return "高"
    if has_m or has_h:
        return "中"
    if has_l:
        return "低"
    nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", s)] if "%" in s or "％" in s else []
    if nums:
        top = max(nums)
        return "高" if top >= 90 else "中" if top >= 75 else "低"
    return ""


def _is_rest(menu):
    return any(w in menu for w in _REST_WORDS)


def _md(d):
    return f"{d.month}/{d.day}"


def parse_start(start_date):
    """calculate_plan_weeks の開始日（YYYY年MM月DD日）を datetime に。解釈できなければ None"""
    try:
        return datetime.strptime(start_date, "%Y年%m月%d日")
    except (TypeError, ValueError):
        return None


def build_weeks(plan_data, start_date):
    """plan_data（AIのJSON）を週カード用データにする。表示できる週がなければ空リスト。

    各週: {no, phase, range, summary, points, days:[{wd, date, menu, detail, level, rest, advice, is_rest, point}]}
    no は _plan_json_to_markdown と同じ規則（week を int 化、変換不能なら配列順）。
    """
    raw = plan_data.get("weekly_schedules") if isinstance(plan_data, dict) else None
    if not isinstance(raw, list):
        return []
    start_dt = parse_start(start_date)
    weeks = []
    for seq, week in enumerate(raw, start=1):
        if not isinstance(week, dict):
            continue
        try:
            no = int(week.get("week", ""))
        except (TypeError, ValueError):
            no = seq
        days = []
        raw_days = week.get("days")
        for d in raw_days if isinstance(raw_days, list) else []:
            if not isinstance(d, dict):
                continue
            date_raw = _text(d.get("date"))
            wd = _extract_weekday(date_raw)
            if start_dt and wd is not None:
                label = _md(start_dt + timedelta(weeks=no - 1, days=_DAY_MAP[wd]))
            else:
                label = date_raw
            menu = _text(d.get("menu"))
            rest_day = _is_rest(menu)
            level = "" if rest_day else normalize_intensity(d.get("intensity"))
            days.append({
                "wd": wd or "", "date": label, "menu": menu or "-", "detail": _text(d.get("detail")),
                "level": level, "rest": _text(d.get("rest")), "advice": _text(d.get("advice")),
                "is_rest": rest_day, "point": level == "高",
            })
        rng = ""
        if start_dt:
            first = start_dt + timedelta(weeks=no - 1)
            rng = f"{_md(first)}〜{_md(first + timedelta(days=6))}"
        weeks.append({"no": no, "phase": _text(week.get("phase")), "range": rng,
                      "summary": _text(week.get("weekly_summary")), "days": days,
                      "points": sum(1 for x in days if x["point"])})
    return weeks if any(w["days"] for w in weeks) else []


_PHASE_KEY_RE = re.compile(r"^\s*(phase\s*\d+|フェーズ\s*\d+|第\s*\d+\s*期)\s*[:：.．、]?\s*", re.IGNORECASE)


def _base_name(name):
    """括弧か「・」の前までの名前（「競技期（テーパリング中期）」「競技期・レース週」→「競技期」）"""
    short = _PHASE_KEY_RE.sub("", name or "", count=1).strip()
    return re.split(r"[（(・]", short, maxsplit=1)[0].strip() or short


def phase_key(name):
    """期のまとまりを判定するキー。AIは週ごとに名前を少し変えるので、
    先頭の番号（Phase 1／フェーズ1／第1期）か、なければ括弧の前の名前が同じなら同じ期とみなす
    （例：「競技期（レース特化）」「競技期（テーパリング中期）」→ 競技期）"""
    m = _PHASE_KEY_RE.match(name or "")
    return re.sub(r"\s+", "", m.group(1)).lower() if m else _base_name(name)


def phase_label(name):
    """表示用の名前（先頭の「Phase 1:」等を外す）"""
    short = _PHASE_KEY_RE.sub("", name or "", count=1).strip()
    return short or (name or "").strip()


def phase_bands(weeks):
    """連続する同じ期をまとめる。[(期の名前, 週数, 開始位置, 終了位置)]（位置は weeks の添字）。
    まとめた週で名前が違えば括弧の前の名前（例「競技期」）、同じならその名前"""
    bands = []
    for i, w in enumerate(weeks):
        key = phase_key(w["phase"])
        if bands and bands[-1][4] == key:
            bands[-1][1] += 1
            bands[-1][3] = i
            bands[-1][5].add(phase_label(w["phase"]))
        else:
            bands.append([phase_label(w["phase"]), 1, i, i, key, {phase_label(w["phase"])}])
    out = []
    for name, n, lo, hi, _, names in bands:
        if len(names) > 1:
            name = _base_name(name)
        out.append((name, n, lo, hi))
    return out


def _week_span(weeks, lo, hi):
    a, b = weeks[lo]["no"], weeks[hi]["no"]
    return f"第{a}週" if a == b else f"第{a}〜{b}週"


def current_week_index(weeks, start_date, today):
    """今日を含む週の添字（0始まり）。計画期間の前・後は None"""
    start_dt = parse_start(start_date)
    if start_dt is None or not weeks:
        return None
    t = today.date() if isinstance(today, datetime) else today
    days = (t - start_dt.date()).days
    if days < 0 or days // 7 >= len(weeks):
        return None
    return days // 7


def _race_label(race_date):
    try:
        d = datetime.strptime(race_date, "%Y-%m-%d")
        return f"{_md(d)}（{WEEKDAYS[d.weekday()]}）"
    except (TypeError, ValueError):
        return _text(race_date)


def hero_html(user_data, weeks, total_weeks, start_date, now_idx, sel_idx=None):
    """ヒーロー：種目・期間・現在→目標・期分けの帯・「いまは第N週」"""
    md, wd = format_start_date(start_date)
    chip = f"{int(total_weeks)}週 ｜ {md}{wd} 〜 {_race_label(user_data.get('race_date'))}"
    head = (f'<div class="sdt-head"><span class="sdt-h2" role="heading" aria-level="2">{_e(user_data.get("distance", ""))} 計画</span>'
            f'<span class="sdt-chip plain">{_e(chip)}</span></div>')
    times = ('<div class="sdt-tt"><div><div class="sdt-label">現在</div>'
             f'<div class="sdt-num">{_e(user_data.get("current_best", ""))}</div></div><div class="sdt-ar">→</div>'
             f'<div><div class="sdt-label">目標</div><div class="sdt-num big">{_e(user_data.get("target_time", ""))}</div></div></div>')
    phases = ""
    if weeks:
        # 強調は「選んでいる週」に連動（未指定ならいまの週、期間外なら第1週）
        cur = sel_idx if sel_idx is not None else (now_idx if now_idx is not None else 0)
        bands = phase_bands(weeks)
        on = lambda lo, hi: cur is not None and lo <= cur <= hi
        # 帯は色だけ（文字を入れると細い期で縦長に崩れる）。名前は下の一覧に出す
        bar = "".join(f'<i class="{"on" if on(lo, hi) else ""}" style="flex:{n}"></i>' for name, n, lo, hi in bands)
        mark = f'<b class="mk" style="left:{(cur + 0.5) / len(weeks) * 100:.2f}%"></b>' 
        rows = "".join(
            f'<div class="r{" on" if on(lo, hi) else ""}"><span class="w">{_week_span(weeks, lo, hi)}</span>'
            f'<span class="n">{_e(name or "—")}</span></div>'
            for name, n, lo, hi in bands)
        w = weeks[cur]
        label = f"第{w['no']}週" + (f"・{phase_label(w['phase'])}" if w["phase"] else "")
        if now_idx is not None and now_idx == cur:
            now = f'<div class="sdt-label">いまは <b class="a">{_e(label)}</b></div>'
        else:
            tail = f'<span class="sdt-label" style="white-space:nowrap"> ／ いまは第{weeks[now_idx]["no"]}週</span>' if now_idx is not None else ""
            now = f'<div class="sdt-label">表示中 <b class="a">{_e(label)}</b>{tail}</div>'
        phases = f'<div class="sdt-phs"><div class="sdt-label">期分け</div><div class="sdt-pb">{bar}{mark}</div><div class="sdt-pl">{rows}</div>{now}</div>'
    return f'{head}<div class="sdt-hero">{times}{phases}</div>'


def week_head_html(week):
    title = f"第{week['no']}週" + (f"　{week['phase']}" if week["phase"] else "")
    meta = " ｜ ".join(x for x in (week["range"], f"ポイント練習 {week['points']}回") if x)
    return (f'<div class="sdt-head wk"><span class="t" role="heading" aria-level="3">{_e(title)}</span>'
            f'<span class="sdt-label">{_e(meta)}</span></div>')


def _small(label, value):
    return "" if value in _BLANK else f'<div class="sm"><span>{_e(label)}</span>{_e(value)}</div>'


def day_html(d):
    cls = " ".join(x for x, on in (("rest", d["is_rest"]), ("pt", d["point"])) if on)
    date = f"<span>{_e(d['date'])}</span>" if d["date"] else ""
    detail = f'<div class="sdt-label">{_e(d["detail"])}</div>' if d["detail"] else ""
    lv = f'<span class="sdt-lv {_LV[d["level"]]}">{_e(d["level"])}</span>' if d["level"] else ""
    return (f'<div class="sdt-dy {cls}"><div class="dd"><b>{_e(d["wd"] or "—")}</b>{date}</div>'
            f'<div class="dm"><b>{_e(d["menu"])}</b>{detail}{_small("休憩", d["rest"])}{_small("ポイント", d["advice"])}</div>{lv}</div>')


_LV = {"低": "lo", "中": "mid", "高": "hi"}


def week_body_html(week):
    summary = f'<div class="sdt-label wsum">{_e(week["summary"])}</div>' if week["summary"] else ""
    return "".join(day_html(d) for d in week["days"]) + summary


def races_html(practice_races):
    """練習レース・記録会（入力があるときだけ）。既存Markdownでは「練習レース・記録会：入力文」の1項目"""
    text = _text(practice_races)
    if not text:
        return ""
    body = "<br>".join(_e(line) for line in text.splitlines() if line.strip())
    return (f'<div class="sdt-head"><span class="sdt-h2" role="heading" aria-level="2">練習レース・記録会</span></div>'
            f'<div class="sdt-races">{body}</div>')


def cta_html(weakness):
    """弱点カテゴリに合わせたAmazonリストへのCTA（未知のカテゴリは general）"""
    v = WEAKNESS_CTA_VARIANTS.get(weakness, WEAKNESS_CTA_VARIANTS["general"])
    return (f'<div class="sdt-card sdt-cta"><div class="sdt-h2" role="heading" aria-level="2">{_e(v["title"])}</div>'
            f'<div class="sdt-sub">{_e(v["sub"])}</div>'
            f'<a class="sdt-btn gold" href="{_e(v["url"])}" target="_blank" rel="noopener noreferrer sponsored">おすすめリストを見る（Amazon）›</a>'
            f'<div class="sdt-label">{AFFILIATE_NOTE}</div></div>')


def supplement_blocks(plan_data):
    """ねらい・各期の内容・注意事項・コーチより（週メニュー以外の本文）。(見出し, 本文)の一覧。本文の改行はMarkdownの改行に変換"""
    if not isinstance(plan_data, dict):
        return []
    out = []
    for key, title in (("introduction", "この計画のねらい"), ("phase_overview", "各期の内容")):
        v = _text(plan_data.get(key))
        if v:
            out.append((title, v.replace("\n", "  \n")))
    pre = plan_data.get("precautions")
    if isinstance(pre, list) and any(_text(p) for p in pre):
        out.append(("注意事項", "\n".join(f"- {_text(p)}" for p in pre if _text(p))))
    v = _text(plan_data.get("coach_message"))
    if v:
        out.append(("コーチより", v.replace("\n", "  \n")))
    return out


def build_download(plan_md, plan_fallback_note, used_plan_fallback, form_diagnosis, form_scores,
                   form_fallback_note, form_used_fallback):
    """ダウンロード用Markdown。従来（STEP3の直書き）と同じ内容"""
    content = plan_md
    if used_plan_fallback:
        content = f"> {plan_fallback_note}\n\n" + content
    if form_diagnosis:
        scores_section = ""
        if form_scores:
            overall = sum(form_scores.values()) / len(form_scores)
            rows = "\n".join(f"| {label} | {form_scores[key]} |" for key, label in SCORE_ITEMS.items())
            scores_section = (
                f"\n## 診断スコア\n\n"
                f"| 項目 | スコア |\n"
                f"|---|---|\n"
                f"{rows}\n"
                f"| **総合スコア** | **{overall:.1f}** |\n\n---\n"
            )
        fallback_line = f"\n> {form_fallback_note}\n" if form_used_fallback else ""
        content += "\n\n---\n\n## フォーム診断結果\n" + fallback_line + scores_section + "\n" + form_diagnosis
    return content
