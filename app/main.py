from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import shutil
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import uuid4

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from PIL import Image
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.database import get_db, init_db
from app.db.models import (
    BotSettings,
    Commission,
    Conversation,
    Lead,
    Message,
    PlatformStatus,
    PostQueue,
    Room,
)
from app.scheduler import bot_scheduler, build_llm_service
from app.services.admin_auth import (
    COOKIE,
    SESSION_SECONDS,
    AdminAuthMiddleware,
    authenticated,
    issue_session,
    login_failures,
    rate_limited,
    same_origin,
    valid_credentials,
)
from app.services.cloud_state_sync import (
    StateSyncError,
    backup_state_to_hf,
    cloud_state_configured,
    restore_state_from_hf,
)
from app.services.novnc_proxy import router as novnc_router
from app.services.caption_processor import replace_contact_info
from app.services.commission import calculate_anhome_commission
from app.services.facebook_graph_api import extract_messenger_events, send_page_message
from app.services.llm_provider import ManualInterventionRequired
from app.services.golden_hours import format_golden_hours, next_golden_slot
from app.services.group_router import (
    detect_source_zone,
    format_target_group_lines,
    load_group_meta,
    parse_target_group_lines,
    select_target_groups_for_zone,
    summarize_group_buckets,
)
from app.services.room_matcher import extract_address_line, parse_budget_vnd
from app.services.zalo_group_config import load_source_groups, source_group_key
from app.workers.browser_manager import DEFAULT_PLATFORM_URLS, browser_manager, update_platform_status
from app.workers.facebook_worker import _find_matching_rooms, _upsert_lead_from_consultation
from app.workers.nhatrovn_worker import format_guide_message_for_customer, record_commission_for_lead

TEMPLATES_DIR = Path(__file__).resolve().parent / "web" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if (settings.in_docker or settings.public_base_url) and not settings.dashboard_admin_password:
        raise RuntimeError("DASHBOARD_ADMIN_PASSWORD is required for cloud deployments.")
    await restore_state_from_hf()
    await init_db()
    bot_scheduler.start()
    try:
        yield
    finally:
        bot_scheduler.shutdown()
        try:
            await browser_manager.close_all()
        finally:
            try:
                await backup_state_to_hf()
            except StateSyncError:
                logger.error("Final encrypted cloud backup failed. Local state has been preserved.")


app = FastAPI(title="Anhome CTV Automation & Chatbot", lifespan=lifespan)
app.add_middleware(AdminAuthMiddleware)
app.include_router(novnc_router)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if not settings.dashboard_admin_password or authenticated(request):
        return RedirectResponse("/", 303)
    return templates.TemplateResponse(request=request, name="login.html", context={"error": ""})


@app.post("/login")
async def login(request: Request, username: str = Form(""), password: str = Form("")):
    if not settings.dashboard_admin_password:
        return RedirectResponse("/", 303)
    if not same_origin(request):
        raise HTTPException(403, "Origin rejected")
    ip = request.client.host if request.client else "unknown"
    if rate_limited(ip):
        return templates.TemplateResponse(request=request, name="login.html", status_code=429,
                                          headers={"Retry-After": "300"}, context={"error": "Thử lại sau 5 phút."})
    if not valid_credentials(username, password):
        login_failures[ip].append(time.monotonic())
        return templates.TemplateResponse(request=request, name="login.html", status_code=401,
                                          context={"error": "Tên đăng nhập hoặc mật khẩu không đúng."})
    login_failures.pop(ip, None)
    response = RedirectResponse("/", 303)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
    response.set_cookie(COOKIE, issue_session(), max_age=SESSION_SECONDS, httponly=True, secure=secure, samesite="lax")
    return response


@app.post("/logout")
async def logout():
    response = RedirectResponse("/login" if settings.dashboard_admin_password else "/", 303)
    response.delete_cookie(COOKIE, httponly=True, samesite="lax")
    return response


@app.post("/api/cloud/backup-now")
async def backup_cloud_now():
    if not cloud_state_configured():
        raise HTTPException(409, "Chưa cấu hình đủ thông tin sao lưu Cloud.")
    try:
        return await backup_state_to_hf()
    except StateSyncError:
        raise HTTPException(502, "Không sao lưu được Cloud. Kiểm tra cấu hình và quyền Dataset.") from None


def _format_vnd(amount: int) -> str:
    return f"{amount:,}".replace(",", ".") + " đ"


IMAGE_FORMATS = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}


