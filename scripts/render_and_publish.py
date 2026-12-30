#!/usr/bin/env python3
"""
Exadas Real Estate & Construction — Automated Vertical Reel & YouTube Shorts Renderer.
Runs on GitHub Actions (0 EUR / month, 0 load on Joomla shared hosting).
- Fetches authenticated job spec from Joomla (com_exadassocial v1.5.0)
- Renders crisp 1080x1920 30fps Full HD H.264 MP4 with smooth Ken Burns pan/zoom,
  permanent transparent top-right Exadas logo (no background box), Greek & English Unicode
  lower-third overlays, branded Exadas closing card (transparent logo, property Ref, site,
  email, phone), crossfades, and optional music
- Uploads MP4 back to Joomla in 1.5MB chunks (safe for any PHP upload_max_filesize)
- Triggers atomic platform publish steps (YouTube Shorts, Facebook Reels, Instagram Reels)
- Always triggers cleanup so temporary MP4 files never accumulate on the web server
"""

import glob
import math
import os
import random
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

WIDTH = 1080
HEIGHT = 1920
FPS = 30
XFADE_SEC = 0.5
OUTRO_SEC = 3.2
CHUNK_BYTES = 1500 * 1024  # 1.5 MB chunks (safe even under 2MB PHP upload limits)

SITE_URL = "www.exadas-crete.com"
CONTACT_EMAIL = "info@exadas-crete.com"
CONTACT_PHONE = "+30 28310 57735"

USER_AGENT = "ExadasReelsWorker/1.5 (+https://www.exadas-crete.com)"


def find_font(bold: bool = False) -> str:
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
        ]
    )
    for path in candidates:
        if os.path.isfile(path):
            return path
    raise RuntimeError("No suitable Greek/Unicode TrueType font found on runner.")


