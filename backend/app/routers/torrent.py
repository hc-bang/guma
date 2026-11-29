"""
GUMA™ Torrent Downloader API Router
.torrent 파일 업로드, 실시간 상태 조회, 다운로드 취소 및 완료 파일 브라우저 스트리밍
"""

import os
import time
import zlib
import struct
import urllib.parse
from typing import Dict, Any, Iterator, List, Tuple
from fastapi import APIRouter, UploadFile, File, HTTPException
from fastapi.responses import FileResponse, StreamingResponse

from pydantic import BaseModel

try:
    from app.services import aria2_service
except ImportError:
    from backend.app.services import aria2_service

router = APIRouter(prefix="/api/torrent", tags=["Torrent Downloader"])


def _dos_datetime(mtime: float) -> Tuple[int, int]:
    """UNIX 타임스탬프를 ZIP 표준 DOS (time, date) 16비트 정수로 변환합니다."""
    lt = time.localtime(mtime)
    year = max(1980, min(2107, lt.tm_year))
    dos_time = (lt.tm_hour << 11) | (lt.tm_min << 5) | (lt.tm_sec // 2)
    dos_date = ((year - 1980) << 9) | (lt.tm_mon << 5) | lt.tm_mday
    return dos_time, dos_date


def _stream_zip64_directory(parent_dir: str, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
    """
    임시 파일(/tmp) 생성 및 CPU 압축 지연 없이 디렉터리 전체를
    표준 ZIP64 무압축(ZIP_STORED) 스트림으로 실시간 전송하는 제너레이터.
    - 4GB 이상(19GB, 100GB 등) 초대용량 폴더 100% 지원
    - 클릭 즉시 첫 바이트 응답 시작 (Cloudflare 100초 타임아웃 완벽 방지)
    - /tmp 임시 디스크 사용량 0바이트, 메모리 사용량 ~1MB 고정
    """
    base_parent = os.path.dirname(parent_dir)
    entries: List[Tuple[str, str]] = []
    for root, _, files in os.walk(parent_dir):
        for fname in sorted(files):
            full_path = os.path.join(root, fname)
            if os.path.isfile(full_path):
                rel_path = os.path.relpath(full_path, base_parent).replace("\\", "/")
                entries.append((full_path, rel_path))

    offset = 0
    central_records: List[bytes] = []
    flags = (1 << 3) | (1 << 11)  # Bit 3: Data Descriptor, Bit 11: UTF-8 파일명

    for full_path, arcname in entries:
        name_bytes = arcname.encode("utf-8")
        try:
            st = os.stat(full_path)
            dos_time, dos_date = _dos_datetime(st.st_mtime)
        except OSError:
            dos_time, dos_date = _dos_datetime(time.time())

        local_header_offset = offset

        # ZIP64 Local File Header (Data Descriptor와 함께 사용 시 0xFFFFFFFF 마커 + 16B ZIP64 Extra)
        zip64_local_extra = struct.pack("<HHQQ", 0x0001, 16, 0, 0)
        local_header = struct.pack(
            "<4sHHHHHIIIHH",
            b"PK\x03\x04",
            45,                  # version needed (4.5 = ZIP64)
            flags,
            0,                   # compression method (0 = ZIP_STORED 무압축)
            dos_time,
            dos_date,
            0,                   # crc32 (Data Descriptor에서 제공)
            0xFFFFFFFF,          # compressed size -> ZIP64
            0xFFFFFFFF,          # uncompressed size -> ZIP64
            len(name_bytes),
            len(zip64_local_extra),
        ) + name_bytes + zip64_local_extra

        yield local_header
        offset += len(local_header)

        # 파일 본문 청크 스트리밍 + 실시간 CRC32 계산
        crc = 0
        file_size = 0
        with open(full_path, "rb") as fp:
            while True:
                chunk = fp.read(chunk_size)
                if not chunk:
                    break
                crc = zlib.crc32(chunk, crc)
                file_size += len(chunk)
                yield chunk
                offset += len(chunk)

        crc &= 0xFFFFFFFF

        # ZIP64 Data Descriptor (64비트 크기 2개 포함: 총 24바이트)
        data_descriptor = struct.pack("<4sIQQ", b"PK\x07\x08", crc, file_size, file_size)
        yield data_descriptor
        offset += len(data_descriptor)

        # Central Directory File Header (ZIP64 Extra: uncompressed, compressed, local_header_offset)
        zip64_cd_extra = struct.pack(
            "<HHQQQ", 0x0001, 24, file_size, file_size, local_header_offset
        )
        cd_record = struct.pack(
            "<4sHHHHHHIIIHHHHHII",
            b"PK\x01\x02",
            45,                  # version made by
            45,                  # version needed (ZIP64)
            flags,
            0,                   # compression method (0 = ZIP_STORED)
            dos_time,
            dos_date,
            crc,
            0xFFFFFFFF,          # compressed size -> ZIP64 extra
            0xFFFFFFFF,          # uncompressed size -> ZIP64 extra
            len(name_bytes),
            len(zip64_cd_extra),
            0,                   # comment length
            0,                   # disk number start
            0,                   # internal file attributes
            0,                   # external file attributes
            0xFFFFFFFF,          # local header offset -> ZIP64 extra
        ) + name_bytes + zip64_cd_extra
        central_records.append(cd_record)

    cd_start_offset = offset
    cd_size = 0
    for rec in central_records:
        yield rec
        cd_size += len(rec)
    offset += cd_size

    entry_count = len(central_records)
    zip64_eocd_offset = offset

    # ZIP64 End of Central Directory Record (56바이트)
    zip64_eocd = struct.pack(
        "<4sQHHIIQQQQ",
        b"PK\x06\x06",
        44,                      # remaining size
        45,                      # version made by
        45,                      # version needed
        0,                       # disk number
        0,                       # disk with CD start
        entry_count,
        entry_count,
        cd_size,
        cd_start_offset,
    )
    yield zip64_eocd

    # ZIP64 End of Central Directory Locator (20바이트)
    zip64_locator = struct.pack(
        "<4sIQI",
        b"PK\x06\x07",
        0,                       # disk with ZIP64 EOCD
        zip64_eocd_offset,
        1,                       # total disks
    )
    yield zip64_locator

    # Standard End of Central Directory Record (22바이트)
    eocd = struct.pack(
        "<4sHHHHIIH",
        b"PK\x05\x06",
        0,
        0,
        min(entry_count, 0xFFFF),
        min(entry_count, 0xFFFF),
        min(cd_size, 0xFFFFFFFF),
        min(cd_start_offset, 0xFFFFFFFF),
        0,
    )
    yield eocd


from starlette.concurrency import run_in_threadpool

@router.post("/upload")
async def upload_torrent(file: UploadFile = File(...)):
    """
    .torrent 파일을 업로드받아 aria2c 다운로드 큐에 등록합니다.
    클라이언트가 업로드한 원본 .torrent 파일 바이트는 엔진에 전달된 즉시 메모리에서 소멸됩니다.
    """
    if not file.filename.lower().endswith(".torrent"):
        raise HTTPException(status_code=400, detail="유효한 .torrent 파일만 업로드할 수 있습니다.")

    try:
        content = await file.read()
        if not content or len(content) < 10:
            raise HTTPException(status_code=400, detail="토렌트 파일 내용이 비어 있거나 손상되었습니다.")

        # 메인 이벤트 루프 블로킹 방지를 위해 백그라운드 워커 스레드풀에서 안전하게 격리 실행
        res = await run_in_threadpool(aria2_service.add_torrent_bytes, content, original_filename=file.filename)
        gid = res.get("gid", "")
        is_dup = res.get("is_duplicate", False)
        status = res.get("task") or (await run_in_threadpool(aria2_service.get_task_status, gid) if gid else None)

        return {
            "success": True,
            "is_duplicate": is_dup,
            "gid": gid,
            "filename": file.filename,
            "task": status,
            "message": "이미 다운로드 목록에 등록되어 있는 토렌트입니다." if is_dup else "토렌트 다운로드가 시작되었습니다."
        }
    except Exception as e:
        err_msg = str(e)
        print(f"[Torrent Upload Error]: {err_msg}")
        raise HTTPException(status_code=500, detail=f"토렌트 등록 실패: {err_msg}")


@router.get("/status")
def get_all_torrent_status():
    """전체 작업 목록과 글로벌 다운로드/업로드 속도 현황을 반환합니다."""
    return aria2_service.get_all_tasks()


@router.get("/status/{gid}")
def get_single_torrent_status(gid: str):
    """특정 토렌트 작업의 실시간 진행률, 속도, 피어 수를 반환합니다."""
    task = aria2_service.get_task_status(gid)
    if not task:
        raise HTTPException(status_code=404, detail="해당 작업을 찾을 수 없습니다.")
    return task


@router.post("/cancel/{gid}")
def cancel_torrent_task(gid: str):
    """토렌트 다운로드 작업을 취소 또는 삭제 요청하고 백그라운드 워커에서 비동기 정리합니다."""
    res = aria2_service.request_cancel_or_delete_task(gid)
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("message", "작업 취소/삭제에 실패했습니다."))
    return res


@router.get("/download/{gid}")
def download_completed_torrent(gid: str):
    """
    다운로드가 완료된 콘텐츠를 브라우저로 즉시 스트리밍 전송합니다.
    - 다중 파일/폴더: 임시 디스크(/tmp)를 사용하지 않는 무압축 ZIP64 실시간 스트리밍 (클릭 즉시 다운로드 시작, 4GB+ 지원)
    - 단일 파일: HTTP Range 이어받기를 지원하는 FileResponse 스트리밍
    - 전송 중 네트워크 끊김 시 재시도를 위해 원본은 자동 삭제하지 않으며, 사용자가 화면의 '삭제' 버튼으로 직접 정리합니다.
    """
    task = aria2_service.get_task_status(gid)
    if not task:
        raise HTTPException(status_code=404, detail="작업을 찾을 수 없습니다.")

    if task.get("status") != "complete":
        raise HTTPException(status_code=400, detail=f"아직 다운로드가 완료되지 않았습니다. (현재 상태: {task.get('status')})")

    file_path = task.get("file_path", "")
    if not file_path or not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="서버에 다운로드된 실제 결과물 파일을 찾을 수 없습니다.")

    is_dir = task.get("is_directory", False) or os.path.isdir(file_path)

    # 1. 다중 파일 또는 디렉터리인 경우: 임시 파일 없는 실시간 무압축 ZIP64 스트리밍
    if is_dir:
        parent_dir = file_path if os.path.isdir(file_path) else os.path.dirname(file_path)
        folder_name = task.get("name") or os.path.basename(parent_dir)
        zip_filename = f"{folder_name}.zip"
        quoted_zipname = urllib.parse.quote(zip_filename)

        return StreamingResponse(
            _stream_zip64_directory(parent_dir),
            media_type="application/zip",
            headers={
                "Content-Disposition": f"attachment; filename=\"{quoted_zipname}\"; filename*=UTF-8''{quoted_zipname}",
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            }
        )

    # 2. 단일 파일인 경우: 원본 파일 그대로 스트리밍 전송 (Range 이어받기 지원)
    if os.path.isfile(file_path):
        filename = os.path.basename(file_path)
        quoted_filename = urllib.parse.quote(filename)

        return FileResponse(
            path=file_path,
            filename=filename,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f"attachment; filename=\"{quoted_filename}\"; filename*=UTF-8''{quoted_filename}",
                "Cache-Control": "no-store",
            }
        )

    raise HTTPException(status_code=404, detail="전송 가능한 파일을 찾을 수 없습니다.")


