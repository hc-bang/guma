import os
import re
import json
import uuid
import threading
import datetime
import time
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional, Dict, Any
import tempfile
import requests
from fastapi import APIRouter, HTTPException, BackgroundTasks, Request
from fastapi.responses import FileResponse, StreamingResponse, Response
from pydantic import BaseModel
import yt_dlp

# ffmpeg 바이너리 자동 로딩 (imageio-ffmpeg 지원)
FFMPEG_PATH = None
try:
    import imageio_ffmpeg
    FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    pass

router = APIRouter(
    prefix="/api/youtube",
    tags=["YouTube"]
)


def _get_youtube_cookiefile() -> Optional[str]:
    """
    서버에 배치된 YouTube 쿠키 파일(Netscape cookies.txt)을 자동 탐색합니다.
    우선순위: YOUTUBE_COOKIES_FILE 환경변수 > 프로젝트 루트/백엔드 폴더의 youtube_cookies.txt / cookies.txt
    """
    env_path = os.getenv("YOUTUBE_COOKIES_FILE", "").strip()
    if env_path and os.path.isfile(env_path):
        return env_path

    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # backend
    project_root = os.path.dirname(base_dir)
    candidates = [
        os.path.join(project_root, "youtube_cookies.txt"),
        os.path.join(project_root, "cookies.txt"),
        os.path.join(base_dir, "youtube_cookies.txt"),
        os.path.join(base_dir, "cookies.txt"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None



def cleanup_file(path: str):
    """다운로드 완료 후 임시 파일을 삭제합니다."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception as e:
        print(f"임시 파일 삭제 실패 ({path}): {e}")



class VideoInfoRequest(BaseModel):
    url: str

class ChannelRequest(BaseModel):
    channel_url: str = "https://www.youtube.com/@RSBilliards/videos"
    limit: int = 10
    offset: int = 0

class ChannelItem(BaseModel):
    id: Optional[str] = None
    name: Optional[str] = None
    url: Optional[str] = None
    channel_id: Optional[str] = None

class FeedRequest(BaseModel):
    channels: List[ChannelItem] = []
    limit: int = 12
    offset: int = 0

# 채널 ID 및 통합 피드 런타임 캐시 (동적 학습 및 인메모리 보관)
CHANNEL_ID_CACHE: Dict[str, str] = {}
FEED_CACHE: Dict[Any, Dict[str, Any]] = {}

def resolve_channel_id(ch_url: str = "", ch_id: Optional[str] = None) -> Optional[str]:
    """
    채널 URL 또는 기존 ID로부터 고유 채널 ID(UC...)를 동적으로 추출하고 런타임 캐시합니다.
    특정 채널을 하드코딩하지 않고 완전 동적으로 동작합니다.
    """
    if ch_id and str(ch_id).startswith("UC"):
        return ch_id
    if not ch_url:
        return None

    clean_url = ch_url.split("?")[0].rstrip("/")
    if clean_url in CHANNEL_ID_CACHE:
        return CHANNEL_ID_CACHE[clean_url]

    # @핸들이나 단순 텍스트인 경우 유튜브 채널 URL로 보정
    target_url = clean_url
    if target_url.startswith("@"):
        target_url = f"https://www.youtube.com/{target_url}"
    elif not target_url.startswith("http"):
        target_url = f"https://www.youtube.com/@{target_url.lstrip('/')}"

    # 1. URL 자체에 /channel/UC... 가 포함되어 있는 경우 즉시 추출
    if "/channel/" in target_url:
        parts = target_url.split("/channel/")
        candidate = parts[1].split("/")[0]
        if candidate.startswith("UC"):
            CHANNEL_ID_CACHE[clean_url] = candidate
            return candidate

    # 2. 핸들(@) 또는 커스텀 URL인 경우 yt-dlp로 채널 메타데이터 1회 동적 해석
    try:
        ydl_opts = {
            'extract_flat': True,
            'playlistend': 1,
            'quiet': True,
            'no_warnings': True,
            'no_check_certificates': True
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
            extracted_id = info.get('channel_id') or (info.get('id') if str(info.get('id', '')).startswith('UC') else None)
            if extracted_id:
                CHANNEL_ID_CACHE[clean_url] = extracted_id
                return extracted_id
    except Exception:
        pass

    return None

def parse_duration_to_seconds(duration_str: str) -> int:
    """'1:17:50' 또는 '46:30' 또는 'PT9M55S' 형태의 재생시간 텍스트를 초 단위로 변환합니다."""
    if not duration_str:
        return 0
    try:
        if duration_str.startswith('PT'):
            # ISO 8601 duration 파싱 (예: PT9M55S, PT1H23M45S)
            m = re.match(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', duration_str)
            if m:
                h = int(m.group(1) or 0)
                minutes = int(m.group(2) or 0)
                s = int(m.group(3) or 0)
                return h * 3600 + minutes * 60 + s
        parts = duration_str.split(':')
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        elif len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
    except Exception:
        pass
    return 0

def extract_meta_from_watch_html(clean_url: str, vid_id: str) -> Dict[str, Any]:
    """유튜브 웹페이지 HTML에서 크롤러/SEO용으로 포함된 duration, viewCount, datePublished 등을 직접 추출합니다."""
    canonical_url = f"https://www.youtube.com/watch?v={vid_id}" if vid_id else clean_url
    data = {}
    try:
        req = urllib.request.Request(canonical_url, headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
            'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7'
        })
        with urllib.request.urlopen(req, timeout=5) as resp:
            html = resp.read().decode('utf-8', errors='ignore')
            
            # 1. 재생시간 (초 단위)
            m_dur_ms = re.search(r'["\']approxDurationMs["\']\s*:\s*["\']?(\d+)["\']?', html)
            if m_dur_ms:
                try:
                    data['duration'] = int(int(m_dur_ms.group(1)) / 1000)
                except Exception:
                    pass

            if not data.get('duration'):
                m_len_sec = re.search(r'["\']lengthSeconds["\']\s*:\s*["\']?(\d+)["\']?', html)
                if m_len_sec:
                    try:
                        data['duration'] = int(m_len_sec.group(1))
                    except Exception:
                        pass

            if not data.get('duration'):
                m_iso = re.search(r'<meta\s+itemprop=["\']duration["\']\s+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
                if m_iso:
                    data['duration'] = parse_duration_to_seconds(m_iso.group(1))

            # 2. 조회수
            m_views = re.search(r'<meta\s+itemprop=["\']interactionCount["\']\s+content=["\'](\d+)["\']', html, re.IGNORECASE)
            if m_views:
                try:
                    data['view_count'] = int(m_views.group(1))
                except Exception:
                    pass
            if not data.get('view_count'):
                m_vc = re.search(r'["\']viewCount["\']\s*:\s*["\']?(\d+)["\']?', html)
                if m_vc:
                    try:
                        data['view_count'] = int(m_vc.group(1))
                    except Exception:
                        pass

            # 3. 업로드 날짜
            m_date = re.search(r'<meta\s+itemprop=["\']datePublished["\']\s+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
            if m_date:
                data['upload_date'] = m_date.group(1)[:10]

            # 4. 제목
            m_title = re.search(r'<meta\s+name=["\']title["\']\s+content=["\']([^"\']+)["\']', html, re.IGNORECASE)
            if m_title:
                data['title'] = m_title.group(1)
    except Exception:
        pass

    return data

@router.post("/info")
def get_video_info(req: VideoInfoRequest):
    """
    유튜브 URL의 영상 메타데이터(제목, 썸네일, 재생시간, 채널명, 조회수, 등록일, 화질)를 추출합니다.
    클라우드/데이터센터 IP의 봇 차단(Sign in to confirm you're not a bot) 우회를 위해 모바일 클라이언트 및 oEmbed+HTML 파싱 폴백을 적용합니다.
    """
    if not req.url:
        raise HTTPException(status_code=400, detail="유효한 유튜브 URL을 입력하세요.")

    clean_url = req.url.strip()
    vid_id = ""
    if "v=" in clean_url:
        vid_id = clean_url.split("v=")[1].split("&")[0]
    elif "youtu.be/" in clean_url:
        vid_id = clean_url.split("youtu.be/")[1].split("?")[0]

    # 1차 시도: yt-dlp (다양한 클라이언트 적용)
    ydl_opts = {
        'dump_single_json': True,
        'no_warnings': True,
        'quiet': True,
        'no_check_certificates': True,
        'http_headers': {
            'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7',
        },
        'extractor_args': {
            'youtube': {
                'player_client': ['mweb', 'web', 'android', 'ios'],
                'lang': ['ko']
            }
        }
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(clean_url, download=False)
            
            # 업로드 날짜 포맷팅 (YYYYMMDD -> YYYY-MM-DD)
            raw_date = info.get("upload_date", "")
            upload_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}" if len(raw_date) == 8 else ""

            # 화질 정보 계산
            height = info.get("height") or 0
            if height >= 2160:
                quality = "4K Ultra HD"
            elif height >= 1440:
                quality = "2K QHD"
            elif height >= 1080:
                quality = "1080p FHD"
            elif height >= 720:
                quality = "720p HD"
            elif height > 0:
                quality = f"{height}p"
            else:
                quality = "HD"

            duration = info.get("duration") or 0
            view_count = info.get("view_count") or 0

            # duration이나 view_count가 누락된 경우 HTML 메타데이터로 보완
            if not duration or not view_count:
                extra = extract_meta_from_watch_html(clean_url, vid_id)
                if not duration:
                    duration = extra.get("duration", 0)
                if not view_count:
                    view_count = extra.get("view_count", 0)
                if not upload_date and extra.get("upload_date"):
                    upload_date = extra.get("upload_date")

            return {
                "success": True,
                "title": info.get("title", "제목 없음"),
                "thumbnail": info.get("thumbnail", f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg" if vid_id else ""),
                "duration": duration,
                "uploader": info.get("uploader", "알 수 없는 채널"),
                "view_count": view_count,
                "upload_date": upload_date,
                "quality": quality,
                "url": clean_url
            }
    except Exception as e:
        err_msg = str(e)
        if any(k in err_msg for k in ["회원 전용", "가입하여", "subscriber_only", "members-only", "Join this channel"]):
            raise HTTPException(status_code=403, detail="이 영상은 채널 유료 회원(멤버십) 전용 콘텐츠로, 일반 다운로드가 지원되지 않습니다.")

        # 2차 시도: 봇 차단 발생 시 공식 oEmbed API + watch 페이지 HTML 파싱으로 무차단 폴백
        try:
            extra = extract_meta_from_watch_html(clean_url, vid_id)
            canonical_url = f"https://www.youtube.com/watch?v={vid_id}" if vid_id else clean_url
            encoded_url = urllib.parse.quote(canonical_url, safe='')
            oe_url = f"https://www.youtube.com/oembed?url={encoded_url}&format=json"
            oe_req = urllib.request.Request(oe_url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
            with urllib.request.urlopen(oe_req, timeout=5) as resp:
                oe_data = json.loads(resp.read().decode('utf-8'))
                
                thumb = oe_data.get("thumbnail_url") or (f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg" if vid_id else "")
                
                return {
                    "success": True,
                    "title": oe_data.get("title") or extra.get("title", "유튜브 동영상"),
                    "thumbnail": thumb,
                    "duration": extra.get("duration", 0),
                    "uploader": oe_data.get("author_name", "알 수 없는 채널"),
                    "view_count": extra.get("view_count", 0),
                    "upload_date": extra.get("upload_date", ""),
                    "quality": "HD",
                    "url": clean_url
                }
        except Exception:
            pass

        raise HTTPException(status_code=500, detail=f"유튜브 영상 분석 실패: {err_msg}")

@router.post("/channel")
def get_channel_videos(req: ChannelRequest):
    """
    유튜브 채널 URL의 최근 동영상 리스트를 페이징(offset, limit)하여 추출합니다.
    """
    if not req.channel_url or not req.channel_url.strip():
        return {
            "success": True,
            "channel_title": "",
            "videos": [],
            "has_more": False,
            "offset": 0,
            "limit": 0
        }

    raw_url = req.channel_url.strip()
    if raw_url.startswith("@"):
        raw_url = f"https://www.youtube.com/{raw_url}"
    elif not raw_url.startswith("http"):
        raw_url = f"https://www.youtube.com/{raw_url}"

    base_url = raw_url.split("?")[0].rstrip("/")
    if not base_url.endswith("/videos"):
        base_url += "/videos"

    query_part = raw_url.split("?")[1] if "?" in raw_url else ""
    if "hl=" not in query_part:
        query_part = (query_part + "&hl=ko&gl=KR").lstrip("&")

    url = f"{base_url}?{query_part}"

    limit = req.limit or 10
    offset = req.offset or 0
    target_count = offset + limit + 1  # has_more 탐색을 위해 1개 더 수집

    # 채널 ID가 캐시되어 있거나 식별 가능한 경우 RSS 우선 조회 (초고속 및 언어 보존)
    matched_ch_id = CHANNEL_ID_CACHE.get(raw_url.split("?")[0].rstrip("/"))
    if matched_ch_id and offset == 0 and limit <= 15:
        rss_vids = fetch_single_channel_feed(ChannelItem(channel_id=matched_ch_id, url=raw_url))
        if rss_vids:
            return {
                "success": True,
                "channel_title": rss_vids[0].get("channel_name", "유튜브 채널"),
                "videos": rss_vids[:limit],
                "has_more": len(rss_vids) > limit,
                "offset": offset,
                "limit": limit
            }

    ydl_opts = {
        'extract_flat': True,
        'playlistend': max(target_count * 4, 30),  # 멤버십 전용 스킵을 고려해 충분한 개수 탐색
        'ignoreerrors': True,
        'quiet': True,
        'no_warnings': True,
        'no_check_certificates': True,
        'http_headers': {
            'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7',
            'Cookie': 'PREF=hl=ko&gl=KR;'
        },
        'extractor_args': {
            'youtube': {
                'lang': ['ko']
            }
        }
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            try:
                info = ydl.extract_info(url, download=False)
            except Exception as ex:
                if "/videos" in url:
                    fallback_url = url.replace("/videos", "")
                    info = ydl.extract_info(fallback_url, download=False)
                else:
                    raise ex

            entries = info.get("entries", []) or []
            
            all_videos = []
            for e in entries:
                if not e:
                    continue
                
                vid = e.get("id") or ""
                v_title = e.get("title", "제목 없음")
                
                # 멤버십/회원 전용 영상 필터링 (다운로드 불가능한 유료 영상 완전 제외)
                entry_str = json.dumps(e)
                availability = e.get("availability")
                is_subscriber_only = availability in ("subscriber_only", "needs_auth", "unlisted_subscriber_only")
                has_member_badge = any(kw in entry_str for kw in ["BADGE_MEMBERS_ONLY", "SPONSORSHIP_STAR", "MEMBERS_ONLY", "members-only", "member_only"])
                title_has_member_kw = any(kw in v_title.lower() for kw in ["멤버십", "회원전용", "멤버 전용", "rs 멤버", "회원 전용"])

                if is_subscriber_only or has_member_badge or title_has_member_kw:
                    continue
                
                v_url = e.get("url") if e.get("url") and "http" in e.get("url") else f"https://www.youtube.com/watch?v={vid}"
                
                thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                if e.get("thumbnails") and len(e["thumbnails"]) > 0:
                    thumb = e["thumbnails"][-1].get("url", thumb)

                timestamp = e.get("timestamp")
                upload_date = ""
                if timestamp:
                    upload_date = datetime.datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d")

                all_videos.append({
                    "id": vid,
                    "title": v_title,
                    "url": v_url,
                    "thumbnail": thumb,
                    "duration": e.get("duration", 0),
                    "view_count": e.get("view_count", 0),
                    "upload_date": upload_date
                })

                if len(all_videos) >= target_count:
                    break

            sliced_videos = all_videos[offset : offset + limit]
            has_more = len(all_videos) > (offset + limit)

            return {
                "success": True,
                "channel_title": info.get("title") or "유튜브 채널",
                "videos": sliced_videos,
                "has_more": has_more,
                "offset": offset,
                "limit": limit
            }
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"채널 영상 추출 실패: 채널 핸들/URL을 확인하세요. ({str(e)})")

def safe_youtube_url(raw_url: str) -> str:
    """한글 핸들이나 다양한 채널 URL 형식을 안전하게 인코딩된 /videos URL로 정규화합니다."""
    clean = (raw_url or "").strip()
    if clean.startswith("@"):
        handle = clean.lstrip("@")
        return f"https://www.youtube.com/@{urllib.parse.quote(handle)}/videos"
    elif not clean.startswith("http"):
        handle = clean.lstrip("/")
        return f"https://www.youtube.com/@{urllib.parse.quote(handle)}/videos"
    else:
        parts = clean.split("/@")
        if len(parts) == 2:
            base = parts[0]
            handle_and_path = parts[1].split("/")
            handle = handle_and_path[0]
            quoted_handle = urllib.parse.quote(handle)
            return f"{base}/@{quoted_handle}/videos"
        else:
            base = clean.split('?')[0].rstrip('/')
            if not base.endswith('/videos'):
                base += '/videos'
            return base



def parse_relative_time_to_seconds(time_str: str) -> int:
    """'방금 전', '5분 전', '2시간 전', '어제', '1일 전', '3주 전', '2개월 전', '2026. 9. 19.' 등을 정확한 경과 초(seconds)로 변환"""
    if not time_str:
        return 999999999
    
    clean = str(time_str).strip()

    # 0. 방금, 오늘, 어제
    if any(kw in clean for kw in ['방금', 'just now', '실시간', 'live']):
        return 0
    if '오늘' in clean:
        return 3600 * 2
    if '어제' in clean:
        return 86400

    # 1. 절대 날짜 형식 (예: 2026. 9. 19. 또는 2026-09-19 또는 26. 9. 19.)
    date_match = re.search(r'(\d{2,4})[\.\-\/]\s*(\d{1,2})[\.\-\/]\s*(\d{1,2})', clean)
    if date_match:
        try:
            raw_y = int(date_match.group(1))
            y = (2000 + raw_y) if raw_y < 100 else raw_y
            m = int(date_match.group(2))
            d = int(date_match.group(3))
            pub_dt = datetime.datetime(y, m, d)
            diff = (datetime.datetime.now() - pub_dt).total_seconds()
            return max(0, int(diff))
        except Exception:
            pass

    # 2. 상대 시간 (숫자 + 단위)
    digits = re.findall(r'\d+', clean)
    n = int(digits[0]) if digits else 1

    if any(u in clean for u in ['초', 'sec', 'second']):
        return n
    if any(u in clean for u in ['분', 'min', 'minute']):
        return n * 60
    if any(u in clean for u in ['시간', 'hour', 'hr']):
        return n * 3600
    if any(u in clean for u in ['일', 'day']):
        return n * 86400
    if any(u in clean for u in ['주', 'week']):
        return n * 604800
    if any(u in clean for u in ['개월', '달', 'month']):
        return n * 2592000
    if any(u in clean for u in ['년', 'year', 'yr']):
        return n * 31536000

    return 999999999

def fetch_single_channel_feed(ch: ChannelItem) -> List[Dict[str, Any]]:
    ch_url = ch.url or ""
    ch_name = ch.name or ""

    target_ch_url = safe_youtube_url(ch_url)

    # 1. 초고속 직접 파싱 (유튜브 Initial Data를 분석하여 한국어 원본 제목, 시간, 조회수, 썸네일을 0.5초 만에 추출)
    if target_ch_url:
        try:
            req = urllib.request.Request(target_ch_url, headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
                'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7'
            })
            html = urllib.request.urlopen(req, timeout=5).read().decode('utf-8', errors='ignore')
            m = re.search(r'var ytInitialData = ({.*?});</script>', html)
            if m:
                data = json.loads(m.group(1))
                parsed_videos = []
                tabs = data.get('contents', {}).get('twoColumnBrowseResultsRenderer', {}).get('tabs', [])
                for tab in tabs:
                    tab_renderer = tab.get('tabRenderer', {})
                    if not tab_renderer.get('selected'):
                        continue
                    contents = tab_renderer.get('content', {}).get('richGridRenderer', {}).get('contents', [])
                    for item_idx, item in enumerate(contents):
                        rich_item = item.get('richItemRenderer', {}).get('content', {})
                        lockup = rich_item.get('lockupViewModel')
                        if not lockup:
                            continue
                        vid = lockup.get('contentId')
                        meta = lockup.get('metadata', {}).get('lockupMetadataViewModel', {})
                        title = meta.get('title', {}).get('content', '')
                        
                        # 1. 회원전용/멤버십/스폰서 유료 영상 완전 제외
                        lockup_str = json.dumps(lockup)
                        if any(kw in lockup_str for kw in ['BADGE_MEMBERS_ONLY', 'SPONSORSHIP_STAR', 'MEMBERS_ONLY', 'members-only', 'member_only']):
                            continue
                        if any(kw in title.lower() for kw in ['멤버십', '회원전용', '멤버 전용', 'rs 멤버', '회원 전용']):
                            continue

                        # 2. 쇼츠(Shorts) 태그 제외
                        if '#shorts' in title.lower():
                            continue
                        
                        content_image = lockup.get('contentImage', {}).get('thumbnailViewModel', {})
                        thumb_sources = content_image.get('image', {}).get('sources', [])
                        thumb = thumb_sources[-1].get('url') if thumb_sources else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                        
                        duration_text = ""
                        for ov in content_image.get('overlays', []):
                            for b in ov.get('thumbnailBottomOverlayViewModel', {}).get('badges', []):
                                duration_text = b.get('thumbnailBadgeViewModel', {}).get('text', '')

                        # 3. 쇼츠(Shorts) 길이 필터 (60초 이하 또는 SHORTS 배지 제외)
                        dur_sec = parse_duration_to_seconds(duration_text)
                        if duration_text.upper() == 'SHORTS' or (dur_sec > 0 and dur_sec <= 60):
                            continue
                        
                        meta_rows = meta.get('metadata', {}).get('contentMetadataViewModel', {}).get('metadataRows', [])
                        views_text = ""
                        time_text = ""
                        if meta_rows:
                            for p in meta_rows[0].get('metadataParts', []):
                                txt = p.get('text', {}).get('content', '')
                                if '조회수' in txt or 'views' in txt:
                                    views_text = txt.replace('조회수', '').replace('views', '').strip()
                                elif any(kw in txt for kw in ['전', 'ago', '스트리밍', '라이브', '오늘', '어제', '최초']):
                                    time_text = txt
                                elif not time_text:
                                    time_text = txt

                        if vid and title:
                            numeric_views = 0
                            if '만' in views_text:
                                try:
                                    numeric_views = int(float(re.findall(r'[\d\.]+', views_text)[0]) * 10000)
                                except Exception:
                                    pass
                            else:
                                digits = re.findall(r'\d+', views_text.replace(',', ''))
                                if digits:
                                    numeric_views = int(digits[0])

                            parsed_videos.append({
                                'id': vid,
                                'title': title,
                                'url': f"https://www.youtube.com/watch?v={vid}",
                                'channel_name': ch_name or "유튜브 채널",
                                'channel_url': target_ch_url,
                                'thumbnail': thumb,
                                'duration_text': duration_text,
                                'duration': dur_sec,
                                'views_text': views_text,
                                'view_count': numeric_views,
                                'time_text': time_text,
                                'published': time_text,
                                'channel_rank': item_idx,
                                'elapsed_seconds': parse_relative_time_to_seconds(time_text)
                            })
                if parsed_videos:
                    return parsed_videos
        except Exception:
            pass

    # 2. yt-dlp flat extraction (폴백)
    if target_ch_url:
        try:
            ydl_opts = {
                'extract_flat': True,
                'playlistend': 15,
                'quiet': True,
                'no_warnings': True,
                'no_check_certificates': True,
                'http_headers': {
                    'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7',
                    'Cookie': 'PREF=hl=ko&gl=KR;'
                }
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(target_ch_url, download=False)
                ch_title = ch_name or info.get("title") or "유튜브 채널"
                entries = info.get("entries") or []
                fallback_videos = []
                for idx, entry in enumerate(entries):
                    if not entry:
                        continue
                    if entry.get("_type") == "playlist":
                        continue
                    vid = entry.get("id") or ""
                    if not vid or vid.startswith("UC"):
                        continue
                    v_title = entry.get("title") or ""
                    if any(v_title.endswith(s) for s in [" - 동영상", " - 라이브", " - Shorts", " - Videos", " - Live"]):
                        continue
                    entry_str = json.dumps(entry)
                    if any(kw in entry_str for kw in ["BADGE_MEMBERS_ONLY", "SPONSORSHIP_STAR", "MEMBERS_ONLY", "members-only"]):
                        continue
                    if any(kw in v_title.lower() for kw in ["멤버십", "회원전용", "멤버 전용", "rs 멤버", "회원 전용", "#shorts"]):
                        continue

                    dur = entry.get("duration") or 0
                    if 0 < dur <= 60:
                        continue

                    thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                    if entry.get("thumbnails") and len(entry["thumbnails"]) > 0:
                        thumb = entry["thumbnails"][-1].get("url", thumb)

                    # 실제 타임스탬프 또는 날짜 기준 경과 시간 계산 (단순 idx*3600 배제)
                    entry_ts = entry.get("timestamp")
                    entry_date = str(entry.get("upload_date") or "")
                    if entry_ts:
                        elapsed = max(0, int(time.time() - entry_ts))
                    elif len(entry_date) == 8:
                        try:
                            dt = datetime.datetime.strptime(entry_date, "%Y%m%d")
                            elapsed = max(0, int((datetime.datetime.now() - dt).total_seconds()))
                        except Exception:
                            elapsed = 86400 * (idx + 1)
                    else:
                        elapsed = 86400 * (idx + 1)

                    fallback_videos.append({
                        "id": vid,
                        "title": v_title,
                        "url": entry.get("url") if entry.get("url") and "http" in entry.get("url") else f"https://www.youtube.com/watch?v={vid}",
                        "published": "",
                        "channel_name": ch_title,
                        "channel_url": target_ch_url,
                        "thumbnail": thumb,
                        "view_count": entry.get("view_count") or 0,
                        "duration": dur,
                        "duration_text": "",
                        "time_text": "",
                        "channel_rank": idx,
                        "elapsed_seconds": elapsed
                    })
                return fallback_videos
        except Exception:
            pass

    return []

@router.post("/feed")
def get_subscription_feed(req: FeedRequest):
    """
    등록된 여러 유튜브 채널의 최신 영상을 날짜/발행시간 순서를 최우선으로 통합 정렬합니다.
    동일한 날짜/시간대(예: 같은 1일 전, 2일 전)인 경우 특정 채널이 몰리지 않고 채널별로 고르게 교차(Interleaving) 배치합니다.
    """
    if not req.channels:
        return {
            "success": True,
            "videos": [],
            "total_count": 0,
            "has_more": False,
            "offset": 0,
            "limit": req.limit
        }

    cache_key = tuple(sorted((c.channel_id or c.url or "") for c in req.channels))
    cached = FEED_CACHE.get(cache_key)

    # 60초 이내 캐시 유효 (빠른 최신 상태 갱신 반영)
    if cached and (time.time() - cached.get("timestamp", 0) < 60):
        all_videos = cached.get("videos", [])
    else:
        with ThreadPoolExecutor(max_workers=min(10, len(req.channels))) as executor:
            channel_results = list(executor.map(fetch_single_channel_feed, req.channels))

        # 채널 결과 통합 및 고유 영상 ID 기준 중복 제거
        seen_ids = set()
        unique_videos = []
        for sub in channel_results:
            for v in sub:
                vid = v.get("id") or v.get("url")
                if vid and vid not in seen_ids:
                    seen_ids.add(vid)
                    unique_videos.append(v)
                elif not vid:
                    unique_videos.append(v)

        all_videos = unique_videos
        
        # [정렬 핵심 로직]: 사용자 지시 "날짜 순서 > 채널 목록 순서"
        # 1. 1차 기준: elapsed_seconds (경과 초가 적을수록 최신)
        # 2. 2차 기준: channel_rank (동일한 시간대/날짜일 때 채널 내 최신 순번 0, 1, 2... 순으로 각 채널 영상이 공평하게 교차되도록 정렬)
        all_videos.sort(key=lambda x: (
            x.get("elapsed_seconds", 999999999),
            x.get("channel_rank", 0)
        ))
        
        FEED_CACHE[cache_key] = {
            "timestamp": time.time(),
            "videos": all_videos
        }

    offset = req.offset or 0
    limit = req.limit or 10
    sliced = all_videos[offset : offset + limit]
    has_more = len(all_videos) > (offset + limit)

    return {
        "success": True,
        "videos": sliced,
        "total_count": len(all_videos),
        "has_more": has_more,
        "offset": offset,
        "limit": limit
    }

@router.get("/download")
def download_video(url: str, format_type: str = "mp4", background_tasks: BackgroundTasks = None):
    """
    선택한 유튜브 포맷(mp4 비디오 또는 mp3 오디오)으로 변환/다운로드하여 스트리밍 파일을 반환합니다.
    - 최신 yt-dlp 기본 클라이언트 전략을 우선 사용하고, 실패 시 다중 클라이언트(tv_embedded/web_safari/mweb → android/ios) 폴백
    - 서버에 youtube_cookies.txt(또는 YOUTUBE_COOKIES_FILE)가 있으면 자동 연동
    """
    if not url:
        raise HTTPException(status_code=400, detail="유효한 유튜브 URL이 필요합니다.")

    temp_dir = tempfile.gettempdir()
    out_tmpl = os.path.join(temp_dir, 'guma_yt_%(id)s.%(ext)s')
    cookiefile = _get_youtube_cookiefile()

    base_ydl_opts: Dict[str, Any] = {
        'outtmpl': out_tmpl,
        'quiet': True,
        'no_warnings': True,
        'no_check_certificates': True,
        'extractor_args': {
            'youtube': {
                'lang': ['ko']
            }
        }
    }
    if cookiefile:
        base_ydl_opts['cookiefile'] = cookiefile

    is_mp3 = (format_type.lower() == "mp3")
    if is_mp3:
        primary_opts = {
            **base_ydl_opts,
            'format': 'bestaudio[ext=m4a]/bestaudio/best',
        }
        if FFMPEG_PATH:
            primary_opts['ffmpeg_location'] = FFMPEG_PATH
            primary_opts['postprocessors'] = [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }]
        media_type = "audio/mpeg"
        default_ext = "mp3"
    else:
        # mp4 format: 1080p/720p 고화질 우선 결합
        primary_opts = {
            **base_ydl_opts,
            'format': 'bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best',
            'merge_output_format': 'mp4',
        }
        if FFMPEG_PATH:
            primary_opts['ffmpeg_location'] = FFMPEG_PATH

        media_type = "video/mp4"
        default_ext = "mp4"

    # 3단계 클라이언트 폴백 전략: (1) yt-dlp 최신 기본 전략 → (2) tv_embedded/web_safari/mweb → (3) android/ios 안전 폴백
    attempts = [
        ("1차(기본 전략)", primary_opts),
        ("2차(tv/web_safari/mweb)", {
            **primary_opts,
            'format': 'ba/bestaudio/best' if is_mp3 else 'best[height<=1080]/bestvideo*+bestaudio/best',
            'extractor_args': {
                'youtube': {
                    'player_client': ['tv_embedded', 'web_safari', 'mweb'],
                    'lang': ['ko']
                }
            }
        }),
        ("3차(android/ios 안전 폴백)", {
            **primary_opts,
            'format': 'ba/bestaudio/best' if is_mp3 else '18/best[height<=1080]/best',
            'extractor_args': {
                'youtube': {
                    'player_client': ['android', 'ios'],
                    'lang': ['ko']
                }
            }
        }),
    ]

    try:
        info = None
        downloaded_file = ""
        last_err: Optional[Exception] = None

        for label, opts in attempts:
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    downloaded_file = ydl.prepare_filename(info)
                break
            except Exception as attempt_err:
                last_err = attempt_err
                print(f"[YouTube] {label} 다운로드 실패: {attempt_err}")
                # 멤버십 전용 영상은 재시도 불필요
                if any(k in str(attempt_err) for k in ["회원 전용", "가입하여", "subscriber_only", "members-only", "Join this channel"]):
                    raise attempt_err

        if info is None:
            raise last_err or RuntimeError("유튜브 영상 추출에 실패했습니다.")

        title = info.get("title", "video").replace("/", "_").replace("\\", "_")

        # mp3/mp4 병합 후 최종 확장자 보정
        if is_mp3 and FFMPEG_PATH:
            base_name, _ = os.path.splitext(downloaded_file)
            if os.path.exists(base_name + ".mp3"):
                downloaded_file = base_name + ".mp3"
        elif not is_mp3:
            base_name, _ = os.path.splitext(downloaded_file)
            if os.path.exists(base_name + ".mp4"):
                downloaded_file = base_name + ".mp4"

        if not downloaded_file or not os.path.exists(downloaded_file):
            # 백업 탐색
            video_id = info.get("id", "")
            files = [os.path.join(temp_dir, f) for f in os.listdir(temp_dir) if f.startswith(f"guma_yt_{video_id}")]
            if files:
                downloaded_file = files[0]
            else:
                raise HTTPException(status_code=500, detail="다운로드된 파일을 찾을 수 없습니다.")

        clean_filename = f"{title}.{default_ext}"
        quoted_filename = urllib.parse.quote(clean_filename)

        # 백그라운드 태스크로 파일 전송 후 임시 파일 자동 삭제
        if background_tasks:
            background_tasks.add_task(cleanup_file, downloaded_file)

        return FileResponse(
            path=downloaded_file,
            filename=clean_filename,
            media_type=media_type,
            headers={
                "Content-Disposition": f"attachment; filename=\"{quoted_filename}\"; filename*=UTF-8''{quoted_filename}"
            }
        )

    except HTTPException:
        raise
    except Exception as e:
        err_msg = str(e)
        print(f"[YouTube Download Error]: {err_msg}")

        if any(k in err_msg for k in ["회원 전용", "가입하여", "subscriber_only", "members-only", "Join this channel"]):
            raise HTTPException(
                status_code=403,
                detail="유튜브 다운로드 불가: 이 영상은 채널 유료 회원(멤버십) 전용 콘텐츠입니다. 유료 가입자 전용 영상은 일반 다운로드가 지원되지 않습니다."
            )

        if any(k in err_msg for k in ["봇이 아님", "Sign in to confirm", "confirm you’re not a bot", "confirm you're not a bot"]):
            raise HTTPException(
                status_code=403,
                detail="유튜브 봇 확인(로그인) 요구: 서버에 youtube_cookies.txt를 배치하거나 yt-dlp를 최신 버전으로 업데이트해 주세요."
            )

        if "Requested format is not available" in err_msg:
            raise HTTPException(
                status_code=502,
                detail="유튜브 포맷 추출 실패: 서버의 yt-dlp를 최신 버전으로 업데이트(pip install -U yt-dlp)해 주세요."
            )

        raise HTTPException(status_code=500, detail=f"유튜브 다운로드 실패: {err_msg}")


# ==============================================================================
# 장시간/대용량 유튜브 영상 안정화 비동기 Job 다운로드 API
# (Cloudflare 100초 타임아웃 및 fetch/Blob Failed to fetch 원천 차단)
# ==============================================================================
DOWNLOAD_JOBS: Dict[str, Dict[str, Any]] = {}
DOWNLOAD_JOBS_LOCK = threading.Lock()
JOB_TTL_SECONDS = 1800  # 완료/실패 후 30분 보관 (브라우저 이어받기/재시도 지원)


class DownloadStartRequest(BaseModel):
    url: str
    format_type: str = "mp4"


def _prune_old_jobs():
    """30분 이상 경과한 완료/실패 다운로드 작업과 임시 파일을 정리합니다."""
    now = time.time()
    to_delete = []
    with DOWNLOAD_JOBS_LOCK:
        for jid, job in list(DOWNLOAD_JOBS.items()):
            if job.get("status") in ("ready", "error") and (now - job.get("updated_at", now) > JOB_TTL_SECONDS):
                to_delete.append((jid, job.get("file_path", "")))
                del DOWNLOAD_JOBS[jid]
    for _, fpath in to_delete:
        if fpath and os.path.exists(fpath):
            cleanup_file(fpath)


def _normalize_youtube_url(url: str) -> str:
    """불필요한 재생목록/트래킹 파라미터를 제거해 단일 영상 표준 URL로 정규화합니다."""
    raw = (url or "").strip()
    m = re.search(r'(?:v=|/shorts/|youtu\.be/|/embed/)([a-zA-Z0-9_-]{11})', raw)
    if m:
        return f"https://www.youtube.com/watch?v={m.group(1)}"
    return raw


def _format_yt_error(err_msg: str) -> str:
    """yt-dlp 예외 메시지를 실제 원인에 맞게 사용자 친화적으로 변환합니다."""
    low = err_msg.lower()
    if any(k in err_msg for k in ["회원 전용", "가입하여", "subscriber_only", "members-only", "Join this channel"]):
        return "유튜브 다운로드 불가: 이 영상은 채널 유료 회원(멤버십) 전용 콘텐츠입니다."
    if any(k in err_msg for k in ["봇이 아님", "Sign in to confirm", "confirm you’re not a bot", "confirm you're not a bot"]):
        return "유튜브 봇 확인(로그인) 요구: 서버에 youtube_cookies.txt를 배치하거나 잠시 후 다시 시도해 주세요."
    if any(k in low for k in ["429", "too many requests", "rate limit", "http error 403"]):
        return "유튜브 서버 일시적 요청 제한(403/429)이 발생했습니다. 잠시 후 다시 시도해 주세요."
    if any(k in low for k in ["timed out", "timeout", "connection reset", "temporarily unavailable", "urlopen error"]):
        return "유튜브 서버 응답이 일시적으로 지연되었습니다. 잠시 후 다시 시도해 주세요."
    if "requested format is not available" in low:
        return "유튜브 영상 스트림을 일시적으로 가져오지 못했습니다. 잠시 후 다시 시도해 주세요. (특정 영상 제한 또는 일시적 응답 오류)"
    return f"유튜브 다운로드 실패: {err_msg}"


def _build_download_attempts(out_tmpl: str, is_mp3: bool, cookiefile: Optional[str], progress_hooks=None) -> List[tuple]:
    """
    간헐적 YouTube 스트림 추출 실패를 서버 내부에서 자동 극복하기 위한
    4단계 클라이언트 + 포맷 폴백 및 쿨다운(백오프) 전략을 생성합니다.
    반환: [(라벨, 대기초, ydl_opts), ...]
    """
    base_opts: Dict[str, Any] = {
        'outtmpl': out_tmpl,
        'quiet': True,
        'no_warnings': True,
        'no_check_certificates': True,
        'cachedir': False,
        'retries': 5,
        'fragment_retries': 5,
        'extractor_retries': 5,
        'socket_timeout': 20,
    }
    if progress_hooks:
        base_opts['progress_hooks'] = progress_hooks
    if cookiefile:
        base_opts['cookiefile'] = cookiefile

    if is_mp3:
        primary_opts: Dict[str, Any] = {
            **base_opts,
            'format': 'bestaudio[ext=m4a]/bestaudio/best',
        }
        if FFMPEG_PATH:
            primary_opts['ffmpeg_location'] = FFMPEG_PATH
            primary_opts['postprocessors'] = [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }]
        fallback_fmt_mid = 'ba/bestaudio/best'
        fallback_fmt_any = 'ba/bestaudio/best'
    else:
        primary_opts = {
            **base_opts,
            'format': 'bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best',
            'merge_output_format': 'mp4',
        }
        if FFMPEG_PATH:
            primary_opts['ffmpeg_location'] = FFMPEG_PATH
        fallback_fmt_mid = 'bestvideo[height<=1080]+bestaudio/best[height<=1080]/b/bv*+ba/best'
        fallback_fmt_any = 'b/bv*+ba/best'

    return [
        ("1차(기본 전략)", 0.0, primary_opts),
        ("2차(android_vr/tv)", 1.5, {
            **primary_opts,
            'format': fallback_fmt_mid,
            'extractor_args': {
                'youtube': {
                    'player_client': ['android_vr', 'tv'],
                }
            }
        }),
        ("3차(web_safari/mweb)", 2.0, {
            **primary_opts,
            'format': fallback_fmt_any,
            'extractor_args': {
                'youtube': {
                    'player_client': ['web_safari', 'mweb'],
                }
            }
        }),
        ("4차(기본 전략 무제한 재시도)", 2.5, {
            **primary_opts,
            'format': fallback_fmt_any,
        }),
    ]


def _cleanup_job_temp_files(temp_dir: str, prefix: str):
    """이전 시도에서 남은 .part 등 부분 임시 파일을 정리합니다."""
    try:
        for fname in os.listdir(temp_dir):
            if fname.startswith(prefix):
                cleanup_file(os.path.join(temp_dir, fname))
    except Exception:
        pass


def _update_job(job_id: str, **kwargs):
    with DOWNLOAD_JOBS_LOCK:
        if job_id in DOWNLOAD_JOBS:
            DOWNLOAD_JOBS[job_id].update(kwargs)
            DOWNLOAD_JOBS[job_id]["updated_at"] = time.time()


def _run_youtube_download_job(job_id: str, url: str, format_type: str):
    """백그라운드 워커 스레드에서 yt-dlp 추출 및 ffmpeg 병합을 4단계 자동 재시도로 안정 실행합니다."""
    clean_url = _normalize_youtube_url(url)
    temp_dir = tempfile.gettempdir()
    file_prefix = f"guma_yt_{job_id}_"
    out_tmpl = os.path.join(temp_dir, f'{file_prefix}%(id)s.%(ext)s')
    cookiefile = _get_youtube_cookiefile()
    is_mp3 = (format_type.lower() == "mp3")
    media_type = "audio/mpeg" if is_mp3 else "video/mp4"
    default_ext = "mp3" if is_mp3 else "mp4"

    def progress_hook(d: Dict[str, Any]):
        st = d.get("status")
        if st == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            pct = int(min(99, round((downloaded / total) * 100))) if total > 0 else 0
            _update_job(job_id, status="downloading", progress=pct, stage=f"서버 다운로드 중... ({pct}%)")
        elif st == "finished":
            _update_job(job_id, status="merging", progress=99, stage="영상/오디오 병합 중...")

    attempts = _build_download_attempts(out_tmpl, is_mp3, cookiefile, progress_hooks=[progress_hook])

    try:
        _update_job(job_id, status="downloading", progress=0, stage="영상 정보 추출 중...")
        info = None
        downloaded_file = ""
        attempt_errors: List[str] = []

        for idx, (label, delay_sec, opts) in enumerate(attempts, start=1):
            if delay_sec > 0:
                _update_job(job_id, status="downloading", progress=0, stage=f"자동 재시도 중 ({idx}/{len(attempts)})...")
                time.sleep(delay_sec)
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(clean_url, download=True)
                    downloaded_file = ydl.prepare_filename(info)
                break
            except Exception as attempt_err:
                err_str = str(attempt_err)
                attempt_errors.append(f"{label}: {err_str}")
                print(f"[YouTube Job {job_id}] {label} 실패: {err_str}")
                _cleanup_job_temp_files(temp_dir, file_prefix)
                # 멤버십 전용 영상은 재시도 불필요
                if any(k in err_str for k in ["회원 전용", "가입하여", "subscriber_only", "members-only", "Join this channel"]):
                    raise attempt_err

        if info is None:
            # 1차 원인과 마지막 원인을 종합해 정확한 메시지 생성 (3차 폴백 오류로 1차 진짜 원인이 가려지지 않도록 함)
            primary_err = attempt_errors[0] if attempt_errors else "유튜브 영상 추출에 실패했습니다."
            raise RuntimeError(primary_err)

        title = info.get("title", "video").replace("/", "_").replace("\\", "_")

        if is_mp3 and FFMPEG_PATH:
            base_name, _ = os.path.splitext(downloaded_file)
            if os.path.exists(base_name + ".mp3"):
                downloaded_file = base_name + ".mp3"
        elif not is_mp3:
            base_name, _ = os.path.splitext(downloaded_file)
            if os.path.exists(base_name + ".mp4"):
                downloaded_file = base_name + ".mp4"

        if not downloaded_file or not os.path.exists(downloaded_file):
            files = [
                os.path.join(temp_dir, f) for f in os.listdir(temp_dir)
                if f.startswith(file_prefix) and not f.endswith(".part")
            ]
            if files:
                downloaded_file = files[0]
            else:
                raise RuntimeError("다운로드된 결과 파일을 찾을 수 없습니다.")

        clean_filename = f"{title}.{default_ext}"
        _update_job(
            job_id,
            status="ready",
            progress=100,
            stage="준비 완료!",
            file_path=downloaded_file,
            filename=clean_filename,
            media_type=media_type,
        )
    except Exception as e:
        err_msg = _format_yt_error(str(e))
        print(f"[YouTube Job {job_id} Error]: {e}")
        _update_job(job_id, status="error", stage="오류 발생", error=err_msg)


@router.post("/download/start")
def start_download_job(req: DownloadStartRequest):
    """비동기 유튜브 다운로드 작업을 백그라운드에서 시작하고 즉시 job_id를 반환합니다."""
    if not req.url:
        raise HTTPException(status_code=400, detail="유효한 유튜브 URL이 필요합니다.")

    _prune_old_jobs()
    job_id = uuid.uuid4().hex[:12]
    now = time.time()
    with DOWNLOAD_JOBS_LOCK:
        DOWNLOAD_JOBS[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "progress": 0,
            "stage": "작업 대기 중...",
            "file_path": "",
            "filename": "",
            "media_type": "video/mp4",
            "error": "",
            "created_at": now,
            "updated_at": now,
        }

    t = threading.Thread(
        target=_run_youtube_download_job,
        args=(job_id, req.url, req.format_type),
        daemon=True,
        name=f"yt-dl-{job_id}"
    )
    t.start()
    return {"success": True, "job_id": job_id}


@router.get("/download/status/{job_id}")
def get_download_job_status(job_id: str):
    """비동기 유튜브 다운로드 작업의 현재 진행 상태를 반환합니다."""
    with DOWNLOAD_JOBS_LOCK:
        job = DOWNLOAD_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="다운로드 작업을 찾을 수 없습니다.")
        return {
            "job_id": job["job_id"],
            "status": job["status"],
            "progress": job["progress"],
            "stage": job["stage"],
            "filename": job["filename"],
            "error": job["error"],
        }


@router.get("/download/file/{job_id}")
def get_download_job_file(job_id: str):
    """준비가 완료된 유튜브 파일을 브라우저 네이티브 다운로드(Range 이어받기 지원)로 전송합니다."""
    with DOWNLOAD_JOBS_LOCK:
        job = DOWNLOAD_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="만료되었거나 존재하지 않는 다운로드 작업입니다.")
        status = job["status"]
        file_path = job["file_path"]
        filename = job["filename"]
        media_type = job["media_type"]

    if status != "ready" or not file_path or not os.path.isfile(file_path):
        raise HTTPException(status_code=400, detail="아직 파일이 준비되지 않았습니다.")

    quoted_filename = urllib.parse.quote(filename)
    return FileResponse(
        path=file_path,
        filename=filename,
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename=\"{quoted_filename}\"; filename*=UTF-8''{quoted_filename}",
            "Cache-Control": "no-store",
        }
    )


# ==============================================================================
# 광고 없는 실시간 유튜브 스트리밍 프록시 API (HTTP Range 탐색 100% 지원)
# ==============================================================================
STREAM_URL_CACHE: Dict[str, Dict[str, Any]] = {}
STREAM_CACHE_LOCK = threading.Lock()
STREAM_CACHE_TTL = 1800  # 30분 캐시 (탐색/Seek 시 재추출 없이 즉시 반응)


def _resolve_stream_info(clean_url: str, force_refresh: bool = False) -> Dict[str, Any]:
    """영상+오디오 합본(Progressive) 스트림 직링크를 추출하고 30분간 캐싱합니다."""
    now = time.time()
    if not force_refresh:
        with STREAM_CACHE_LOCK:
            cached = STREAM_URL_CACHE.get(clean_url)
            if cached and cached.get("expires_at", 0) > now:
                return cached

    cookiefile = _get_youtube_cookiefile()
    base_opts: Dict[str, Any] = {
        'quiet': True,
        'no_warnings': True,
        'no_check_certificates': True,
        'cachedir': False,
        'extractor_retries': 3,
        'socket_timeout': 15,
        'format': 'best[ext=mp4][vcodec!=none][acodec!=none]/best[vcodec!=none][acodec!=none]/18/best',
    }
    if cookiefile:
        base_opts['cookiefile'] = cookiefile

    # android_vr / tv 클라이언트는 PO Token 없이도 4MB 이후 전체 구간 Range 요청이 안정적
    attempts = [
        ("android_vr/tv", {
            **base_opts,
            'extractor_args': {'youtube': {'player_client': ['android_vr', 'tv']}}
        }),
        ("web_safari/mweb", {
            **base_opts,
            'extractor_args': {'youtube': {'player_client': ['web_safari', 'mweb']}}
        }),
        ("기본 전략", base_opts),
    ]

    last_err = None
    for label, opts in attempts:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(clean_url, download=False)
                stream_url = info.get("url")
                if not stream_url:
                    # requested_formats 또는 formats에서 합본 스트림 탐색
                    fmts = info.get("formats") or []
                    prog = [
                        f for f in fmts
                        if f.get("url") and f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none")
                    ]
                    if prog:
                        prog.sort(key=lambda x: (x.get("height") or 0, x.get("tbr") or 0), reverse=True)
                        stream_url = prog[0]["url"]
                        info = prog[0]
                if stream_url:
                    ext = (info.get("ext") or "mp4").lower()
                    ctype = "video/mp4" if ext == "mp4" else (f"video/{ext}" if ext in ("webm", "ogg") else "video/mp4")
                    result = {
                        "stream_url": stream_url,
                        "http_headers": info.get("http_headers") or {},
                        "content_type": ctype,
                        "expires_at": now + STREAM_CACHE_TTL,
                    }
                    with STREAM_CACHE_LOCK:
                        STREAM_URL_CACHE[clean_url] = result
                    return result
        except Exception as e:
            last_err = e
            print(f"[YouTube Stream] {label} 추출 실패: {e}")

    raise HTTPException(status_code=502, detail=_format_yt_error(str(last_err or "스트림 URL 추출 실패")))


@router.get("/stream")
def stream_youtube_video(url: str, request: Request):
    """
    유튜브 영상을 디스크 저장 없이 실시간 프록시 스트리밍합니다.
    - 1MB 단위 청크를 백엔드에서 안전하게 완독한 뒤 HTTP 206 Partial Content로 반환하여
      전송 도중 YouTube 연결 끊김에 의한 Cloudflare 502 오류를 원천 차단합니다.
    """
    if not url:
        raise HTTPException(status_code=400, detail="유효한 유튜브 URL이 필요합니다.")

    clean_url = _normalize_youtube_url(url)
    raw_range = (request.headers.get("range") or "").strip()

    # 1MB 단위 청크: YouTube 4MB 제한·Cloudflare 502 방지 및 빠른 구간 탐색(Seek) 최적화
    MAX_CHUNK_BYTES = 1 * 1024 * 1024

    start_byte = 0
    end_byte: Optional[int] = None
    if raw_range.startswith("bytes="):
        spec = raw_range[6:].split(",")[0].strip()
        if "-" in spec:
            s_part, e_part = spec.split("-", 1)
            if s_part.strip().isdigit():
                start_byte = int(s_part.strip())
            if e_part.strip().isdigit():
                end_byte = int(e_part.strip())

    if end_byte is None or (end_byte - start_byte + 1) > MAX_CHUNK_BYTES:
        end_byte = start_byte + MAX_CHUNK_BYTES - 1

    chunked_range = f"bytes={start_byte}-{end_byte}"

    def fetch_chunk(stream_info: Dict[str, Any]):
        hdrs = dict(stream_info.get("http_headers") or {})
        hdrs.setdefault(
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        )
        hdrs["Range"] = chunked_range
        r = requests.get(stream_info["stream_url"], headers=hdrs, timeout=20)
        try:
            data = r.content
            return r.status_code, dict(r.headers), data
        finally:
            r.close()

    last_err_detail = ""
    for attempt in range(2):
        force = (attempt > 0)
        stream_info = _resolve_stream_info(clean_url, force_refresh=force)
        try:
            status_code, up_headers, body = fetch_chunk(stream_info)
        except Exception as e:
            last_err_detail = str(e)
            continue

        if status_code in (200, 206) and body:
            resp_headers: Dict[str, str] = {
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Content-Length": str(len(body)),
            }
            cr = up_headers.get("Content-Range") or up_headers.get("content-range")
            if cr:
                resp_headers["Content-Range"] = cr

            media_type = (
                up_headers.get("Content-Type")
                or up_headers.get("content-type")
                or stream_info.get("content_type", "video/mp4")
            )
            return Response(
                content=body,
                status_code=status_code,
                media_type=media_type,
                headers=resp_headers,
            )

        last_err_detail = f"HTTP {status_code}"
        if status_code not in (403, 410, 429, 500, 502, 503):
            break

    raise HTTPException(status_code=502, detail=f"유튜브 스트림 연결 실패 ({last_err_detail})")