def find_logo_file() -> Path | None:
    repo_root = Path(__file__).resolve().parent.parent
    candidates = [
        repo_root / "assets" / "logo.png",
        repo_root / "logo.png",
        repo_root / "assets" / "exadas_logo.png",
        repo_root / "assets" / "logo.webp",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def load_trimmed_logo(logo_path: Path, max_w: int, max_h: int) -> Image.Image:
    """Load transparent logo, auto-trim any empty transparent margins, and resize crisply."""
    with Image.open(logo_path) as raw_logo:
        logo = raw_logo.convert("RGBA")
        alpha = logo.getchannel("A")
        mask = alpha.point(lambda a: 255 if a > 15 else 0)
        bbox = mask.getbbox()
        if bbox:
            logo = logo.crop(bbox)
        scale = min(max_w / max(1, logo.width), max_h / max(1, logo.height))
        nw = max(1, int(round(logo.width * scale)))
        nh = max(1, int(round(logo.height * scale)))
        return logo.resize((nw, nh), Image.Resampling.LANCZOS)


def paste_logo_transparent(
    base_img: Image.Image,
    logo_path: Path,
    x: int,
    y: int,
    max_w: int,
    max_h: int,
    align_right: bool = False,
    align_center: bool = False,
    shadow_alpha: int = 120,
    shadow_blur: int = 6,
) -> tuple[int, int]:
    """
    Composite the transparent Exadas logo directly onto base_img with NO background box,
    adding only a subtle soft drop-shadow around the logo's own shape for legibility on any photo.
    Returns (placed_width, placed_height).
    """
    logo = load_trimmed_logo(logo_path, max_w=max_w, max_h=max_h)
    nw, nh = logo.size

    if align_center:
        px = x + (max_w - nw) // 2
    elif align_right:
        px = x - nw
    else:
        px = x
    py = y

    layer = Image.new("RGBA", base_img.size, (0, 0, 0, 0))

    if shadow_alpha > 0:
        alpha_ch = logo.getchannel("A")
        scaled_alpha = alpha_ch.point(lambda a: int(a * (shadow_alpha / 255.0)))
        shadow = Image.new("RGBA", logo.size, (0, 0, 0, 0))
        shadow.putalpha(scaled_alpha)
        pad = shadow_blur * 3
        shadow_canvas = Image.new("RGBA", (nw + pad * 2, nh + pad * 2), (0, 0, 0, 0))
        shadow_canvas.paste(shadow, (pad, pad))
        shadow_canvas = shadow_canvas.filter(ImageFilter.GaussianBlur(radius=shadow_blur))
        layer.alpha_composite(shadow_canvas, (px - pad + 2, py - pad + 4))

    layer.alpha_composite(logo, (px, py))

    if base_img.mode != "RGBA":
        comp = Image.alpha_composite(base_img.convert("RGBA"), layer)
        base_img.paste(comp.convert(base_img.mode))
    else:
        base_img.alpha_composite(layer)

    return nw, nh


def joomla_url(base_url: str, task: str, params: dict) -> str:
    base = base_url.rstrip("/")
    qs = "&".join(f"{k}={requests.utils.quote(str(v), safe='')}" for k, v in params.items())
    return f"{base}/index.php?option=com_exadassocial&task={task}&{qs}"


def fetch_spec(base_url: str, job_id: str, token: str) -> dict:
    url = joomla_url(base_url, "cron.videoJob", {"job_id": job_id, "token": token})
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
    r.raise_for_status()
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Joomla rejected job spec: {data}")
    return data


def download_image(url: str, dest_path: Path) -> Path:
    last_err = None
    for attempt in range(3):
        try:
            r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30, stream=True)
            r.raise_for_status()
            with open(dest_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
            if dest_path.stat().st_size > 8000:
                return dest_path
            last_err = f"Image too small ({dest_path.stat().st_size} bytes)"
        except Exception as e:
            last_err = str(e)
            time.sleep(1.5)
    raise RuntimeError(f"Failed downloading image {url}: {last_err}")


def prepare_motion_canvas(img_path: Path, out_path: Path) -> tuple[int, int, str]:
    """
    Prepare an overscaled RGB JPEG canvas for smooth, jitter-free FFmpeg panning:
    - Landscape/standard photos -> height=1920, width>=1260 so FFmpeg pans smoothly horizontally
      across the real estate / construction scene without losing the sides.
    - Portrait photos -> width=1080, height>=2140 so FFmpeg pans smoothly vertically.
    """
    with Image.open(img_path) as raw:
        im = ImageOps.exif_transpose(raw).convert("RGB")
        w, h = im.size
        ratio = w / max(1, h)
        target_ratio = WIDTH / HEIGHT  # 0.5625

        if ratio > target_ratio + 0.08:
            new_h = HEIGHT
            new_w = int(round(new_h * ratio))
            if new_w < WIDTH + 220:
                scale = (WIDTH + 220) / max(1, new_w)
                new_w = int(round(new_w * scale))
                new_h = int(round(new_h * scale))
            max_w = int(WIDTH * 1.85)
            im = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
            if new_w > max_w:
                left = (new_w - max_w) // 2
                im = im.crop((left, 0, left + max_w, new_h))
                new_w = max_w
            if new_h > HEIGHT:
                top = (new_h - HEIGHT) // 2
                im = im.crop((0, top, new_w, top + HEIGHT))
                new_h = HEIGHT
            mode = "pan_x"
        else:
            new_w = WIDTH
            new_h = int(round(new_w / max(0.01, ratio)))
            if new_h < HEIGHT + 200:
                scale = (HEIGHT + 200) / max(1, new_h)
                new_w = int(round(new_w * scale))
                new_h = int(round(new_h * scale))
            im = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
            if new_w > WIDTH:
                left = (new_w - WIDTH) // 2
                im = im.crop((left, 0, left + WIDTH, new_h))
                new_w = WIDTH
            max_h = int(HEIGHT * 1.25)
            if new_h > max_h:
                top = (new_h - max_h) // 2
                im = im.crop((0, top, new_w, top + max_h))
                new_h = max_h
            mode = "pan_y"

        even_w = im.size[0] - (im.size[0] % 2)
        even_h = im.size[1] - (im.size[1] % 2)
        if (even_w, even_h) != im.size:
            im = im.crop((0, 0, even_w, even_h))

        im.save(out_path, "JPEG", quality=93, optimize=True)
        return im.size[0], im.size[1], mode


def create_overlay_png(overlay: dict, out_path: Path, logo_path: Path | None = None) -> Path:
    """
    Create a sleek 1080x1920 transparent RGBA overlay with:
    - Subtle top & bottom dark gradients for clean legibility
    - Branded top pill badge (EXADAS • RETHYMNO CRETE)
    - Permanent transparent Exadas logo at top-right (larger, no white background box)
    - Clean lower-third title + subtitle safely above Reels/Shorts bottom UI
    """
    img = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    for y in range(280):
        alpha = int(125 * (1.0 - y / 280.0) ** 1.4)
        draw.line([(0, y), (WIDTH, y)], fill=(11, 29, 31, alpha))

    for y in range(1220, HEIGHT):
        prog = (y - 1220) / float(HEIGHT - 1220)
        alpha = int(205 * (prog ** 1.25))
        draw.line([(0, y), (WIDTH, y)], fill=(11, 29, 31, alpha))

    font_badge = ImageFont.truetype(find_font(bold=True), 28)
    font_hook = ImageFont.truetype(find_font(bold=True), 54)
    font_sub = ImageFont.truetype(find_font(bold=False), 34)

    badge_text = (overlay.get("badge") or "EXADAS • RETHYMNO CRETE").strip().upper()
    bbox = draw.textbbox((0, 0), badge_text, font=font_badge)
    bw = bbox[2] - bbox[0]
    bh = bbox[3] - bbox[1]
    pad_x, pad_y = 32, 16
    x0 = (WIDTH - (bw + pad_x * 2)) // 2
    y0 = 115
    draw.rounded_rectangle(
        [x0, y0, x0 + bw + pad_x * 2, y0 + bh + pad_y * 2],
        radius=32,
        fill=(11, 29, 31, 195),
        outline=(196, 154, 40, 235),
        width=3,
    )
    draw.text((x0 + pad_x - bbox[0], y0 + pad_y - bbox[1]), badge_text, font=font_badge, fill=(243, 198, 79, 255))

    if logo_path and logo_path.is_file():
        paste_logo_transparent(
            img,
            logo_path,
            x=WIDTH - 52,
            y=205,
            max_w=240,
            max_h=270,
            align_right=True,
            shadow_alpha=125,
            shadow_blur=6,
        )

    hook_raw = (overlay.get("hook") or "Exadas Crete").strip()
    sub_raw = (overlay.get("subtitle") or "Rethymno, Crete • Since 2005").strip()

    hook_lines = textwrap.wrap(hook_raw, width=25)[:2]
    sub_lines = textwrap.wrap(sub_raw, width=38)[:2]

    base_y = 1365
    block_h = len(hook_lines) * 66 + len(sub_lines) * 46 + 24

    draw.rounded_rectangle(
        [64, base_y, 76, base_y + block_h],
        radius=6,
        fill=(196, 154, 40, 255),
    )

    cur_y = base_y + 2
    for line in hook_lines:
        draw.text((100, cur_y + 2), line, font=font_hook, fill=(0, 0, 0, 160))
        draw.text((98, cur_y), line, font=font_hook, fill=(255, 255, 255, 255))
        cur_y += 66

    cur_y += 12
    for line in sub_lines:
        draw.text((100, cur_y + 2), line, font=font_sub, fill=(0, 0, 0, 160))
        draw.text((98, cur_y), line, font=font_sub, fill=(243, 198, 79, 255))
        cur_y += 46

    img.save(out_path, "PNG")
    return out_path


def create_outro_card_png(
    overlay: dict,
    out_path: Path,
    source_type: str = "",
    source_ref: str = "",
    logo_path: Path | None = None,
) -> Path:
    """Create a crisp branded Exadas 1080x1920 closing card with transparent logo, Ref code, site, email & phone."""
    img = Image.new("RGB", (WIDTH, HEIGHT), (11, 29, 31))
    draw = ImageDraw.Draw(img)

    for y in range(HEIGHT):
        t = abs(y - HEIGHT * 0.45) / (HEIGHT * 0.55)
        r = int(16 - 6 * t)
        g = int(45 - 18 * t)
        b = int(48 - 18 * t)
        draw.line([(0, y), (WIDTH, y)], fill=(max(6, r), max(16, g), max(18, b)))

    draw.rounded_rectangle(
        [54, 120, WIDTH - 54, HEIGHT - 120],
        radius=28,
        outline=(196, 154, 40),
        width=4,
    )

    font_brand = ImageFont.truetype(find_font(bold=True), 84)
    font_sub = ImageFont.truetype(find_font(bold=True), 32)
    font_since = ImageFont.truetype(find_font(bold=False), 30)
    font_ref = ImageFont.truetype(find_font(bold=True), 35)
    font_web = ImageFont.truetype(find_font(bold=True), 38)
    font_email = ImageFont.truetype(find_font(bold=True), 35)
    font_phone = ImageFont.truetype(find_font(bold=False), 32)

    def draw_centered(text: str, y: int, font, color):
        bb = draw.textbbox((0, 0), text, font=font)
        tw = bb[2] - bb[0]
        draw.text(((WIDTH - tw) // 2 - bb[0], y - bb[1]), text, font=font, fill=color)
        return bb[3] - bb[1]

    if logo_path and logo_path.is_file():
        logo_box_w, logo_box_h = 380, 410
        logo_y = 355
        _, placed_h = paste_logo_transparent(
            img,
            logo_path,
            x=(WIDTH - logo_box_w) // 2,
            y=logo_y,
            max_w=logo_box_w,
            max_h=logo_box_h,
            align_center=True,
            shadow_alpha=110,
            shadow_blur=8,
        )
        draw = ImageDraw.Draw(img)
        cur_y = logo_y + placed_h + 52
    else:
        draw_centered("EXADAS", 540, font_brand, (243, 198, 79))
        cur_y = 655

    th = draw_centered("REAL ESTATE & CONSTRUCTION", cur_y, font_sub, (255, 255, 255))
    cur_y += th + 28
    draw.line([(WIDTH // 2 - 140, cur_y), (WIDTH // 2 + 140, cur_y)], fill=(196, 154, 40), width=4)
    cur_y += 28
    th = draw_centered("Rethymno, Crete  •  Since 2005", cur_y, font_since, (216, 228, 229))
    cur_y += th + 62

    clean_ref = str(source_ref or "").strip()
    if source_type == "property" and clean_ref:
        ref_text = f"ΚΩΔΙΚΟΣ ΑΚΙΝΗΤΟΥ / REF: {clean_ref}"
    elif clean_ref:
        ref_text = f"REF: {clean_ref[:28]}"
    else:
        ref_text = ""

    if ref_text:
        bb = draw.textbbox((0, 0), ref_text, font=font_ref)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        px, py = 40, 20
        rx0 = (WIDTH - (tw + px * 2)) // 2
        draw.rounded_rectangle(
            [rx0, cur_y, rx0 + tw + px * 2, cur_y + th + py * 2],
            radius=28,
            fill=(16, 46, 50),
            outline=(243, 198, 79),
            width=3,
        )
        draw.text((rx0 + px - bb[0], cur_y + py - bb[1]), ref_text, font=font_ref, fill=(243, 198, 79))
        cur_y += th + py * 2 + 48

    bb = draw.textbbox((0, 0), SITE_URL, font=font_web)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    px, py = 54, 24
    rx0 = (WIDTH - (tw + px * 2)) // 2
    draw.rounded_rectangle(
        [rx0, cur_y, rx0 + tw + px * 2, cur_y + th + py * 2],
        radius=44,
        fill=(196, 154, 40),
    )
    draw.text((rx0 + px - bb[0], cur_y + py - bb[1]), SITE_URL, font=font_web, fill=(11, 29, 31))
    cur_y += th + py * 2 + 48

    th = draw_centered(CONTACT_EMAIL, cur_y, font_email, (255, 255, 255))
    cur_y += th + 32
    draw_centered(CONTACT_PHONE, cur_y, font_phone, (243, 198, 79))

    img.save(out_path, "PNG")
    return out_path


def find_music_file() -> str | None:
    repo_music_dir = Path(__file__).resolve().parent.parent / "music"
    tracks = []
    for ext in ("*.mp3", "*.m4a", "*.wav", "*.aac"):
        tracks.extend(glob.glob(str(repo_music_dir / ext)))
    return random.choice(tracks) if tracks else None


def render_video(spec: dict, work_dir: Path) -> Path:
    images = spec.get("images") or []
    if len(images) < 2:
        raise RuntimeError(f"Need at least 2 images to render Reel (got {len(images)}).")

    slide_dur = float(spec.get("slide_duration") or 3.5)
    slide_dur = max(2.5, min(5.0, slide_dur))
    overlay = spec.get("overlay") or {}
    source_type = str(spec.get("source_type") or "").strip().lower()
    source_ref = str(spec.get("source_ref") or "").strip()

    logo_path = find_logo_file()
    if logo_path:
        print(f"[INFO] Using Exadas logo: {logo_path}")
    else:
        print("[WARN] Logo not found (upload assets/logo.png or logo.png to enable logo branding).")

    overlay_png = create_overlay_png(overlay, work_dir / "overlay.png", logo_path=logo_path)
    outro_png = create_outro_card_png(
        overlay,
        work_dir / "outro.png",
        source_type=source_type,
        source_ref=source_ref,
        logo_path=logo_path,
    )

    slide_clips: list[Path] = []
    for idx, img_url in enumerate(images[:6]):
        raw_img = download_image(img_url, work_dir / f"raw_{idx}.jpg")
        canvas_jpg = work_dir / f"canvas_{idx}.jpg"
        cw, ch, mode = prepare_motion_canvas(raw_img, canvas_jpg)

        if mode == "pan_x":
            max_x = max(0, cw - WIDTH)
            if idx % 2 == 0:
                x_expr = f"{int(max_x * 0.08)}+{int(max_x * 0.84)}*t/{slide_dur:.2f}"
            else:
                x_expr = f"{int(max_x * 0.92)}-{int(max_x * 0.84)}*t/{slide_dur:.2f}"
            crop_filter = f"crop={WIDTH}:{HEIGHT}:x='{x_expr}':y='(ih-{HEIGHT})/2'"
        else:
            max_y = max(0, ch - HEIGHT)
            if idx % 2 == 0:
                y_expr = f"{int(max_y * 0.08)}+{int(max_y * 0.84)}*t/{slide_dur:.2f}"
            else:
                y_expr = f"{int(max_y * 0.92)}-{int(max_y * 0.84)}*t/{slide_dur:.2f}"
            crop_filter = f"crop={WIDTH}:{HEIGHT}:x='(iw-{WIDTH})/2':y='{y_expr}'"

        clip_path = work_dir / f"clip_{idx}.mp4"
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-framerate", str(FPS), "-t", f"{slide_dur:.2f}", "-i", str(canvas_jpg),
            "-loop", "1", "-framerate", str(FPS), "-t", f"{slide_dur:.2f}", "-i", str(overlay_png),
            "-filter_complex", f"[0:v]{crop_filter},format=rgba[bg];[bg][1:v]overlay=0:0,format=yuv420p[v]",
            "-map", "[v]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-r", str(FPS),
            "-an", str(clip_path),
        ]
        subprocess.run(cmd, check=True)
        slide_clips.append(clip_path)

    outro_clip = work_dir / "clip_outro.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-framerate", str(FPS), "-t", f"{OUTRO_SEC:.2f}", "-i", str(outro_png),
            "-vf", "format=yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-r", str(FPS),
            "-an", str(outro_clip),
        ],
        check=True,
    )
    all_clips = slide_clips + [outro_clip]
    clip_durs = [slide_dur] * len(slide_clips) + [OUTRO_SEC]

    inputs = []
    for c in all_clips:
        inputs.extend(["-i", str(c)])

    music_file = find_music_file()
    total_dur = sum(clip_durs) - XFADE_SEC * (len(all_clips) - 1)
    audio_idx = len(all_clips)
    if music_file:
        inputs.extend(["-stream_loop", "-1", "-i", music_file])
    else:
        inputs.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])

    filters = []
    prev_label = "[0:v]"
    acc_dur = clip_durs[0]
    transitions = ["fade", "smoothleft", "fade", "smoothright", "fade"]
    for i in range(1, len(all_clips)):
        offset = max(0.2, acc_dur - XFADE_SEC)
        out_label = f"[v{i}]" if i < len(all_clips) - 1 else "[vout]"
        tr = transitions[(i - 1) % len(transitions)]
        filters.append(f"{prev_label}[{i}:v]xfade=transition={tr}:duration={XFADE_SEC:.2f}:offset={offset:.2f}{out_label}")
        prev_label = out_label
        acc_dur = offset + clip_durs[i]

    fade_out_start = max(0.5, total_dur - 1.4)
    if music_file:
        filters.append(
            f"[{audio_idx}:a]atrim=0:{total_dur:.2f},afade=t=in:st=0:d=0.6,"
            f"afade=t=out:st={fade_out_start:.2f}:d=1.4,volume=0.22[aout]"
        )
    else:
        filters.append(f"[{audio_idx}:a]atrim=0:{total_dur:.2f}[aout]")

    final_mp4 = work_dir / f"exadas_reel_{spec['job_id']}.mp4"
    cmd_final = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        *inputs,
        "-filter_complex", ";".join(filters),
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.0",
        "-pix_fmt", "yuv420p", "-r", str(FPS),
        "-b:v", "4500k", "-maxrate", "5500k", "-bufsize", "9000k",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        "-movflags", "+faststart",
        "-shortest",
        str(final_mp4),
    ]
    subprocess.run(cmd_final, check=True)
    size_mb = final_mp4.stat().st_size / (1024 * 1024)
    print(f"[OK] Rendered {final_mp4.name} ({size_mb:.2f} MB, {total_dur:.1f}s, music={'yes' if music_file else 'silent-aac'})")
    return final_mp4


