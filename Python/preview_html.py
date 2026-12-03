"""
Preview shell HTML generator for Simple Markdown Editor.
Generates a static page loaded once per theme; content is updated via innerHTML.
"""

import json
import sys
from pathlib import Path

from pygments.formatters import HtmlFormatter


def _vendor_dir() -> Path:
    """Vendor directory — works both in dev and PyInstaller (sys._MEIPASS) builds."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "vendor"  # type: ignore[attr-defined]
    return Path(__file__).parent.parent / "vendor"


def _vendor_script_tag(name: str) -> str | None:
    """Return a <script src="file://..."> tag for a vendor JS file, or None if missing.

    The file is referenced rather than inlined: inlining kept the whole library
    as a Python str for the process lifetime (mermaid: ~11 MB, as it contains
    non-ASCII chars) and rebuilt a ~28 MB shell string plus a ~7 MB temp file
    on every preview reload.
    """
    path = _vendor_dir() / name
    if path.exists():
        return f'<script src="{path.resolve().as_uri()}"></script>'
    return None


_MERMAID_CDN = "https://cdn.jsdelivr.net/npm/mermaid@{version}/dist/mermaid.min.js"
_MERMAID_CDN_DEFAULT_VERSION = "12"  # used only when vendor/VERSIONS.json is unreadable


def _mermaid_cdn_version() -> str:
    """Mermaid version recorded by update_mermaid.py, so the CDN fallback matches vendor."""
    try:
        with open(_vendor_dir() / "VERSIONS.json", encoding="utf-8") as f:
            return json.load(f)["mermaid"]
    except (OSError, ValueError, KeyError):
        return _MERMAID_CDN_DEFAULT_VERSION


def _mermaid_script_tag() -> str:
    """Return a <script> tag for mermaid.js.

    Prefers the local vendor file for offline use.
    Falls back to the CDN (same version as vendor) if the vendor file is missing.
    """
    return (_vendor_script_tag("mermaid.min.js")
            or f'<script src="{_MERMAID_CDN.format(version=_mermaid_cdn_version())}"></script>')


def _elk_script_tag() -> str:
    """Return a <script> tag for elk.bundled.js, or empty string if unavailable."""
    return _vendor_script_tag("elk.bundled.js") or ""


# JavaScript function injected into the shell page.
# Prepends an ELK init directive to complex flowcharts (edge count >= 20)
# so the ELK layout engine is used automatically — same logic as the standalone HTML.
_AUTO_ELK_JS = """\
  function autoInjectElk() {
    if (typeof ELK === 'undefined') return;
    document.querySelectorAll('.mermaid').forEach(el => {
      const code = el.textContent.trim();
      if (!code.startsWith('%%{init') && /^(flowchart|graph)\\b/im.test(code)) {
        const n = (code.match(/(-+>|=+>|-.->|--[^-])/g) || []).length;
        if (n >= 20) {
          el.textContent = "%%{init: {'flowchart': {'defaultRenderer': 'elk'}} }%%\\n" + code;
        }
      }
    });
  }
"""


def _shell_html(theme: dict, dark: bool, png_default_scale: int = 2) -> str:
    """Static page loaded once per theme. Content is updated via innerHTML."""
    t = theme
    # Pygments CSS for syntax highlighting
    style_name = "github-dark" if dark else "github"
    try:
        pygments_css = HtmlFormatter(style=style_name).get_style_defs(".codehilite")
    except Exception:
        pygments_css = HtmlFormatter(style="default").get_style_defs(".codehilite")

    return f"""\
