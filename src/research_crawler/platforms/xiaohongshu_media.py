# -*- coding: utf-8 -*-
# Copyright (c) 2025 relakkes@gmail.com
#
# This file is part of MediaCrawler project.
# Repository: https://github.com/NanmiCoder/MediaCrawler/blob/main/media_platform/xhs/media.py
# GitHub: https://github.com/NanmiCoder
# Licensed under NON-COMMERCIAL LEARNING LICENSE 1.1
#

# 声明：本代码仅供学习和研究目的使用。使用者应遵守以下原则：
# 1. 不得用于任何商业用途。
# 2. 使用时应遵守目标平台的使用条款和robots.txt规则。
# 3. 不得进行大规模爬取或对平台造成运营干扰。
# 4. 应合理控制请求频率，避免给目标平台带来不必要的负担。
# 5. 不得用于任何非法或不当的用途。
#
# 详细许可条款请参阅项目根目录下的LICENSE文件。
# 使用本代码即表示您同意遵守上述原则和LICENSE中的所有条款。

"""小红书媒体地址提取。

输入是 ``/api/sns/web/v1/feed`` 返回的原始 ``note_card``（snake_case 字段），
输出是下载器可直接消费的 ``MediaItem`` 列表。无 IO（配置控制国际版与实况策略）。
"""

from __future__ import annotations

from typing import Dict, List

# Adaptation: no global config; media candidates returned to shared manager.


def _as_dict(value) -> Dict:
    return value if isinstance(value, dict) else {}


def _to_int(value, default=0):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _direct_url(value):
    """Only absolute URLs actually present in the selected platform response."""
    from urllib.parse import urlsplit
    if not isinstance(value, str):
        return ''
    try:
        parts = urlsplit(value)
        return value if parts.scheme in {'https', 'http'} and parts.hostname and not parts.username and not parts.password else ''
    except ValueError:
        return ''


def _rank(item):
    width, height = item.get('width', 0), item.get('height', 0)
    return (item.get('representation_kind') != 'preview', bool(height), height,
            width * height, item.get('bitrate', 0))


def stream_representations(stream, field):
    result = []
    for bucket, items in _as_dict(stream).items():
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict) or not _direct_url(item.get('master_url')):
                continue
            rep = {'url': item['master_url'], 'source_field': f'{field}.{bucket}[{index}].master_url',
                   'representation_kind': 'platform_version',
                   'quality': str(bucket)[:80],
                   'backup_urls': list(dict.fromkeys(value for value in item.get('backup_urls', [])
                       if _direct_url(value))) if isinstance(item.get('backup_urls'), list) else []}
            for source, target in [('width', 'width'), ('height', 'height'), ('avg_bitrate', 'bitrate')]:
                if _to_int(item.get(source)):
                    rep[target] = _to_int(item[source])
            if isinstance(item.get('codec'), str):
                rep['codec'] = item['codec'][:80]
            result.append(rep)
    return sorted(result, key=_rank, reverse=True)


def video_representations(note_item):
    if note_item.get('type') != 'video':
        return []
    video = _as_dict(note_item.get('video'))
    # A private/object key is not a returned URL. Never construct a CDN URL or
    # claim that a variant is the creator's original/watermark-free file.
    return stream_representations(_as_dict(video.get('media')).get('stream'), 'video.media.stream')


def image_representations(image_item, field='image'):
    image_item = _as_dict(image_item)
    result, seen = [], set()
    for index, item in enumerate(image_item.get('info_list') or []):
        if not isinstance(item, dict) or not _direct_url(item.get('url')):
            continue
        rep = {'url': item['url'], 'backup_urls': [], 'source_field': f'{field}.info_list[{index}].url',
               'representation_kind': 'platform_version'}
        # Per-variant dimensions only. Parent image dimensions may describe an
        # upstream image rather than the transformed URL and cannot rank it.
        for key in ('width', 'height'):
            if _to_int(item.get(key)):
                rep[key] = _to_int(item[key])
        if isinstance(item.get('image_scene'), str):
            rep['quality'] = item['image_scene'][:80]
        result.append(rep); seen.add(rep['url'])
    for key in ('url_default', 'url', 'url_pre'):
        url = _direct_url(image_item.get(key))
        if url and url not in seen:
            result.append({'url': url, 'backup_urls': [], 'source_field': f'{field}.{key}',
                'representation_kind': 'preview' if key == 'url_pre' else 'platform_version'})
            seen.add(url)
    return sorted(result, key=_rank, reverse=True)


def candidate(representations, kind, **fields):
    if not representations:
        return None
    return {'candidate_schema_version': 2, 'kind': kind, 'url': representations[0]['url'],
            'representations': representations, **fields}


def missing_candidate(kind, reason, **fields):
    return {'candidate_schema_version': 2, 'kind': kind, 'availability': 'missing',
            'missing_reason': reason, **fields}


def media_coverage(items):
    """Candidate availability only; this does not certify downloaded bytes."""
    missing = [{'kind': item['kind'], 'reason': item['missing_reason'],
                **({'index': item['index']} if 'index' in item else {})}
               for item in items if item.get('availability') == 'missing']
    return {'media_expected_count': len(items), 'media_missing_count': len(missing),
            'media_complete': not missing, 'media_missing': missing}


def build_media_items(note_item):
    result = []
    if note_item.get('type') == 'video':
        cover = _as_dict(_as_dict(note_item.get('video')).get('cover')) or _as_dict(note_item.get('cover'))
        cover_reps = image_representations(cover, 'cover')
        if not cover_reps:
            images = note_item.get('image_list') or []
            cover_reps = image_representations(images[0], 'image_list[0]') if images else []
        video = candidate(video_representations(note_item), 'video') or missing_candidate('video', 'video_url_unavailable')
        for value in (candidate(cover_reps, 'image', role='cover'), video):
            if value: result.append(value)
    else:
        for index, image in enumerate(note_item.get('image_list') or [], 1):
            if not isinstance(image, dict): continue
            reps = image_representations(image, f'image_list[{index-1}]')
            still = candidate(reps, 'image', index=index)
            if still: result.append(still)
            if image.get('live_photo'):
                motion = stream_representations(image.get('stream'), f'image_list[{index-1}].stream')
                live = candidate(motion, 'live_photo', index=index,
                    **({'image_url': reps[0]['url'], 'image_representations': reps} if reps else {}))
                result.append(live or missing_candidate('live_photo', 'live_photo_video_unavailable', index=index))
    return result


def extract_video_urls(note_item: Dict, international=False) -> List[str]:
    return [item['url'] for item in video_representations(note_item)]


def _image_url_of(image_item):
    reps = image_representations(image_item)
    return reps[0]['url'] if reps else ''


def extract_image_urls(note_item: Dict) -> List[str]:
    return [url for image in note_item.get('image_list') or [] if (url := _image_url_of(image))]


def extract_live_photo_video_urls(image_item: Dict) -> List[str]:
    if not isinstance(image_item, dict) or not image_item.get('live_photo'): return []
    # Legacy presentation field only; downloads consume structured candidates.
    return list(dict.fromkeys(url for item in stream_representations(image_item.get('stream'), 'image.stream')
        for url in [item['url'], *item['backup_urls']]))


def extract_cover_url(note_item: Dict) -> str:
    if note_item.get('type') == 'video':
        return next((item['url'] for item in build_media_items(note_item) if item.get('role') == 'cover'), '')
    images = extract_image_urls(note_item)
    return images[0] if images else ''
