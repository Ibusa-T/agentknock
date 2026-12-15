# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
agentknock._locale — Shared i18n Wake Nudge Catalog & Locale Resolution (R2: Wake, Not Command).

セキュリティ不変条件 (R2):
CONIN$ へ注入する文字列は必ず以下のローカル定数カタログ由来でなければならず、
外部メッセージ (msg_data) のいかなるフィールドからも文字列を導出してはならない。
"""
from __future__ import annotations

import os
from types import MappingProxyType
from typing import Final, Mapping, Optional

DEFAULT_LOCALE: Final[str] = "en"
ENV_CONINJECT_LOCALE: Final[str] = "CONINJECT_LOCALE"
ENV_CONINJECT_WAKE_LOCALE: Final[str] = "CONINJECT_WAKE_LOCALE"
ENV_CONINJECT_OUTPUT_LOCALE: Final[str] = "CONINJECT_OUTPUT_LOCALE"

SUPPORTED_LOCALES: Final[tuple[str, ...]] = (
    "en",
    "ja",
    "zh",
    "ko",
    "es",
    "fr",
    "de",
)

WAKE_BODY_CATALOG: Final[Mapping[str, str]] = MappingProxyType(
    {
        "en": "A new message arrived. Review your inbox and begin.",
        "ja": "受信メッセージを確認して作業に着手してください。",
        "zh": "收到新消息，请查看收件箱并开始处理。",
        "ko": "새 메시지가 도착했습니다. 수신함을 확인하고 작업을 시작하세요.",
        "es": "Llegó un nuevo mensaje. Revisa tu bandeja de entrada y comienza.",
        "fr": "Un nouveau message est arrivé. Consultez votre boîte de réception et commencez.",
        "de": "Eine neue Nachricht ist eingegangen. Prüfen Sie Ihren Posteingang und beginnen Sie.",
    }
)

OUTPUT_DIRECTIVE_CATALOG: Final[Mapping[str, str]] = MappingProxyType(
    {
        "en": "Respond in English.",
        "ja": "日本語で応答してください。",
        "zh": "请用中文回复。",
        "ko": "한국어로 응답해 주세요.",
        "es": "Responde en español.",
        "fr": "Répondez en français.",
        "de": "Antworten Sie auf Deutsch.",
    }
)

# 英語デフォルト。キー=locale。ナッジ本文自体をその言語で記述＋明示的出力言語指示を併記
# (language mirroring を味方につけつつ、明示指示で決定論的に出力言語を固定する)
WAKE_NUDGE_CATALOG: Final[Mapping[str, str]] = MappingProxyType(
    {
        loc: f"{WAKE_BODY_CATALOG[loc]} {OUTPUT_DIRECTIVE_CATALOG[loc]}"
        for loc in SUPPORTED_LOCALES
    }
)


def _normalize_supported_locale(candidate: Optional[str]) -> Optional[str]:
    """候補文字列を正規化し、SUPPORTED_LOCALES に含まれる場合のみそのキーを返す。"""
    if not isinstance(candidate, str):
        return None
    normalized = candidate.strip().lower()
    if normalized in WAKE_NUDGE_CATALOG:
        return normalized
    return None


def resolve_locale(
    locale: Optional[str] = None,
    *,
    env_var: str = ENV_CONINJECT_LOCALE,
) -> str:
    """
    ロケール解決純粋関数:
    優先順位: env CONINJECT_LOCALE -> ライブラリ引数 locale -> DEFAULT_LOCALE ('en')
    未指定・空文字の場合は次段へフォールスルーし、不正/未対応コードが指定された場合は
    即座に DEFAULT_LOCALE ('en') へ fail-closed する。
    """
    env_raw = os.environ.get(env_var)
    if env_raw is not None and env_raw.strip() != "":
        resolved_env = _normalize_supported_locale(env_raw)
        return resolved_env if resolved_env is not None else DEFAULT_LOCALE

    if locale is not None and (not isinstance(locale, str) or locale.strip() != ""):
        resolved_arg = _normalize_supported_locale(locale)
        return resolved_arg if resolved_arg is not None else DEFAULT_LOCALE

    return DEFAULT_LOCALE


def resolve_wake_locale(wake_locale: Optional[str] = None) -> str:
    """
    [軸A: R2境界内・ローカル専権]
    起床ナッジ本文のロケール (wake_locale) を解決する純粋関数。
    ※ R2不変条件: 送信者ペイロード (msg_data) は引数に取らず一切参照しない。
    優先順位: env CONINJECT_WAKE_LOCALE -> env CONINJECT_LOCALE -> 引数 wake_locale -> 'en'
    """
    env_wake = os.environ.get(ENV_CONINJECT_WAKE_LOCALE)
    if env_wake is not None and env_wake.strip() != "":
        resolved = _normalize_supported_locale(env_wake)
        return resolved if resolved is not None else DEFAULT_LOCALE

    return resolve_locale(wake_locale, env_var=ENV_CONINJECT_LOCALE)


def resolve_output_locale(
    output_locale: Optional[str] = None,
    *,
    fallback_locale: Optional[str] = None,
) -> str:
    """
    [軸B: 出力言語解決・ローカル主権]
    被注入側AIが応答すべき出力言語ロケール (output_locale) を解決する純粋関数。
    ※ agy.exe (surface_custom_json=No, honor_sender_locale=No) ではローカル設定のみを参照。
    優先順位: env CONINJECT_OUTPUT_LOCALE -> env CONINJECT_LOCALE -> 引数 output_locale
              -> fallback_locale (通常は解決済み wake_locale) -> 'en'
    """
    env_out = os.environ.get(ENV_CONINJECT_OUTPUT_LOCALE)
    if env_out is not None and env_out.strip() != "":
        resolved = _normalize_supported_locale(env_out)
        return resolved if resolved is not None else DEFAULT_LOCALE

    env_common = os.environ.get(ENV_CONINJECT_LOCALE)
    if env_common is not None and env_common.strip() != "":
        resolved = _normalize_supported_locale(env_common)
        return resolved if resolved is not None else DEFAULT_LOCALE

    if output_locale is not None and (
        not isinstance(output_locale, str) or output_locale.strip() != ""
    ):
        resolved = _normalize_supported_locale(output_locale)
        return resolved if resolved is not None else DEFAULT_LOCALE

    if fallback_locale is not None:
        resolved_fb = _normalize_supported_locale(fallback_locale)
        if resolved_fb is not None:
            return resolved_fb

    return DEFAULT_LOCALE


def resolve_wake_prompt(
    wake_locale: Optional[str] = None,
    output_locale: Optional[str] = None,
) -> str:
    """
    [R2保証境界]
    CONIN$ に注入する起床ナッジ定数文字列を決定論的に解決する純粋関数。
    戻り値は必ずローカル定数カタログ (WAKE_NUDGE_CATALOG 等) 由来の文字列となる。
    - wake_locale と output_locale が同一（既定）の場合は WAKE_NUDGE_CATALOG[locale] を返す。
    - 独立に異なるロケールが設定された場合は WAKE_BODY_CATALOG[wake_locale] と
      OUTPUT_DIRECTIVE_CATALOG[output_locale] の定数同士を結合して返す。
    """
    w_loc = resolve_wake_locale(wake_locale)
    o_loc = resolve_output_locale(output_locale, fallback_locale=w_loc)
    if w_loc == o_loc:
        return WAKE_NUDGE_CATALOG[w_loc]
    return f"{WAKE_BODY_CATALOG[w_loc]} {OUTPUT_DIRECTIVE_CATALOG[o_loc]}"