def upload_video_chunked(base_url: str, job_id: str, token: str, mp4_path: Path) -> dict:
    total_bytes = mp4_path.stat().st_size
    total_chunks = max(1, math.ceil(total_bytes / CHUNK_BYTES))
    print(f"[INFO] Uploading {total_bytes} bytes in {total_chunks} chunk(s) to Joomla...")

    last_resp = {}
    with open(mp4_path, "rb") as f:
        for idx in range(total_chunks):
            chunk_data = f.read(CHUNK_BYTES)
            url = joomla_url(
                base_url,
                "cron.videoCallback",
                {
                    "job_id": job_id,
                    "token": token,
                    "chunk_index": idx,
                    "total_chunks": total_chunks,
                },
            )
            r = requests.post(
                url,
                headers={"User-Agent": USER_AGENT},
                files={"chunk": (f"chunk_{idx}.part", chunk_data, "application/octet-stream")},
                timeout=45,
            )
            r.raise_for_status()
            last_resp = r.json()
            if not last_resp.get("ok"):
                raise RuntimeError(f"Chunk {idx+1}/{total_chunks} upload rejected: {last_resp}")
            print(f"  -> Chunk {idx+1}/{total_chunks} OK")

    return last_resp


def publish_step(base_url: str, job_id: str, token: str, platform: str) -> dict:
    url = joomla_url(
        base_url,
        "cron.videoPublish",
        {"job_id": job_id, "token": token, "platform": platform},
    )
    r = requests.post(url, headers={"User-Agent": USER_AGENT}, timeout=45)
    try:
        data = r.json()
    except Exception:
        data = {"ok": False, "platform": platform, "message": f"HTTP {r.status_code}: {r.text[:300]}"}
    print(f"[PUBLISH:{platform}] -> {data}")
    return data


