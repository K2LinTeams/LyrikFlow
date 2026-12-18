"""OpenAI-compatible helpers for optional lyric assistance."""
from __future__ import annotations

import json
import re
import time
from typing import Optional

import requests

from core import settings
from core.providers.base import SearchSongItem


TRANSLATION_STYLE_PRESETS: dict[str, tuple[str, str]] = {
    "balanced": ("自然均衡", "翻译自然流畅、忠实原意，兼顾歌词节奏与简练表达，不生硬直译也不随意发挥。"),
    "poetic": ("诗意优美", "富有诗意与古典/文学韵味，意象连贯、凝练雅致；善用四字/五字/六字/七字对称短句并自然押韵，避免直白散文腔与生僻字堆砌。"),
    "literal": ("忠实直译", "尽量忠实贴近原文语义与句式结构，不做过度意译或主观拔高。"),
    "anime": ("动画风格", "贴合日系动画/二次元曲风，表达鲜活自然、富有画面感与情绪张力，同时保持原意。"),
    "custom": ("自定义", "严格遵循用户自定义的翻译风格与额外要求。"),
}


def get_effective_style_instruction(preset: str, custom_text: str) -> str:
    key = str(preset or "balanced").strip()
    description = TRANSLATION_STYLE_PRESETS.get(key, TRANSLATION_STYLE_PRESETS["balanced"])[1]
    custom = str(custom_text or "").strip()
    return f"{description}\n额外要求: {custom}" if custom else description


def _normalize_chat_url(base_url: str) -> str:
    url = str(base_url or "").strip().rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    return url


