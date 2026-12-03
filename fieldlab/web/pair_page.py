"""Phone pairing page (big QR code shown on the computer) and the home-screen app icon."""
from __future__ import annotations

import html
import io
import json

from PIL import Image, ImageDraw


def render_icon_png(size: int) -> bytes:
    """Simple lens/aperture style icon, drawn on the fly so no image files are needed."""
    scale = 4
    s = size * scale
    img = Image.new("RGB", (s, s), (10, 9, 12))
    d = ImageDraw.Draw(img)
    c = s / 2

    def ring(r: float, fill) -> None:
        d.ellipse([c - r, c - r, c + r, c + r], fill=fill)

    # Keep artwork inside the central 80% "safe zone" so maskable crops don't cut it.
    ring(s * 0.36, (214, 60, 52))
    ring(s * 0.29, (10, 9, 12))
    ring(s * 0.22, (58, 22, 30))
    ring(s * 0.13, (240, 236, 230))
    ring(s * 0.06, (10, 9, 12))
    img = img.resize((size, size), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


_STYLE = """
* { box-sizing: border-box; }
body { margin: 0; min-height: 100vh; background: #0A090C; color: #EDE7E3;
  font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Helvetica Neue", sans-serif;
  display: flex; align-items: center; justify-content: center; padding: 28px; }
.wrap { max-width: 980px; width: 100%; display: grid; grid-template-columns: auto 1fr; gap: 40px; align-items: center; }
h1 { font-size: 30px; margin: 0 0 6px; }
.sub { color: #A79E99; margin: 0 0 22px; font-size: 15px; }
.qr { background: #fff; border-radius: 22px; padding: 14px; box-shadow: 0 0 0 4px #D63C34; }
.qr img { display: block; width: 360px; height: 360px; image-rendering: pixelated; }
.url { margin-top: 12px; font-family: ui-monospace, Menlo, monospace; font-size: 12px; color: #A79E99;
  word-break: break-all; max-width: 388px; }
ol { padding-left: 22px; margin: 0; line-height: 1.75; font-size: 16px; }
li b { color: #fff; }
.card { background: #16131A; border: 1px solid #2A2430; border-radius: 14px; padding: 14px 16px; margin-top: 18px;
  font-size: 14px; line-height: 1.7; color: #CFC6C1; }
.warn { border-color: #8a5a00; background: #241a06; color: #ffd48a; }
details summary { cursor: pointer; color: #EDE7E3; }
.alt { display: flex; gap: 14px; align-items: center; margin-top: 10px; }
.alt img { width: 150px; height: 150px; background: #fff; border-radius: 10px; padding: 6px; image-rendering: pixelated; }
.off { max-width: 640px; text-align: center; }
.off code { background: #221d27; padding: 2px 6px; border-radius: 6px; }
@media (max-width: 760px) { .wrap { grid-template-columns: 1fr; justify-items: center; } .qr img { width: 280px; height: 280px; } }
"""


def render_pair_page(info: dict) -> str:
    if not info.get("lan_enabled"):
        return f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>FieldLab · 手机连接</title>
<style>{_STYLE}</style></head><body><div class="off">
<h1>📱 手机连接还没打开</h1>
<p class="sub">现在是「仅本机」模式，手机连不上。</p>
<div class="card">关掉现在这个 FieldLab 窗口，然后双击项目文件夹里的
<code>Start_FieldLab_户外手机版</code> 启动器（Mac 为 .command，Windows 为 .bat），这里就会出现可以扫的二维码。</div>
</div></body></html>"""

    url = html.escape(info.get("url") or "")
    mdns_url = info.get("mdns_url")
    no_net = not info.get("has_network", True)
    warn = ""
    if no_net:
        warn = """<div class="card warn">⚠️ 电脑现在没有连上任何 Wi-Fi 或热点，手机暂时连不上。
在户外请先打开<b>手机的个人热点</b>，让电脑连上它；连上后这一页会自动刷新二维码。</div>"""
    alt = ""
    if mdns_url:
        alt = f"""<div class="card"><details><summary>换了网络二维码就变？iPhone 可以用这个不变的地址</summary>
<div class="alt"><img id="qrMdns" src="/pair/qr.svg?which=mdns" alt="QR"><div>
用这个码添加到主屏幕后，无论电脑连的是家里 Wi-Fi 还是手机热点都能直接打开（需要 iPhone；部分安卓手机不支持）。
<div class="url">{html.escape(mdns_url)}</div></div></div></details></div>"""

    url_js = json.dumps(info.get("url") or "").replace("</", "<\\/")
    return f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>FieldLab · 扫码连接手机</title>
<link rel="icon" href="/icons/icon-192.png"><style>{_STYLE}</style></head><body>
<div class="wrap">
  <div>
    <div class="qr"><img id="qrIp" src="/pair/qr.svg?which=ip" alt="手机扫码连接"></div>
    <div class="url" id="urlText">{url}</div>
  </div>
  <div>
    <h1>📱 用手机相机扫一下</h1>
    <p class="sub">只需第一次扫码。之后手机会记住，不用再碰电脑。</p>
    <ol>
      <li>手机和电脑连<b>同一个 Wi-Fi</b>。户外没有 Wi-Fi 时：打开<b>手机个人热点</b>，让电脑连上它。</li>
      <li>用手机<b>相机</b>扫左边的二维码，点弹出的链接。</li>
      <li><b>添加到主屏幕</b>，以后像 App 一样点开：<br>
        iPhone：Safari 底部「分享」→「添加到主屏幕」<br>
        安卓：Chrome 右上角「⋮」→「添加到主屏幕」</li>
      <li>以后出门：电脑双击<b>户外手机版启动器</b> → 手机点主屏图标，就能用。</li>
    </ol>
    {warn}
    {alt}
    <div class="card">🔒 二维码里含有访问口令，相当于密码，别发给别人。口令会一直保持不变；
    如果手机丢了或口令泄露，在网页「⚙ 设置 → 手机访问」里点「重置口令」，旧手机就会失效。</div>
  </div>
</div>
<script>
  // Keep the QR code current if the computer switches Wi-Fi / hotspot (IP changes) or the token is reset.
  let last = {url_js};
  let lastNet = {"false" if no_net else "true"};
  setInterval(async () => {{
    try {{
      const d = await (await fetch("/api/network", {{cache: "no-store"}})).json();
      if (d.url !== last || String(!!d.has_network) !== String(lastNet)) location.reload();
    }} catch (e) {{}}
  }}, 4000);
</script>
</body></html>"""