def cleanup(base_url: str, job_id: str, token: str, worker_error: str = "") -> None:
    params = {"job_id": job_id, "token": token}
    if worker_error:
        params["worker_error"] = worker_error[:1000]
    url = joomla_url(base_url, "cron.videoCleanup", params)
    try:
        r = requests.post(url, headers={"User-Agent": USER_AGENT}, timeout=30)
        print(f"[CLEANUP] -> {r.text[:500]}")
    except Exception as e:
        print(f"[WARN] Cleanup callback failed: {e}")


def main() -> int:
    job_id = os.environ.get("JOB_ID", "").strip()
    token = os.environ.get("JOB_TOKEN", "").strip()
    base_url = os.environ.get("JOOMLA_BASE_URL", "").strip()

    if not job_id or not token or not base_url:
        print("[ERROR] Missing JOB_ID, JOB_TOKEN, or JOOMLA_BASE_URL environment variables.")
        return 1

    worker_error = ""
    try:
        spec = fetch_spec(base_url, job_id, token)
        print(
            f"[OK] Loaded job #{job_id} ({spec.get('source_type')}:{spec.get('source_ref')}), "
            f"images={len(spec.get('images', []))}, render_only={spec.get('render_only')}, "
            f"platforms={spec.get('platforms')}"
        )

        with tempfile.TemporaryDirectory(prefix="exadas_reel_") as tmp:
            mp4_path = render_video(spec, Path(tmp))
            up_res = upload_video_chunked(base_url, job_id, token, mp4_path)
            print(f"[OK] Video hosted at: {up_res.get('video_url')}")

        if spec.get("render_only"):
            print("[INFO] render_only=1 -> Skipping publishing so you can preview the MP4 in Joomla Dashboard.")
            return 0

        platforms = spec.get("platforms") or []
        if "youtube" in platforms:
            publish_step(base_url, job_id, token, "youtube")

        if "facebook" in platforms:
            publish_step(base_url, job_id, token, "facebook")

        if "instagram" in platforms:
            init_res = publish_step(base_url, job_id, token, "instagram_init")
            if init_res.get("ok"):
                for poll in range(1, 25):
                    time.sleep(5)
                    fin = publish_step(base_url, job_id, token, "instagram_finish")
                    if fin.get("state") != "in_progress":
                        break
                    print(f"  ... Instagram encoding poll {poll}/24")

        return 0
    except Exception as exc:
        worker_error = str(exc)
        print(f"[ERROR] {worker_error}")
        return 1
    finally:
        cleanup(base_url, job_id, token, worker_error)


if __name__ == "__main__":
    sys.exit(main())