<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<style>
  body {{
    margin: 0; padding: 24px 32px;
    font-family: 'Hiragino Sans', 'Yu Gothic', 'Meiryo', sans-serif;
    font-size: 15px; line-height: 1.75;
    background: {t['surface']}; color: {t['text']};
  }}
  h1,h2,h3,h4,h5,h6 {{ font-weight:700; margin:1.4em 0 .5em; color:{t['accent']}; }}
  h1 {{ font-size:1.9em; border-bottom:2px solid {t['accent']}; padding-bottom:.25em; }}
  h2 {{ font-size:1.45em; border-bottom:1px solid {t['border']}; padding-bottom:.2em; }}
  h3 {{ font-size:1.2em; }}
  p {{ margin:.75em 0; }}
  a {{ color:{t['accent']}; text-decoration:underline; }}
  strong {{ font-weight:700; }} em {{ font-style:italic; }}
  del {{ text-decoration:line-through; color:{t['text2']}; }}
  code {{
    font-family:'JetBrains Mono','Fira Code','Consolas',monospace;
    font-size:.88em; background:{t['surface2']}; padding:.15em .4em;
    border-radius:4px; color:{t['accent']};
  }}
  pre {{
    background:{t['surface2']}; border:1px solid {t['border']}; border-radius:6px;
    padding:0; overflow-x:auto; margin:1em 0;
  }}
  pre code {{ background:none; padding:0; color:{t['text']}; font-size:.85em; }}
  .codehilite {{ padding:16px; margin:0; }}
  .codehilite pre {{ padding:0; border:none; margin:0; background:transparent; }}
  blockquote {{
    border-left:3px solid {t['accent']}; margin:1em 0; padding:.5em 1em;
    color:{t['text2']}; background:{t['accent_bg']}; border-radius:0 6px 6px 0;
  }}
  ul, ol {{ padding-left:1.5em; margin:.75em 0; }}
  li {{ margin:.3em 0; }}
  table {{ border-collapse:collapse; width:100%; margin:1em 0; }}
  th, td {{ border:1px solid {t['border']}; padding:.5em .8em; text-align:left; }}
  th {{ background:{t['surface2']}; font-weight:600; }}
  tr:nth-child(even) td {{ background:{t['surface2']}; }}
  img {{ max-width:100%; border-radius:6px; }}
  hr {{ border:none; border-top:1px solid {t['border']}; margin:1.5em 0; }}
  /* mermaid / plantuml diagrams */
  .mermaid, .plantuml {{
    position: relative; text-align: center; margin: 1em 0;
    padding: 16px 16px 44px;
    background: {t['surface2']}; border: 1px solid {t['border']}; border-radius: 6px;
    overflow-x: auto;
  }}
  .plantuml svg {{ max-width: 100%; height: auto; }}
  /* previous diagram, shown dimmed while the edited one renders */
  .plantuml-stale {{ opacity: .45; }}
  .plantuml-error ul {{ margin: .4em 0; padding-left: 1.4em; text-align: left; }}
  .plantuml-error details {{ margin: .4em 0; text-align: left; }}
  .plantuml-error {{
    margin: 1em 0; padding: 12px 16px;
    background: {"#3a1515" if dark else "#fff0f0"};
    border: 1px solid {"#7a2020" if dark else "#f0a0a0"};
    border-radius: 6px; color: {"#f08080" if dark else "#c00"};
    font-size: .9em;
  }}
  .plantuml-error code {{ background: transparent; color: inherit; }}
  .plantuml-pending {{
    margin: 1em 0; padding: 12px 16px;
    background: {"#1e2a1e" if dark else "#f0f8f0"};
    border: 1px solid {"#3a5a3a" if dark else "#a0c8a0"};
    border-radius: 6px; color: {"#80b880" if dark else "#5a8a5a"};
    font-size: .9em; text-align: center;
  }}
  .diagram-actions {{
    position: absolute; bottom: 8px; right: 8px;
    display: flex; gap: 6px;
    opacity: 0; transition: opacity .2s;
  }}
  .mermaid:hover .diagram-actions, .plantuml:hover .diagram-actions {{ opacity: 1; }}
  .diagram-btn {{
    padding: 3px 10px; font-size: 11px; cursor: pointer;
    border: 1px solid {t['border']}; border-radius: 4px;
    background: {t['surface']}; color: {t['text2']};
    font-family: 'JetBrains Mono', monospace;
    transition: background .15s, color .15s, border-color .15s;
  }}
  .diagram-btn:hover {{ background: {t['accent']}; color: #fff; border-color: {t['accent']}; }}
  .diagram-btn.ok {{ background: #2a7a2a; color: #fff; border-color: #2a7a2a; }}
  .diagram-btn.ng {{ background: #a02020; color: #fff; border-color: #a02020; }}
  .png-scale-select {{
    padding: 3px 4px; font-size: 11px; cursor: pointer;
    border: 1px solid {t['border']}; border-radius: 4px;
    background: {t['surface']}; color: {t['text2']};
    font-family: 'JetBrains Mono', monospace;
    transition: background .15s, color .15s, border-color .15s;
  }}
  ::-webkit-scrollbar {{ width:6px; height:6px; }}
  ::-webkit-scrollbar-track {{ background:{t['surface2']}; }}
  ::-webkit-scrollbar-thumb {{ background:{t['border']}; border-radius:3px; }}
  /* Pygments */
  {pygments_css}

  /* ── Print / PDF ───────────────────────────────────────────────────────────── */
  @media print {{
    body {{
      font-size: 10.5pt;
      line-height: 1.6;
      background: white !important;
      color: black !important;
      padding: 0 !important;
      margin: 0 !important;
    }}
    h1, h2, h3, h4, h5, h6 {{ color: #111 !important; }}
    h1 {{ border-bottom-color: #333 !important; }}
    h2 {{ border-bottom-color: #aaa !important; }}
    a {{ color: #1a0dab !important; }}
    code {{
      background: #f4f4f4 !important;
      color: #333 !important;
    }}
    pre {{
      background: #f4f4f4 !important;
      border: 1px solid #ccc !important;
      overflow: visible;
      white-space: pre-wrap;
      page-break-inside: avoid;
      break-inside: avoid;
    }}
    blockquote {{
      background: #f9f9f9 !important;
      border-left-color: #888 !important;
      color: #444 !important;
    }}
    th {{ background: #eee !important; }}
    tr:nth-child(even) td {{ background: #f9f9f9 !important; }}
    table {{ page-break-inside: avoid; break-inside: avoid; }}
    /* 図のアクションボタンは非表示 */
    .diagram-actions {{ display: none !important; }}
    /* 図コンテナ: overflow を解放してクリップを防ぐ */
    .mermaid, .plantuml {{
      overflow: visible !important;
      padding: 8px !important;
      background: white !important;
      border: 1px solid #ccc !important;
      page-break-inside: avoid;
      break-inside: avoid;
      max-width: 100%;
    }}
    /* SVG: ページ幅に収まるよう縮小、縦横比を維持 */
    .mermaid svg, .plantuml svg {{
      max-width: 100% !important;
      width: auto !important;
      height: auto !important;
    }}
    img {{ max-width: 100% !important; }}
  }}
</style>
{_mermaid_script_tag()}
{_elk_script_tag()}
<script>
  const _mermaidTheme = '{"dark" if dark else "default"}';
  const BASE_FONT_SIZE = 14;
  let _currentFontSize = BASE_FONT_SIZE;
  window._defaultPngScale = {png_default_scale};

  // Mermaid's default font ("trebuchet ms", verdana, arial) has no Japanese
  // glyphs, so CJK text falls back to an OS-chosen font. On Windows this made
  // the label size Mermaid measured differ from the rendered text, cutting
  // labels off. Naming CJK-capable fonts explicitly keeps the two consistent.
  const _MERMAID_FONT_FAMILY =
    "'Hiragino Sans', 'Meiryo', 'Yu Gothic', 'Noto Sans CJK JP', sans-serif";

  function _initMermaid() {{
    mermaid.initialize({{
      startOnLoad: false,
      theme: _mermaidTheme,
      fontFamily: _MERMAID_FONT_FAMILY,
    }});
  }}
  _initMermaid();

  // Let HTML labels overflow their <foreignObject> instead of being clipped,
  // so any remaining measure/render mismatch never makes text unreadable.
  // Set as an attribute (not page CSS) so it also survives SVG/PNG export.
  function unclipLabels(svg) {{
    svg.querySelectorAll('foreignObject').forEach(fo => {{
      fo.setAttribute('overflow', 'visible');
    }});
  }}

  // Scale a rendered mermaid SVG by setting width/height from viewBox × scale factor.
  // This is more reliable than mermaid's fontSize config option.
  function scaleSvg(svg) {{
    const vb = svg.viewBox && svg.viewBox.baseVal;
    if (!vb || vb.width === 0) return;
    const scale = _currentFontSize / BASE_FONT_SIZE;
    svg.setAttribute('width',  (vb.width  * scale).toFixed(1));
    svg.setAttribute('height', (vb.height * scale).toFixed(1));
  }}

  // Called from Python on font size change — scales all existing diagrams instantly
  window.applyFontSize = function(px) {{
    _currentFontSize = px;
    document.body.style.fontSize = px + 'px';
    document.querySelectorAll('.mermaid svg').forEach(scaleSvg);
  }};

  // SVG → PNG data URL (white background)
  // Uses viewBox for full diagram size, not the clipped viewport rect.
  function svgToPngDataUrl(svg, scale) {{
    return new Promise((resolve, reject) => {{
      // Prefer viewBox (full diagram) over getBoundingClientRect (visible area only)
      const vb = svg.viewBox && svg.viewBox.baseVal;
      const w = (vb && vb.width  > 0) ? vb.width  : (svg.getBoundingClientRect().width  || 800);
      const h = (vb && vb.height > 0) ? vb.height : (svg.getBoundingClientRect().height || 400);

      // Clone and set explicit px dimensions so the browser renders at full size
      const clone = svg.cloneNode(true);
      clone.setAttribute('width',  w);
      clone.setAttribute('height', h);
      // Ensure xmlns is present for standalone serialization
      if (!clone.getAttribute('xmlns'))
        clone.setAttribute('xmlns', 'http://www.w3.org/2000/svg');

      const svgData = new XMLSerializer().serializeToString(clone);
      const b64 = btoa(unescape(encodeURIComponent(svgData)));
      const img = new Image();
      img.onload = () => {{
        const canvas = document.createElement('canvas');
        canvas.width  = w * scale;
        canvas.height = h * scale;
        const ctx = canvas.getContext('2d');
        ctx.scale(scale, scale);
        ctx.fillStyle = 'white';
        ctx.fillRect(0, 0, w, h);
        ctx.drawImage(img, 0, 0, w, h);
        resolve(canvas.toDataURL('image/png'));
      }};
      img.onerror = reject;
      img.src = 'data:image/svg+xml;base64,' + b64;
    }});
  }}

  async function copyAsPng(svg, btn, scaleSelect) {{
    const orig = btn.textContent;
    const scale = parseFloat(scaleSelect.value) || 2;
    try {{
      const dataUrl = await svgToPngDataUrl(svg, scale);
      const res   = await fetch(dataUrl);
      const blob  = await res.blob();
      await navigator.clipboard.write([new ClipboardItem({{'image/png': blob}})]);
      btn.textContent = '✓ Copied!'; btn.classList.add('ok');
      setTimeout(() => {{ btn.textContent = orig; btn.classList.remove('ok'); }}, 2000);
    }} catch(e) {{
      btn.textContent = '✗ Error'; btn.classList.add('ng');
      setTimeout(() => {{ btn.textContent = orig; btn.classList.remove('ng'); }}, 2000);
      console.error('Copy PNG failed:', e);
    }}
  }}

  function downloadSvg(svg, idx) {{
    const svgData = new XMLSerializer().serializeToString(svg);
    const dataUrl = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svgData);
    const a = document.createElement('a');
    a.href     = dataUrl;
    a.download = 'diagram_' + (idx + 1) + '.svg';
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
  }}

  // Intercept anchor-only links (#fragment) and smooth-scroll instead of navigating.
  // This avoids a full page reload that would wipe the JS-injected content.
  document.addEventListener('click', function(e) {{
    const a = e.target.closest('a[href^="#"]');
    if (!a) return;
    const fragment = a.getAttribute('href').slice(1);
    if (!fragment) return;
    const target = document.getElementById(fragment);
    if (target) {{
      e.preventDefault();
      target.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
    }}
  }});

  function addDiagramActions(el, idx) {{
    if (el.dataset.actions) return;
    const svg = el.querySelector('svg');
    if (!svg) return;  // SVG not ready yet (Mermaid async); MutationObserver will retry
    el.dataset.actions = '1';
    scaleSvg(svg);  // apply current font size scale immediately after render
    unclipLabels(svg);
    const wrap = document.createElement('div');
    wrap.className = 'diagram-actions';
    const scaleSelect = document.createElement('select');
    scaleSelect.className = 'png-scale-select';
    scaleSelect.title = 'PNG resolution (×)';
    const defaultScale = String(window._defaultPngScale || 2);
    for (const [label, val] of [['1×', '1'], ['2×', '2'], ['4×', '4'], ['8×', '8']]) {{
      const opt = document.createElement('option');
      opt.value = val; opt.textContent = label;
      if (val === defaultScale) opt.selected = true;
      scaleSelect.appendChild(opt);
    }}
    const pngBtn = document.createElement('button');
    pngBtn.className = 'diagram-btn';
    pngBtn.textContent = '📋 Copy PNG';
    pngBtn.onclick = () => copyAsPng(svg, pngBtn, scaleSelect);
    const svgBtn = document.createElement('button');
    svgBtn.className = 'diagram-btn';
    svgBtn.textContent = '⬇ SVG';
    svgBtn.onclick = () => downloadSvg(svg, idx);
    wrap.appendChild(scaleSelect); wrap.appendChild(pngBtn); wrap.appendChild(svgBtn);
    el.appendChild(wrap);
  }}

{_AUTO_ELK_JS}
</script>
</head>
<body><div id="content"></div></body>
</html>
"""
