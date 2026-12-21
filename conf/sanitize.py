"""HTML 白名單清理：後台編輯器內容在儲存與輸出時使用"""
import nh3

_TAGS = {
    'p', 'br', 'hr', 'div', 'span', 'a', 'img', 'iframe', 'blockquote', 'pre', 'code',
    'strong', 'b', 'em', 'i', 'u', 's', 'sub', 'sup', 'ol', 'ul', 'li',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'table', 'thead', 'tbody', 'tr', 'th', 'td',
}
_ATTRIBUTES = {
    '*': {'class', 'title', 'style'},
    'a': {'href', 'target'},
    'img': {'src', 'alt', 'width', 'height'},
    'iframe': {'src', 'width', 'height', 'frameborder', 'allowfullscreen'},
    'td': {'colspan', 'rowspan'},
    'th': {'colspan', 'rowspan'},
}
_STYLES = {'width', 'height', 'display', 'margin', 'float', 'text-align', 'color', 'background-color'}
_IFRAME_SRC = ('https://www.youtube.com/embed/', 'https://www.youtube-nocookie.com/embed/', '//www.youtube.com/embed/')


def _filter_attribute(tag, attribute, value):
    if attribute in ('src', 'href'):
        v = value.strip().lower()
        if tag == 'iframe':
            return value if v.startswith(_IFRAME_SRC) else None
        if v.startswith('data:') and not (tag == 'img' and v.startswith('data:image/')):
            return None
    return value


def sanitize_html(html):
    """移除 script、事件屬性、javascript: 連結等，保留編輯器會產生的格式。None 與空字串原樣回傳。"""
    if not html:
        return html
    return nh3.clean(
        str(html), tags=_TAGS, attributes=_ATTRIBUTES, attribute_filter=_filter_attribute,
        url_schemes={'http', 'https', 'mailto', 'tel', 'data'}, filter_style_properties=_STYLES,
    )


def sanitize_italic(html):
    """只保留斜體標籤（學名），其餘文字跳脫"""
    return nh3.clean(str(html), tags={'i', 'em'}, attributes={'i': {'class'}, 'em': {'class'}})
