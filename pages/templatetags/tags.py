import json
import re
from typing import List, Dict
from bs4 import BeautifulSoup
from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe 
from django.utils.translation import gettext
from datetime import timedelta
from conf.sanitize import sanitize_html, sanitize_italic
from conf.utils import notif_map
from pages.models import Notification
from manager.models import User

register = template.Library()

with open('/code/data/variants.json', 'r', encoding='utf-8') as f:
    var_dict = json.load(f)

with open('/code/data/composites.json', 'r', encoding='utf-8') as f:
    comp_dict = json.load(f)


# 1. 異體字群組

variant_groups: List[List[str]] = var_dict

# 2. 會意字 ↔ 合成組合 映射
composite_map: Dict[str, str] = comp_dict
reverse_composite_map: Dict[str, str] = {v: k for k, v in composite_map.items()}

# 3. 查詢某個字的異體群組
def get_word_variants(char: str) -> List[str]:
    for group in variant_groups:
        if char in group:
            return group
    return [char]

# 4. 對一串文字生成正則 pattern，例如「台灣」→ [台臺]灣
def generate_pattern_from_word(word: str) -> str:
    return ''.join(
        f"[{''.join(get_word_variants(c))}]" if len(get_word_variants(c)) > 1 else c
        for c in word
    )

# 5. 主處理函式：將輸入文字轉換為包含異體字與會意字 pattern 的版本
def process_text_variants(text: str) -> str:
    result = ''
    i = 0
    while i < len(text):
        matched = False
        # 處理會意字組合：優先處理最長的詞組
        for composite, composed in composite_map.items():
            if text.startswith(composite, i):
                pattern = f"({composite}|{generate_pattern_from_word(composed)})"
                result += pattern
                i += len(composite)
                matched = True
                break
            elif text.startswith(composed, i):
                pattern = f"({composite}|{generate_pattern_from_word(composed)})"
                result += pattern
                i += len(composed)
                matched = True
                break
        if not matched:
            char = text[i]
            variants = get_word_variants(char)
            if len(variants) > 1:
                result += f"[{''.join(variants)}]"
            else:
                result += char
            i += 1
    return result


def strip_html_tags(html):
    # 把 html 解析成純文字，保留內部文字，但去除所有標籤
    return ''.join(BeautifulSoup(html, "html.parser").stripped_strings)


def strip_html_tags_except_italic(html):
    """移除 HTML 標籤但保留斜體標籤 <i> 和 <em>"""
    if not html:
        return html
    
    # 先保護斜體標籤
    italic_placeholders = {}
    counter = 0
    text = str(html)
    
    # 找出所有斜體標籤（包含屬性）並用佔位符替換
    for tag in ['i', 'em']:
        pattern = f'<{tag}[^>]*>(.*?)</{tag}>'
        matches = re.finditer(pattern, text, re.IGNORECASE | re.DOTALL)
        for match in matches:
            placeholder = f'__ITALIC_PLACEHOLDER_{counter}__'
            italic_placeholders[placeholder] = match.group(0)
            text = text.replace(match.group(0), placeholder)
            counter += 1
    
    # 使用 BeautifulSoup 移除其他 HTML 標籤
    text = ''.join(BeautifulSoup(text, "html.parser").stripped_strings)

    # 還原斜體標籤
    for placeholder, original in italic_placeholders.items():
        text = text.replace(placeholder, original)
        
    return sanitize_italic(text)


@register.filter
def safe_html(html):
    """取代 |safe：輸出後台編輯的 HTML 前先以白名單清理"""
    return mark_safe(sanitize_html(html) or '')


@register.simple_tag
def highlight(text, keyword, taxon_related=0):
    # 先移除所有 HTML 標籤，只保留純文字
    text = strip_html_tags_except_italic(text)
    if taxon_related == '1':
        keyword = re.sub(' +', ' ', keyword)
    keyword = process_text_variants(re.escape(keyword))
    new_value = re.sub(keyword, r'<span class="col_red">\g<0></span>', text, flags=re.IGNORECASE)
    return mark_safe(new_value)


@register.simple_tag
def extract_text_summary(html, context_len=40):
    """
    從 HTML 擷取第一個 <span class="col_red"> 及其前後 context_len 字，
    其他 HTML 標籤會被移除，只保留該 span。
    """
    soup = BeautifulSoup(html, "html.parser")

    # 找到第一個 col_red 的 <span>
    col_red_span = soup.find("span", class_="col_red")
    if not col_red_span:
        # 沒有就回傳純文字摘要（無高亮）
        text = soup.get_text(separator=' ', strip=True)
        return escape(text[:context_len * 2] + "..." if len(text) > context_len * 2 else text)

    # 取得該 span 的文字
    keyword = col_red_span.get_text(strip=True)

    # 把整體轉為純文字（沒有 HTML tag）
    full_text = soup.get_text(separator=' ', strip=True)

    # 找該文字在純文字中的位置
    keyword_pos = full_text.find(keyword)
    if keyword_pos == -1:
        return escape(full_text[:context_len * 2] + "..." if len(full_text) > context_len * 2 else full_text)

    # 前後字數範圍
    start = max(keyword_pos - context_len, 0)
    end = keyword_pos + len(keyword) + context_len
    snippet_before = full_text[start:keyword_pos]
    snippet_after = full_text[keyword_pos + len(keyword):end]

    # 重新組裝：保留 <span> 包裹的內容
    keyword_html = f'<span class="col_red">{escape(keyword)}</span>'
    result = escape(snippet_before) + keyword_html + escape(snippet_after)

    if end < len(full_text):
        result += "..."

    return result


@register.filter
def get_notif(user_id):
    notifications = Notification.objects.filter(user_id=user_id).order_by('-created')[:10]

    results = ""
    for n in notifications:
      if n.type in notif_map.keys(): 
        href = notif_map[n.type]
      elif n.type == 2:
          if User.objects.filter(id=user_id,is_system_admin=True).exists():
              href = '/manager/system/info?menu=feedback'
          else:
              href = '/manager/partner/info?menu=feedback'
      elif n.type == 3:
          if User.objects.filter(id=user_id,is_system_admin=True).exists():
              href = '/manager/system/info?menu=sensitive'
          else:
              href = '/manager/partner/info?menu=sensitive'
      elif n.type == 5:
          if User.objects.filter(id=user_id,is_system_admin=True).exists():
              href = '/manager/system/info?menu=account'
          else:
              href = '/manager/partner/info?menu=account'
      else:
          href = '/manager'

      created_8 = n.created + timedelta(hours=8)
      if not n.is_read: 
          is_read = '<div class="dottt"></div>'
      else:
          is_read = ''
      results += f"""
                  <li class="redirectToAdmin" data-nid="{n.id}" data-href="{href}">
                  {is_read}
                  <div class="txtcont">
                    <p class="date">{created_8.strftime('%Y-%m-%d %H:%M:%S')}</p>
                    <p>{gettext(n.get_type_display()).replace('0000', escape(n.content or ''))}</p>
                  </div>
                </li>
              """
    if not results:
        results = f"""
                    <li>
                    <div class="txtcont">
                      <p class="date"></p>
                      <p>{gettext('暫無通知')}</p>
                    </div>
                  </li>
                """
    return mark_safe(results)


@register.filter
def get_notif_count(user_id):
    count = Notification.objects.filter(user_id=user_id,is_read=False).count()
    return count