def _image_urls(image_paths_json: str) -> list[str]:
    try:
        paths = json.loads(image_paths_json or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(paths, list) or not paths:
        return []
    root = settings.images_dir.resolve()
    urls = []
    for raw_path in paths:
        try:
            path = Path(raw_path).resolve()
            relative = path.relative_to(root)
        except (TypeError, ValueError, OSError, RuntimeError):
            continue
        if path.suffix.lower() in IMAGE_FORMATS and relative.parts[0].lower() != "incoming" and path.is_file():
            urls.append("/media/images/" + quote(relative.as_posix()))
    return urls


templates.env.filters["vnd"] = _format_vnd
templates.env.filters["image_urls"] = _image_urls


@app.get("/media/images/{subpath:path}")
async def room_image(subpath: str):
    root = settings.images_dir.resolve()
    if Path(subpath).anchor or ".." in Path(subpath).parts or any(c in subpath for c in ("\\", ":", "\0")):
        raise HTTPException(400, "Đường dẫn ảnh không hợp lệ.")
    try:
        path = (root / subpath).resolve()
        relative = path.relative_to(root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(400, "Đường dẫn ảnh không hợp lệ.") from exc
    if path.suffix.lower() not in IMAGE_FORMATS or relative.parts[0].lower() == "incoming" or not path.is_file():
        raise HTTPException(404, "Không tìm thấy ảnh.")
    return FileResponse(path, headers={"X-Content-Type-Options": "nosniff"})


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, db: AsyncSession = Depends(get_db)):
    cfg = await db.get(BotSettings, 1)
    platforms = (await db.execute(select(PlatformStatus))).scalars().all()
    posts = (
        await db.execute(select(PostQueue).order_by(PostQueue.created_at.desc()).limit(30))
    ).scalars().all()
    conversations = (
        await db.execute(
            select(Conversation).order_by(Conversation.last_message_at.desc()).limit(30)
        )
    ).scalars().all()
    leads = (
        await db.execute(select(Lead).order_by(Lead.created_at.desc()).limit(50))
    ).scalars().all()
    commissions = (
        await db.execute(
            select(Commission).order_by(Commission.payout_wednesday_date.desc()).limit(50)
        )
    ).scalars().all()

    total_gross = sum(c.gross_commission_vnd for c in commissions)
    total_tax = sum(c.pit_tax_vnd for c in commissions)
    total_net = sum(c.net_commission_vnd for c in commissions)
    all_rooms = (await db.execute(select(Room))).scalars().all()
    room_count = len(all_rooms)
    rooms_by_id = {r.id: r for r in all_rooms}

    source_groups_text = "\n".join(json.loads(cfg.source_fb_groups_json or "[]")) if cfg else ""
    target_urls = json.loads(cfg.target_fb_groups_json or "[]") if cfg else []
    group_meta = load_group_meta(cfg.target_fb_group_meta_json if cfg else "{}")
    target_groups_text = format_target_group_lines(target_urls, group_meta)
    group_summary = summarize_group_buckets(target_urls, group_meta)
    source_zalo_groups_error = ""
    try:
        source_zalo_groups = load_source_groups(cfg.source_zalo_groups_json) if cfg else []
    except (TypeError, ValueError) as exc:
        logger.warning("Invalid Zalo source groups configuration (%s)", type(exc).__name__)
        source_zalo_groups = []
        source_zalo_groups_error = "Cấu hình group Zalo nguồn không hợp lệ. Tạm ngừng quét cho đến khi cấu hình được sửa."
    golden_hours_text = ", ".join(format_golden_hours(cfg.golden_hours_json if cfg else None))

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "cfg": cfg,
            "platforms": platforms,
            "posts": posts,
            "rooms_by_id": rooms_by_id,
            "conversations": conversations,
            "leads": leads,
            "commissions": commissions,
            "total_gross": total_gross,
            "total_tax": total_tax,
            "total_net": total_net,
            "room_count": room_count,
            "source_groups_text": source_groups_text,
            "target_groups_text": target_groups_text,
            "group_summary": group_summary,
            "source_zalo_groups": source_zalo_groups,
            "source_zalo_groups_error": source_zalo_groups_error,
            "golden_hours_text": golden_hours_text,
            "admin_auth_enabled": bool(settings.dashboard_admin_password),
            "novnc_enabled": settings.novnc_enabled,
            "cloud_configured": cloud_state_configured(),
        },
    )


@app.get("/api/health")
async def health():
    return {"status": "ok", "service": "anhome-ctv-bot"}


