"""
SDT - UIコンポーネント
"""
import os
import streamlit as st


def load_css() -> None:
    css_path = os.path.join(os.path.dirname(__file__), "styles.css")
    if os.path.exists(css_path):
        with open(css_path, "r", encoding="utf-8") as f:
            st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)


def render_html(markup: str) -> None:
    """1行のHTMLを描画する（改行や字下げを入れるとMarkdownのコードブロックになる）"""
    st.markdown(markup, unsafe_allow_html=True)


def render_result(result_text: str) -> None:
    """計画の全文をMarkdownで表示する（plan_data が無いときのフォールバック）"""
    st.markdown("---")
    st.subheader("トレーニング計画")
    st.markdown(result_text)