def _extract_json_object(text: str) -> Optional[dict]:
    cleaned = re.sub(r"<think\b[^>]*>.*?</think\s*>", "", str(text or ""), flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"```\s*(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("```", "").strip()
    try:
        value = json.loads(cleaned)
        if isinstance(value, dict):
            return value
    except (ValueError, TypeError):
        pass
    decoder = json.JSONDecoder()
    for pos, char in enumerate(cleaned):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(cleaned[pos:])
            if isinstance(value, dict):
                return value
        except (ValueError, TypeError):
            continue
    return None


def _log(msg: str) -> None:
    print(f"[ai_assistant] {msg}", flush=True)


def chat_completion(
    messages: list[dict[str, str]],
    *,
    base_url: str,
    api_key: str,
    model: str,
    timeout_sec: int = 8,
    max_tokens: Optional[int] = None,
    temperature: float = 0.0,
    purpose: str = "chat",
) -> str:
    url = _normalize_chat_url(base_url)
    effective_timeout = max(1, int(timeout_sec))
    prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
    headers = {"Content-Type": "application/json"}
    key = str(api_key or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    payload: dict[str, object] = {
        "model": str(model),
        "messages": messages,
        "temperature": float(temperature),
    }
    if max_tokens is not None:
        payload["max_tokens"] = int(max_tokens)

    _log(
        f"POST {url} | purpose={purpose} | model={model} | timeout={effective_timeout}s "
        f"| max_tokens={max_tokens} | prompt_chars={prompt_chars}"
    )
    started = time.monotonic()
    try:
        response = requests.post(
            url,
            headers=headers,
            json=payload,
            timeout=effective_timeout,
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        response.raise_for_status()
        data = response.json()
        choice = data["choices"][0]
        finish_reason = choice.get("finish_reason")
        usage = data.get("usage") if isinstance(data, dict) else None
        usage_str = ""
        if isinstance(usage, dict):
            pt = usage.get("prompt_tokens")
            ct = usage.get("completion_tokens")
            if pt is not None or ct is not None:
                usage_str = f" | usage=({pt}->{ct})"
        _log(
            f"HTTP {getattr(response, 'status_code', 200)} | purpose={purpose} "
            f"| elapsed={elapsed_ms}ms | finish_reason={finish_reason}{usage_str}"
        )
        content = choice["message"].get("content")
        if not isinstance(content, str) or not content.strip():
            _log(f"INVALID RESPONSE | purpose={purpose} | finish_reason={finish_reason} | raw_preview={str(data)[:300]}")
            if finish_reason == "length":
                raise RuntimeError("模型输出被截断（max_tokens 不足）")
            raise RuntimeError("模型响应内容为空")
        return content.strip()
    except requests.Timeout:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        _log(f"TIMEOUT after {elapsed_ms}ms | purpose={purpose} | url={url}")
        raise RuntimeError("请求超时") from None
    except requests.RequestException as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
        body_preview = ""
        if resp is not None:
            try:
                body_preview = str(getattr(resp, "text", "") or "")[:300].replace("\n", " ")
            except Exception:
                body_preview = ""
        _log(f"HTTP ERROR status={status} | purpose={purpose} | elapsed={elapsed_ms}ms | body={body_preview}")
        raise RuntimeError(f"请求失败 (HTTP {status})" if status else "请求失败") from None
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        _log(f"INVALID RESPONSE FORMAT | purpose={purpose} | err={exc}")
        raise RuntimeError("模型响应格式无效") from None


def test_connection(base_url: str, api_key: str, model: str, timeout_sec: int = 8) -> tuple[bool, str]:
    started = time.monotonic()
    try:
        chat_completion(
            [{"role": "user", "content": "Reply OK"}],
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_sec=timeout_sec,
            max_tokens=None,
            temperature=0.0,
            purpose="test_connection",
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return True, f"连接成功 ({elapsed_ms}ms)"
    except Exception as exc:
        return False, str(exc) or "连接失败"


def _ai_settings() -> tuple[str, str, str, int]:
    return settings.get_ai_base_url(), settings.get_ai_api_key(), settings.get_ai_model(), settings.get_ai_timeout_sec()


def _format_candidate_entry(index: int, item: SearchSongItem) -> str:
    duration = f"{max(0, int(item.duration_ms)) // 1000}s" if item.duration_ms else "unknown"
    return f"[{index}] {item.title} | {item.artist} | {item.album} | {item.sub_name} | {duration}"


def choose_best_version(
    title: str,
    artist: str,
    candidates: list[SearchSongItem],
    *,
    provider: str = "",
) -> Optional[SearchSongItem]:
    try:
        if len(candidates) <= 1 or not settings.is_ai_ready():
            return None
    except Exception:
        return None
    try:
        selected = candidates[:8]
        entries = [_format_candidate_entry(i, item) for i, item in enumerate(selected)]
        prompt = (
            f"Requested song: {title} | {artist}\nProvider: {provider}\nCandidates:\n" + "\n".join(entries)
            + '\nChoose the candidate that best matches the requested recording. Reply only with JSON: '
            '{"index": <int>} or {"index": -1}.'
        )
        base_url, api_key, model, timeout = _ai_settings()
        answer = chat_completion(
            [{"role": "user", "content": prompt}], base_url=base_url, api_key=api_key,
            model=model, timeout_sec=timeout, max_tokens=None,
            purpose=f"match_version:{provider or 'unknown'}",
        )
        result = _extract_json_object(answer)
        index = result.get("index") if result else None
        if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(selected):
            picked = selected[index]
            _log(f"choose_best_version | provider={provider} | picked=[{index}] {picked.title} - {picked.artist}")
            return picked
        _log(f"choose_best_version | provider={provider} | no match index={index} | raw={answer[:200]}")
    except Exception as exc:
        _log(f"choose_best_version 异常: {exc}")
    return None


def choose_best_versions_batch(
    title: str,
    artist: str,
    candidates_by_provider: dict[str, list[SearchSongItem]],
) -> dict[str, SearchSongItem]:
    try:
        if not settings.is_ai_ready():
            return {}
        scoped = {
            str(prov): items[:6]
            for prov, items in candidates_by_provider.items()
            if items and len(items) >= 2
        }
        if not scoped:
            return {}
    except Exception:
        return {}

    sections = []
    for prov, items in scoped.items():
        lines = [_format_candidate_entry(i, item) for i, item in enumerate(items)]
        sections.append(f"Provider {prov}:\n" + "\n".join(lines))

    keys_hint = ", ".join(f'"{prov}": <int>' for prov in scoped)
    prompt = (
        f"Requested song: {title} | {artist}\n"
        + "\n\n".join(sections)
        + "\nFor each provider, choose the candidate index that best matches the requested recording (or -1 if none). "
        f"Reply only with JSON: {{{keys_hint}}}."
    )
    try:
        base_url, api_key, model, timeout = _ai_settings()
        answer = chat_completion(
            [{"role": "user", "content": prompt}],
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_sec=timeout,
            max_tokens=None,
            purpose="match_version:batch",
        )
        result = _extract_json_object(answer) or {}
        picked_map: dict[str, SearchSongItem] = {}
        for prov, items in scoped.items():
            idx = result.get(prov)
            if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(items):
                picked_map[prov] = items[idx]
                _log(f"choose_best_versions_batch | provider={prov} | picked=[{idx}] {items[idx].title} - {items[idx].artist}")
            else:
                _log(f"choose_best_versions_batch | provider={prov} | no match index={idx}")
        if not picked_map:
            _log(f"choose_best_versions_batch | empty selection | raw={answer[:200]}")
        return picked_map
    except Exception as exc:
        _log(f"choose_best_versions_batch 异常: {exc}")
        return {}


def choose_preferred_translation(
    title: str,
    artist: str,
    samples: dict[str, list[tuple[str, str]]],
    style_instruction: str,
) -> Optional[str]:
    try:
        usable = {
            str(provider): [(str(original), str(translated)) for original, translated in rows
                            if str(original).strip() and str(translated).strip()][:4]
            for provider, rows in samples.items()
        }
        usable = {provider: rows for provider, rows in usable.items() if rows}
        if len(usable) < 2 or not settings.is_ai_ready():
            return None
    except Exception:
        return None
    payload = {
        "title": title,
        "artist": artist,
        "translation_style": style_instruction,
        "samples": {key: [{"original": original, "translation": translated} for original, translated in rows]
                    for key, rows in usable.items()},
    }
    prompt = (
        "Select the provider whose translations best match the source lyrics and requested style. "
        'Reply only with JSON: {"provider":"<key>"}.\n'
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    )
    try:
        base_url, api_key, model, timeout = _ai_settings()
        answer = chat_completion(
            [{"role": "user", "content": prompt}], base_url=base_url, api_key=api_key,
            model=model, timeout_sec=timeout, max_tokens=None,
            purpose=f"select_translation:{title}",
        )
        result = _extract_json_object(answer)
        provider = result.get("provider") if result else None
        if isinstance(provider, str) and provider in usable:
            _log(f"choose_preferred_translation | song={title} | picked={provider}")
            return provider
        _log(f"choose_preferred_translation | song={title} | invalid provider={provider} | raw={answer[:200]}")
        return None
    except Exception as exc:
        _log(f"choose_preferred_translation 异常: {exc}")
        return None


def is_mostly_chinese(lines: list[str]) -> bool:
    text = "".join(str(line or "") for line in lines)
    if any(0x3040 <= ord(ch) <= 0x30FF or 0x31F0 <= ord(ch) <= 0x31FF for ch in text):
        return False
    if any(0x1100 <= ord(ch) <= 0x11FF or 0x3130 <= ord(ch) <= 0x318F or 0xAC00 <= ord(ch) <= 0xD7AF for ch in text):
        return False
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return False
    han_count = sum(
        0x3400 <= ord(ch) <= 0x4DBF or 0x4E00 <= ord(ch) <= 0x9FFF
        or 0xF900 <= ord(ch) <= 0xFAFF or 0x20000 <= ord(ch) <= 0x3134F
        for ch in letters
    )
    return han_count / len(letters) >= 0.55


def _parse_translation_response(answer: str) -> dict[int, str]:
    result: dict[int, str] = {}
    obj = _extract_json_object(answer)
    translations = obj.get("translations") if obj else None
    if isinstance(translations, dict):
        for key, value in translations.items():
            try:
                index = int(key)
            except (TypeError, ValueError):
                continue
            if isinstance(value, str) and value.strip():
                result[index] = value.strip()
        if result:
            return result
    cleaned = re.sub(r"<think\b[^>]*>.*?</think\s*>", "", str(answer or ""), flags=re.IGNORECASE | re.DOTALL)
    for line in cleaned.splitlines():
        match = re.match(r"\s*(?:\[)?(\d+)(?:\])?\s*[:：]\s*(.*?)\s*$", line)
        if match and match.group(2).strip():
            result[int(match.group(1))] = match.group(2).strip().strip('"')
    return result


_POETIC_FEW_SHOT = (
    "【诗意译法示范（学习其凝练度、空格节奏与意象衔接，切勿照抄词句）】\n"
    "1. 幾重に重なるも 消えては流れゆく -> 任凭千重万叠 依旧消失不见\n"
    "2. 湖面に輪を宿す 視界に流れこむ光と -> 月轮悬沉湖面 流光映入眼帘\n"
    "3. 私怨に惑わす手に添う矢の葉を 止水に痴を問う仮縫う砂の様 -> 深锁幽邃私怨 箭叶缠萦指尖 痴心投寄止水 细砂黯蚀青岩"
)


def _translation_temperature(style_preset: str) -> float:
    preset = str(style_preset or "balanced").strip().lower()
    if preset == "poetic":
        return 0.35
    if preset == "literal":
        return 0.0
    return 0.2


def _build_translate_system_prompt(style_instruction: str, style_preset: str) -> str:
    preset = str(style_preset or "balanced").strip().lower()
    rules = [
        "你是专业歌词翻译，请将输入歌词译为简体中文。",
        "1. 先通读 full_lyrics_context 把握全曲意象、情感基调与上下文指代，再翻译 lines 中对应编号的每一行。",
        "2. 严格保持编号一对一映射，严禁合并或拆分行号（每行对应独立时间轴）。",
        "3. 若原句内部以空格分隔多个意象/分句，译文也用单个空格对应切分，保持唱词呼吸感。",
        "4. 只输出最终译文，不要附加注音、括号解释、原句或赏析。",
        '5. 仅输出合法 JSON，格式为 {"translations":{"0":"..."}}，键名与 lines 的数字编号完全一致。',
        f"翻译风格要求：{style_instruction}",
    ]
    if preset == "poetic" or any(tag in style_instruction for tag in ("诗意", "古风", "雅致")):
        rules.append(
            "诗意润色要点：优先采用四/五/六/七字凝练短句与对仗节奏，相邻句尽量自然押韵；"
            "结合前后意象补全主语或画面（如月轮、夜色、光影），但不得曲解原意或堆砌生僻字。"
        )
        rules.append(_POETIC_FEW_SHOT)
    return "\n".join(rules)


def translate_lyrics_lines(
    title: str,
    artist: str,
    lines: list[str],
    style_instruction: str,
    *,
    style_preset: Optional[str] = None,
) -> Optional[list[str]]:
    try:
        if not settings.is_ai_ready() or not lines:
            return None
        if is_mostly_chinese(lines):
            _log(f"skip translate: mostly Chinese ({title} - {artist})")
            return None
    except Exception:
        return None
    unique_lines = list(dict.fromkeys(str(line) for line in lines if str(line).strip()))
    if not unique_lines:
        return None
    preset = str(
        style_preset if style_preset is not None else settings.get_ai_translation_style_preset()
    ).strip().lower()
    temperature = _translation_temperature(preset)
    system_prompt = _build_translate_system_prompt(style_instruction, preset)
    full_context = "\n".join(str(line or "").strip() for line in lines)
    try:
        base_url, api_key, model, timeout = _ai_settings()
        translations: dict[str, str] = {}
        _log(
            f"translate_lyrics_lines | song={title} - {artist} | preset={preset} "
            f"| temp={temperature} | unique={len(unique_lines)} | total={len(lines)}"
        )
        for start in range(0, len(unique_lines), 120):
            batch = unique_lines[start:start + 120]
            indexed = {str(i): line for i, line in enumerate(batch)}
            prompt_data = {
                "title": title,
                "artist": artist,
                "full_lyrics_context": full_context,
                "lines": indexed,
            }
            user_prompt = json.dumps(prompt_data, ensure_ascii=False, separators=(",", ":"))
            answer = chat_completion(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                base_url=base_url,
                api_key=api_key,
                model=model,
                timeout_sec=max(timeout, 45),
                max_tokens=None,
                temperature=temperature,
                purpose=f"translate:{title}",
            )
            parsed_batch = _parse_translation_response(answer)
            if not parsed_batch:
                _log(f"translate_lyrics_lines | empty parse | raw_preview={answer[:300]}")
            for local_index, translated in parsed_batch.items():
                if 0 <= local_index < len(batch):
                    translations[batch[local_index]] = translated
        _log(f"translate_lyrics_lines | done | translated={len(translations)}/{len(unique_lines)} unique lines")
        if not translations:
            return None
        return [translations.get(str(line), "") if str(line).strip() else "" for line in lines]
    except Exception as exc:
        _log(f"translate_lyrics_lines 异常: {exc}")
        return None
