"""
core/lyrics_fetcher.py — 多源歌词获取
"""
from __future__ import annotations

import difflib
import copy
import re
import threading
import unicodedata
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

from core import ai_assistant, db_cache, settings
from core.lyrics_parser import ParsedLyrics, apply_translation, parse_raw_bundle, parse_yrc
from core.providers import (
    LrclibLyricProvider,
    NeteaseLyricProvider,
    QQMusicLyricProvider,
    RawLyricResult,
    SearchSongItem,
)

# 音源单例
NETEASE_PROVIDER = NeteaseLyricProvider()
QQMUSIC_PROVIDER = QQMusicLyricProvider()
LRCLIB_PROVIDER = LrclibLyricProvider()

# 内存 LRU 快速缓存 with cache control
MAX_MEM_CACHE_SIZE = 50
_mem_cache: OrderedDict[str, tuple[Optional[ParsedLyrics], Optional[bytes], str]] = OrderedDict()
_mem_lock = threading.Lock()


def _get_from_mem_cache(key: str) -> Optional[tuple[Optional[ParsedLyrics], Optional[bytes], str]]:
    with _mem_lock:
        if key in _mem_cache:
            _mem_cache.move_to_end(key)
            return _mem_cache[key]
    return None


def _put_into_mem_cache(key: str, val: tuple[Optional[ParsedLyrics], Optional[bytes], str]) -> None:
    with _mem_lock:
        if key in _mem_cache:
            _mem_cache.move_to_end(key)
        _mem_cache[key] = val
        while len(_mem_cache) > MAX_MEM_CACHE_SIZE:
            _mem_cache.popitem(last=False)


def _extract_netease_ref_lrc(
    raw_netease: Optional[RawLyricResult], title: str = "", artist: str = ""
) -> str:
    if not raw_netease or raw_netease.is_instrumental:
        return ""
    lrc = (raw_netease.lrc or "").strip()
    if lrc:
        return lrc
    yrc = (raw_netease.yrc or "").strip()
    if yrc:
        parsed = parse_yrc(yrc, title=title, artist=artist)
        return "\n".join(
            f"[{line.time_ms // 60000:02d}:{(line.time_ms % 60000) / 1000:06.3f}]{line.text}"
            for line in parsed.lines
            if line.text.strip()
        )
    return ""


def _remove_from_mem_cache(key: str) -> None:
    with _mem_lock:
        _mem_cache.pop(key, None)


def _is_matching_title(cand_title: str, query_title: str) -> bool:
    if not cand_title or not query_title:
        return True

    def _clean(s: str) -> str:
        s = unicodedata.normalize('NFKC', s).lower().strip()
        s = re.sub(r"\(.*?\)|\[.*?\]|（.*?）|【.*?】", "", s)
        s = re.sub(r"\b(?:feat\.?|ft\.?|with)\b.*", "", s, flags=re.IGNORECASE)
        return re.sub(r"[^\w\u4e00-\u9fa5]+", "", s)

    c = _clean(cand_title)
    q = _clean(query_title)
    if not c or not q:
        return True
    if c == q or c in q or q in c:
        return True
    return difflib.SequenceMatcher(None, c, q).ratio() >= 0.60


_VERSION_CONFLICT_TAGS = (
    "live",
    "remix",
    "acoustic",
    "cover",
    "instrumental",
    "inst",
    "tv size",
    "tv_size",
    "伴奏",
    "纯音乐",
    "翻唱",
    "现场",
    "dj",
)


def _contains_version_tag(text: str, tag: str) -> bool:
    if tag.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(tag)}(?![a-z0-9])", text) is not None
    return tag in text


def _has_version_mismatch_tag(cand_title: str, cand_sub: str, req_title: str) -> bool:
    cand_text = unicodedata.normalize("NFKC", f"{cand_title or ''} {cand_sub or ''}").lower()
    req_text = unicodedata.normalize("NFKC", req_title or "").lower()
    return any(
        _contains_version_tag(cand_text, tag) and not _contains_version_tag(req_text, tag)
        for tag in _VERSION_CONFLICT_TAGS
    )


def _needs_ai_version_match(title: str, artist: str, candidates: list[SearchSongItem]) -> bool:
    if len(candidates) < 2:
        return False
    top = candidates[0]
    if _has_version_mismatch_tag(top.title, top.sub_name, title):
        return True
    req_t = unicodedata.normalize("NFKC", title or "").lower().strip()
    top_t = unicodedata.normalize("NFKC", top.title or "").lower().strip()
    if not req_t or top_t != req_t:
        return True
    req_a = unicodedata.normalize("NFKC", artist or "").lower().strip()
    top_a = unicodedata.normalize("NFKC", top.artist or "").lower().strip()
    if req_a and (not top_a or (req_a not in top_a and top_a not in req_a)):
        return True
    return False


