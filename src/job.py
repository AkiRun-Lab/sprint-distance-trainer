"""
フォーム診断1回分・計画作成1回分の処理をバックグラウンドで実行する

画面の再実行や再接続で処理が中断・二重実行（＝二重課金）されないよう、画面から切り離す。
このモジュールと、ここから呼ぶ関数では streamlit（st.*）を呼ばないこと。
関数は「モジュール経由」で呼ぶ（テストで差し替えられるようにするため）。
"""
import threading
import time

from . import analyzer, planner, screener

UPLOAD, SCREEN, ANALYZE = range(3)
_UNEXPECTED = "予期しないエラーが発生しました。しばらく待ってから再試行してください。"


def diagnosis_error_message(err):
    if "429_RATE_LIMITED" in err:
        return "APIのレート制限に達しました。しばらく待ってから再試行してください。"
    if "503_SERVICE_UNAVAILABLE" in err:
        return "APIが一時的に利用できません。しばらく待ってから再試行してください。"
    if "TIMEOUT_EXCEEDED" in err:
        return "解析が5分を超えたため中断しました。動画を短くする・圧縮するなどして再試行してください。（診断回数は消費されていません）"
    return f"エラーが発生しました: {err}"


def plan_error_message(err):
    if "503_SERVICE_UNAVAILABLE" in err:
        return "サーバーが混雑しています。しばらく待ってから再試行してください。"
    if "429_RATE_LIMITED" in err:
        return "APIのリクエスト上限に達しました。しばらく待ってから再試行してください。"
    if "TIMEOUT_EXCEEDED" in err:
        return "計画生成が10分を超えたため中断しました。時間をおいて再試行してください。"
    return f"計画の生成に失敗しました: {err}"


class DiagnosisJob:
    """アップロード→診断できる動画かチェック→解析→動画削除"""

    def __init__(self, client, video_bytes, filename, context):
        self.client, self.video_bytes, self.filename, self.context = client, video_bytes, filename, context
        self.stage = UPLOAD
        self.progress = {"attempt": 1}
        self.started = time.monotonic()
        self.stage_started = self.started
        self.result = None            # 成功時の dict
        self.error = None             # 失敗時の表示文
        self.can_retry = False        # 同じ動画でもう一度試せる失敗か
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def wait(self, timeout):
        """終わったら True"""
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def _next(self, stage):
        self.stage, self.stage_started = stage, time.monotonic()

    def _run(self):
        video_file = None
        try:
            video_file = analyzer.upload_video(self.client, self.video_bytes, self.filename)
            self.video_bytes = None
            self._next(SCREEN)
            screened = screener.screen_video(self.client, video_file)
            if not screened["ok"]:
                raise ValueError(screened["reason"])
            self._next(ANALYZE)
            text = analyzer.analyze_form(self.client, video_file, self.context, self.progress)
            body, scores = analyzer.extract_scores_json(text)
            body, weakness = analyzer.extract_weakness_tag(body)
            result = {"text": body, "scores": scores, "weakness": weakness,
                      "used_fallback": bool(self.progress.get("fallback"))}
        except ValueError as e:
            self.error = str(e)
        except Exception as e:
            self.error, self.can_retry = diagnosis_error_message(str(e)), True
        else:
            self.result = result
        finally:
            self.video_bytes = None
            if video_file:
                analyzer.cleanup_video(self.client, video_file)


class PlanJob:
    """計画作成。直前の診断が代替モデルだった場合は代替モデルから始める"""

    def __init__(self, api_key, user_data, form_diagnosis, start_with_fallback=False):
        self.user_data, self.form_diagnosis = user_data, form_diagnosis
        self.total_weeks, start_date = planner.calculate_plan_weeks(user_data["race_date"], user_data["distance"])
        self.progress = {"fallback": start_with_fallback}
        self.started = time.monotonic()
        self.result = None            # 成功時の計画本文
        self.result_data = None       # 成功時の表示用JSON（dict）。無ければ None
        self.error = None
        self._results, self._errors, self._data = [], [], []
        self._thread = threading.Thread(
            target=planner.generate_plan,
            args=(api_key, user_data, form_diagnosis, self.total_weeks, start_date,
                  self._results, self._errors, self.progress, start_with_fallback, self._data),
            daemon=True,
        )

    def start(self):
        self._thread.start()
        return self

    def wait(self, timeout):
        """終わったら True。結果は result / error に入る"""
        self._thread.join(timeout)
        if self._thread.is_alive():
            return False
        if self._results:
            self.result = self._results[0]
            self.result_data = self._data[0] if self._data else None
        else:
            self.error = plan_error_message(self._errors[0] if self._errors else "UNKNOWN")
        return True

    @property
    def used_fallback(self):
        return bool(self.progress.get("fallback"))
