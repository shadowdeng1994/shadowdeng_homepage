#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""update.py —— 从 content/ 生成静态个人主页。

依赖：pyyaml、markdown；照片压缩需要 Pillow（未安装则按原图复制）。
若运行环境缺少 markdown 包，会自动回退到内置的极简 Markdown 渲染器
（仅用于本地预览；GitHub Actions 中会安装真正的 markdown 包）。

用法：
    python update.py            # 生成到 local/（本地预览）
    python update.py --out _site  # 生成到指定目录（供 CI 上传 Pages 产物）
"""
import os
import re
import sys
import glob
import html
import shutil
import hashlib
import struct
import argparse
import datetime

import yaml

try:
    from PIL import Image, ImageOps
    _HAS_PIL = True
except Exception:  # noqa: BLE001
    _HAS_PIL = False

try:
    import markdown as _markdown
    _HAVE_MARKDOWN = True
except ImportError:
    _markdown = None
    _HAVE_MARKDOWN = False

ROOT = os.path.dirname(os.path.abspath(__file__))
SOURCES = os.path.join(ROOT, 'sources')          # 手动维护的源文件（about / papers / news / software 清单 / research）
CONTENT = os.path.join(ROOT, 'content')          # 由 tool 脚本生成的数据（papers yml / news md / software yml）
TEMPLATES = os.path.join(ROOT, 'templates')
STATIC = os.path.join(ROOT, 'static')

ABOUT_DIR = os.path.join(SOURCES, 'about')
RESEARCH_DIR = os.path.join(SOURCES, 'research')
PAPERS_PDF = os.path.join(SOURCES, 'papers')      # 只放 PDF
PAPERS_YML = os.path.join(CONTENT, 'papers')      # 由 pdf2yml 生成
NEWS_DIR = os.path.join(CONTENT, 'news')          # md 与图片由 word2news 生成
SOFTWARE_DIR = os.path.join(CONTENT, 'software')  # yml 由 fetch_software 生成
PHOTOS_DIR = os.path.join(SOURCES, 'photos')      # 手动放照片（按日期文件夹）

PLACEHOLDER_RE = re.compile(r'\{\{[A-Z_]+\}\}')
FRONT_RE = re.compile(r'^\s*---\s*\n(.*?)\n---\s*\n?(.*)$', re.S)


# ---------------- 基础工具 ----------------
def read_text(path):
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()


def write_text(path, text):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def load_yaml(path):
    with open(path, 'r', encoding='utf-8') as f:
        return yaml.safe_load(f) or {}


def esc(s):
    return html.escape(str(s), quote=True)


def norm_ws(s):
    return ' '.join(str(s).split())


def _is_latin(ch):
    return bool(ch) and ch.isascii() and ch.isalnum()


def unwrap_zh(s):
    """中文段落内的软换行不加空格（仅英文单词之间的换行保留一个空格）；
    以列表标记开头的行仍作为新的一项。避免 Markdown 把软换行渲染成空格。"""
    paras = re.split(r'\n\s*\n', str(s or ''))
    out = []
    for p in paras:
        merged = []
        for ln in [x.strip() for x in p.split('\n') if x.strip()]:
            if not merged or re.match(r'^([-*+]|\d+\.)\s', ln):
                merged.append(ln)
            else:
                prev = merged[-1]
                sep = ' ' if (_is_latin(prev[-1:]) and _is_latin(ln[:1])) else ''
                merged[-1] = prev + sep + ln
        if merged:
            out.append('\n'.join(merged))
    return '\n\n'.join(out)


def render_inline(s):
    s = esc(s)
    s = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', s)
    s = re.sub(r'\*([^*]+)\*', r'<em>\1</em>', s)
    return s


def lang_block(en_html, zh_html, tag='span', cls=''):
    """把同一段内容的中英两版包进 .lang-en / .lang-zh，由前端按语言切换显示。"""
    c = (' ' + cls) if cls else ''
    return ('<%s class="lang-en%s">%s</%s><%s class="lang-zh%s">%s</%s>'
            % (tag, c, en_html, tag, tag, c, zh_html, tag))


def prettify_slug(slug):
    return slug.replace('-', ' ').replace('_', ' ').strip()


def fill(template, mapping):
    out = template
    for k, v in mapping.items():
        out = out.replace('{{%s}}' % k, v)
    left = set(PLACEHOLDER_RE.findall(out))
    if left:
        raise RuntimeError('未替换的占位符: ' + ', '.join(sorted(left)))
    return out


# ---------------- Markdown 渲染 ----------------
def _inline(s):
    s = esc(s)
    s = re.sub(r'!\[([^\]]*)\]\(([^)\s]+)(?:\s+&quot;[^&]*&quot;)?\)',
               r'<img src="\2" alt="\1">', s)
    s = re.sub(r'\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;[^&]*&quot;)?\)',
               r'<a href="\2">\1</a>', s)
    s = re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
    s = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', s)
    s = re.sub(r'(?<!\*)\*([^*]+)\*(?!\*)', r'<em>\1</em>', s)
    return s


def _mini_md(text):
    blocks = re.split(r'\n\s*\n', text.strip())
    out = []
    for b in blocks:
        lines = b.split('\n')
        st = [ln.strip() for ln in lines]
        nonempty = [x for x in st if x]
        if nonempty and all(re.match(r'^[-*]\s+', x) for x in nonempty):
            items = ''.join('<li>%s</li>' % _inline(re.sub(r'^[-*]\s+', '', x))
                            for x in nonempty)
            out.append('<ul>%s</ul>' % items)
        elif nonempty and all(re.match(r'^\d+\.\s+', x) for x in nonempty):
            items = ''.join('<li>%s</li>' % _inline(re.sub(r'^\d+\.\s+', '', x))
                            for x in nonempty)
            out.append('<ol>%s</ol>' % items)
        elif nonempty and all(x.startswith('> ') for x in nonempty):
            out.append('<blockquote>%s</blockquote>'
                       % '<br>'.join(_inline(x[2:]) for x in nonempty))
        elif len(nonempty) == 1 and re.match(r'^#{1,6}\s+', nonempty[0]):
            m = re.match(r'^(#{1,6})\s+(.*)$', nonempty[0])
            lvl = len(m.group(1))
            out.append('<h%d>%s</h%d>' % (lvl, _inline(m.group(2)), lvl))
        else:
            out.append('<p>%s</p>' % '<br>'.join(_inline(ln) for ln in lines if ln.strip()))
    return '\n'.join(out)


def render_md(text):
    text = (text or '').strip()
    if not text:
        return ''
    if _HAVE_MARKDOWN:
        return _markdown.markdown(text, extensions=['extra', 'sane_lists'])
    return _mini_md(text)


# ---------------- 数据加载 ----------------
def load_about():
    return load_yaml(os.path.join(ABOUT_DIR, 'info.yml'))


def load_research():
    files = glob.glob(os.path.join(RESEARCH_DIR, '*.yml'))
    items = []
    for f in files:
        d = load_yaml(f)
        try:
            order = int(d.get('order'))
        except (TypeError, ValueError):
            order = 999
        items.append((order, os.path.splitext(os.path.basename(f))[0], d))
    items.sort(key=lambda t: (t[0], t[1]))
    return [d for _, _, d in items]


def load_software():
    files = glob.glob(os.path.join(SOFTWARE_DIR, '*.yml'))
    items = []
    for f in files:
        d = load_yaml(f)
        try:
            order = int(d.get('order'))
        except (TypeError, ValueError):
            order = 999
        items.append((order, os.path.splitext(os.path.basename(f))[0], d))
    items.sort(key=lambda t: (t[0], t[1]))
    return [d for _, _, d in items]


def load_software_links():
    """读取 sources/software.txt 的「第二列」站点链接。

    每行格式：<GitHub 仓库链接>[<空白><站点链接>]。
    返回 {GitHub 链接(去尾部斜杠): 站点链接}，用于把卡片点击目标改成第二列；
    没有第二列的行不进入映射（仍跳 GitHub）。
    """
    path = os.path.join(SOURCES, 'software.txt')
    links = {}
    if not os.path.exists(path):
        return links
    for line in read_text(path).splitlines():
        parts = line.strip().split()
        if not parts or parts[0].startswith('#'):
            continue
        gh = parts[0].rstrip('/').lower()
        if len(parts) > 1:
            links[gh] = parts[1]
    return links


# ---------------- 照片墙 ----------------
PHOTO_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.gif')
PHOTO_MAX_DIM = 1920              # 长边超过这个像素就缩放
PHOTO_MAX_BYTES = 600 * 1024      # 超过这个体积就重新压缩
PHOTO_QUALITY = 82
PHOTO_THUMB_DIM = 640             # 首页/列表缩略图长边
PHOTO_THUMB_QUALITY = 80
if _HAS_PIL:
    _PHOTO_RESAMPLE = getattr(getattr(Image, 'Resampling', Image), 'LANCZOS', 1)


def _photo_size(path):
    """读取照片宽高；有 Pillow 时按 EXIF 方向校正。"""
    if _HAS_PIL:
        try:
            with Image.open(path) as im:
                im = ImageOps.exif_transpose(im)
                return im.size
        except Exception:  # noqa: BLE001
            pass
    return _image_size(path)


def _image_size(path):
    """用标准库读取图片宽高（PNG / JPEG / GIF / WebP），失败返回 (0, 0)。"""
    try:
        with open(path, 'rb') as f:
            head = f.read(32)
            if head.startswith(b'\x89PNG\r\n\x1a\n'):
                return struct.unpack('>II', head[16:24])
            if head[:6] in (b'GIF87a', b'GIF89a'):
                return struct.unpack('<HH', head[6:10])
            if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
                chunk = head[12:16]
                if chunk == b'VP8X':
                    return (1 + int.from_bytes(head[24:27], 'little'),
                            1 + int.from_bytes(head[27:30], 'little'))
                if chunk == b'VP8 ':
                    return (struct.unpack('<H', head[26:28])[0] & 0x3fff,
                            struct.unpack('<H', head[28:30])[0] & 0x3fff)
                if chunk == b'VP8L':
                    bits = int.from_bytes(head[21:25], 'little')
                    return ((bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1)
            if head[:2] == b'\xff\xd8':  # JPEG
                f.seek(2)
                while True:
                    b = f.read(1)
                    while b and b != b'\xff':
                        b = f.read(1)
                    if not b:
                        break
                    marker = f.read(1)
                    while marker == b'\xff':
                        marker = f.read(1)
                    if not marker:
                        break
                    if marker[0] in (0xD8, 0xD9):
                        continue
                    lb = f.read(2)
                    if len(lb) < 2:
                        break
                    seglen = struct.unpack('>H', lb)[0]
                    if marker[0] in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6,
                                     0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        data = f.read(5)
                        if len(data) < 5:
                            break
                        h, w = struct.unpack('>HH', data[1:5])
                        return w, h
                    f.seek(seglen - 2, 1)
    except Exception:
        pass
    return 0, 0


def _photo_date(name, path):
    m = re.match(r'(\d{4})[-_.]?(\d{2})[-_.]?(\d{2})', name)
    if m:
        return '%s-%s-%s' % m.groups()
    try:
        return datetime.datetime.fromtimestamp(os.path.getmtime(path)).strftime('%Y-%m-%d')
    except Exception:
        return ''


def _date_key(s):
    """把 2026-10-24 / 20261024 / 2026.10.24 统一成可排序的 8 位数字。"""
    digits = re.sub(r'\D', '', str(s or ''))
    return digits or '00000000'


def load_photos():
    """读取 sources/photos/ 下的照片。

    推荐结构：sources/photos/<日期>/<图片>（文件夹名即日期，如 2026-10-24）。
    也兼容直接放在 sources/photos/ 下的图片（日期取文件名前缀或文件时间）。
    按日期从新到旧排序。
    """
    if not os.path.isdir(PHOTOS_DIR):
        return []
    items = []
    for entry in sorted(os.listdir(PHOTOS_DIR)):
        full = os.path.join(PHOTOS_DIR, entry)
        if os.path.isdir(full):
            # 日期文件夹
            for f in sorted(os.listdir(full)):
                p = os.path.join(full, f)
                if not os.path.isfile(p) or os.path.splitext(f)[1].lower() not in PHOTO_EXTS:
                    continue
                w, h = _photo_size(p)
                items.append({
                    'file': f, 'rel': entry + '/' + f, 'date': entry,
                    'width': w or 1, 'height': h or 1,
                    'size': os.path.getsize(p),
                })
        elif os.path.isfile(full) and os.path.splitext(entry)[1].lower() in PHOTO_EXTS:
            w, h = _photo_size(full)
            items.append({
                'file': entry, 'rel': entry, 'date': _photo_date(entry, full),
                'width': w or 1, 'height': h or 1,
                'size': os.path.getsize(full),
            })
    items.sort(key=lambda d: (_date_key(d['date']), d['rel']), reverse=True)
    return items


def _photo_aspect(p):
    w = p.get('width') or 1
    h = p.get('height') or 1
    return min(max(w / h, 0.4), 2.6)


def build_photo_wall(photos, nominal_width=820, target_h=380):
    """首页拼接照片墙：取最新的一行，按各图比例横向拼接（约容下 3 张竖图）。"""
    if not photos:
        return ('<p class="photo-empty">%s</p>'
                % lang_block('Photos coming soon.', '照片整理中，敬请期待。'))
    row, ar_sum = [], 0.0
    for p in photos:
        ar = _photo_aspect(p)
        row.append((p, ar))
        ar_sum += ar
        if ar_sum * target_h >= nominal_width:
            break
    out = ['<div class="photo-row" style="aspect-ratio: %.4f;%s">'
           % (ar_sum, (' max-width: %.0fpx; margin: 0 auto;' % (440 * ar_sum)) if len(row) == 1 else '')]
    for p, ar in row:
        full = p.get('web_rel') or p['rel']
        thumb = p.get('thumb_rel') or full
        out.append(
            '<a class="photo-tile" href="photos/%s" target="_blank" rel="noopener" '
            'style="flex: %.4f 1 0;"><img src="photos/%s" alt="%s" loading="lazy"></a>'
            % (esc(full), ar, esc(thumb), esc(p['file'])))
    out.append('</div>')
    return '\n'.join(out)


def build_photo_gallery(photos):
    """全部照片页：瀑布流，从新到旧。"""
    if not photos:
        return ('<p class="photo-empty">%s</p>'
                % lang_block('Photos coming soon.', '照片整理中，敬请期待。'))
    out = []
    for p in photos:
        full = p.get('web_rel') or p['rel']
        thumb = p.get('thumb_rel') or full
        out.append(
            '<figure class="photo-item"><a href="photos/%s" target="_blank" rel="noopener">'
            '<img src="photos/%s" alt="%s" loading="lazy"></a></figure>'
            % (esc(full), esc(thumb), esc(p['file'])))
    return '\n'.join(out)


def _photo_target(dest, rel):
    path = os.path.join(dest, *rel.split('/'))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _save_jpeg(im, path, quality=PHOTO_QUALITY):
    im.convert('RGB').save(path, 'JPEG', quality=quality,
                           optimize=True, progressive=True)


def _make_thumb(dest, full_rel, thumb_rel):
    """从压缩后的全图生成列表/首页用的小图。"""
    src_path = os.path.join(dest, *full_rel.split('/'))
    with Image.open(src_path) as im:
        im = ImageOps.exif_transpose(im)
        im.thumbnail((PHOTO_THUMB_DIM, PHOTO_THUMB_DIM), _PHOTO_RESAMPLE)
        ext = os.path.splitext(thumb_rel)[1].lower()
        out_path = _photo_target(dest, thumb_rel)
        if ext in ('.jpg', '.jpeg'):
            _save_jpeg(im, out_path, quality=PHOTO_THUMB_QUALITY)
        elif ext == '.webp':
            im.save(out_path, 'WEBP', quality=PHOTO_THUMB_QUALITY, method=6)
        elif ext == '.png':
            has_alpha = im.mode in ('RGBA', 'LA') or 'transparency' in im.info
            if has_alpha:
                im.save(out_path, 'PNG', optimize=True)
            else:
                _save_jpeg(im, out_path, quality=PHOTO_THUMB_QUALITY)
        else:
            shutil.copy2(src_path, out_path)


def copy_photos(out, photos):
    """把照片复制到输出目录；过大/过重的照片自动缩放并重新压缩。"""
    dest = os.path.join(out, 'photos')
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    if not photos:
        return
    if not _HAS_PIL:
        print('  [warn] 未安装 Pillow，照片将按原图复制（pip install Pillow 可启用压缩）')

    for p in photos:
        src = os.path.join(PHOTOS_DIR, *p['rel'].split('/'))
        rel = p['rel']
        ext = os.path.splitext(rel)[1].lower()
        target_rel = rel
        done = False

        if _HAS_PIL and ext != '.gif':
            try:
                with Image.open(src) as im:
                    im = ImageOps.exif_transpose(im)
                    w, h = im.size
                    too_big = max(w, h) > PHOTO_MAX_DIM
                    too_heavy = p.get('size', 0) > PHOTO_MAX_BYTES
                    if too_big or too_heavy:
                        if too_big:
                            im.thumbnail((PHOTO_MAX_DIM, PHOTO_MAX_DIM), _PHOTO_RESAMPLE)
                        if ext in ('.jpg', '.jpeg'):
                            target_rel = rel
                            _save_jpeg(im, _photo_target(dest, target_rel))
                        elif ext == '.png':
                            has_alpha = (im.mode in ('RGBA', 'LA')
                                         or 'transparency' in im.info)
                            if has_alpha:
                                target_rel = rel
                                im.save(_photo_target(dest, target_rel), 'PNG', optimize=True)
                            else:
                                target_rel = os.path.splitext(rel)[0] + '.jpg'
                                _save_jpeg(im, _photo_target(dest, target_rel))
                        elif ext == '.webp':
                            target_rel = rel
                            im.save(_photo_target(dest, target_rel), 'WEBP',
                                    quality=PHOTO_QUALITY, method=6)
                        else:
                            target_rel = rel
                            shutil.copy2(src, _photo_target(dest, target_rel))
                        done = True
                        # 压缩后反而更大：回退原图
                        if target_rel == rel:
                            target = _photo_target(dest, target_rel)
                            if os.path.getsize(target) >= p.get('size', 0):
                                shutil.copy2(src, target)
            except Exception as e:  # noqa: BLE001
                print('  [warn] 照片压缩失败，使用原图: %s (%s)' % (rel, e))
                done = False
                target_rel = rel

        if not done:
            target_rel = rel
            shutil.copy2(src, _photo_target(dest, target_rel))

        p['web_rel'] = target_rel
        if _HAS_PIL and ext != '.gif':
            thumb_rel = 'thumbs/' + target_rel
            try:
                _make_thumb(dest, target_rel, thumb_rel)
                p['thumb_rel'] = thumb_rel
            except Exception as e:  # noqa: BLE001
                print('  [warn] 缩略图生成失败，使用原图: %s (%s)' % (rel, e))
                p['thumb_rel'] = target_rel
        else:
            p['thumb_rel'] = target_rel


def _paper_date_key(s):
    m = re.match(r'(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?', str(s or ''))
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


def _find_pdf(slug):
    for d in (PAPERS_PDF, PAPERS_YML):
        p = os.path.join(d, slug + '.pdf')
        if os.path.exists(p):
            return p
    return None


def load_papers():
    slugs = set()
    for f in glob.glob(os.path.join(PAPERS_YML, '*.yml')):
        slugs.add(os.path.splitext(os.path.basename(f))[0])
    for f in glob.glob(os.path.join(PAPERS_PDF, '*.pdf')):
        slugs.add(os.path.splitext(os.path.basename(f))[0])
    papers = []
    for slug in slugs:
        ypath = os.path.join(PAPERS_YML, slug + '.yml')
        ppath = _find_pdf(slug)
        data = load_yaml(ypath) if os.path.exists(ypath) else {}
        date = str(data.get('date') or '')
        try:
            citations = int(data.get('citations'))
        except (TypeError, ValueError):
            citations = None
        papers.append({
            'slug': slug,
            'title': data.get('title') or prettify_slug(slug),
            'authors': data.get('authors') or [],
            'venue': data.get('venue') or '',
            'year': _paper_date_key(date)[0],
            'date': date,
            'doi': data.get('doi') or '',
            'citations': citations,
            'corresponding': data.get('corresponding') or [],
            'co_first': data.get('co_first') or [],
            'abstract': data.get('abstract') or '',
            'abstract_en': data.get('abstract_en') or '',
            'has_pdf': ppath is not None,
        })
    papers.sort(key=lambda p: (_paper_date_key(p['date']), p['slug']), reverse=True)
    return papers


def _fmt_date(v, stem):
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.strftime('%Y-%m-%d')
    if v:
        return str(v)
    m = re.match(r'(\d{4}-\d{2}-\d{2})', stem)
    return m.group(1) if m else ''


def _date_key(s):
    try:
        return datetime.datetime.strptime(s, '%Y-%m-%d')
    except (ValueError, TypeError):
        return datetime.datetime.min


def _strip_md(text):
    t = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', text)
    t = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', t)
    t = re.sub(r'[#>*_`]', '', t)
    return re.sub(r'\s+', ' ', t).strip()


def _summarize(text, n=120):
    s = _strip_md(text)
    return s[:n].rstrip() + '…' if len(s) > n else s


def load_news():
    d = NEWS_DIR
    posts = []
    for f in glob.glob(os.path.join(d, '*.md')):
        stem = os.path.splitext(os.path.basename(f))[0]
        raw = read_text(f)
        m = FRONT_RE.match(raw)
        if m:
            fm = yaml.safe_load(m.group(1)) or {}
            body = m.group(2)
        else:
            fm, body = {}, raw
        title = fm.get('title') or prettify_slug(re.sub(r'^\d{4}-\d{2}-\d{2}-', '', stem))
        title_en = fm.get('title_en') or ''
        body_en = fm.get('body_en') or ''
        date_str = _fmt_date(fm.get('date'), stem)
        first = lambda t: re.split(r'\n\s*\n', (t or '').strip())[0]
        posts.append({
            'stem': stem, 'title': title, 'title_en': title_en,
            'date': date_str, 'body': body, 'body_en': body_en,
            'summary': _summarize(first(body)),
            'summary_en': _summarize(first(body_en)) if body_en else '',
        })
    posts.sort(key=lambda p: (_date_key(p['date']), p['stem']), reverse=True)
    return posts


# ---------------- 片段构建 ----------------
def build_about(info, avatar_src):
    name_zh = info.get('name', '')
    name_en = info.get('name_en') or name_zh
    head_en = ' · '.join([x for x in [info.get('title_en'), info.get('affiliation_en')] if x])
    head_zh = ' · '.join([x for x in [info.get('title'), info.get('affiliation')] if x])
    if avatar_src:
        avatar_html = '<img class="avatar" src="%s" alt="%s">' % (esc(avatar_src), esc(name_en))
    else:
        avatar_html = '<div class="avatar">%s</div>' % esc(name_en[:1])
    email = info.get('email', '')
    email_html = ('<p class="muted"><a href="mailto:%s">%s</a></p>' % (esc(email), esc(email))) if email else ''
    links = info.get('links') or []
    links_html = ''
    if links:
        parts = []
        for l in links:
            url = str(l.get('url', ''))
            ext = ' target="_blank" rel="noopener"' if url.startswith('http') else ''
            label_en = l.get('label_en') or l.get('label', '')
            label_zh = l.get('label') or l.get('label_en', '')
            parts.append('<span class="link-item">%s: <a href="%s"%s>%s</a></span>'
                         % (lang_block(esc(label_en), esc(label_zh)), esc(url), ext, esc(url)))
        links_html = '<div class="links">%s</div>' % ''.join(parts)
    bio_html = lang_block(render_md(info.get('bio_en', '')), render_md(unwrap_zh(info.get('bio', ''))),
                          tag='div', cls='bio')
    return (
        '<div class="about-header">\n'
        '  %s\n'
        '  <div>\n'
        '    <h1 class="about-name">%s</h1>\n'
        '    <p class="muted">%s</p>\n'
        '    %s\n'
        '    %s\n'
        '  </div>\n'
        '</div>\n'
        '%s'
    ) % (avatar_html, lang_block(esc(name_en), esc(name_zh)),
         lang_block(esc(head_en), esc(head_zh)), email_html, links_html, bio_html)


def build_research(items):
    slides = []
    for i, d in enumerate(items, 1):
        def block(title, desc, tags):
            tag_items = ''.join('<li>%s</li>' % esc(t) for t in (tags or []))
            return ('<h3 class="slide-title">%s</h3>\n'
                    '<p class="slide-desc">%s</p>\n'
                    '<ul class="slide-tags">%s</ul>') % (esc(title), esc(desc), tag_items)
        en = block(d.get('title_en') or d.get('title', ''),
                   norm_ws(d.get('description_en') or d.get('description', '')),
                   d.get('tags_en') or d.get('tags'))
        zh = block(d.get('title', ''), unwrap_zh(d.get('description', '')), d.get('tags'))
        slides.append(
            '<div class="slide">\n'
            '  <div class="slide-num">%02d</div>\n'
            '  <div class="lang-en">%s</div>\n'
            '  <div class="lang-zh">%s</div>\n'
            '</div>' % (i, en, zh)
        )
    return '\n'.join(slides)


def build_software(items, links=None, limit=None):
    links = links or {}
    sel = items[:limit] if limit else items
    out = []
    for d in sel:
        title_en = d.get('title_en') or d.get('title') or d.get('name') or ''
        title = d.get('title') or title_en
        url = str(d.get('url') or '')
        # software.txt 若给了第二列站点链接，点击卡片时优先跳转该地址
        url = links.get(url.rstrip('/').lower(), url)
        desc_en = d.get('description_en') or d.get('description') or ''
        desc = d.get('description') or desc_en
        lang = d.get('language') or ''
        tags = d.get('tags') or []
        tags_en = d.get('tags_en') or tags
        lang_chip = '<span class="sw-lang">%s</span>' % esc(lang) if lang else ''
        tag_items = ''.join('<li>%s</li>' % esc(t) for t in tags)
        tag_items_en = ''.join('<li>%s</li>' % esc(t) for t in tags_en)
        href = (' href="%s" target="_blank" rel="noopener"' % esc(url)) if url else ''
        out.append(
            '<li class="software-card">\n'
            '  <a class="sw-title"%s>%s <span class="sw-ext">↗</span></a>\n'
            '  <p class="sw-desc">%s</p>\n'
            '  <div class="sw-meta">%s'
            '<ul class="sw-tags lang-en">%s</ul>'
            '<ul class="sw-tags lang-zh">%s</ul></div>\n'
            '</li>' % (href, lang_block(esc(title_en), esc(title)),
                       lang_block(esc(norm_ws(desc_en)), esc(unwrap_zh(desc))),
                       lang_chip, tag_items_en, tag_items)
        )
    return '\n'.join(out)


def _name_key(s):
    return re.sub(r'[^a-z]', '', str(s).lower())


def _paper_meta(p):
    corr = set(_name_key(x) for x in p.get('corresponding') or [])
    cof = set(_name_key(x) for x in p.get('co_first') or [])

    def disp(a):
        marks = ''
        if _name_key(a) in cof:
            marks += '#'
        if _name_key(a) in corr:
            marks += '*'
        out = render_inline(a)
        if marks:
            out += '<sup class="author-mark">%s</sup>' % marks
        return out

    parts = []
    if p['authors']:
        parts.append(', '.join(disp(a) for a in p['authors']))
    if p['venue']:
        parts.append(render_inline(p['venue']))
    if p['year']:
        parts.append(str(p['year']))
    return ' · '.join(parts)


SELF_NAME = 'Shanjun Deng'


def is_lead_paper(p):
    """本人为通讯（含共通）、一作或共一的论文。"""
    key = _name_key(SELF_NAME)
    corr = set(_name_key(x) for x in p.get('corresponding') or [])
    cof = set(_name_key(x) for x in p.get('co_first') or [])
    if key in corr or key in cof:
        return True
    return bool(p['authors']) and _name_key(p['authors'][0]) == key


def build_papers(papers, limit=None, numbered=False):
    sel = papers[:limit] if limit else papers
    out = []
    for i, p in enumerate(sel, 1):
        bits = ['<li class="paper">']
        if numbered:
            bits.append('  <div class="item-num">%02d</div>' % i)
        bits.append('  <h3>%s</h3>' % render_inline(p['title']))
        meta = _paper_meta(p)
        if meta:
            bits.append('  <p class="meta">%s</p>' % meta)
        if (p.get('citations') or 0) > 0:
            bits.append('  <span class="cite-badge">%s</span>'
                        % lang_block('Cited by %d' % p['citations'], '被引 %d' % p['citations']))
        notes_en = []
        notes_zh = []
        if p.get('co_first'):
            notes_en.append('# Co-first author')
            notes_zh.append('# 共同第一作者')
        if p.get('corresponding'):
            notes_en.append('* Corresponding author')
            notes_zh.append('* 通讯作者')
        if notes_en:
            bits.append('  <p class="author-note">%s</p>'
                        % lang_block(esc(' · '.join(notes_en)), esc(' · '.join(notes_zh))))
        if p.get('abstract_en'):
            bits.append('  <p class="abstract lang-en">%s</p>' % render_inline(norm_ws(p['abstract_en'])))
        if p['abstract']:
            bits.append('  <p class="abstract lang-zh">%s</p>' % render_inline(unwrap_zh(p['abstract'])))
        if p['has_pdf']:
            bits.append('  <a class="pdf-link" href="assets/papers/%s.pdf" target="_blank" rel="noopener">📄 %s</a>'
                        % (esc(p['slug']), lang_block('Download PDF', '下载 PDF')))
        bits.append('</li>')
        out.append('\n'.join(bits))
    return '\n'.join(out)


def build_news(posts, limit=None, numbered=False):
    sel = posts[:limit] if limit else posts
    out = []
    for i, p in enumerate(sel, 1):
        num = ('  <div class="item-num">%02d</div>\n' % i) if numbered else ''
        title_html = lang_block(esc(p['title_en']), esc(p['title'])) if p.get('title_en') else esc(p['title'])
        summary_html = (lang_block(esc(p['summary_en']), esc(p['summary']))
                        if p.get('summary_en') else esc(p['summary']))
        out.append(
            '<li class="news-item">\n'
            '%s'
            '  <span class="date">%s</span>\n'
            '  <a class="title" href="news/%s/">%s</a>\n'
            '  <p class="summary">%s</p>\n'
            '</li>' % (num, esc(p['date']), esc(p['stem']), title_html, summary_html)
        )
    return '\n'.join(out)


# ---------------- 资源与页面输出 ----------------
def copy_assets(info, out):
    assets = os.path.join(out, 'assets')
    if os.path.isdir(assets):
        shutil.rmtree(assets)
    os.makedirs(os.path.join(assets, 'papers'), exist_ok=True)
    avatar_src = None
    avatar = info.get('avatar')
    if avatar:
        src = os.path.join(ABOUT_DIR, avatar)
        if os.path.exists(src):
            dest = os.path.join(assets, avatar)
            shutil.copy2(src, dest)
            with open(dest, 'rb') as f:
                v = hashlib.sha1(f.read()).hexdigest()[:10]
            avatar_src = 'assets/%s?v=%s' % (avatar, v)
    for d in (PAPERS_PDF, PAPERS_YML):
        for f in glob.glob(os.path.join(d, '*.pdf')):
            shutil.copy2(f, os.path.join(assets, 'papers', os.path.basename(f)))
    return avatar_src


def logo_files():
    bright = None
    for n in ('logo_bright.png', 'logo.png', 'logo.jpg', 'logo.jpeg', 'logo.webp', 'logo.svg'):
        if os.path.exists(os.path.join(STATIC, n)):
            bright = n
            break
    dark = None
    for n in ('logo_dark.png', 'logo_dark.jpg', 'logo_dark.jpeg', 'logo_dark.webp'):
        if os.path.exists(os.path.join(STATIC, n)):
            dark = n
            break
    if bright is None:
        bright = 'logo.svg'
    if dark is None:
        dark = bright
    return bright, dark


def asset_version():
    h = hashlib.sha1()
    for name in set(['style.css', 'main.js', 'celltree.js'] + list(logo_files())):
        with open(os.path.join(STATIC, name), 'rb') as f:
            h.update(f.read())
    return h.hexdigest()[:10]


def build_news_pages(posts, out, asset_v, logo_light, logo_dark):
    newsdir = os.path.join(out, 'news')
    if os.path.isdir(newsdir):
        shutil.rmtree(newsdir)
    tpl = read_text(os.path.join(TEMPLATES, 'post.template.html'))
    for p in posts:
        dest = os.path.join(newsdir, p['stem'])
        os.makedirs(dest, exist_ok=True)
        imgsrc = os.path.join(CONTENT, 'news', p['stem'])
        if os.path.isdir(imgsrc):
            for f in os.listdir(imgsrc):
                fp = os.path.join(imgsrc, f)
                if os.path.isfile(fp):
                    shutil.copy2(fp, os.path.join(dest, f))
        title_html = lang_block(esc(p['title_en']), esc(p['title'])) if p.get('title_en') else esc(p['title'])
        content_html = render_md(unwrap_zh(p['body']))
        if p.get('body_en'):
            content_html = lang_block(render_md(p['body_en']), content_html, tag='div')
        page = fill(tpl, {
            'TITLE': title_html,
            'DATE': esc(p['date']),
            'CONTENT': content_html,
            'ASSET_V': asset_v,
            'LOGO_LIGHT': logo_light,
            'LOGO_DARK': logo_dark,
        })
        write_text(os.path.join(dest, 'index.html'), page)


def copy_static(out):
    for name in ('style.css', 'main.js', 'celltree.js'):
        shutil.copy2(os.path.join(STATIC, name), os.path.join(out, name))
    for name in set(logo_files()):
        shutil.copy2(os.path.join(STATIC, name), os.path.join(out, name))
    write_text(os.path.join(out, '.nojekyll'), '')


def main():
    ap = argparse.ArgumentParser(description='生成静态个人主页')
    ap.add_argument('--out', default=os.path.join(ROOT, 'local'),
                    help='输出目录（默认 local/，本地预览用；CI 用 --out _site）')
    ap.add_argument('--no-citations', action='store_true',
                    help='跳过按 DOI 抓取引用数（沿用 yml 现有值）')
    args = ap.parse_args()
    out = os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)

    # 先按 DOI 抓取引用数写回 yml（失败则沿用现有值，不影响构建）
    if not args.no_citations:
        try:
            sys.path.insert(0, os.path.join(ROOT, 'tool'))
            import fetch_citations
            print('抓取引用数（OpenAlex）...')
            fetch_citations.update_all(verbose=True)
        except Exception as e:  # noqa: BLE001
            print('  [warn] 引用数抓取失败，沿用 yml 现有值: %s' % e)

    info = load_about()
    name_zh = info.get('name', '')
    name_en = info.get('name_en') or name_zh
    updated = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    asset_v = asset_version()
    logo_light, logo_dark = logo_files()

    avatar_src = copy_assets(info, out)
    photos = load_photos()
    copy_photos(out, photos)
    about_html = build_about(info, avatar_src)
    research_html = build_research(load_research())
    papers = load_papers()
    news = load_news()
    lead_papers = [p for p in papers if is_lead_paper(p)]
    if news:
        news_all = build_news(news, numbered=True)
        news_latest = build_news(news, 5)
    else:
        news_all = news_latest = '<li class="news-empty">%s</li>' % lang_block(
            'No news yet — stay tuned.', '暂无新闻，敬请期待。')

    software = load_software()
    software_links = load_software_links()
    if software:
        software_html = build_software(software, software_links, limit=6)
    else:
        software_html = '<li class="software-empty">%s</li>' % lang_block(
            'Repositories coming soon.', '代码库整理中，敬请期待。')

    photos_html = build_photo_wall(photos)

    idx = fill(read_text(os.path.join(TEMPLATES, 'index.template.html')), {
        'NAME_EN': esc(name_en),
        'NAME_ZH': esc(name_zh),
        'ABOUT': about_html,
        'RESEARCH': research_html,
        'PAPERS': build_papers(lead_papers, 5),
        'NEWS': news_latest,
        'SOFTWARE': software_html,
        'PHOTOS': photos_html,
        'UPDATED_AT': esc(updated),
        'ASSET_V': asset_v,
        'LOGO_LIGHT': logo_light,
        'LOGO_DARK': logo_dark,
    })
    write_text(os.path.join(out, 'index.html'), idx)

    write_text(os.path.join(out, 'papers.html'),
               fill(read_text(os.path.join(TEMPLATES, 'papers.template.html')), {
                   'NAME_EN': esc(name_en),
                   'NAME_ZH': esc(name_zh),
                   'PAPERS': build_papers(papers, numbered=True),
                   'UPDATED_AT': esc(updated),
                   'ASSET_V': asset_v,
                   'LOGO_LIGHT': logo_light,
                   'LOGO_DARK': logo_dark,
               }))

    write_text(os.path.join(out, 'news.html'),
               fill(read_text(os.path.join(TEMPLATES, 'news.template.html')), {
                   'NAME_EN': esc(name_en),
                   'NAME_ZH': esc(name_zh),
                   'NEWS': news_all,
                   'UPDATED_AT': esc(updated),
                   'ASSET_V': asset_v,
                   'LOGO_LIGHT': logo_light,
                   'LOGO_DARK': logo_dark,
               }))

    software_all_html = (build_software(software, software_links) if software
                         else '<li class="software-empty">%s</li>' % lang_block(
                             'Repositories coming soon.', '代码库整理中，敬请期待。'))
    write_text(os.path.join(out, 'software.html'),
               fill(read_text(os.path.join(TEMPLATES, 'software.template.html')), {
                   'NAME_EN': esc(name_en),
                   'NAME_ZH': esc(name_zh),
                   'SOFTWARE': software_all_html,
                   'UPDATED_AT': esc(updated),
                   'ASSET_V': asset_v,
                   'LOGO_LIGHT': logo_light,
                   'LOGO_DARK': logo_dark,
               }))

    write_text(os.path.join(out, 'photos.html'),
               fill(read_text(os.path.join(TEMPLATES, 'photos.template.html')), {
                   'NAME_EN': esc(name_en),
                   'NAME_ZH': esc(name_zh),
                   'PHOTOS': build_photo_gallery(photos),
                   'UPDATED_AT': esc(updated),
                   'ASSET_V': asset_v,
                   'LOGO_LIGHT': logo_light,
                   'LOGO_DARK': logo_dark,
               }))

    build_news_pages(news, out, asset_v, logo_light, logo_dark)
    copy_static(out)

    print('生成完成 -> %s' % out)
    print('  markdown 渲染器: %s' % ('markdown 包' if _HAVE_MARKDOWN else '内置极简回退'))
    print('  论文 %d 篇 / 新闻 %d 篇 / 研究卡片 %d 张'
          % (len(papers), len(news), len(research_html.split('class="slide"')) - 1))


if __name__ == '__main__':
    main()
