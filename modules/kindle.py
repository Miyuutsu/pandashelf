"""Pure-stdlib zero-JS, e-ink friendly HTML catalog for Kindle Paperwhite browsers."""

import html
import urllib.parse
from typing import Any


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def _fmt_size(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes / (1024**3):.2f} GB"
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024**2):.1f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.0f} KB"
    return f"{size_bytes} B"


def _page_shell(title: str, kindle_prefix: str, body_html: str, query: str = "") -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)} - PandaShelf</title>
<style>
  body {{ font-family: Georgia, serif; background: #fff; color: #000; margin: 12px; line-height: 1.4; }}
  h1, h2 {{ margin: 0 0 10px 0; }}
  a {{ color: #000; text-decoration: underline; }}
  .nav {{ border-bottom: 2px solid #000; padding-bottom: 8px; margin-bottom: 12px; }}
  .nav a {{ display: inline-block; margin-right: 12px; font-weight: bold; font-size: 16px; }}
  .search {{ margin-bottom: 14px; }}
  .search input[type="text"] {{ font-size: 16px; padding: 6px; width: 65%; border: 2px solid #000; }}
  .search button {{ font-size: 16px; padding: 6px 12px; border: 2px solid #000; background: #eee; color: #000; }}
  .row {{ border-bottom: 1px solid #999; padding: 10px 0; }}
  .title {{ font-size: 18px; font-weight: bold; }}
  .meta {{ font-size: 14px; color: #333; margin-top: 2px; }}
  .dl {{ display: inline-block; margin-top: 6px; padding: 6px 12px; border: 2px solid #000; text-decoration: none; font-weight: bold; }}
  .pager {{ margin-top: 16px; padding-top: 10px; border-top: 2px solid #000; }}
  .pager a {{ display: inline-block; padding: 6px 12px; border: 2px solid #000; margin-right: 10px; text-decoration: none; font-weight: bold; }}
</style>
</head>
<body>
<div class="nav">
  <a href="{_esc(kindle_prefix)}">Home</a>
  <a href="{_esc(kindle_prefix)}/recent">Recent</a>
  <a href="{_esc(kindle_prefix)}/continue">Continue</a>
  <a href="{_esc(kindle_prefix)}/favorites">Favorites</a>
</div>
<form class="search" method="get" action="{_esc(kindle_prefix)}/search">
  <input type="text" name="q" value="{_esc(query)}" placeholder="Search title, author, series...">
  <button type="submit">Search</button>
</form>
{body_html}
</body>
</html>
"""


def _pager_html(
    base_href: str,
    *,
    total: int,
    limit: int,
    offset: int,
    extra_query: dict[str, str] | None = None,
) -> str:
    if total <= 0 or (total <= limit and offset == 0):
        return ""
    links: list[str] = []

    def _url(new_off: int) -> str:
        params = dict(extra_query or {})
        params["limit"] = str(limit)
        params["offset"] = str(new_off)
        return f"{base_href}?{urllib.parse.urlencode(params)}"

    if offset > 0:
        links.append(f'<a href="{_esc(_url(max(0, offset - limit)))}">&laquo; Prev</a>')
    start_n = min(total, offset + 1)
    end_n = min(total, offset + limit)
    links.append(f"<span>{start_n}-{end_n} of {total:,}</span>")
    if offset + limit < total:
        links.append(f'<a href="{_esc(_url(offset + limit))}">Next &raquo;</a>')
    return f'<div class="pager">{" ".join(links)}</div>'


def render_kindle_home(kindle_prefix: str, libraries: list[dict[str, Any]]) -> str:
    rows = ["<h1>PandaShelf</h1>"]
    if not libraries:
        rows.append("<p>No libraries indexed yet.</p>")
    for lib in libraries:
        sub = f"{lib['item_count']:,} items"
        if lib.get("series_count", 0) > 0:
            sub += f" &middot; {lib['series_count']:,} series"
        rows.append(
            f'<div class="row">'
            f'<div class="title"><a href="{_esc(kindle_prefix)}/libraries/{lib["id"]}">{_esc(lib["name"])}</a></div>'
            f'<div class="meta">{sub} ({_esc(lib["lib_type"])})</div>'
            f"</div>"
        )
    return _page_shell("Home", kindle_prefix, "\n".join(rows))


def render_kindle_series_list(
    *,
    kindle_prefix: str,
    lib: dict[str, Any],
    series_rows: list[dict[str, Any]],
    total: int,
    limit: int,
    offset: int,
) -> str:
    base_href = f"{kindle_prefix}/libraries/{lib['id']}"
    parts = [
        f"<h1>{_esc(lib['name'])} (Series)</h1>",
        f'<p><a href="{_esc(base_href)}?view=items">Switch to All Items ({lib["item_count"]:,})</a></p>',
    ]
    for ser in series_rows:
        meta_bits = [f"{ser.get('item_count', 0):,} volume(s)"]
        if ser.get("publisher"):
            meta_bits.append(ser["publisher"])
        parts.append(
            f'<div class="row">'
            f'<div class="title"><a href="{_esc(kindle_prefix)}/series/{ser["id"]}">{_esc(ser["title"])}</a></div>'
            f'<div class="meta">{_esc(" • ".join(meta_bits))}</div>'
            f"</div>"
        )
    parts.append(_pager_html(base_href, total=total, limit=limit, offset=offset))
    return _page_shell(lib["name"], kindle_prefix, "\n".join(parts))


def render_kindle_items_list(
    *,
    kindle_prefix: str,
    download_prefix: str,
    title: str,
    base_href: str,
    items: list[dict[str, Any]],
    total: int,
    limit: int,
    offset: int,
    subtitle: str = "",
    switch_link: tuple[str, str] | None = None,
    query: str = "",
    extra_query: dict[str, str] | None = None,
) -> str:
    parts = [f"<h1>{_esc(title)}</h1>"]
    if subtitle:
        parts.append(f"<p>{_esc(subtitle)}</p>")
    if switch_link:
        parts.append(f'<p><a href="{_esc(switch_link[0])}">{_esc(switch_link[1])}</a></p>')
    if not items:
        parts.append("<p>No items found.</p>")

    for it in items:
        mtype = (it.get("media_type") or "comic").upper()
        meta_bits: list[str] = [mtype]
        if it.get("artists_text"):
            meta_bits.append(it["artists_text"])
        if it.get("series"):
            s_lbl = it["series"]
            if it.get("volume"):
                s_lbl += f" Vol. {it['volume']}"
            elif it.get("number"):
                s_lbl += f" #{it['number']}"
            meta_bits.append(s_lbl)
        if it.get("size_bytes"):
            meta_bits.append(_fmt_size(it["size_bytes"]))

        dl_href = f"{download_prefix}/{it['id']}/download"
        parts.append(
            f'<div class="row">'
            f'<div class="title">{_esc(it["title"] or it["name"])}</div>'
            f'<div class="meta">{_esc(" • ".join(meta_bits))}</div>'
            f'<a class="dl" href="{_esc(dl_href)}">Download {mtype}</a>'
            f"</div>"
        )

    parts.append(
        _pager_html(base_href, total=total, limit=limit, offset=offset, extra_query=extra_query)
    )
    return _page_shell(title, kindle_prefix, "\n".join(parts), query=query)