@app.post("/api/emergency-pause")
async def toggle_emergency_pause(db: AsyncSession = Depends(get_db)):
    cfg = await db.get(BotSettings, 1)
    if cfg is None:
        raise HTTPException(status_code=404, detail="Settings not initialized")
    cfg.emergency_paused = not cfg.emergency_paused
    await db.commit()
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/settings/toggles")
async def update_toggles(
    auto_replace_contact_name: bool = Form(False),
    golden_hours_enabled: bool | None = Form(None),
    auto_post_groups: bool = Form(False),
    auto_reply_fb_messenger: bool = Form(False),
    rental_trigger_enabled: bool | None = Form(None),
    auto_submit_nhatrovn: bool = Form(False),
    auto_notify_coordinator: bool = Form(False),
    auto_notify_guide_to_customer: bool = Form(False),
    auto_followup: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    cfg = await db.get(BotSettings, 1)
    if cfg is None:
        raise HTTPException(status_code=404, detail="Settings not initialized")
    cfg.auto_replace_contact_name = auto_replace_contact_name
    if golden_hours_enabled is not None:
        cfg.golden_hours_enabled = golden_hours_enabled
    cfg.auto_post_groups = auto_post_groups
    cfg.auto_reply_fb_messenger = auto_reply_fb_messenger
    if rental_trigger_enabled is not None:
        cfg.rental_trigger_enabled = rental_trigger_enabled
    cfg.auto_submit_nhatrovn = auto_submit_nhatrovn
    cfg.auto_notify_coordinator = auto_notify_coordinator
    cfg.auto_notify_guide_to_customer = auto_notify_guide_to_customer
    cfg.auto_followup = auto_followup
    await db.commit()
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/zalo/group-settings")
async def save_zalo_group_settings(
    db: Annotated[AsyncSession, Depends(get_db)],
    auto_scrape_zalo_groups: bool = Form(False),
    zalo_group_scrape_interval_minutes: int = Form(15, ge=1, le=1440),
    enabled_group_keys: Annotated[list[str] | None, Form()] = None,
):
    cfg = await db.get(BotSettings, 1)
    if cfg is None:
        raise HTTPException(status_code=404, detail="Settings not initialized")
    try:
        groups = load_source_groups(cfg.source_zalo_groups_json)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    selected = set(enabled_group_keys or [])
    if selected - {group["key"] for group in groups}:
        raise HTTPException(status_code=422, detail="Group Zalo nguồn không tồn tại trong cấu hình.")
    stored = json.loads(cfg.source_zalo_groups_json or "[]")
    for group in stored:
        group["enabled"] = source_group_key(group) in selected
    cfg.source_zalo_groups_json = json.dumps(stored, ensure_ascii=False)
    cfg.auto_scrape_zalo_groups = auto_scrape_zalo_groups
    cfg.zalo_group_scrape_interval_minutes = zalo_group_scrape_interval_minutes
    await db.commit()
    return RedirectResponse(url="/#posts", status_code=303)


@app.post("/api/zalo/scrape-groups-now")
async def scrape_zalo_groups_now(db: Annotated[AsyncSession, Depends(get_db)]):
    return await bot_scheduler.zalo_group_worker.scrape_groups(db, force=True)


@app.post("/api/settings")
async def save_settings(
    ctv_name: str = Form(""),
    ctv_phone: str = Form(""),
    coordinator_zalo_name: str = Form(""),
    source_fb_groups: str = Form(""),
    target_fb_groups: str = Form(""),
    golden_hours: str = Form("06:30, 11:45, 20:45, 00:00"),
    fb_browser_channel: Literal["chrome", "msedge", "chromium"] = Form("chrome"),
    rental_trigger_keywords: str = Form("", max_length=4000),
    max_posts_per_day: int = Form(10),
    min_delay_minutes: int = Form(15),
    max_delay_minutes: int = Form(45),
    llm_provider: str = Form("muse_web"),
    muse_web_url: str = Form("https://muse.ai"),
    ollama_base_url: str = Form("http://localhost:11434"),
    ollama_model: str = Form("qwen2.5:7b"),
    openai_base_url: str = Form(""),
    openai_api_key: str = Form(""),
    openai_model: str = Form("gpt-4o-mini"),
    fb_verify_token: str = Form("anhome_ctv_verify"),
    fb_page_access_token: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    cfg = await db.get(BotSettings, 1)
    if cfg is None:
        raise HTTPException(status_code=404, detail="Settings not initialized")

    cfg.ctv_name = ctv_name.strip()
    cfg.ctv_phone = ctv_phone.strip()
    cfg.coordinator_zalo_name = coordinator_zalo_name.strip()
    cfg.fb_browser_channel = fb_browser_channel
    cfg.rental_trigger_keywords = rental_trigger_keywords.strip()
    cfg.source_fb_groups_json = json.dumps(
        [line.strip() for line in source_fb_groups.splitlines() if line.strip()],
        ensure_ascii=False,
    )
    parsed_target_urls, updated_group_meta = parse_target_group_lines(
        target_fb_groups,
        existing_meta=load_group_meta(cfg.target_fb_group_meta_json),
    )
    cfg.target_fb_groups_json = json.dumps(parsed_target_urls, ensure_ascii=False)
    cfg.target_fb_group_meta_json = json.dumps(updated_group_meta, ensure_ascii=False)
    cfg.golden_hours_json = json.dumps(format_golden_hours(golden_hours), ensure_ascii=False)
    cfg.max_posts_per_day = max(1, min(max_posts_per_day, 50))
    cfg.min_delay_minutes = max(5, min_delay_minutes)
    cfg.max_delay_minutes = max(cfg.min_delay_minutes, max_delay_minutes)
    cfg.llm_provider = llm_provider.strip() or "muse_web"
    cfg.muse_web_url = muse_web_url.strip() or "https://muse.ai"
    cfg.ollama_base_url = ollama_base_url.strip() or "http://localhost:11434"
    cfg.ollama_model = ollama_model.strip() or "qwen2.5:7b"
    cfg.openai_base_url = openai_base_url.strip()
    if openai_api_key.strip():
        cfg.openai_api_key = openai_api_key.strip()
    cfg.openai_model = openai_model.strip() or "gpt-4o-mini"
    cfg.fb_verify_token = fb_verify_token.strip() or "anhome_ctv_verify"
    if fb_page_access_token.strip():
        cfg.fb_page_access_token = fb_page_access_token.strip()

    await db.commit()
    return RedirectResponse(url="/#settings", status_code=303)


@app.post("/api/platforms/{platform}/login")
async def open_platform_login(platform: str, db: AsyncSession = Depends(get_db)):
    if platform not in DEFAULT_PLATFORM_URLS:
        raise HTTPException(status_code=400, detail="Unsupported platform")
    cfg = await db.get(BotSettings, 1)
    url = cfg.muse_web_url if (platform == "muse_web" and cfg) else DEFAULT_PLATFORM_URLS[platform]
    try:
        channel = cfg.fb_browser_channel if platform == "facebook" and cfg else None
        await browser_manager.open_login_session(platform, url=url, channel=channel)
        await update_platform_status(
            db, platform, "ready", f"Đã mở trình duyệt đăng nhập ({url})"
        )
    except Exception as exc:
        await update_platform_status(db, platform, "error", f"Lỗi mở trình duyệt: {exc}")
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return RedirectResponse(url="/", status_code=303)


@app.post("/api/llm/test")
async def test_llm_connection(db: AsyncSession = Depends(get_db)):
    cfg = await db.get(BotSettings, 1)
    if cfg is None:
        raise HTTPException(status_code=404, detail="Settings not found")
    llm = build_llm_service(cfg)
    try:
        res = await llm.consult_customer([], [], "Chào bạn, phòng này còn không?")
        return JSONResponse({"ok": True, "provider": cfg.llm_provider, "replies": res.reply_messages})
    except Exception as exc:
        return JSONResponse({"ok": False, "provider": cfg.llm_provider, "error": str(exc)}, status_code=502)


@app.post("/api/facebook/sync-group-names")
async def sync_facebook_group_names(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    raw_groups: str | None = None
    try:
        body = await request.json()
        if isinstance(body, dict) and isinstance(body.get("target_fb_groups"), str):
            raw_groups = body["target_fb_groups"]
    except Exception:
        raw_groups = None

    if raw_groups is not None:
        cfg = await db.get(BotSettings, 1)
        if cfg is not None:
            parsed_urls, updated_meta = parse_target_group_lines(
                raw_groups,
                existing_meta=load_group_meta(cfg.target_fb_group_meta_json),
            )
            cfg.target_fb_groups_json = json.dumps(parsed_urls, ensure_ascii=False)
            cfg.target_fb_group_meta_json = json.dumps(updated_meta, ensure_ascii=False)
            await db.commit()

    result = await bot_scheduler.fb_worker.sync_target_group_names(db)
    return JSONResponse(result, status_code=200 if result.get("ok") else 409)


@app.post("/api/facebook/poll-now")
async def trigger_facebook_poll_now(db: Annotated[AsyncSession, Depends(get_db)]):
    cfg = await db.get(BotSettings, 1)
    if cfg is None:
        raise HTTPException(status_code=404, detail="Thiếu cấu hình bot.")
    trace: list[str] = []
    replied = await bot_scheduler.fb_worker.poll_messenger_inbox(
        db, build_llm_service(cfg), trace=trace, dry_run=True
    )
    return {"dry_run": True, "replied": replied, "trace": trace}


@app.post("/api/zalo/poll-now")
async def trigger_zalo_poll_now(db: AsyncSession = Depends(get_db)):
    cfg = await db.get(BotSettings, 1)
    if cfg is None:
        raise HTTPException(status_code=404, detail="Settings not found")
    llm = build_llm_service(cfg)
    trace: list[str] = []
    try:
        replied = await bot_scheduler.zalo_worker.poll_zalo_messages(db, llm, trace=trace)
        return JSONResponse({"ok": True, "replied": replied, "trace": trace})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc), "trace": trace}, status_code=500)