@router.get("/download/{gid}/file/{file_index}")
def download_single_torrent_file(gid: str, file_index: int):
    """
    다중 파일 토렌트(폴더) 내부의 특정 개별 파일을 직접 스트리밍 다운로드합니다.
    FileResponse 기반이므로 HTTP Range(이어받기)를 기본 지원합니다.
    """
    task = aria2_service.get_task_status(gid)
    if not task:
        raise HTTPException(status_code=404, detail="작업을 찾을 수 없습니다.")

    files_detail = task.get("files_detail") or []
    if file_index < 0 or file_index >= len(files_detail):
        raise HTTPException(status_code=404, detail="요청한 파일 인덱스를 찾을 수 없습니다.")

    target = files_detail[file_index]
    if task.get("status") != "complete" and float(target.get("progress", 0)) < 100.0:
        raise HTTPException(status_code=400, detail="아직 완료되지 않은 파일입니다.")

    target_path = target.get("path", "")
    if not target_path or not os.path.isfile(target_path):
        raise HTTPException(status_code=404, detail="서버에서 해당 개별 파일을 찾을 수 없습니다.")

    # 경로 탈출(Path Traversal) 방지 보안 검증
    real_base = os.path.realpath(aria2_service.TORRENT_DOWNLOAD_DIR)
    real_target = os.path.realpath(target_path)
    if os.path.commonpath([real_base, real_target]) != real_base:
        raise HTTPException(status_code=403, detail="허용되지 않은 파일 경로입니다.")

    filename = os.path.basename(real_target)
    quoted_filename = urllib.parse.quote(filename)

    return FileResponse(
        path=real_target,
        filename=filename,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename=\"{quoted_filename}\"; filename*=UTF-8''{quoted_filename}",
            "Cache-Control": "no-store",
        }
    )


@router.post("/engine/start")
def start_engine():
    """aria2c 엔진을 수동으로 구동합니다."""
    started = aria2_service.start_daemon()
    return {
        "success": started,
        "is_ready": aria2_service.is_rpc_alive(),
        "port": aria2_service.ARIA2_RPC_PORT
    }