def _probe_dynamic_lyrics(
    provider_name: str,
    title: str,
    chosen_item: SearchSongItem,
    chosen_raw: Optional[RawLyricResult],
    candidates: list[SearchSongItem],
    fetch_fn: Callable[[SearchSongItem], Optional[RawLyricResult]],
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> tuple[SearchSongItem, Optional[RawLyricResult]]:
    has_dynamic = bool(
        chosen_raw and (chosen_raw.yrc if provider_name == "netease" else chosen_raw.qrc)
    )
    if has_dynamic or (chosen_raw and chosen_raw.is_instrumental):
        return chosen_item, chosen_raw

    probed = 0
    for cand in candidates:
        if is_cancelled and is_cancelled():
            break
        if cand.song_id == chosen_item.song_id:
            continue
        if not _is_matching_title(cand.title, title):
            continue
        if _has_version_mismatch_tag(cand.title, cand.sub_name, title):
            continue
        probed += 1
        if probed > 2:
            break
        try:
            probe_raw = fetch_fn(cand)
        except Exception:
            continue
        if not probe_raw:
            continue
        probe_dynamic = bool(probe_raw.yrc if provider_name == "netease" else probe_raw.qrc)
        if probe_dynamic:
            if chosen_raw:
                if not probe_raw.tlyric and chosen_raw.tlyric:
                    probe_raw.tlyric = chosen_raw.tlyric
                if not probe_raw.romalrc and chosen_raw.romalrc:
                    probe_raw.romalrc = chosen_raw.romalrc
                if not probe_raw.lrc and chosen_raw.lrc:
                    probe_raw.lrc = chosen_raw.lrc
            print(
                f"[lyrics_fetcher] 动态歌词探测升级({provider_name}): "
                f"{chosen_item.song_id} -> {cand.title} ({cand.song_id})",
                flush=True,
            )
            return cand, probe_raw
    return chosen_item, chosen_raw


def _maybe_apply_ai_fallback_translation(
    title: str,
    artist: str,
    parsed: Optional[ParsedLyrics],
) -> bool:
    if (
        not parsed
        or parsed.is_instrumental
        or not parsed.lines
        or any(line.translation for line in parsed.lines)
        or not settings.get_show_translation()
        or not settings.is_ai_ready()
        or not settings.get_ai_fallback_translate()
    ):
        return False

    try:
        cached_trans = db_cache.get_song_translations(title, artist)
        ai_entry = cached_trans.get("ai")
        if ai_entry and (ai_entry.get("tlyric") or "").strip():
            applied, _ = apply_translation(
                parsed,
                ai_entry["tlyric"],
                trans_provider="ai",
                cross_source=False,
            )
            if applied:
                print(f"[lyrics_fetcher] AI 译文命中缓存: {title} - {artist}", flush=True)
                return True

        print(f"[lyrics_fetcher] 开始 AI 兜底翻译: {title} - {artist} ({len(parsed.lines)} 行)", flush=True)
        style_instruction = ai_assistant.get_effective_style_instruction(
            settings.get_ai_translation_style_preset(),
            settings.get_ai_translation_style_custom(),
        )
        ai_translations = ai_assistant.translate_lyrics_lines(
            title, artist, [line.text for line in parsed.lines], style_instruction
        )
        if ai_translations and len(ai_translations) == len(parsed.lines) and any(ai_translations):
            for line, translated in zip(parsed.lines, ai_translations):
                line.translation = translated
            parsed.trans_provider = "ai"
            filled = sum(1 for t in ai_translations if t)
            print(f"[lyrics_fetcher] AI 兜底翻译完成: {title} - {artist} ({filled}/{len(parsed.lines)} 行)", flush=True)
            ai_tlyric = "\n".join(
                f"[{line.time_ms // 60000:02d}:{(line.time_ms % 60000) / 1000:05.2f}]{line.translation}"
                for line in parsed.lines
                if line.translation
            )
            if ai_tlyric:
                db_cache.save_song_translations(title, artist, {"ai": (ai_tlyric, "")})
            return True
        print(f"[lyrics_fetcher] AI 兜底翻译未生成译文: {title} - {artist}", flush=True)
    except Exception as e:
        print(f"[lyrics_fetcher] AI 兜底翻译异常: {e}", flush=True)
    return False


def apply_ai_fallback_to_cached(
    title: str,
    artist: str,
    parsed: Optional[ParsedLyrics],
    hd_cover: Optional[bytes] = None,
    sub_name: str = "",
) -> Optional[ParsedLyrics]:
    if not parsed:
        return None
    parsed_copy = copy.deepcopy(parsed)
    if not _maybe_apply_ai_fallback_translation(title, artist, parsed_copy):
        return None
    db_cache.save_song_cache(
        title=title,
        artist=artist,
        parsed=parsed_copy,
        hd_cover=hd_cover,
        sub_name=sub_name,
        provider=parsed_copy.provider,
        song_id=parsed_copy.song_id,
    )
    cache_key = f"{title.lower().strip()}|||{artist.lower().strip()}"
    _put_into_mem_cache(cache_key, (parsed_copy, hd_cover, sub_name))
    return parsed_copy


def fetch_lyrics_multi(
    title: str,
    artist: str,
    on_progress: Optional[Callable[[float], None]] = None,
    on_sub_name: Optional[Callable[[str, str, str], None]] = None,
    on_cover: Optional[Callable[[str, str, bytes], None]] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> tuple[Optional[ParsedLyrics], Optional[bytes], str]:
    cache_key = f"{title.lower().strip()}|||{artist.lower().strip()}"
    cached_result = _get_from_mem_cache(cache_key)
    if cached_result is not None:
        cached_parsed, cached_cover, cached_sub_name = cached_result
        if _maybe_apply_ai_fallback_translation(title, artist, cached_parsed):
            db_cache.save_song_cache(
                title=title,
                artist=artist,
                parsed=cached_parsed,
                hd_cover=cached_cover,
                sub_name=cached_sub_name,
                provider=cached_parsed.provider,
                song_id=cached_parsed.song_id,
            )
            cached_result = (cached_parsed, cached_cover, cached_sub_name)
            _put_into_mem_cache(cache_key, cached_result)
        if on_progress:
            on_progress(1.0)
        return cached_result

    if on_progress:
        on_progress(0.10)

    # 1. 优先从 SQLite 读取已持久化的干净结构化缓存
    cached_db = db_cache.get_song_cache(title, artist)
    if cached_db and cached_db.get("parsed"):
        parsed = cached_db["parsed"]
        hd_cover = cached_db.get("hd_cover")
        sub_name = cached_db.get("sub_name", "")
        if _maybe_apply_ai_fallback_translation(title, artist, parsed):
            db_cache.save_song_cache(
                title=title,
                artist=artist,
                parsed=parsed,
                hd_cover=hd_cover,
                sub_name=sub_name,
                provider=parsed.provider,
                song_id=parsed.song_id,
            )
        if on_progress:
            on_progress(1.0)
        _put_into_mem_cache(cache_key, (parsed, hd_cover, sub_name))
        return parsed, hd_cover, sub_name

    final_lyrics: Optional[ParsedLyrics] = None
    final_cover: Optional[bytes] = None
    final_sub_name: str = ""

    # 2. 并行获取网易云与 QQ 音乐元数据和歌词
    raw_netease: Optional[RawLyricResult] = None
    item_netease: Optional[SearchSongItem] = None
    cover_netease: Optional[bytes] = None

    raw_qq: Optional[RawLyricResult] = None
    item_qq: Optional[SearchSongItem] = None
    cover_qq: Optional[bytes] = None

    meta_lock = threading.Lock()

    def _update_sub_name(candidate_sub: str, is_qq: bool = False):
        nonlocal final_sub_name
        if not candidate_sub:
            return
        with meta_lock:
            # QQ音乐副标题优先，若已有则仅在更短或来自QQ时更新
            if not final_sub_name:
                final_sub_name = candidate_sub
                if on_sub_name:
                    on_sub_name(title, artist, final_sub_name)
            elif is_qq or len(candidate_sub) < len(final_sub_name):
                final_sub_name = candidate_sub
                if on_sub_name:
                    on_sub_name(title, artist, final_sub_name)

    def _update_cover(candidate_cover: bytes, is_qq: bool = False):
        nonlocal final_cover
        if not candidate_cover or len(candidate_cover) <= 1000:
            return
        with meta_lock:
            # 封面图优先采用 QQ 音乐，若先到了网易云则先展示网易云，QQ 到了再替换
            if not final_cover or is_qq:
                final_cover = candidate_cover
                if on_cover:
                    on_cover(title, artist, final_cover)

    netease_candidates: list[SearchSongItem] = []
    qq_candidates: list[SearchSongItem] = []
    batch_picks: dict[str, SearchSongItem] = {}

    if settings.is_ai_ready() and settings.get_ai_auto_match_version():
        def _search_netease_list() -> list[SearchSongItem]:
            try:
                return NETEASE_PROVIDER.search_songs(title, artist, limit=6)
            except Exception as e:
                print(f"[lyrics_fetcher] netease 候选搜索异常: {e}")
                return []

        def _search_qq_list() -> list[SearchSongItem]:
            try:
                return QQMUSIC_PROVIDER.search_songs(title, artist, limit=6)
            except Exception as e:
                print(f"[lyrics_fetcher] qqmusic 候选搜索异常: {e}")
                return []

        with ThreadPoolExecutor(max_workers=2) as search_executor:
            f_n_list = search_executor.submit(_search_netease_list)
            f_q_list = search_executor.submit(_search_qq_list)
            netease_candidates = f_n_list.result()
            qq_candidates = f_q_list.result()

        ambiguous: dict[str, list[SearchSongItem]] = {}
        if _needs_ai_version_match(title, artist, netease_candidates):
            ambiguous["netease"] = netease_candidates
        if _needs_ai_version_match(title, artist, qq_candidates):
            ambiguous["qqmusic"] = qq_candidates
        if ambiguous:
            batch_picks = ai_assistant.choose_best_versions_batch(title, artist, ambiguous)

    def _worker_netease():
        nonlocal raw_netease, item_netease, cover_netease
        try:
            picked = batch_picks.get("netease")
            if picked and _is_matching_title(picked.title, title):
                item_netease = picked
            elif len(netease_candidates) >= 2 and not _needs_ai_version_match(title, artist, netease_candidates):
                item_netease = netease_candidates[0]
            else:
                item_netease = NETEASE_PROVIDER.search_song(title, artist)
            if item_netease and not _is_matching_title(item_netease.title, title):
                item_netease = None
            if item_netease and (not is_cancelled or not is_cancelled()):
                raw_netease = NETEASE_PROVIDER.get_lyrics(item_netease)
                if netease_candidates:
                    item_netease, raw_netease = _probe_dynamic_lyrics(
                        "netease",
                        title,
                        item_netease,
                        raw_netease,
                        netease_candidates,
                        NETEASE_PROVIDER.get_lyrics,
                        is_cancelled=is_cancelled,
                    )
                if item_netease.sub_name:
                    _update_sub_name(item_netease.sub_name, is_qq=False)
                if item_netease.pic_url and (not is_cancelled or not is_cancelled()):
                    cover_netease = NETEASE_PROVIDER.download_cover(item_netease.pic_url)
                    if cover_netease and (not is_cancelled or not is_cancelled()):
                        _update_cover(cover_netease, is_qq=False)
        except Exception as e:
            print(f"[lyrics_fetcher] netease 并行获取异常: {e}")

    def _worker_qq():
        nonlocal raw_qq, item_qq, cover_qq
        try:
            pre_lyr: Optional[RawLyricResult] = None
            picked = batch_picks.get("qqmusic")
            if picked and _is_matching_title(picked.title, title):
                item_qq = picked
            elif len(qq_candidates) >= 2 and not _needs_ai_version_match(title, artist, qq_candidates):
                item_qq = qq_candidates[0]
            else:
                item_qq, pre_lyr = QQMUSIC_PROVIDER.search_song_with_lyrics(title, artist)
            if item_qq and not _is_matching_title(item_qq.title, title):
                item_qq = None
                pre_lyr = None
            if item_qq and (not is_cancelled or not is_cancelled()):
                # 优先复用探测好的歌词，避免重复请求
                if pre_lyr:
                    raw_qq = pre_lyr
                else:
                    raw_qq = QQMUSIC_PROVIDER.get_lyrics(item_qq)
                if qq_candidates:
                    item_qq, raw_qq = _probe_dynamic_lyrics(
                        "qqmusic",
                        title,
                        item_qq,
                        raw_qq,
                        qq_candidates,
                        QQMUSIC_PROVIDER.get_lyrics,
                        is_cancelled=is_cancelled,
                    )
                if item_qq.sub_name:
                    _update_sub_name(item_qq.sub_name, is_qq=True)
                # 封面下载放在歌词就绪后，避免阻塞歌词
                if item_qq.pic_url and (not is_cancelled or not is_cancelled()):
                    cover_qq = QQMUSIC_PROVIDER.download_cover(item_qq.pic_url)
                    if cover_qq and (not is_cancelled or not is_cancelled()):
                        _update_cover(cover_qq, is_qq=True)
        except Exception as e:
            print(f"[lyrics_fetcher] qqmusic 并行获取异常: {e}")

    if on_progress:
        on_progress(0.20)

    with ThreadPoolExecutor(max_workers=2) as executor:
        f_netease = executor.submit(_worker_netease)
        f_qq = executor.submit(_worker_qq)
        f_netease.result()
        f_qq.result()

    if is_cancelled and is_cancelled():
        return None, None, ""

    trans_candidates: dict[str, tuple[str, str]] = {}
    if raw_netease and raw_netease.tlyric.strip():
        trans_candidates["netease"] = (raw_netease.tlyric, raw_netease.lrc or "")
    if raw_qq and raw_qq.tlyric.strip():
        trans_candidates["qqmusic"] = (raw_qq.tlyric, raw_qq.lrc or "")
    if trans_candidates:
        db_cache.save_song_translations(title, artist, trans_candidates)

    if on_progress:
        on_progress(0.70)

    # 兜底确保元数据状态一致
    if not final_cover:
        if cover_qq and len(cover_qq) > 1000:
            final_cover = cover_qq
        elif cover_netease and len(cover_netease) > 1000:
            final_cover = cover_netease

    if not final_sub_name:
        if item_qq and item_qq.sub_name:
            final_sub_name = item_qq.sub_name
        elif item_netease and item_netease.sub_name:
            final_sub_name = item_netease.sub_name

    # 【Tier 0】纯音乐快速熔断：若任一平台确认为纯音乐，定性并终止
    is_inst = False
    inst_provider = ""
    inst_id = ""
    if raw_netease and raw_netease.is_instrumental:
        is_inst = True
        inst_provider = raw_netease.provider
        inst_id = raw_netease.song_id
    elif raw_qq and raw_qq.is_instrumental:
        is_inst = True
        inst_provider = raw_qq.provider
        inst_id = raw_qq.song_id
    elif raw_netease and raw_netease.lrc and not raw_netease.yrc:
        check_lrc = parse_raw_bundle(
            lrc_text=raw_netease.lrc,
            title=item_netease.title if item_netease else title,
            artist=item_netease.artist if item_netease else artist,
            provider=raw_netease.provider,
            song_id=raw_netease.song_id,
        )
        if check_lrc.is_instrumental and not check_lrc.lines:
            is_inst = True
            inst_provider = raw_netease.provider
            inst_id = raw_netease.song_id
    elif raw_qq and raw_qq.lrc and not raw_qq.qrc:
        check_qq_lrc = parse_raw_bundle(
            lrc_text=raw_qq.lrc,
            title=item_qq.title if item_qq else title,
            artist=item_qq.artist if item_qq else artist,
            provider=raw_qq.provider,
            song_id=raw_qq.song_id,
        )
        if check_qq_lrc.is_instrumental and not check_qq_lrc.lines:
            is_inst = True
            inst_provider = raw_qq.provider
            inst_id = raw_qq.song_id

    if is_inst:
        final_lyrics = parse_raw_bundle(
            title=item_netease.title if item_netease else (item_qq.title if item_qq else title),
            artist=item_netease.artist if item_netease else (item_qq.artist if item_qq else artist),
            provider=inst_provider,
            song_id=inst_id,
            is_instrumental=True,
        )

    # 【Tier 1】网易云 YRC 逐字
    if not final_lyrics and raw_netease and raw_netease.yrc:
        parsed_netease = parse_raw_bundle(
            yrc_text=raw_netease.yrc,
            lrc_text=raw_netease.lrc,
            tlyric_text=raw_netease.tlyric,
            romalrc_text=raw_netease.romalrc,
            title=item_netease.title if item_netease else title,
            artist=item_netease.artist if item_netease else artist,
            provider=raw_netease.provider,
            song_id=raw_netease.song_id,
            is_instrumental=raw_netease.is_instrumental,
        )
        if parsed_netease.has_words:
            final_lyrics = parsed_netease

    # 【Tier 2】QQ 音乐 QRC 逐字
    if not final_lyrics and raw_qq and raw_qq.qrc:
        cross_lrc = raw_qq.lrc or (raw_netease.lrc if raw_netease else "")
        cross_trans = raw_qq.tlyric or (raw_netease.tlyric if raw_netease else "")
        cross_roma = raw_qq.romalrc or (raw_netease.romalrc if raw_netease else "")
        parsed_qq = parse_raw_bundle(
            qrc_text=raw_qq.qrc,
            lrc_text=cross_lrc,
            tlyric_text=cross_trans,
            romalrc_text=cross_roma,
            title=item_qq.title if item_qq else title,
            artist=item_qq.artist if item_qq else artist,
            provider=raw_qq.provider,
            song_id=raw_qq.song_id,
            is_instrumental=raw_qq.is_instrumental,
        )
        if parsed_qq.has_words:
            final_lyrics = parsed_qq

    # 【Tier 3】两大平台均无逐字
    if not final_lyrics and raw_netease and (raw_netease.lrc or raw_netease.is_instrumental):
        parsed_netease_lrc = parse_raw_bundle(
            lrc_text=raw_netease.lrc,
            tlyric_text=raw_netease.tlyric,
            romalrc_text=raw_netease.romalrc,
            title=item_netease.title if item_netease else title,
            artist=item_netease.artist if item_netease else artist,
            provider=raw_netease.provider,
            song_id=raw_netease.song_id,
            is_instrumental=raw_netease.is_instrumental,
        )
        if parsed_netease_lrc.lines or parsed_netease_lrc.is_instrumental:
            final_lyrics = parsed_netease_lrc

    # 【Tier 4】退避至 QQ 音乐
    if not final_lyrics and raw_qq and (raw_qq.lrc or raw_qq.is_instrumental):
        cross_trans = raw_qq.tlyric or (raw_netease.tlyric if raw_netease else "")
        cross_roma = raw_qq.romalrc or (raw_netease.romalrc if raw_netease else "")
        parsed_qq_lrc = parse_raw_bundle(
            lrc_text=raw_qq.lrc,
            tlyric_text=cross_trans,
            romalrc_text=cross_roma,
            title=item_qq.title if item_qq else title,
            artist=item_qq.artist if item_qq else artist,
            provider=raw_qq.provider,
            song_id=raw_qq.song_id,
            is_instrumental=raw_qq.is_instrumental,
        )
        if parsed_qq_lrc.lines or parsed_qq_lrc.is_instrumental:
            final_lyrics = parsed_qq_lrc

    # 【Tier 5】前两源均无歌词
    if not final_lyrics:
        try:
            if on_progress:
                on_progress(0.85)
            item_lrclib = LRCLIB_PROVIDER.search_song(title, artist)
            if item_lrclib:
                raw_lrclib = LRCLIB_PROVIDER.get_lyrics(item_lrclib)
                if raw_lrclib and raw_lrclib.lrc:
                    parsed_lrclib = parse_raw_bundle(
                        lrc_text=raw_lrclib.lrc,
                        title=item_lrclib.title or title,
                        artist=item_lrclib.artist or artist,
                        provider=raw_lrclib.provider,
                        song_id=raw_lrclib.song_id,
                        is_instrumental=raw_lrclib.is_instrumental,
                    )
                    if parsed_lrclib.lines or parsed_lrclib.is_instrumental:
                        final_lyrics = parsed_lrclib
        except Exception as e:
            print(f"[lyrics_fetcher] lrclib 获取异常: {e}")

    if final_lyrics and not final_lyrics.is_instrumental and final_lyrics.lines and trans_candidates:
        song_pref = db_cache.get_song_trans_pref(title, artist)
        global_pref = settings.get_preferred_trans_provider()
        supported = ("netease", "qqmusic")
        priority_providers: list[str] = []
        ai_translation_pref: Optional[str] = None
        try:
            if (
                not song_pref
                and len(trans_candidates) >= 2
                and settings.is_ai_ready()
                and settings.get_ai_auto_select_translation()
            ):
                aligned_samples: dict[str, list[tuple[str, str]]] = {}
                for provider, (tlyric, ref_lrc) in trans_candidates.items():
                    trial = copy.deepcopy(final_lyrics)
                    applied, _ = apply_translation(
                        trial,
                        tlyric,
                        trans_provider=provider,
                        cross_source=(provider != final_lyrics.provider),
                        ref_lrc_text=ref_lrc,
                        min_match_ratio=(0.35 if provider != final_lyrics.provider else 0.0),
                    )
                    if not applied:
                        continue
                    pairs = [
                        (orig_line.text, trans_line.translation)
                        for orig_line, trans_line in zip(final_lyrics.lines, trial.lines)
                        if orig_line.text.strip() and trans_line.translation.strip()
                    ]
                    if len(pairs) > 6:
                        indexes = [round(i * (len(pairs) - 1) / 5) for i in range(6)]
                        pairs = [pairs[index] for index in indexes]
                    if pairs:
                        aligned_samples[provider] = pairs
                if len(aligned_samples) >= 2:
                    style_instruction = ai_assistant.get_effective_style_instruction(
                        settings.get_ai_translation_style_preset(),
                        settings.get_ai_translation_style_custom(),
                    )
                    selected = ai_assistant.choose_preferred_translation(
                        title, artist, aligned_samples, style_instruction
                    )
                    if selected in trans_candidates:
                        ai_translation_pref = selected
                        print(f"[lyrics_fetcher] AI 择译: {title} - {artist} -> {selected}", flush=True)
        except Exception as e:
            print(f"[lyrics_fetcher] AI 择译异常: {e}", flush=True)

        if ai_translation_pref:
            priority_providers.append(ai_translation_pref)
        for provider in (song_pref, global_pref, final_lyrics.provider, *trans_candidates.keys()):
            if provider in supported and provider not in priority_providers:
                priority_providers.append(provider)

        for provider in priority_providers:
            if provider not in trans_candidates:
                continue
            tlyric, ref_lrc = trans_candidates[provider]
            applied, _ = apply_translation(
                final_lyrics,
                tlyric,
                trans_provider=provider,
                cross_source=(provider != final_lyrics.provider),
                ref_lrc_text=ref_lrc,
                min_match_ratio=(0.35 if provider != final_lyrics.provider else 0.0),
            )
            if applied:
                if provider == ai_translation_pref:
                    db_cache.set_song_trans_pref(title, artist, provider)
                break

    _maybe_apply_ai_fallback_translation(title, artist, final_lyrics)

    if final_lyrics and not final_lyrics.is_instrumental and final_lyrics.provider != "netease":
        final_lyrics.netease_ref_lrc = _extract_netease_ref_lrc(raw_netease, title, artist)

    if on_progress:
        on_progress(1.0)

    # 持久化纯净结构化 JSON
    if final_lyrics:
        db_cache.save_song_cache(
            title=title,
            artist=artist,
            parsed=final_lyrics,
            hd_cover=final_cover,
            sub_name=final_sub_name,
            provider=final_lyrics.provider,
            song_id=final_lyrics.song_id,
        )

    result = (final_lyrics, final_cover, final_sub_name)
    if final_lyrics:
        _put_into_mem_cache(cache_key, result)
    return result


def fetch_and_apply_override(
    track_title: str,
    track_artist: str,
    song_item: SearchSongItem,
    on_progress: Optional[Callable[[float], None]] = None,
    on_sub_name: Optional[Callable[[str, str, str], None]] = None,
    on_cover: Optional[Callable[[str, str, bytes], None]] = None,
) -> tuple[Optional[ParsedLyrics], Optional[bytes], str]:
    if on_progress:
        on_progress(0.2)

    prov = song_item.provider.lower()
    raw_res: Optional[RawLyricResult] = None
    cover_data: Optional[bytes] = None

    if prov == "netease":
        if song_item.pic_url:
            cover_data = NETEASE_PROVIDER.download_cover(song_item.pic_url)
        raw_res = NETEASE_PROVIDER.get_lyrics(song_item)
    elif prov == "qqmusic":
        if song_item.pic_url:
            cover_data = QQMUSIC_PROVIDER.download_cover(song_item.pic_url)
        raw_res = QQMUSIC_PROVIDER.get_lyrics(song_item)
    elif prov == "lrclib":
        raw_res = LRCLIB_PROVIDER.get_lyrics(song_item)

    if on_progress:
        on_progress(0.7)

    parsed_lyrics: Optional[ParsedLyrics] = None
    sub_name = song_item.sub_name or (raw_res.sub_name if raw_res else "")

    if raw_res:
        if raw_res.cover_data and not cover_data:
            cover_data = raw_res.cover_data
        parsed_lyrics = parse_raw_bundle(
            yrc_text=raw_res.yrc,
            qrc_text=raw_res.qrc,
            lrc_text=raw_res.lrc,
            tlyric_text=raw_res.tlyric,
            romalrc_text=raw_res.romalrc,
            title=song_item.title or track_title,
            artist=song_item.artist or track_artist,
            provider=song_item.provider,
            song_id=song_item.song_id,
            is_instrumental=raw_res.is_instrumental,
        )

    if raw_res and (raw_res.tlyric or "").strip() and prov in ("netease", "qqmusic"):
        db_cache.save_song_translations(
            track_title,
            track_artist,
            {prov: (raw_res.tlyric, raw_res.lrc or "")},
        )
    if (parsed_lyrics and parsed_lyrics.lines and not parsed_lyrics.trans_provider
            and raw_res and (raw_res.tlyric or "").strip()):
        parsed_lyrics.trans_provider = prov
    _maybe_apply_ai_fallback_translation(track_title, track_artist, parsed_lyrics)

    if on_sub_name and sub_name:
        on_sub_name(track_title, track_artist, sub_name)
    if on_cover and cover_data:
        on_cover(track_title, track_artist, cover_data)

    if parsed_lyrics:
        # 直接更新数据库本地缓存与内存缓存
        db_cache.save_song_cache(
            title=track_title,
            artist=track_artist,
            parsed=parsed_lyrics,
            hd_cover=cover_data,
            sub_name=sub_name,
            provider=song_item.provider,
            song_id=song_item.song_id,
        )
        cache_key = f"{track_title.lower().strip()}|||{track_artist.lower().strip()}"
        _put_into_mem_cache(cache_key, (parsed_lyrics, cover_data, sub_name))

    if on_progress:
        on_progress(1.0)

    return parsed_lyrics, cover_data, sub_name


def fetch_and_apply_translation_override(
    track_title: str,
    track_artist: str,
    song_item: SearchSongItem,
) -> tuple[Optional[ParsedLyrics], str]:
    cached_db = db_cache.get_song_cache(track_title, track_artist)
    parsed = cached_db.get("parsed") if cached_db else None
    if not parsed or parsed.is_instrumental or not parsed.lines:
        return None, "当前歌曲尚无主歌词，请先选用完整版本"

    prov = (song_item.provider or "").lower().strip()
    provider = {
        "netease": NETEASE_PROVIDER,
        "qqmusic": QQMUSIC_PROVIDER,
        "lrclib": LRCLIB_PROVIDER,
    }.get(prov)
    raw_res = provider.get_lyrics(song_item) if provider else None
    if not raw_res or not (raw_res.tlyric or "").strip():
        return None, "该版本未提供译文歌词"

    need_align = (
        prov != (parsed.provider or "").lower().strip()
        or str(song_item.song_id) != str(parsed.song_id)
    )
    ok, _ = apply_translation(
        parsed,
        raw_res.tlyric,
        trans_provider=prov,
        cross_source=need_align,
        ref_lrc_text=raw_res.lrc or "",
        min_match_ratio=0.20,
    )
    if not ok:
        return None, "该版本译文时间轴与当前主歌词差异过大，未拼合"

    if prov in ("netease", "qqmusic"):
        db_cache.save_song_translations(
            track_title, track_artist, {prov: (raw_res.tlyric, raw_res.lrc or "")}
        )
        db_cache.set_song_trans_pref(track_title, track_artist, prov)

    db_cache.save_song_cache(
        title=track_title,
        artist=track_artist,
        parsed=parsed,
        hd_cover=cached_db.get("hd_cover"),
        sub_name=cached_db.get("sub_name", ""),
        provider=cached_db.get("provider") or parsed.provider,
        song_id=cached_db.get("song_id") or parsed.song_id,
    )
    cache_key = f"{track_title.lower().strip()}|||{track_artist.lower().strip()}"
    existing_mem = _get_from_mem_cache(cache_key)
    if existing_mem:
        _put_into_mem_cache(cache_key, (parsed, existing_mem[1], existing_mem[2]))
    else:
        _put_into_mem_cache(
            cache_key,
            (parsed, cached_db.get("hd_cover"), cached_db.get("sub_name", "")),
        )
    return parsed, ""


def get_available_translation_sources(title: str, artist: str) -> list[str]:
    return list(db_cache.get_song_translations(title, artist).keys())


def switch_song_translation(
    title: str,
    artist: str,
    target_provider: str,
    parsed: Optional[ParsedLyrics] = None,
) -> tuple[Optional[ParsedLyrics], str]:
    target = (target_provider or "").strip().lower()
    if target not in ("netease", "qqmusic"):
        return None, "不支持的翻译源"

    if parsed is None:
        cached = db_cache.get_song_cache(title, artist)
        parsed = cached.get("parsed") if cached else None
    if not parsed or parsed.is_instrumental or not parsed.lines:
        return None, "当前歌曲无可用歌词"

    candidates = db_cache.get_song_translations(title, artist)
    if target not in candidates:
        raw_tlyric = ""
        raw_lrc = ""
        try:
            if target == "netease":
                item = NETEASE_PROVIDER.search_song(title, artist)
                if item and _is_matching_title(item.title, title):
                    raw = NETEASE_PROVIDER.get_lyrics(item)
                    if raw:
                        raw_tlyric = raw.tlyric or ""
                        raw_lrc = raw.lrc or ""
            else:
                item, pre_lyr = QQMUSIC_PROVIDER.search_song_with_lyrics(title, artist)
                if item and _is_matching_title(item.title, title):
                    raw = pre_lyr or QQMUSIC_PROVIDER.get_lyrics(item)
                    if raw:
                        raw_tlyric = raw.tlyric or ""
                        raw_lrc = raw.lrc or ""
        except Exception as e:
            print(f"[lyrics_fetcher] {target} 译文懒加载异常: {e}")
        if raw_tlyric.strip():
            db_cache.save_song_translations(title, artist, {target: (raw_tlyric, raw_lrc)})
            candidates = db_cache.get_song_translations(title, artist)
        else:
            label = "网易云音乐" if target == "netease" else "QQ 音乐"
            return None, f"{label}暂无该歌曲译文"

    entry = candidates.get(target)
    if not entry or not apply_translation(
        parsed,
        entry["tlyric"],
        trans_provider=target,
        cross_source=(target != parsed.provider),
        ref_lrc_text=entry.get("ref_lrc", ""),
        min_match_ratio=0.20,
    )[0]:
        return None, "该翻译源时间轴与当前版本差异过大，未应用"

    db_cache.set_song_trans_pref(title, artist, target)
    cached_db = db_cache.get_song_cache(title, artist)
    hd_cover = cached_db.get("hd_cover") if cached_db else None
    sub_name = cached_db.get("sub_name", "") if cached_db else ""
    db_cache.save_song_cache(
        title=title,
        artist=artist,
        parsed=parsed,
        hd_cover=hd_cover,
        sub_name=sub_name,
        provider=parsed.provider,
        song_id=parsed.song_id,
    )
    cache_key = f"{title.lower().strip()}|||{artist.lower().strip()}"
    existing_mem = _get_from_mem_cache(cache_key)
    if existing_mem:
        _put_into_mem_cache(cache_key, (parsed, existing_mem[1], existing_mem[2]))
    else:
        _put_into_mem_cache(cache_key, (parsed, hd_cover, sub_name))
    return parsed, ""


def clear_song_cache(title: str, artist: str = "") -> None:
    db_cache.delete_song_cache(title, artist)
    cache_key = f"{title.lower().strip()}|||{artist.lower().strip()}"
    _remove_from_mem_cache(cache_key)


def search_all_sources(
    title: str,
    artist: str = "",
    provider_filter: str = "all",
    limit: int = 15
) -> list[SearchSongItem]:
    prov = (provider_filter or "all").lower().strip()
    if prov != "all":
        if prov == "netease":
            return NETEASE_PROVIDER.search_songs(title, artist, limit=limit)
        elif prov == "qqmusic":
            return QQMUSIC_PROVIDER.search_songs(title, artist, limit=limit)
        elif prov == "lrclib":
            return LRCLIB_PROVIDER.search_songs(title, artist, limit=limit)
        return []

    results: list[SearchSongItem] = []
    with ThreadPoolExecutor(max_workers=3) as executor:
        f_wy = executor.submit(NETEASE_PROVIDER.search_songs, title, artist, limit)
        f_qq = executor.submit(QQMUSIC_PROVIDER.search_songs, title, artist, limit)
        f_lrc = executor.submit(LRCLIB_PROVIDER.search_songs, title, artist, limit)

        for f in (f_wy, f_qq, f_lrc):
            try:
                items = f.result()
                if items:
                    results.extend(items)
            except Exception as e:
                print(f"[lyrics_fetcher] 并行 search_songs 异常: {e}")

    return results