def _save_room_image(upload: UploadFile, dest: Path) -> None:
    try:
        formats = [IMAGE_FORMATS[dest.suffix]]
        with Image.open(upload.file, formats=formats) as image:
            image.verify()
        # JPEG verification alone does not decode the pixels of a truncated file.
        upload.file.seek(0)
        with Image.open(upload.file, formats=formats) as image:
            image.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise HTTPException(400, "Ảnh bị hỏng hoặc không đúng định dạng.") from exc
    upload.file.seek(0)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("xb") as output:
        shutil.copyfileobj(upload.file, output)


@app.post("/api/rooms/manual")
async def add_manual_room(
    region: str = Form("Hồ Chí Minh"),
    district: str = Form(""),
    exact_address: str = Form(""),
    price_vnd: int = Form(0, ge=0),
    raw_caption: str = Form(...),
    target_group_url: str = Form(""),
    source_zone: Literal["auto", "sai_gon", "thu_duc_binh_duong", "ha_noi", "all"] = Form("auto"),
    queue_group_count: int | None = Form(None, ge=1),
    queue_all_matched: bool = Form(False),
    use_golden_hours: bool = Form(False),
    images: list[UploadFile] = File(default=[]),
    replace_contact_name: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    queue_all_matched = queue_all_matched or queue_group_count is None
    cfg = await db.get(BotSettings, 1)
    ctv_phone = cfg.ctv_phone if cfg else ""
    ctv_name = cfg.ctv_name if cfg else ""
    replaced = replace_contact_info(
        raw_caption, ctv_phone, ctv_name=ctv_name, replace_name=replace_contact_name
    )
    post_id = hashlib.sha256(f"manual:{raw_caption}:{datetime.now().isoformat()}".encode()).hexdigest()[:24]

    room = Room(
        source_post_id=post_id,
        source_group_url="manual",
        region=region,
        district=district,
        exact_address=exact_address.strip() or extract_address_line(raw_caption),
        price_vnd=price_vnd or parse_budget_vnd(raw_caption),
        raw_caption=raw_caption,
        spun_caption=replaced,
    )
    db.add(room)
    await db.flush()

    targets = [target_group_url.strip()] if target_group_url.strip() else []
    if not targets and cfg:
        groups = list(dict.fromkeys(url.strip() for url in json.loads(cfg.target_fb_groups_json or "[]") if url.strip()))
        group_meta = load_group_meta(cfg.target_fb_group_meta_json)
        resolved_zone = (
            detect_source_zone(raw_caption, region=region, district=district)
            if source_zone == "auto"
            else source_zone
        )
        matched = select_target_groups_for_zone(
            groups,
            group_meta,
            resolved_zone,
            caption=raw_caption,
            district=district,
            limit=None if queue_all_matched else queue_group_count,
        )
        targets = [g.url for g in matched]
        # Backward-compatibility fallback only when auto mode has exclusively unscanned numeric URLs
        if not targets and source_zone == "auto" and groups:
            summary = summarize_group_buckets(groups, group_meta)
            if summary["unknown"] == summary["total"]:
                targets = groups if queue_all_matched else groups[:queue_group_count]
    minimum, maximum = (cfg.min_delay_minutes, cfg.max_delay_minutes) if cfg else (15, 45)
    paths: list[Path] = []
    try:
        for upload in images:
            if not upload.filename:
                continue
            suffix = Path(upload.filename).suffix.lower()
            if suffix not in IMAGE_FORMATS:
                raise HTTPException(400, "Chỉ nhận ảnh JPG, JPEG, PNG hoặc WebP.")
            dest = settings.images_dir / "rooms" / str(room.id) / f"{uuid4().hex}{suffix}"
            paths.append(dest)
            await asyncio.to_thread(_save_room_image, upload, dest)
        room.image_paths_json = json.dumps([str(path) for path in paths], ensure_ascii=False)
        now = datetime.now()
        scheduled = now
        # Keep a copyable draft when the operator hasn't configured a group yet.
        for idx, url in enumerate(targets or [""]):
            if use_golden_hours and url:
                scheduled = next_golden_slot(
                    now, cfg.golden_hours_json if cfg else None, slot_index=idx
                )
            else:
                scheduled += timedelta(minutes=random.randint(minimum, max(minimum, maximum)))
            db.add(
                PostQueue(
                    room_id=room.id,
                    target_group_url=url,
                    caption_to_post=replaced,
                    image_paths_json=room.image_paths_json,
                    scheduled_at=scheduled,
                    status="approved" if url and cfg and cfg.auto_post_groups else "pending_approval",
                )
            )
        await db.commit()
    except Exception:
        await db.rollback()
        for path in paths:
            path.unlink(missing_ok=True)
        raise
    return RedirectResponse(url="/#posts", status_code=303)


@app.post("/api/rooms/{room_id}/toggle-sold-out")
async def toggle_room_sold_out(room_id: int, db: AsyncSession = Depends(get_db)):
    """Toggle room sold-out (😡) state and auto-skip unposted queue items when sold out."""
    room = await db.get(Room, room_id)
    if room is None:
        raise HTTPException(status_code=404, detail="Room not found")
    if room.status == "sold_out":
        room.status = "available"
    else:
        room.status = "sold_out"
        await db.execute(
            update(PostQueue)
            .where(
                PostQueue.room_id == room_id,
                PostQueue.status.in_(("pending_approval", "approved")),
            )
            .values(status="skipped")
        )
    await db.commit()
    return RedirectResponse(url="/#posts", status_code=303)


@app.post("/api/posts/{post_id}/dry-run")
async def dry_run_post(post_id: int, db: Annotated[AsyncSession, Depends(get_db)]):
    ok, result = await bot_scheduler.fb_worker.publish_post_by_id(db, post_id, dry_run=True)
    if isinstance(result, str):
        return JSONResponse(
            {"ok": False, "dry_run": True, "clicked_submit": False, "post_id": post_id, "message": result},
            status_code=404,
        )
    return {"ok": ok, **result}


@app.post("/api/posts/{post_id}/publish-now")
async def publish_post_now(post_id: int, db: AsyncSession = Depends(get_db)):
    await bot_scheduler.fb_worker.publish_post_by_id(db, post_id)
    return RedirectResponse(url="/#posts", status_code=303)


@app.post("/api/posts/{post_id}/approve")
async def approve_post(post_id: int, db: AsyncSession = Depends(get_db)):
    item = await db.get(PostQueue, post_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Post not found")
    item.status = "approved"
    if item.scheduled_at is None:
        item.scheduled_at = datetime.now()
    await db.commit()
    return RedirectResponse(url="/#posts", status_code=303)


@app.post("/api/posts/{post_id}/skip")
async def skip_post(post_id: int, db: AsyncSession = Depends(get_db)):
    item = await db.get(PostQueue, post_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Post not found")
    item.status = "skipped"
    await db.commit()
    return RedirectResponse(url="/#posts", status_code=303)


@app.post("/api/posts/{post_id}/mark-posted")
async def mark_post_posted(post_id: int, db: AsyncSession = Depends(get_db)):
    """Mark a post as manually published on the user's real browser (zero FB ban risk)."""
    item = await db.get(PostQueue, post_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Post not found")
    item.status = "posted"
    item.posted_at = datetime.now()
    item.error_message = ""
    await db.commit()
    return RedirectResponse(url="/#posts", status_code=303)


@app.post("/api/posts/clear")
async def clear_posts(db: AsyncSession = Depends(get_db)):
    await db.execute(update(Lead).values(room_id=None))
    await db.execute(delete(PostQueue))
    await db.execute(delete(Room))
    await db.commit()
    return RedirectResponse(url="/#posts", status_code=303)


@app.post("/api/posts/{post_id}/delete")
async def delete_post(post_id: int, db: AsyncSession = Depends(get_db)):
    item = await db.get(PostQueue, post_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Post not found")
    room_id = item.room_id
    await db.delete(item)
    await db.flush()

    remaining_posts = (
        await db.execute(select(func.count(PostQueue.id)).where(PostQueue.room_id == room_id))
    ).scalar_one()
    linked_leads = (
        await db.execute(select(func.count(Lead.id)).where(Lead.room_id == room_id))
    ).scalar_one()
    if remaining_posts == 0 and linked_leads == 0:
        room = await db.get(Room, room_id)
        if room is not None:
            await db.delete(room)
    await db.commit()
    return RedirectResponse(url="/#posts", status_code=303)


@app.get("/webhook/facebook")
async def verify_facebook_webhook(
    hub_mode: str = Query("", alias="hub.mode"),
    hub_verify_token: str = Query("", alias="hub.verify_token"),
    hub_challenge: str = Query("", alias="hub.challenge"),
    db: AsyncSession = Depends(get_db),
):
    """Official Meta Messenger Webhook verification endpoint."""
    cfg = await db.get(BotSettings, 1)
    expected = cfg.fb_verify_token if cfg else "anhome_ctv_verify"
    if hub_mode == "subscribe" and hub_verify_token == expected:
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Invalid Facebook webhook verify token")


@app.post("/webhook/facebook")
async def receive_facebook_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """Receive incoming Facebook Fanpage Messenger messages via Official Meta API."""
    payload = await request.json()
    events = extract_messenger_events(payload)
    if not events:
        return {"status": "ignored", "processed": 0}

    cfg = await db.get(BotSettings, 1)
    if cfg is None or cfg.emergency_paused:
        return {"status": "paused", "processed": 0}

    llm = build_llm_service(cfg)
    processed = 0

    for event in events:
        conv = (
            await db.execute(
                select(Conversation).where(
                    Conversation.channel == "fb_fanpage",
                    Conversation.external_user_id == event.sender_id,
                )
            )
        ).scalar_one_or_none()
        if conv is None:
            conv = Conversation(
                channel="fb_fanpage",
                external_user_id=event.sender_id,
                customer_name=f"Khách Fanpage ({event.sender_id[-4:]})",
            )
            db.add(conv)
            await db.flush()

        fingerprint = f"fb_mid:{event.mid}" if event.mid else None
        if fingerprint:
            already = await db.scalar(
                select(Message).where(
                    Message.conversation_id == conv.id,
                    Message.source_fingerprint == fingerprint,
                ).limit(1)
            )
            if already is not None:
                continue

        db.add(
            Message(
                conversation_id=conv.id,
                role="user",
                content=event.text,
                source_fingerprint=fingerprint,
            )
        )
        conv.last_message_at = datetime.now()
        await db.flush()

        if conv.bot_paused:
            await db.commit()
            continue

        history_rows = (
            await db.execute(
                select(Message)
                .where(Message.conversation_id == conv.id)
                .order_by(Message.created_at.asc())
            )
        ).scalars().all()
        history = [{"role": m.role, "content": m.content} for m in history_rows[-8:]]
        rooms = await _find_matching_rooms(db, query_text=event.text)

        try:
            result = await llm.consult_customer(history, rooms, event.text)
        except ManualInterventionRequired as exc:
            await update_platform_status(db, "muse_web", "needs_attention", str(exc))
            continue
        except (TimeoutError, RuntimeError, OSError) as exc:
            logger.warning("[Webhook] Muse consult failed (%s): %s", type(exc).__name__, exc)
            await db.rollback()
            continue
        if result.needs_human_handoff:
            conv.bot_paused = True
            conv.handoff_reason = result.handoff_reason or "AI yêu cầu người thật tiếp quản"
            await db.commit()
            processed += 1
            continue

        for reply in result.reply_messages:
            if cfg.fb_page_access_token:
                await send_page_message(cfg.fb_page_access_token, event.sender_id, reply)
            db.add(Message(conversation_id=conv.id, role="assistant", content=reply))

        if result.extracted_phone:
            await _upsert_lead_from_consultation(db, cfg, conv, result)

        await db.commit()
        processed += 1

    return {"status": "ok", "processed": processed}


@app.post("/api/conversations/clear")
async def clear_conversations(db: AsyncSession = Depends(get_db)):
    await db.execute(update(Lead).values(conversation_id=None))
    await db.execute(delete(Message))
    await db.execute(delete(Conversation))
    await db.commit()
    return RedirectResponse(url="/#inbox", status_code=303)


@app.post("/api/conversations/{conv_id}/delete")
async def delete_conversation(conv_id: int, db: AsyncSession = Depends(get_db)):
    conv = await db.get(Conversation, conv_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    await db.execute(update(Lead).where(Lead.conversation_id == conv_id).values(conversation_id=None))
    await db.delete(conv)
    await db.commit()
    return RedirectResponse(url="/#inbox", status_code=303)


@app.post("/api/conversations/{conv_id}/toggle-pause")
async def toggle_conversation_pause(conv_id: int, db: AsyncSession = Depends(get_db)):
    conv = await db.get(Conversation, conv_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.bot_paused = not conv.bot_paused
    if not conv.bot_paused:
        conv.handoff_reason = ""
    await db.commit()
    return RedirectResponse(url="/#inbox", status_code=303)


@app.post("/api/leads/manual")
async def create_manual_lead(
    customer_name: str = Form(...),
    customer_phone: str = Form(...),
    viewing_date: str = Form(""),
    viewing_time: str = Form(""),
    room_summary: str = Form(""),
    preferred_area: str = Form(""),
    budget_vnd: int = Form(0),
    lead_source: str = Form("Facebook"),
    occupants_count: int = Form(2),
    vehicles_count: int = Form(2),
    move_in_timeline: str = Form("Xem xong mới chọn"),
    pet_status: str = Form("Chưa biết"),
    db: AsyncSession = Depends(get_db),
):
    cfg = await db.get(BotSettings, 1)
    lead = Lead(
        customer_name=customer_name.strip(),
        customer_phone=customer_phone.strip(),
        viewing_date=viewing_date.strip(),
        viewing_time=viewing_time.strip(),
        room_summary=room_summary.strip(),
        preferred_area=preferred_area.strip(),
        budget_vnd=budget_vnd,
        lead_source=lead_source.strip() or "Facebook",
        occupants_count=max(1, occupants_count),
        vehicles_count=max(0, vehicles_count),
        move_in_timeline=move_in_timeline.strip() or "Xem xong mới chọn",
        pet_status=pet_status.strip() or "Chưa biết",
        nhatrovn_status="approved" if (cfg and cfg.auto_submit_nhatrovn) else "pending_approval",
    )
    db.add(lead)
    await db.commit()
    return RedirectResponse(url="/#leads", status_code=303)


@app.post("/api/leads/{lead_id}/dry-run")
async def dry_run_nhatrovn_lead(lead_id: int, db: AsyncSession = Depends(get_db)):
    ok, report = await bot_scheduler.nhatrovn_worker.submit_lead_by_id(db, lead_id, dry_run=True)
    status_code = 200 if ok else (404 if "Không tìm thấy" in str(report.get("message", "")) else 200)
    return JSONResponse({"ok": ok, **report}, status_code=status_code)


@app.post("/api/leads/{lead_id}/submit-now")
async def submit_nhatrovn_lead_now(lead_id: int, db: AsyncSession = Depends(get_db)):
    cfg = await db.get(BotSettings, 1)
    if cfg and cfg.emergency_paused:
        return JSONResponse({"ok": False, "message": "Bot đang tạm dừng khẩn cấp."}, status_code=409)
    ok, report = await bot_scheduler.nhatrovn_worker.submit_lead_by_id(db, lead_id, dry_run=False)
    status_code = 404 if (not ok and "Không tìm thấy" in str(report.get("message", ""))) else 200
    return JSONResponse({"ok": ok, **report}, status_code=status_code)


@app.post("/api/leads/{lead_id}/notify-guide")
async def notify_guide_to_customer(lead_id: int, db: AsyncSession = Depends(get_db)):
    lead = await db.get(Lead, lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    if not lead.guide_phone:
        raise HTTPException(status_code=400, detail="Chưa có thông tin bạn dẫn (Người nhận tin) từ Nhatrovn.")
    msg = format_guide_message_for_customer(lead)
    if lead.conversation_id:
        conv = await db.get(Conversation, lead.conversation_id)
        if conv and conv.channel == "zalo":
            await bot_scheduler.zalo_worker.send_direct_message(db, conv.customer_name, msg)
    lead.guide_notified_customer_at = datetime.now()
    await db.commit()
    return RedirectResponse(url="/#leads", status_code=303)


@app.post("/api/leads/{lead_id}/approve")
async def approve_lead(lead_id: int, db: AsyncSession = Depends(get_db)):
    lead = await db.get(Lead, lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    lead.nhatrovn_status = "approved"
    await db.commit()
    return RedirectResponse(url="/#leads", status_code=303)


@app.post("/api/leads/{lead_id}/mark-success")
async def mark_lead_success(
    lead_id: int,
    room_price_vnd: int = Form(...),
    contract_months: int = Form(6),
    db: AsyncSession = Depends(get_db),
):
    lead = await db.get(Lead, lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    lead.nhatrovn_status = "success"
    await record_commission_for_lead(
        db, lead, room_price_vnd=room_price_vnd, contract_months=contract_months
    )
    await db.commit()
    return RedirectResponse(url="/#commissions", status_code=303)


@app.post("/api/leads/clear")
async def clear_leads(db: AsyncSession = Depends(get_db)):
    await db.execute(delete(Commission))
    await db.execute(delete(Lead))
    await db.commit()
    return RedirectResponse(url="/#leads", status_code=303)


@app.post("/api/leads/{lead_id}/delete")
async def delete_lead(lead_id: int, db: AsyncSession = Depends(get_db)):
    lead = await db.get(Lead, lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    await db.delete(lead)
    await db.commit()
    return RedirectResponse(url="/#leads", status_code=303)


@app.post("/api/commissions/clear")
async def clear_commissions(db: AsyncSession = Depends(get_db)):
    await db.execute(delete(Commission))
    await db.commit()
    return RedirectResponse(url="/#commissions", status_code=303)


@app.post("/api/commissions/{comm_id}/delete")
async def delete_commission(comm_id: int, db: AsyncSession = Depends(get_db)):
    comm = await db.get(Commission, comm_id)
    if comm is None:
        raise HTTPException(status_code=404, detail="Commission not found")
    await db.delete(comm)
    await db.commit()
    return RedirectResponse(url="/#commissions", status_code=303)


@app.get("/api/commission/preview")
async def preview_commission(room_price_vnd: int, contract_months: int = 6):
    try:
        res = calculate_anhome_commission(
            room_price_vnd=room_price_vnd, contract_months=contract_months
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "eligible": res.eligible,
        "reason": res.reason,
        "gross_commission_vnd": res.gross_commission_vnd,
        "pit_tax_vnd": res.pit_tax_vnd,
        "net_commission_vnd": res.net_commission_vnd,
        "payout_wednesday_date": res.payout_wednesday_date.isoformat() if res.payout_wednesday_date else None,
    }
