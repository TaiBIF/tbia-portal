import math
import secrets
import pytz
import csv
import io
import os
import zipfile
import threading
import shutil
from conf.background import run_light, run_heavy
import json
import re
import requests
import pandas as pd
from pathlib import Path
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta
from urllib import parse
from urllib.parse import quote
from allauth.socialaccount.models import SocialAccount
from django import forms
from django.shortcuts import render
from django.contrib.auth import authenticate, login, logout
from django.shortcuts import render, redirect
from django.core.files.storage import FileSystemStorage
from django.core.mail import EmailMessage
from django.contrib.auth.backends import ModelBackend
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.urls import reverse
from django.utils.http import content_disposition_header, url_has_allowed_host_and_scheme, urlsafe_base64_decode, urlsafe_base64_encode
from django.utils.encoding import force_bytes, force_str 
from django.utils.translation import gettext, get_language
from django.utils.html import escape
from django.http import FileResponse, Http404, JsonResponse, HttpResponse
from django.db import connection, transaction
from django.db.models import Q, Max, Sum 
from conf.settings import env, MEDIA_ROOT, MEDIA_URL, SOLR_TIMEOUT, RECORDS_URL
from conf.utils import scheme
from conf.sanitize import sanitize_html
from conf.uploads import DOCUMENT_EXTENSIONS, IMAGE_EXTENSIONS, upload_error
from manager.utils import generate_token, check_due, clean_quill_html, get_sensitive_status, verify_turnstile
from data.utils import solr_quote, ark_generator, sensitive_cols, if_raw_map, rights_holder_color_map, rights_holder_list, map_collection, map_occurrence, create_query_display, full_search_query_display, get_page_list, create_query_a, search_again_url, query_a_href, taxon_group_map_c, taxon_group_map_e, create_search_query, parse_query_string, build_query_string, to_int, to_source_database, source_database_aliases
from api.v1_query import SENSITIVE_COLS_V1  # [V1-API-REMOVE] 舊格式下載檔的敏感欄位名稱
from api.models import APIkey
from conf.decorators import login_post_required, system_admin_post_required
from manager.permissions import (
    is_partner_member, is_request_reviewer, is_system_admin, owns_sensitive_query, partner_news_queryset,
)
from manager.models import *
from pages.models import Keyword, Qa, Feedback, News, Notification, Resource, ResourceVersion, Link, SiteSetting


def private_media(request, folder, name):
    """敏感資料下載檔、研究計畫書與成果報告：不由 nginx 直接提供（見 portal.conf），限申請人本人與審核單位下載"""
    # 未登入：導回首頁並跳出登入視窗，登入後自動下載（base.js 的 login_next）
    if not request.user.is_authenticated:
        return redirect(f"{reverse('index')}?{parse.urlencode({'login_next': f'{MEDIA_URL}{folder}/{name}'})}")

    path = f'{folder}/{name}'
    if folder == 'research_proposal':
        query_ids = list(SensitiveDataRequest.objects.filter(research_proposal=path).values_list('query_id', flat=True))
    elif folder == 'sensitive_report':
        query_ids = list(SensitiveDataReport.objects.filter(file=path).values_list('query_id', flat=True))
    else:  # download/sensitive/tbia_<query_id>.zip
        m = re.fullmatch(r'tbia_(\w+)\.zip', name)
        query_ids = list(SearchQuery.objects.filter(query_id=m.group(1), type='sensitive').values_list('query_id', flat=True)) if m else []
    if not query_ids:
        raise Http404
    if not (any(owns_sensitive_query(request.user, q) for q in query_ids) or is_request_reviewer(request.user, query_ids)):
        # 回首頁並詢問是否改用其他帳號登入（例如瀏覽器有多個 Google 帳號，登入到錯的帳號）
        return redirect(f"{reverse('index')}?{parse.urlencode({'login_next': f'{MEDIA_URL}{folder}/{name}', 'denied': 1})}")
    fs = FileSystemStorage()
    if not fs.exists(path):
        raise Http404

    filename = os.path.basename(name)
    if request.headers.get('X-Accel-Enabled'):
        # 由 nginx 傳檔：下載檔可能很大，不佔用 gunicorn worker，也不受 60 秒 timeout 限制
        response = HttpResponse(content_type='application/octet-stream')
        response['Content-Disposition'] = content_disposition_header(True, filename)
        response['X-Accel-Redirect'] = f'/protected-media/{quote(path)}'
    else:
        response = FileResponse(fs.open(path), as_attachment=True, filename=filename)  # 本機開發沒有 nginx
    response['Cache-Control'] = 'private, no-store'
    return response


def _source_database_param(request, key='rights_holder'):
    """後台統計的來源資料庫參數轉成 v2 sourceDatabase 名稱（4.1）。
    夥伴後台下拉來自 Partner.info.dbname，8.1 ② migration 前是舊名稱；DataStat / TaxonStat / Solr 已是新名稱。
    'total' 原樣回傳。"""
    val = request.GET.get(key)
    return to_source_database(val) if val else val


def _same_source_database(a, b):
    """新舊名稱都轉成新名稱再比對（Partner.dbname 與已存統計在 4.4 migration 前後新舊都有可能）"""
    return bool(a) and bool(b) and to_source_database(a) == to_source_database(b)

quality_map = {
    3: '金',
    2: '銀',
    1: '銅'
}

quality_color_map = {
    3: '#FFD700',
    2: '#C0C0C0',
    1: '#CD7F32'
}

quality_color_map_system = {
    3: '#FFD700',
    2: '#C0C0C0',
    1: '#CD7F32'
}

quality_color_map_holder = {
    3: '#FFC107',
    2: '#E0E0E0',
    1: '#D2691E'
}

taxon_group_color_map = {
    '甲蟲類':    { 'dark': '#4A7A4B', 'light': '#7AAF7C' },
    '蛾類':      { 'dark': '#6B9E6C', 'light': '#9BCF9D' },
    '蝶類':      { 'dark': '#5B8A5C', 'light': '#8BBF8D' },
    '蜻蛉類':    { 'dark': '#3D6E3E', 'light': '#6D9E6F' },
    '其他昆蟲':  { 'dark': '#7AAE7B', 'light': '#AADEAD' },
    '蜘蛛':      { 'dark': '#B8C7B8', 'light': '#E4EDE4' },
    '魚類':      { 'dark': '#2A3B2F', 'light': '#556C5A' },
    '兩棲類':    { 'dark': '#D3C5A0', 'light': '#F2E8CB' },
    '爬蟲類':    { 'dark': '#C19540', 'light': '#E8C575' },
    '鳥類':      { 'dark': '#666',    'light': '#AAA'    },
    '哺乳類':    { 'dark': '#C7A545', 'light': '#E8D575' },
    '蝸牛與貝類':{ 'dark': '#7A9AAA', 'light': '#AACADA' },
    '蝦蟹類':    { 'dark': '#C07850', 'light': '#E0A880' },
    '被子植物':  { 'dark': '#2B2B2B', 'light': '#666666' },
    '裸子植物':  { 'dark': '#444444', 'light': '#888888' },
    '蕨類植物':  { 'dark': '#2C6A98', 'light': '#5A98C8' },
    '苔蘚植物':  { 'dark': '#1E2B1F', 'light': '#4A574B' },
    '藻類':      { 'dark': '#A24040', 'light': '#D27070' },
    '真菌':      { 'dark': '#42364B', 'light': '#72667B' },
    '病毒':      { 'dark': '#999',    'light': '#CCC'    },
    '細菌':      { 'dark': '#7A5B2A', 'light': '#AA855A' },
}


class NewsForm(forms.ModelForm):
    class Meta:
        model = News
        fields = (
            'content',
        )


class LinkForm(forms.ModelForm):
    class Meta:
        model  = Link
        fields = ('content',)


class registerBackend(ModelBackend):
    def authenticate(self, email):
        user = User.objects.get(email=email, is_email_verified=True)
        if user:
            return user


class EmailThread(threading.Thread):
    def __init__(self, email):
        self.email = email
        threading.Thread.__init__(self)
    def run(self):
        self.email.send()


def get_is_authenticated(request):
    check_if_authenticated = False
    if not request.user.is_anonymous:  
        u = request.user
        if u.is_active:
            check_if_authenticated = True
        else:
            check_if_authenticated = False
    return JsonResponse({'is_authenticated': check_if_authenticated}, safe=False)
                

def send_feedback(request):
    if request.method == 'POST':

        # Honeypot：bot 通常會填這個隱藏欄位
        if request.POST.get('web_url'):
            # 假裝成功，bot 收到 fail 會 retry
            return HttpResponse(json.dumps({'status': 'done'}), content_type='application/json')

        # Turnstile 驗證
        # 登入者的表單沒有驗證元件，不需驗證
        if not request.user.is_authenticated and not verify_turnstile(request.POST.get('cf-turnstile-response')):
            return HttpResponse(json.dumps({'status': 'fail'}), content_type='application/json')

        partner_id = request.POST.get('partner_id')
        if partner_id == '0':
            partner_id = None
        email = request.POST.get('email')
        content = request.POST.get('content')
        type = request.POST.get('type')
        fb = Feedback.objects.create(
            partner_id = partner_id,
            email= email,
            content= content,
            type = type
        )

        # 先暫時調整成只寄通知給系統管理員
        for u in User.objects.filter(is_system_admin=True):
            nn = Notification.objects.create(
                type = 2,
                content = fb.id,
                user = u
            )
            content = nn.get_type_display().replace('0000', str(nn.content))
            content = content.replace("，請至後台查看", "")
            content += f"<br><br><b>回饋者email：</b>{escape(fb.email or '')}"
            content += f"<br><b>回饋類型：</b>{Feedback.objects.get(id=fb.id).get_type_display()}"
            content += f"<br><b>回饋內容：</b>{escape(fb.content or '')}"
            send_notification([u.id],content,'意見回饋通知')

        return JsonResponse({'status': 'success'}, safe=False)


def send_issue(request):
    if request.method == 'POST':

        email = request.POST.get('email')
        content = request.POST.get('content')
        url = request.POST.get('url')
        type = to_int(request.POST.get('type'))

        type_map = {
            2: '坐標錯誤',
            3: '其他'
        }

        if type not in type_map:
            return JsonResponse({'status': 'fail'}, status=400)
        if not request.user.is_authenticated and not verify_turnstile(request.POST.get('cf-turnstile-response')):
            return JsonResponse({'status': 'fail'}, status=400)

        # 寄通知給系統管理員
        for u in User.objects.filter(is_system_admin=True):
            email_content = f"有新的問題回報<br>"
            email_content += f"<br><b>問題類型：</b>{type_map[type]}"
            email_content += f"<br><b>問題描述：</b>{escape(content or '')}"
            email_content += f"<br><b>頁面連結：</b>{escape(url or '')}"
            email_content += f"<br><b>回報者email：</b>{escape(email or '')}"
            send_notification([u.id],email_content,'問題回報通知')

        return JsonResponse({'status': 'success'}, safe=False)


@system_admin_post_required
def update_feedback(request):
    if request.method == 'POST':
        current_id = request.POST.get('current_id')
        if Feedback.objects.filter(id=current_id).exists():
            fb = Feedback.objects.get(id=current_id)
            if fb.is_replied:
                fb.is_replied = False
            else:
                fb.is_replied = True
            fb.save()

        return JsonResponse({'status': 'success'}, safe=False)


# change_manager_page 各 menu 的權限
_MANAGER_PAGE_PERMS = {
    # 個人帳號後台
    'notification': lambda u, frm: True,
    'download_taxon': lambda u, frm: True,
    'sensitive': lambda u, frm: True,
    'download': lambda u, frm: True,
    # 系統後台
    'feedback': lambda u, frm: u.is_system_admin,
    'sensitive_track': lambda u, frm: u.is_system_admin,
    'news_apply': lambda u, frm: u.is_system_admin,
    'resource': lambda u, frm: u.is_system_admin,
    'qa': lambda u, frm: u.is_system_admin,
    # 單位後台 / 系統後台
    'account': lambda u, frm: (u.is_partner_admin and u.partner_id) if frm == 'partner' else u.is_system_admin,
    'sensitive_apply': lambda u, frm: (u.is_partner_admin and u.partner_id) if frm == 'partner' else u.is_system_admin,
    # 單位後台 最新消息
    'news': lambda u, frm: u.is_partner_admin or u.is_partner_account,
}


def change_manager_page(request):
    if request.method != 'POST':
        return JsonResponse({'message': 'Method not allowed'}, status=405)
    if not request.user.is_authenticated:
        return JsonResponse({'message': 'Permission denied'}, status=403)

    params = request.POST
    menu = params.get('menu')
    perm = _MANAGER_PAGE_PERMS.get(menu)
    if not perm:
        return JsonResponse({'message': 'Invalid menu'}, status=400)
    if not perm(request.user, params.get('from')):
        return JsonResponse({'message': 'Permission denied'}, status=403)

    # 這邊和帳號後台相關的要translation active
    lang = params.get('lang')
    translation.activate(lang)
    page = max(to_int(params.get('page'), 1), 1)
    offset = (page-1) * 10
    response = {}
    now = datetime.now()
    now = now.replace(tzinfo=pytz.timezone('UTC'))
    data = []
    if menu == 'notification': # 個人帳號後台通知
        
        notifications = Notification.objects.filter(user_id=request.user.id).order_by('-created')[offset:offset+10]
        for n in notifications:
            created = n.created + timedelta(hours=8)
            content = '<p>' + gettext(n.get_type_display()).replace('0000', escape(n.content or ''))+ '</p>'
            if not n.is_read:
                content = '<div class="noti-dottt"></div>' + content
                content = f'<div class="d-flex">{content}</div>'
            data.append({'created': created.strftime('%Y-%m-%d %H:%M:%S'), 
                        'content': content})

        total_page = math.ceil(Notification.objects.filter(user_id=request.user.id).count() / 10)

    elif menu == 'download_taxon': # 個人帳號名錄下載

        for t in SearchQuery.objects.filter(user_id=request.user.id,type='taxon').order_by('-id')[offset:offset+10]:
            if t.modified:
                date = t.modified + timedelta(hours=8)
                date = date.strftime('%Y-%m-%d %H:%M:%S').replace(' ', '<br/>')
                if t.status != 'expired':
                    if now - t.modified > timedelta(days=31) and now < t.modified + timedelta(days=63):
                        expired_date = t.modified + timedelta(days=63)
                        date += f'<br><span class="expired-notice">*{gettext("資料下載連結將於")}{expired_date.year}-{expired_date.month}-{expired_date.day}{gettext("後失效")}</span>'
            else:
                date = ''

            # 進階搜尋
            search_dict = parse_query_string(t.query)
            query = create_query_display(search_dict, lang)
            link = ''
            if t.status == 'pass' and t.status != 'expired':
                link = f'<a class="btn-style1" target="_blank" href="/media/download/taxon/tbia_{ t.query_id }.zip">{gettext("下載")}</a>'

            if search_dict.get("record_type") == 'col':
                search_prefix = 'collection'
            else:
                search_prefix = 'occurrence'

            query_a = search_again_url(t.query, search_dict, search_prefix)

            query = query_a_href(query,query_a)

            if Ark.objects.filter(model_id=t.id, type='data').exists():
                now_ark_id = Ark.objects.get(model_id=t.id, type='data').ark
                ark = f'<a href="{env("TBIA_ARKLET_PUBLIC")}ark:/{env("ARK_NAAN")}/{now_ark_id}" target="_blank">ark:/{env("ARK_NAAN")}/{now_ark_id}</a>'
            elif t.status == 'pass':
                ark = f'<a class="btn-style1 applyARK" data-query_id="{ t.query_id }"=>{gettext("申請")}</a>'
            else:
                ark = ''
            
            data.append({
                'id': f"#{t.personal_id}",
                'query_id': t.query_id,
                'date': date,
                'query': query,
                'status': gettext(t.get_status_display()),
                'link': link,
                'ark': ark
            })

        total_page = math.ceil(SearchQuery.objects.filter(user_id=request.user.id,type='taxon').count() / 10)
    
    elif menu == 'sensitive': # 個人帳號敏感資料

        for s in SearchQuery.objects.filter(user_id=request.user.id, type='sensitive').order_by('-id')[offset:offset+10]:
            if s.modified:
                date = s.modified + timedelta(hours=8)
                date = date.strftime('%Y-%m-%d %H:%M:%S').replace(' ', '<br/>')
                if s.status != 'expired':
                    if now - s.modified > timedelta(days=31) and now < s.modified + timedelta(days=63):
                        expired_date = s.modified + timedelta(days=63)
                        date += f'<br><span class="expired-notice">*{gettext("資料下載連結將於")}{expired_date.year}-{expired_date.month}-{expired_date.day}{gettext("後失效")}</span>'
            else:
                date = ''

            result = get_sensitive_status(s.query_id)

            link = ''
            if result in ['通過','部分通過','不通過'] and s.status != 'expired' and os.path.exists(f'/tbia-volumes/media/download/sensitive/tbia_{ s.query_id }.zip'):
                link = f'<a class="btn-style1" target="_blank" href="/media/download/sensitive/tbia_{ s.query_id }.zip">{gettext("下載")}</a>'
            elif result != '等待審核':
                link = gettext(s.get_status_display())

            if Ark.objects.filter(model_id=s.id, type='data').exists():
                now_ark_id = Ark.objects.get(model_id=s.id, type='data').ark
                ark = f'<a href="{env("TBIA_ARKLET_PUBLIC")}ark:/{env("ARK_NAAN")}/{now_ark_id}" target="_blank">ark:/{env("ARK_NAAN")}/{now_ark_id}</a>'
            elif s.status == 'pass':
                ark = f'<a class="btn-style1 applyARK" data-query_id="{ s.query_id }"=>{gettext("申請")}</a>'
            else:
                ark = ''
            
            # 回報按鈕
            report = ''
            # 全部都不通過的話 就不要顯示回報按鈕

            if s.status in ['pass','expired'] and result != '不通過':
                report_file, report_content = '', ''
                if SensitiveDataReport.objects.filter(query_id=s.query_id).exists():
                    report_file = SensitiveDataReport.objects.get(query_id=s.query_id).file
                    report_content = SensitiveDataReport.objects.get(query_id=s.query_id).content
                
                report = f'<a class="btn-style1 addReport" data-query_id="{ s.query_id }" data-report_file="{ escape(report_file or "") }" data-report_content="{ escape(report_content or "") }">{gettext("回報")}</a>'
                report_date = s.modified + relativedelta(years=2)
                report += f'<br><span class="expired-notice">*{gettext("建議回報完成時間")}：{report_date.strftime("%Y-%m-%d")}</span>'
                # 就算已回報過也可以顯示 可重複回報
            
            data.append({
                'id': f'#{s.personal_id}',
                'query_id': s.query_id,
                'info': f'<a class="pointer btn-style1" target="_blank" href="/manager/apply/{ s.query_id }">{gettext("查看")}</a></td>',
                'result': result,
                'report': report,
                'date':  date,
                'link': link,
                'ark': ark
            })
        total_page = math.ceil(SearchQuery.objects.filter(user_id=request.user.id, type='sensitive').count() / 10)
    
    elif menu == 'download': # 個人帳號資料下載

        for r in SearchQuery.objects.filter(user_id=request.user.id,type='record').order_by('-id')[offset:offset+10]:
            if r.modified:
                date = r.modified + timedelta(hours=8)
                date = date.strftime('%Y-%m-%d %H:%M:%S').replace(' ', '<br/>')
                if r.status != 'expired':
                    if now - r.modified > timedelta(days=31) and now < r.modified + timedelta(days=63):
                        expired_date = r.modified + timedelta(days=63)
                        date += f'<br><span class="expired-notice">*{gettext("資料下載連結將於")}{expired_date.year}-{expired_date.month}-{expired_date.day}{gettext("後失效")}</span>'
            else:
                date = ''

            # 整理搜尋條件
            # 全站搜尋
            query = ''
            fd = parse_query_string(r.query)

            # 全站搜尋下載：舊紀錄有 from_full=yes（條件包在 search_str，parse_query_string 已攤平）；
            # 新紀錄（只存查詢條件，3.4）以 keyword 判斷
            if fd.get('from_full') == 'yes' or fd.get('keyword'):
                inner = fd
                query = full_search_query_display(inner)  # 12/15：補「類別」
                inner.pop('total_count', None)
                query_a = '/search/full?' + build_query_string(inner)
                
            else:
            # 進階搜尋
                search_dict = parse_query_string(r.query)
                query = create_query_display(search_dict, lang)

                if search_dict.get("record_type") == 'col':
                    search_prefix = 'collection'
                else:
                    search_prefix = 'occurrence'

                query_a = search_again_url(r.query, search_dict, search_prefix)

            link = ''
            if r.status == 'pass' and r.status != 'expired':
                link = f'<a class="btn-style1" target="_blank" href="/media/download/record/tbia_{ r.query_id }.zip">{gettext("下載")}</a>'

            query = query_a_href(query,query_a,lang)

            if Ark.objects.filter(model_id=r.id, type='data').exists():
                now_ark_id = Ark.objects.get(model_id=r.id, type='data').ark
                ark = f'<a href="{env("TBIA_ARKLET_PUBLIC")}ark:/{env("ARK_NAAN")}/{now_ark_id}" target="_blank">ark:/{env("ARK_NAAN")}/{now_ark_id}</a>'
            elif r.status == 'pass':
                ark = f'<a class="btn-style1 applyARK" data-query_id="{ r.query_id }"=>{gettext("申請")}</a>'
            else:
                ark = ''
            
            data.append({
                'id': f'#{r.personal_id}',
                'query_id': r.query_id,
                'date': date,
                'query': query,
                'status': gettext(r.get_status_display()),
                'link': link,
                'ark': ark
            })

        total_page = math.ceil(SearchQuery.objects.filter(user_id=request.user.id,type='record').count() / 10)

    elif menu == 'feedback': # 意見回饋 系統帳號

        for f in Feedback.objects.all().order_by('-id')[offset:offset+10]:
            if f.created:
                date = f.created + timedelta(hours=8)
                date = date.strftime('%Y-%m-%d %H:%M:%S').replace(' ', '<br/>')
            else:
                date = ''

            if f.partner:
                if lang == 'en-us':
                    partner_title = f.partner.select_title_en
                else:
                    partner_title = f.partner.select_title 
            else:
                if lang == 'en-us':
                    partner_title = 'Taiwan Biodiversity Information Alliance'
                else:
                    partner_title = 'TBIA 臺灣生物多樣性資訊聯盟'

            a = f"""<select name="is_replied" class="w-100p" data-fid="{ f.id }"><option value="true" { 'selected' if f.is_replied else '' }>已回覆</option><option value="false" { 'selected' if not f.is_replied else '' }>未回覆</option></select>"""

            data.append({
                'id': f"#{f.id}",
                'partner': escape(partner_title or ''),
                'created': date,
                'email': escape(f.email or ''),
                'type': f.get_type_display(),
                'content': escape(f.content or ''),
                'a': a
            })

        total_page = math.ceil(Feedback.objects.all().count() / 10)

    elif menu == 'sensitive_track': # 系統帳號 敏感資料申請審核追蹤

        # 需要被顯示出來的 1. 全部轉交給單位審核 2. 個人研究計畫 3. 部分轉交給單位審核 -> 直接用partner_id不是null的去篩選就好
        for s in SensitiveDataResponse.objects.filter(partner_id__isnull=False).distinct('query_id').order_by('-query_id')[offset:offset+10]:
            date = ''
            if s.created:
                date = s.created + timedelta(hours=8)
                date = date.strftime('%Y-%m-%d %H:%M:%S').replace(' ', '<br/>')
                due = s.due.strftime('%Y-%m-%d')

            # 進階搜尋
            sq = SearchQuery.objects.get(query_id=s.query_id)
            a = f'<a class="pointer btn-style1" target="_blank" href="/manager/apply/{ s.query_id }">查看</a></td>' 

            result = get_sensitive_status(sq.query_id)

            link = ''
            if result in ['通過','部分通過','不通過'] and sq.status != 'expired' and os.path.exists(f'/tbia-volumes/media/download/sensitive/tbia_{ sq.query_id }.zip'):
                link = f'<a class="btn-style1" target="_blank" href="/media/download/sensitive/tbia_{ sq.query_id }.zip">{gettext("下載")}</a>'
            elif result != '等待審核':
                link = gettext(sq.get_status_display())

            data.append({
                'id': f"#{s.id}",
                'name': escape(sq.user.name),
                'query_id': s.query_id,
                'date':  date + '<br>審核期限：<br>' + due,
                'status': result,
                'a': a,
                'link': link
            })

        total_page = math.ceil(SearchQuery.objects.filter(type='sensitive',query_id__in=SensitiveDataResponse.objects.exclude(partner_id=None).values_list('query_id',flat=True)).count() / 10)

    elif menu == 'sensitive_apply': # 敏感資料申請 單位後台 / 系統後台
        if params.get('from') == 'partner':
            for sdr in SensitiveDataResponse.objects.filter(partner_id=request.user.partner.id).order_by('-id')[offset:offset+10]:
                created = sdr.created + timedelta(hours=8)
                due = sdr.due.strftime('%Y-%m-%d')
                created = created.strftime('%Y-%m-%d %H:%M:%S').replace(' ', '<br/>')
                # 整理搜尋條件
                if SearchQuery.objects.filter(query_id=sdr.query_id).exists():
                    r = SearchQuery.objects.get(query_id=sdr.query_id)
                    search_dict = parse_query_string(r.query)
                    query = create_query_display(search_dict)
                    if search_dict.get("record_type") == 'col':
                        search_prefix = 'collection'
                    else:
                        search_prefix = 'occurrence'
                    query_a = search_again_url(r.query, search_dict, search_prefix)
                    a = f'<a class="pointer btn-style1" target="_blank" href="/manager/apply/{ sdr.query_id }?sdr_id={sdr.id}">查看</a></td>' 
                    
                    link = ''
                    # # TODO 這邊是不是有問題
                    if os.path.exists(f'/tbia-volumes/media/download/sensitive/tbia_{ r.query_id }.zip') and r.status != 'expired':
                        link = f'<a class="btn-style1" target="_blank" href="/media/download/sensitive/tbia_{ r.query_id }.zip">{gettext("下載")}</a>'
                    elif r.status == 'expired':
                        link = gettext(r.get_status_display())

                    status_str = sdr.get_status_display()

                    if sdr.status == 'pending':
                        status_str += f'<button class="pointer btn-style1 extendDue" target="" data-sdr_id="{ sdr.id }">延長審核期限</button>'

                    data.append({
                        'id': f'#{sdr.id}',
                        'name': escape(r.user.name),
                        'created':  created + '<br>審核期限：<br>'+due,
                        'status': status_str,
                        'a': a,
                        'link': link
                    })

            total_page = math.ceil(SensitiveDataResponse.objects.filter(partner_id=request.user.partner.id).count() / 10)

        else:
            for sdr in SensitiveDataResponse.objects.filter(partner_id__isnull=True).distinct('query_id').order_by('-query_id')[offset:offset+10]:

                created = sdr.created + timedelta(hours=8)

                # 整理搜尋條件
                if SearchQuery.objects.filter(query_id=sdr.query_id).exists():
                    r = SearchQuery.objects.get(query_id=sdr.query_id)

                    if sdr.is_transferred:
                        status = '已轉交單位審核'
                        created = created.strftime('%Y-%m-%d %H:%M:%S').replace(' ', '<br/>')
                    else:
                        status = sdr.get_status_display()
                        due = sdr.due.strftime('%Y-%m-%d')
                        created = created.strftime('%Y-%m-%d %H:%M:%S').replace(' ', '<br/>')
                    
                    date = created + '<br>審核期限：<br>' + due if due else created
                    
                    a = f'<a class="pointer btn-style1" target="_blank" href="/manager/apply/{ sdr.query_id }?sdr_id={sdr.id}&from_system=true">查看</a></td>' 

                    link = ''
                    # TODO 這邊是不是有問題
                    if os.path.exists(f'/tbia-volumes/media/download/sensitive/tbia_{ r.query_id }.zip') and r.status != 'expired':
                        link = f'<a class="btn-style1" target="_blank" href="/media/download/sensitive/tbia_{ r.query_id }.zip">{gettext("下載")}</a>'
                    elif r.status == 'expired':
                        link = gettext(r.get_status_display())

                    status_str = sdr.get_status_display()

                    if sdr.status == 'pending':
                        status_str += f'<button class="pointer btn-style1 extendDue" target="" data-sdr_id="{ sdr.id }">延長審核期限</button>'

                    data.append({
                        'id': f'#{sdr.id}',
                        'name': escape(r.user.name),
                        'query_id': sdr.query_id,
                        'created':  date,
                        'status': status_str,
                        'a': a,
                        'link': link,
                    })

            total_page = math.ceil(SensitiveDataResponse.objects.filter(partner_id=None).count() / 10)

    elif menu == 'account': # 單位帳號管理 單位後台 / 系統後台
        # 正式會員
        if params.get('from') == 'partner':
            # 排除掉自己的
            for a in User.objects.filter(partner_id=request.user.partner.id).order_by('-id').exclude(status='withdraw').exclude(id=request.user.id)[offset:offset+10]:

                if a.is_partner_admin:
                    select = f"""<select name="role" class="w-100p" data-id="{ a.id }"><option value="is_partner_admin" selected>單位管理員</option><option value="is_partner_account">單位帳號</option></select>"""
                else:
                    select = f"""<select name="role" class="w-100p" data-id="{ a.id }"><option value="is_partner_admin">單位管理員</option><option value="is_partner_account" selected>單位帳號</option></select>"""

                status = f'<select name="status" class="w-100p" data-id="{ a.id }">'
                
                for s in User._meta.get_field('status').choices[:-1]:
                    if s[0] == a.status:
                        status += f'<option value="{ s[0] }" selected>{ s[1] }</option>'
                    else:
                        status += f'<option value="{ s[0] }">{ s[1] }</option>'

                status +=  '</select>'
                data.append({
                    'id': f"#{a.id}",
                    'name': escape(f"{a.name} ({a.email})"),
                    'select': select,
                    'status': status,
                    'a': f'<button class="btn-style1 save_btn" data-id="{ a.id }">儲存</button>'
                })
            total_page = math.ceil(User.objects.filter(partner_id=request.user.partner.id).exclude(status='withdraw').exclude(id=request.user.id).count() / 10)

        # 系統後台
        else:
            for a in User.objects.filter(partner_id__isnull=False).order_by('-id').exclude(status='withdraw')[offset:offset+10]:
                if a.partner:
                    partner_title = a.partner.select_title 
                else:
                    partner_title = ''

                if a.is_partner_admin:
                    select = f"""<select name="role" class="w-100p" data-id="{ a.id }"><option value="is_partner_admin" selected>單位管理員</option><option value="is_partner_account">單位帳號</option></select>"""
                else:
                    select = f"""<select name="role" class="w-100p" data-id="{ a.id }"><option value="is_partner_admin">單位管理員</option><option value="is_partner_account" selected>單位帳號</option></select>"""

                status = f'<select name="status" class="w-100p" data-id="{ a.id }">'
                
                for s in User._meta.get_field('status').choices[:-1]:
                    if s[0] == a.status:
                        status += f'<option value="{ s[0] }" selected>{ s[1] }</option>'
                    else:
                        status += f'<option value="{ s[0] }">{ s[1] }</option>'

                status +=  '</select>'

                data.append({
                    'id': f"#{a.id}",
                    'name': escape(f"{a.name} ({a.email})"),
                    'partner_title': escape(partner_title or ''),
                    'select': select,
                    'status': status,
                    'a': f'<button class="btn-style1 save_btn saveStatus" data-pmid="{ a.id }">儲存</button>'
                })

            total_page = math.ceil(User.objects.filter(partner_id__isnull=False).exclude(status='withdraw').count() / 10)

    elif menu == 'news_apply':
                        
        for n in News.objects.all().order_by('-modified')[offset:offset+10]:
            if n.partner:
                partner_title = n.partner.select_title
            else:
                partner_title = ''

            if n.modified:
                modified = n.modified + timedelta(hours=8)
                modified = modified.strftime('%Y-%m-%d %H:%M:%S').replace(' ', '<br/>')
            else:
                modified = ''

            if n.publish_date:
                publish_date = n.publish_date
                publish_date = publish_date.strftime('%Y-%m-%d')
            else:
                publish_date = ''

            data.append({
                'edit': f'<a class="btn-style1" href="/manager/system/news?menu=edit&news_id={ n.id }">編輯</a>',
                'id': f'#{n.id}',
                'a': f'<a class="search-again-a" target="_blank" href="/news/detail/{n.id}">{ escape(n.title) }</a>',
                'type': n.get_type_display(),
                'lang': n.get_lang_display(),
                'partner_title': escape(partner_title or ''),
                'publish_date': publish_date,
                'status': n.get_status_display(),
                'modified': modified,
            })
        total_page = math.ceil(News.objects.all().count() / 10)

    elif menu == 'news': # 
        # 單位管理者 -> 目前單位全部；單位帳號 -> 目前單位中自己申請的
        news_list = partner_news_queryset(request.user).order_by('-modified')
        total_page = math.ceil(news_list.count()/10)

        for n in news_list[offset:offset+10]:
            if n.modified:
                modified = n.modified + timedelta(hours=8)
                modified = modified.strftime('%Y-%m-%d %H:%M:%S').replace(' ', '<br/>')
            else:
                modified = ''

            if n.publish_date:
                publish_date = n.publish_date 
                publish_date = publish_date.strftime('%Y-%m-%d')
            else:
                publish_date = ''
            
            if n.status == 'pending':
                a = f'<a class="btn-style1" href="/withdraw_news?news_id={ n.id }">撤回</a>'
            else:
                a = f'<a class="btn-style1" href="/manager/partner/news?menu=edit&news_id={ n.id }">編輯</a>'

            data.append({
                'id': f"#{n.id}",
                'title': f'<a class="search-again-a" target="_blank" href="/news/detail/{n.id}">{ escape(n.title) }</a>',
                'type': n.get_type_display(),
                'lang': n.get_lang_display(),
                'user': escape(n.user.name) if n.user else '',
                'publish_date': publish_date,
                'modified': modified,
                'status': n.get_status_display(),
                'a': a
            })

    elif menu == 'resource':
        for r in Resource.objects.all().order_by('-modified')[offset:offset+10]:
            data.append({
                'title': escape(r.title),
                'resource_type': r.get_resource_type_display(),
                'content_type': r.get_content_type_display(),
                'lang': r.get_lang_display(),
                'publish_date': r.publish_date.strftime('%Y-%m-%d'),
                'modified': r.modified.strftime('%Y-%m-%d %H:%M:%S').replace(' ', '<br/>'),
                'edit': f'<a class="btn-style1" href="/manager/system/resource?menu=edit&resource_id={ r.id }">編輯</a>',
            })
        total_page = math.ceil(Resource.objects.all().count() / 10)

    elif menu == 'qa':
        for q in Qa.objects.all().order_by('order')[offset:offset+10]:
            data.append({
                'content_type': q.get_type_display(),
                'order': q.order,
                'question': escape(q.question),
                'edit': f'<a class="btn-style1" href="/manager/system/qa?menu=edit&qa_id={q.id}">編輯</a>',
                'delete': f'<a class="delete_qa del_btn" data-qa_id="{q.id}">刪除</a>', 
            })

        total_page = math.ceil(Qa.objects.all().count() / 10)

    df = pd.DataFrame(data)
    html_table = df.to_html(index=False,escape=False)
    page_list = get_page_list(page, total_page)
    response['data'] = html_table.split('<tbody>')[1].split('</tbody>')[0]
    response['page_list'] = page_list
    response['total_page'] = total_page
    response['current_page'] = page

    return HttpResponse(json.dumps(response), content_type='application/json')


def manager(request):
    menu = request.GET.get('menu','info')

    from_google = User.objects.filter(id=request.user.id, register_method='google').exists()

    return render(request, 'manager/manager.html', {'menu': menu, 'from_google': from_google})


@login_post_required
def update_personal_info(request):
    if request.method == 'POST':
        user = request.user
        user.name = request.POST.get('name')
        user.save()
        response = {'message': '修改完成'}
        # 不一定要修改密碼
        if request.POST.get('has_password') == 'true':
        # 確定密碼是否正確
            if user.check_password(request.POST.get('now_password')):
                user.set_password(request.POST.get('new_password'))
                user.save()
                logout(request)
                response = {'message': '修改完成！請重新登入'}
            else:
                response = {'message': '現在的密碼錯誤'}
        
        return JsonResponse(response, safe=False)


def get_auth_callback(request):
    next2 = request.GET.get('next2','/')
    for k in request.GET.keys():
        if k != 'next2':
            for kk in request.GET.getlist(k):
                next2 += f'&{k}={kk}'
    # 只允許站內網址，避免登入後被導到外部網站（釣魚）
    if not url_has_allowed_host_and_scheme(next2, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        next2 = '/'
    if email := request.user.email:
        if User.objects.filter(email=email).exists():
            u = User.objects.filter(email=email).first()
            if not u.first_login:
                login(request, u, backend='django.contrib.auth.backends.ModelBackend')
                return redirect(next2)
            else:
                if SocialAccount.objects.filter(user=request.user).exists():
                    data = SocialAccount.objects.get(user=request.user).extra_data
                    u.name = data.get('name')
                u.first_login = False
                u.username = email
                u.save()
                login(request, u, backend='django.contrib.auth.backends.ModelBackend')
                return redirect('register_success')
        else:
            data = SocialAccount.objects.get(user=request.user).extra_data
            new_user = User(
                name = data.get('name'),
                email = data.get('email'),
                username = data.get('email'),
                last_name = data.get('family_name'),
                first_name = data.get('given_name'),
                is_email_verified = True,
                is_active = True,
                register_method = 'google',
            )
            new_user.save()
            return redirect('register_success')


def send_verification_email(user, request):
    email_subject = '[TBIA 生物多樣性資料庫共通查詢系統] 驗證您的帳號 Verify your account'
    email_body = render_to_string('email/verification.html',{
        'scheme': scheme,
        'user': user,
        'domain': request.get_host(),
        'uid': urlsafe_base64_encode(force_bytes(user.pk)), # encrypt userid for security
        'token': generate_token.make_token(user)
    })

    email = EmailMessage(subject=email_subject, body=email_body, from_email='TBIA <no-reply@tbiadata.tw>',to=[user.email])

    EmailThread(email).start()


def resend_verification_email(request):
    if request.method == 'POST':
        if User.objects.filter(email=request.POST.get('email','')).exists():
            user = User.objects.get(email=request.POST.get('email',''))
            email_subject = '[TBIA 生物多樣性資料庫共通查詢系統] 驗證您的帳號 Verify your account'
            email_body = render_to_string('email/verification.html',{
                'scheme': scheme,
                'user': user,
                'domain': request.get_host(),
                'uid': urlsafe_base64_encode(force_bytes(user.pk)), # encrypt userid for security
                'token': generate_token.make_token(user)
            })

            email = EmailMessage(subject=email_subject, body=email_body, from_email='TBIA <no-reply@tbiadata.tw>',to=[user.email])

            EmailThread(email).start()
            return JsonResponse({"status": 'success'}, safe=False)
        else:
            return JsonResponse({"status": 'fail'}, safe=False)


def verify_user(request, uidb64, token):
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)

    except Exception as e:
        user = None

    if user and generate_token.check_token(user, token):
        user.is_email_verified = True
        user.is_active = True
        user.first_login = False
        user.save()
        login(request, user, backend='manager.views.registerBackend') 
        return redirect(register_success)

    return render(request, 'email/verification-fail.html', {"user": user})


def send_reset_password(request):
    if request.method == 'POST':
        if User.objects.filter(email=request.POST.get('email','')).exists():
            user = User.objects.get(email=request.POST.get('email',''))
            email_subject = '[TBIA 生物多樣性資料庫共通查詢系統] 重設您的密碼 Reset your password'
            email_body = render_to_string('email/verification_reset_password.html',{
                'scheme': scheme,
                'user': user,
                'domain': request.get_host(),
                'uid': urlsafe_base64_encode(force_bytes(user.pk)), # encrypt userid for security
                'token': generate_token.make_token(user)
            })

            email = EmailMessage(subject=email_subject, body=email_body, from_email='TBIA <no-reply@tbiadata.tw>',to=[user.email])

            EmailThread(email).start()
        # 不論 email 是否存在都回相同訊息，避免被用來查詢誰有註冊
        return JsonResponse({"message": '已送出重設密碼信件'}, safe=False)


def verify_reset_password(request, uidb64, token):
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)

    except Exception as e:
        user = None

    if user and generate_token.check_token(user, token):
        # 不可使用 session['email']：register 會寫入未經驗證的 email
        request.session['reset_password'] = {'uid': user.pk, 'at': timezone.now().timestamp()}
        return redirect(reset_password)

    return render(request, 'email/verification-fail.html', {"user": user})


RESET_PASSWORD_SESSION_SECONDS = 30 * 60  # 點開重設信後，須在時限內送出新密碼


def _reset_password_user(request):
    """通過重設信 token 驗證（verify_reset_password）的使用者，沒有或逾時回 None"""
    data = request.session.get('reset_password') or {}
    if timezone.now().timestamp() - data.get('at', 0) > RESET_PASSWORD_SESSION_SECONDS:
        return None
    return User.objects.filter(pk=data.get('uid')).first()


def reset_password(request):
    if not _reset_password_user(request):
        return redirect('index')
    return render(request, 'manager/reset_password.html')


def reset_password_submit(request):
    if request.method != 'POST':
        return JsonResponse({'status': 'fail', 'message': 'Method not allowed'}, status=405)
    password = request.POST.get('password') or ''
    u = _reset_password_user(request)
    if u and len(password) >= 6:
        u.set_password(password)
        u.save()
        request.session.pop('reset_password', None)
        response = {'status':'success', 'message': '重設密碼成功，請重新登入'}
    else:
        response = {'status':'fail', 'message': '發生未知錯誤！請聯絡管理員'}

    return HttpResponse(json.dumps(response), content_type='application/json')


def register(request):
    if request.method == 'POST':
        context = {'has_error': False, 'data': request.POST}
        email = request.POST.get('email')
        request.session['email'] = email
        name = request.POST.get('name')
        password = request.POST.get('password')
        # make sure email is unique
        if User.objects.filter(email=email,is_email_verified=True).exists():
            response = {'status':'fail', 'message': '此信箱已註冊過，請直接登入'}
        else:
            if not User.objects.filter(email=email).exists():
                user = User.objects.create_user(email=email, name=name, password=password, is_email_verified=False, is_active=False, register_method='portal')
                user.username = email
                user.save()
            else:
                user = User.objects.get(email=email)
            send_verification_email(user, request)
            # '註冊成功，請至註冊信箱收信進行驗證')
            response = {'status':'success', 'message': '註冊成功，請至註冊信箱收信進行驗證'}
        return HttpResponse(json.dumps(response), content_type='application/json')


def register_verification(request):
    email = request.session['email']
    return render(request, 'manager/register_verification.html', {'email': email})


def register_success(request):
    return render(request, 'manager/register_success.html')


def login_user(request):
    if request.method != 'POST':
        return redirect('index')
    else:
        # username是django用來登入的default
        
        # Turnstile 驗證
        if not verify_turnstile(request.POST.get('cf-turnstile-response')):
            return HttpResponse(json.dumps({'status': 'fail'}), content_type='application/json')

        email = request.POST.get('email')
        # email 不存在時也照樣驗證並回相同訊息，避免被用來查詢誰有註冊
        username = User.objects.filter(email=email).values_list('username', flat=True).first() or email
        password = request.POST.get('password')
        rememberme = request.POST.get('rememberme')
        user = authenticate(request, username=username, password=password)
        if user and user.is_email_verified:
            if not rememberme:
                request.session.set_expiry(0)
            login(request, user, backend='django.contrib.auth.backends.ModelBackend')
            response = {'status':'success', 'message': ''}
        elif user:
            response = {'status':'unverified', 'message': 'Email尚未驗證，請至信箱進行驗證'}
        else:
            response = {'status':'fail', 'message': '密碼錯誤，或此帳號停用'}

    return HttpResponse(json.dumps(response), content_type='application/json')


def logout_user(request):

    logout(request)

    # 從「權限不足，改用其他帳號登入」來的：登出後回首頁跳出登入視窗，登入後繼續下載
    next_path = request.GET.get('login_next') or ''
    if re.fullmatch(r'/media/(download/sensitive|research_proposal|sensitive_report)/[^\\]+', next_path) and '..' not in next_path:
        return redirect(f"{reverse('index')}?{parse.urlencode({'login_next': next_path})}")
    return redirect('index') # return to previous page


@login_post_required
def update_partner_info(request):
    if request.method == 'POST':
        # 先取得原本的dictionary
        # 只能修改自己單位的資料
        if not is_partner_member(request.user):
            return JsonResponse({'status': 'fail', 'message': 'Permission denied'}, status=403)
        partner_id = request.user.partner_id
        info = Partner.objects.get(id=partner_id).info
        new_info = []
        for l in range(len(info)):
            i = info[l]
            i['link'] = request.POST.get(f'link_{l}')
            # 網址會放進前台的 href，不可是 javascript: 等可執行的連結（瀏覽器會忽略其中的空白與控制字元）
            if re.sub(r'[\x00-\x20]', '', i['link'] or '').lower().startswith(('javascript:', 'data:', 'vbscript:')):
                return JsonResponse({'message': '聯絡網址格式錯誤'}, safe=False)
            i['description'] = request.POST.get(f'description_{l}')  # 輸出時才清理 HTML（partner.html 的 safe_html）
            i['description_en'] = request.POST.get(f'description_en_{l}')
            new_info.append(i)
        p = Partner.objects.get(id=partner_id)
        p.info = new_info
        p.save()
        response = {'message': '修改完成'}
        
        return JsonResponse(response, safe=False)


@system_admin_post_required
def update_keywords(request):
    if request.method == 'POST':
        for i in range(3):
            order = i+1
            Keyword.objects.filter(order=order,lang='zh-hant').update(keyword=request.POST.get(f"keyword_{order}"))
        for i in range(3):
            order = i+1
            Keyword.objects.filter(order=order,lang='en-us').update(keyword=request.POST.get(f"keyword_en_{order}"))
        return JsonResponse({"status": 'success'}, safe=False)


@login_post_required
def send_partner_request(request):
    if request.method == 'POST':
        u = request.user
        user_id = u.id
        partner_id = to_int(request.POST.get('partner_id'))
        # 已有單位（審核中或通過）須先撤回，否則會帶著原本的權限換到其他單位
        if (u.partner_id and u.status in ('pending', 'pass')) or not Partner.objects.filter(id=partner_id).exists():
            return JsonResponse({'status': 'fail', 'message': 'Invalid request'}, status=400)
        u.partner_id = partner_id
        u.status = 'pending'
        u.is_partner_account = False
        u.is_partner_admin = False
        u.save()
        # 寄送通知給系統管理員 & 單位管理員
        # type = 5
        for u in User.objects.filter(Q(is_system_admin=True)|Q(is_partner_admin=True, partner_id=partner_id)):
            nn = Notification.objects.create(
                type = 5,
                content = user_id,
                user = u
            )
            content = nn.get_type_display().replace('0000', str(nn.content))
            send_notification([u.id],content,'單位帳號申請通知')
        response = {'message': '申請已送出'}
        return JsonResponse(response, safe=False)


@login_post_required
def withdraw_partner_request(request):
    user_id = request.user.id

    if User.objects.filter(id=user_id).exists():
        user = User.objects.get(id=user_id)
        partner_id = user.partner_id

        user.status='withdraw'
        user.is_partner_account=False
        user.is_partner_admin=False
        user.partner_id=None
        user.save()

        # 寄信通知夥伴單位 & 系統管理員申請已撤回
        for u in User.objects.filter(Q(is_system_admin=True)|Q(is_partner_admin=True, partner_id=partner_id)):
            nn = Notification.objects.create(
                type = 9,
                content = user_id,
                user = u
            )
            content = nn.get_type_display().replace('0000', str(nn.content))
            send_notification([u.id],content,'單位帳號申請撤回通知')

        response = {'message': '申請已撤回'}
        return JsonResponse(response, safe=False)


def partner_news(request):
    menu = request.GET.get('menu','news')
    form = NewsForm()
    n = []
    if news_id := request.GET.get('news_id'):
        n = partner_news_queryset(request.user).filter(id=news_id).first()
        if not n:
            return redirect('partner_news')
        form.fields["content"].initial = n.content

    return render(request, 'manager/partner/news.html', {'form':form, 'menu': menu, 'n': n })


def partner_info(request):
    menu = request.GET.get('menu','info')
    partner_admin = ''
    info = []

    if not request.user.is_anonymous:
        current_user = request.user
        if current_user.partner:
            if User.objects.filter(Q(partner_id=current_user.partner.id,is_partner_admin=True)).exists():
                partner_admin = User.objects.filter(Q(partner_id=current_user.partner.id,is_partner_admin=True)).values_list('name')
                partner_admin = [p[0] for p in partner_admin]
                partner_admin = ','.join(partner_admin)
            info = Partner.objects.filter(group=current_user.partner.group).values_list('info')

    return render(request, 'manager/partner/info.html', {'partner_admin': partner_admin, 'info': info, 'menu': menu,})



def download_sensitive_report(request):
    translation.activate('zh-hant') # 強制使用中文

    now = timezone.now() + timedelta(hours=8)
    now = now.strftime('%Y-%m-%d')
    df = pd.DataFrame()

    sensitive_response = []
    if not request.user.is_anonymous:
        current_user = request.user
        if request.POST.get('from') == 'partner':
            if current_user.partner:
                if User.objects.filter(id=current_user.id, is_partner_admin=True).exists():
                    sensitive_response = SensitiveDataResponse.objects.filter(partner_id=current_user.partner)
        elif request.POST.get('from') == 'system':
            if User.objects.filter(id=current_user.id, is_system_admin=True).exists():
                sensitive_response = SensitiveDataResponse.objects.filter(partner_id__isnull=True)
        elif request.POST.get('from') == 'track':
            if User.objects.filter(id=current_user.id, is_system_admin=True).exists():
                sensitive_response = SensitiveDataResponse.objects.filter(partner_id__isnull=False)

    rows = []
    if len(sensitive_response):
        # 一次撈出相關資料，避免每列各查一次
        sensitive_response = sensitive_response.select_related('partner')
        query_ids = sensitive_response.values_list('query_id',flat=True)
        responses = {}
        for sdr in sensitive_response:
            responses.setdefault(sdr.query_id, []).append(sdr)
        details = {d.query_id: d for d in SensitiveDataRequest.objects.filter(query_id__in=query_ids)}

        # 申請請求
        sensitive_query = SearchQuery.objects.filter(query_id__in=query_ids).select_related('user')
        for s in sensitive_query:
            # 進階搜尋
            search_dict = parse_query_string(s.query)
            query = create_query_display(search_dict, escape_values=False)
            query = query.replace('<b>','').replace('</b>','')
            query = query.replace('<br>','\n')

            date = s.created + timedelta(hours=8)
            date = date.strftime('%Y-%m-%d %H:%M:%S')

            # request
            detail = details.get(s.query_id)
            if not detail:
                continue

            users = []
            for u in detail.users:
                users.append(f"姓名：{u.get('user_name')}\n單位：{u.get('user_affiliation')}\n職稱：{u.get('user_job_title')}")

            # response
            comment = []
            for sdr in responses.get(s.query_id, []):
                if sdr.is_transferred:
                    comment.append('已轉交單位審核')
                else:
                    if sdr.partner:
                        partner_name = sdr.partner.select_title 
                    else:
                        partner_name = 'TBIA 臺灣生物多樣性資訊聯盟'
                    comment.append(f"審核單位：{partner_name}\n審核者姓名：{sdr.reviewer_name}\n審核意見：{sdr.comment if sdr.comment else ''}\n審核結果：{sdr.get_status_display()}")

            comment_str = '\n---\n'.join(comment)

            rows.append({'申請時間': date,
                                                '檔案編號': s.query_id,
                                                '搜尋條件': query,
                                                '申請人姓名': detail.applicant,
                                                '聯絡電話': detail.phone,
                                                '聯絡地址': detail.address,
                                                '申請人Email': s.user.email,
                                                '申請人所屬單位': detail.affiliation,
                                                '申請人職稱': detail.job_title,
                                                '計畫類型': detail.get_type_display(),
                                                '計畫名稱': detail.project_name,
                                                '委託計畫單位': detail.project_affiliation,
                                                '計畫主持人姓名': detail.principal_investigator,
                                                '計畫摘要': detail.abstract,
                                                '是否同意提供研究成果': detail.is_agreed_report,
                                                '此批申請資料其他使用者': '\n---\n'.join(users),
                                                '審核意見': comment_str,
                                                # '通過與否': ,
                                                '檔案狀態': s.get_status_display(),
                                                })
        df = pd.DataFrame(rows)


    response = HttpResponse(content_type='application/xlsx')
    response['Content-Disposition'] = f'attachment; filename="tbia_sensitive_report_{now}.xlsx"'
    with pd.ExcelWriter(response) as writer:
        df.to_excel(writer, sheet_name='Sheet1', index=None)

    return response


def download_partner_sensitive_report(request):
    translation.activate('zh-hant') # 強制使用中文


    if not request.user.is_anonymous:
        current_user = request.user
        if current_user.partner:
            # 參數化：dbname 來自 partner.info，不可直接串進 SQL 字串
            # 已存的 sensitive_stat 在 4.4 migration 前有舊名稱，dbname 也可能是舊名稱：新舊名稱都比對
            db_clauses, db_params = [], []
            names = []
            for ii in (current_user.partner.info or []):
                if ii.get('dbname'):
                    names += source_database_aliases(ii.get('dbname'))
            for name in dict.fromkeys(names):
                db_clauses.append("sq.sensitive_stat @> %s::jsonb")
                db_params.append(json.dumps([{"val": name}]))

            now = timezone.now() + timedelta(hours=8)
            now = now.strftime('%Y-%m-%d')
            df = pd.DataFrame()

            # 無任何 db 時不查詢，避免產生無效的 WHERE ()
            if not db_clauses:
                results = []
            else:
                now_dbs_str = ' OR '.join(db_clauses)
                query = '''
                        SELECT sq.created, sq.query_id, sq.query, p.select_title
                        FROM   manager_searchquery sq
                        JOIN   tbia_user tu ON tu.id = sq.user_id
                        LEFT JOIN   partner p ON p.id = tu.partner_id
                        WHERE  ({})
                        AND (tu.is_partner_account = 't' OR tu.is_partner_admin = 't' OR tu.is_system_admin = 't')
                        ORDER BY created ASC;
                        '''.format(now_dbs_str)

                with connection.cursor() as cursor:
                    cursor.execute(query, db_params)
                    results = cursor.fetchall()

                rows = []
                for s in results:
                    query = ''
                    search_dict = parse_query_string(s[2])
                    if search_dict.get('from_full') == 'yes' or search_dict.get('keyword'):
                        query = '全站搜尋<br>'
                        # parse_query_string 已攤平舊的 search_str（3.4）；12/8 改用共用函式，補「類別」
                        query += full_search_query_display(search_dict, escape_values=False)
                        query = query.replace('<b>', '').replace('</b>', '')
                    else:
                        query = '進階搜尋<br>'
                        query += create_query_display(search_dict, escape_values=False)
                        query = query.replace('<b>','').replace('</b>','')

                    query = query.replace('<br>','\n')

                    date = s[0] + timedelta(hours=8)
                    date = date.strftime('%Y-%m-%d %H:%M:%S')

                    if not s[3]:
                        partner_title = 'TBIA 臺灣生物多樣性資訊聯盟'
                    else:
                        partner_title = s[3]

                    rows.append({
                                                    '下載時間': date,
                                                    '檔案編號': s[1],
                                                    '搜尋條件': query,
                                                    '下載者所屬單位': partner_title,
                                                    '下載檔案連結': f'{scheme}://{request.get_host()}/media/download/record/{s[1]}.zip'
                                                    })
                df = pd.DataFrame(rows)
            
            response = HttpResponse(content_type='application/xlsx')
            response['Content-Disposition'] = f'attachment; filename="tbia_partner_sensitive_report_{now}.xlsx"'
            with pd.ExcelWriter(response) as writer:
                df.to_excel(writer, sheet_name='Sheet1', index=None)

            return response


def get_request_detail(request):
    detail = {}
    review = {}
    partners = []
    has_partial_transferred = False
    already_transfer_partners = []

    query_id = request.GET.get('query_id')
    if not query_id or not is_request_reviewer(request.user, [query_id]):
        return JsonResponse({'status': 'fail', 'message': 'Permission denied'}, status=403)
    else:
        if SensitiveDataRequest.objects.filter(query_id=query_id).exists():
            detail = SensitiveDataRequest.objects.filter(query_id=query_id).values()[0]
            detail['applicant_email'] = SearchQuery.objects.get(query_id=query_id).user.email
            detail['applicant_user_id'] = SearchQuery.objects.get(query_id=query_id).user.id
            
    if sdr_id := request.GET.get('sdr_id'):
        if SensitiveDataResponse.objects.filter(id=sdr_id, query_id=query_id).exclude(is_transferred=True, partner_id__isnull=True).exists():

            review = SensitiveDataResponse.objects.filter(id=sdr_id, query_id=query_id).exclude(is_transferred=True, partner_id__isnull=True).values()[0]

        # 列出所有相關的partner
        # 有可能之前只有存秘書處 這邊要重新query所有的夥伴單位

        sq = SearchQuery.objects.get(query_id=query_id)
        req_dict = parse_query_string(sq.query)

        query_list = create_search_query(req_dict=req_dict, get_raw_map=False)

        query = { "query": "rawDecimalLatitude:*", # 要只轉交給有敏感資料的單位（v2 欄位，3.2）
                "offset": 0,
                "limit": 0,
                "filter": query_list,
                "facet": {
                    "group": {
                        "type": "terms",
                        "field": "group",
                        "limit": -1,
                        }
                    }
                }

        if not query_list:
            query.pop('filter')

        response = requests.post(RECORDS_URL, data=json.dumps(query), headers={'content-type': "application/json" }, timeout=SOLR_TIMEOUT)
        group = response.json()['facets']['group']['buckets']
        groups = []
        for g in group:
            groups.append(g['val'])

        partners = Partner.objects.filter(group__in=groups).order_by('abbreviation','id')

        # 要排除掉已經轉交過的partners
        sdrss = SensitiveDataResponse.objects.filter(query_id=query_id,is_partial_transferred=True).exclude(partner_id__isnull=True).values_list('partner_id',flat=True)

        if len(sdrss):
            has_partial_transferred = True

        already_transfer_partners = [p.select_title for p in partners if p.id in sdrss]

        partners = [{'id': p.id, 'select_title': p.select_title} for p in partners if p.id not in sdrss]


    return JsonResponse({'detail': detail, 'review': review, 'partners': partners, 'has_partial_transferred': has_partial_transferred,
                         'already_transfer_partners': already_transfer_partners}, safe=False)


def manager_partner(request):
    download_url = []
    holder_list = []
    stat_year = [*range(2023, timezone.now().year+1)]
    stat_month = [*range(1, 13, 1)]

    if not request.user.is_anonymous:
        current_user = request.user
        if current_user.partner:
            for pp in current_user.partner.info:
                holder_list.append(to_source_database(pp.get('dbname')))  # 下拉值 = v2 sourceDatabase
            data_year = int(DataStat.objects.filter(type='data').aggregate(Max('year_month'))['year_month__max'].split('-')[0])

    return render(request, 'manager/partner/manager.html',{ 'download_url': download_url, 'holder_list': holder_list,
                                                            'data_year': data_year, 'stat_year': stat_year, 'stat_month': stat_month,
                                                            'match_units': match_units(request.user, scope='partner')})


def get_partner_stat(request):
    data_count = 0
    total_count = 0
    no_taxon = 0
    has_taxon = 0
    data_total = []
    image_data_total = []
    taxon_group_stat = []
    quality_data_list = []
    quality_data_list_system = []
    quality_data_list_holder = []
    db_quality_stat = []
    download_url = ''

    # 以下改用來源資料庫取得資料

    if rights_holder := _source_database_param(request):

        rh_q = f'sourceDatabase:{solr_quote(rights_holder)}'  # 名稱含空白/括號，需加引號
        f = ['-taxonID:*', rh_q]
        # TaiCOL對應狀況
        query = {
            "query": '*:*',
            "filter": f,
            "limit": 0,
            "facet": {},
            }
        response = requests.post(RECORDS_URL, data=json.dumps(query), headers={'content-type': "application/json" }, timeout=SOLR_TIMEOUT)
        no_taxon = response.json()['response']['numFound']

        # 資料筆數
        data = requests.get(RECORDS_URL, params={'q': rh_q, 'rows': 0}, timeout=SOLR_TIMEOUT).json()
        data_count = data['response']['numFound']
        data_total.append({'name': rights_holder,'y': data_count, 'color': '#9AC4E8'})
                        
        response = requests.get(f'{RECORDS_URL}?q=*:*&rows=0', timeout=SOLR_TIMEOUT)
        if response.status_code == 200:
            total_count = response.json()['response']['numFound']
            total_count = total_count - data_count
            data_total += [{'name': '其他來源資料庫','y': total_count, 'color': '#ddd'}]
            has_taxon = data_count - no_taxon

        # 影像資料筆數

        # 原本傳了兩個 q，Solr 只取第一個；改成 q + fq 才是「該單位的影像筆數」
        data = requests.get(RECORDS_URL, params={'q': rh_q, 'fq': 'associatedMedia:*', 'rows': 0}, timeout=SOLR_TIMEOUT).json()
        image_count = data['response']['numFound']
        image_data_total.append({'name': rights_holder,'y': image_count, 'color': '#B2D4B2'})
                        
        response = requests.get(f'{RECORDS_URL}?q=associatedMedia:*&rows=0', timeout=SOLR_TIMEOUT)
        if response.status_code == 200:
            other_image_count = response.json()['response']['numFound']
            other_image_count = other_image_count - image_count
            image_data_total += [{'name': '其他來源資料庫','y': other_image_count, 'color': '#ddd'}]  # 原本誤用 total_count

        # 資料品質 (入口網)
        url = f"{RECORDS_URL}?facet.field=dataQuality&facet=true&q.op=OR&q=*:*&rows=0&start=0"
        data = requests.get(url, timeout=SOLR_TIMEOUT).json()
        if data['responseHeader']['status'] == 0:
            facets = data['facet_counts']['facet_fields']['dataQuality']
            for r in range(0,len(facets),2):
                quality_data_list_system.append({
                    'name': '系統整體 - ' + quality_map[int(float(facets[r]))],
                    'color': quality_color_map_system[int(float(facets[r]))],
                    'y': facets[r+1]
                })

        # 資料品質 (來源資料庫)

        quality_data = requests.get(RECORDS_URL, params={'facet.pivot': 'sourceDatabase,dataQuality', 'facet': 'true', 'q': rh_q, 'rows': 0}, timeout=SOLR_TIMEOUT).json()

        if quality_data['responseHeader']['status'] == 0:
            facets = quality_data['facet_counts']['facet_pivot']['sourceDatabase,dataQuality']
            for f in facets:
                p_dbname = f.get('value')
                quality_str_list = []
                for q in [3,2,1]:
                    has_data = False
                    for fp in f.get('pivot'):
                        if q == int(float(fp.get('value'))):
                            quality_data_list_holder.append({
                                'name': p_dbname + ' - ' + quality_map[q],
                                'color': quality_color_map_holder[q],
                                'y': fp.get('count')
                            })
                            quality_str_list.append('{}級 {} 筆'.format(quality_map[q], fp.get('count')))
                            has_data = True
                    if not has_data:
                        quality_data_list_holder.append({
                            'name': p_dbname + ' - ' + quality_map[q],
                            'color': quality_color_map_holder[q],
                            'y': 0
                        })
                        quality_str_list.append('{}級 0 筆'.format(quality_map[q]))
                db_quality_stat.append('<li><b>{}</b>：<br>{}</li>'.format(p_dbname, '、'.join(quality_str_list)))

        # 系統整體資料
        taxon_query_system = list(TaxonStat.objects.filter(year='x', month='x', rights_holder='total',type='taxon_group').order_by('-count').values('name','count'))
        system_dict = {taxon_group_map_c[d['name']]: d['count'] for d in taxon_query_system}

        # 某單位資料
        taxon_query_holder = list(TaxonStat.objects.filter(year='x', month='x', rights_holder=rights_holder,type='taxon_group').order_by('-count').values('name','count'))
        holder_dict = {taxon_group_map_c[d['name']]: d['count'] for d in taxon_query_holder}

        # 建立類群順序
        taxon_groups = ['甲蟲類', '蛾類', '蝶類', '蜻蛉類', '其他昆蟲',
                '蜘蛛', '魚類', '兩棲類', '爬蟲類', '鳥類', '哺乳類',
                '蝸牛與貝類', '蝦蟹類',
                '被子植物', '裸子植物', '蕨類植物', '苔蘚植物',
                '藻類', '真菌', '病毒', '細菌']

        # 格式化成 bar chart 需要的格式
        # 系統整體資料

        # 佔入口網臺灣鳥類資料筆數 0.24%，佔TaiCOL臺灣鳥類物種數 48.89%

        taxon_group_stat = []
        # 第一階段：先加入所有系統的 series
        for i, group in enumerate(taxon_groups):
            system_count = system_dict.get(group, 0)
            system_data = [0] * len(taxon_groups)
            system_data[i] = system_count
            taxon_group_stat.append({
                'name': f'{group}-系統',
                'data': system_data,
                'color': taxon_group_color_map[group]['dark'],
            })

        # 第二階段：再加入所有單位的 series
        for i, group in enumerate(taxon_groups):
            holder_count = holder_dict.get(group, 0)
            system_count = system_dict.get(group, 0)
            unit_percentage = round((holder_count / system_count) * 100, 2) if system_count else 0 # 佔入口網鳥類
            holder_data = [0] * len(taxon_groups)
            holder_data[i] = holder_count
            taxon_group_stat.append({
                'name': f'{group}-單位',
                'data': holder_data,
                'color': taxon_group_color_map[group]['light'],
                'unitPercentage': unit_percentage,
                'taiwanPercentage': TaxonStat.objects.get(type='taiwan_percentage',  name=taxon_group_map_e[group], rights_holder=rights_holder).count if TaxonStat.objects.filter(type='taiwan_percentage',  name=taxon_group_map_e[group], rights_holder=rights_holder).exists() else 0
            })

        # Partner.dbname 可能仍是舊名稱（8.1 ② 前），轉新名稱再比
        for partner in Partner.objects.order_by('id'):
            pp = next((i for i in (partner.info or []) if _same_source_database(i.get('dbname'), rights_holder)), None)
            if pp:
                download_url = f'/media/match_log/{partner.group}_{pp["id"]}_match_log.zip'
                break

    response = {
        'data_total': data_total,
        'has_taxon': has_taxon,
        'no_taxon': no_taxon,
        'image_data_total': image_data_total,
        'taxon_group_stat': taxon_group_stat,
        'quality_data_list': quality_data_list,
        'quality_data_list_system': quality_data_list_system,
        'quality_data_list_holder': quality_data_list_holder,
        'db_quality_stat': db_quality_stat,
        'download_url': download_url
    }
    return JsonResponse(response, safe=False)


def get_taxon_group_stat(request):
    taxon_group_stat = []

    # 以下改用來源資料庫取得資料

    if rights_holder := _source_database_param(request):

        # 系統整體資料
        taxon_query_system = list(TaxonStat.objects.filter(year='x', month='x', rights_holder='total',type='taxon_group').order_by('-count').values('name','count'))
        system_dict = {taxon_group_map_c[d['name']]: d['count'] for d in taxon_query_system}

        # 建立類群順序
        taxon_groups = ['甲蟲類', '蛾類', '蝶類', '蜻蛉類', '其他昆蟲',
                '蜘蛛', '魚類', '兩棲類', '爬蟲類', '鳥類', '哺乳類',
                '蝸牛與貝類', '蝦蟹類',
                '被子植物', '裸子植物', '蕨類植物', '苔蘚植物',
                '藻類', '真菌', '病毒', '細菌']

        # 格式化成 bar chart 需要的格式
        # 系統整體資料

        # 佔入口網臺灣鳥類資料筆數 0.24%，佔TaiCOL臺灣鳥類物種數 48.89%

        taxon_group_stat = []

        taxon_query_holder = list(TaxonStat.objects.filter(year='x', month='x', rights_holder=rights_holder,type='taxon_group').order_by('-count').values('name','count'))
        holder_dict = {taxon_group_map_c[d['name']]: d['count'] for d in taxon_query_holder}

        for i, group in enumerate(taxon_groups):
            holder_count = holder_dict.get(group, 0)
            system_count = system_dict.get(group, 0)
            unit_percentage = round((holder_count / system_count) * 100, 2) if system_count else 0 # 佔入口網鳥類

            holder_data = [0] * len(taxon_groups)
            holder_data[i] = holder_count
            taxon_group_stat.append({
                'name': f'{group}-單位',
                'data': holder_data,
                'color': taxon_group_color_map[group]['light'],
                'unitPercentage': unit_percentage,
                'taiwanPercentage': TaxonStat.objects.filter(type='taiwan_percentage', name=taxon_group_map_e[group], rights_holder=rights_holder).values_list('count', flat=True).first() or 0
            })
        
    response = {
        'taxon_group_stat': taxon_group_stat,
    }
    return JsonResponse(response, safe=False)


def get_user_download_stat(request):

    year = int(request.GET.get('year'))
    type = request.GET.get('type')

    resp = {}

    if rights_holder := _source_database_param(request):
        # 從 model 取得 choices 字典
        OPTION_DICT = dict(UserDownloadStat.option_choice)
        colors = [
            '#8DB4E2', '#A8D5A8', '#F4C2A1', '#DEB8D6', '#B8D4D4',
            '#E6C2A6', '#C8C8D0', '#D4B8A8', '#A8C8E6', '#C4D4A8', '#E6B8C4'
        ]
    

        data_list = list(UserDownloadStat.objects.filter(
            year_month__contains=f'{year}-', 
            rights_holder=rights_holder, 
            type=type
        ).order_by('year_month').values('count','year_month','option'))

        # 建立資料結構
        option_data = {}  
        
        # 初始化所有選項的12個月資料為0
        for option_code, option_name in UserDownloadStat.option_choice:
            if any(item['option'] == option_code for item in data_list):  # 只處理有資料的選項
                option_data[option_code] = [0] * 12
        
        # 填入實際資料
        for item in data_list:
            month_index = int(item['year_month'].split('-')[1]) - 1  # 轉換為 0-11 的索引
            option_data[item['option']][month_index] = item['count']
        
        # 轉換為 Highcharts 格式
        series_data = []
        color_index = 0
        
        for option_code, monthly_counts in option_data.items():
            option_name = OPTION_DICT[option_code]
            series_data.append({
                'name': option_name,
                'data': monthly_counts,
                'color': colors[color_index % len(colors)]  # 循環使用顏色
            })
            color_index += 1

        resp['data'] = series_data

    # 該年完全沒有資料時仍回傳一條 0 的線，前端才畫得出圖（原本回傳空陣列，圖不會出現）
    resp['categories'] = [f'{year}-{i:02d}' for i in range(1, 13)]
    if not resp.get('data'):
        resp['data'] = [{'name': '無資料', 'data': [0] * 12, 'color': '#ccc'}]

    return JsonResponse(resp, safe=False)


def manager_system(request):
    no_taxon = 0
    has_taxon = 0
    partner_admin = ''
    stat_year = [*range(2023, timezone.now().year+1)]
    stat_month = [*range(1, 13, 1)]
    if not request.user.is_anonymous:
        # 改成用solr取得 如果沒有在列表就是代表沒有
        response = requests.get(f'{RECORDS_URL}?facet.field=sourceDatabase&facet.mincount=1&facet.limit=-1&facet=true&q.op=OR&q=*%3A*&rows=0', timeout=SOLR_TIMEOUT)
        f_list = response.json()['facet_counts']['facet_fields']['sourceDatabase']
        holder_list = [f_list[x] for x in range(0, len(f_list),2)]
        holder_list.append('total')
        # TaiCOL對應狀況
        response = requests.get(f'{RECORDS_URL}?q=*:*&rows=0', timeout=SOLR_TIMEOUT)
        if response.status_code == 200:
            total_count = response.json()['response']['numFound']
        response = requests.get(f'{RECORDS_URL}?q=-taxonID:*&rows=0', timeout=SOLR_TIMEOUT)
        if response.status_code == 200:
            no_taxon = response.json()['response']['numFound']
        has_taxon = total_count - no_taxon
        match_logs = []
        for p in Partner.objects.all():
            for pp in p.info:
                if os.path.exists(f'/tbia-volumes/media/match_log/{p.group}_{pp["id"]}_match_log.zip'):
                    match_logs.append({'url': f'/media/match_log/{p.group}_{pp["id"]}_match_log.zip','name':f"{p.title} - {pp['subtitle']}"})
        keyword_year = int(KeywordStat.objects.aggregate(Max('year_month'))['year_month__max'].split('-')[0])
        keyword_month = int(KeywordStat.objects.aggregate(Max('year_month'))['year_month__max'].split('-')[1])
        checklist_year = int(ChecklistStat.objects.aggregate(Max('year_month'))['year_month__max'].split('-')[0])
        data_year = int(DataStat.objects.filter(type='data').aggregate(Max('year_month'))['year_month__max'].split('-')[0])
        
    return render(request, 'manager/system/manager.html',{'partner_admin': partner_admin, 'no_taxon': no_taxon, 'has_taxon': has_taxon,
                                                          'match_logs': match_logs, 'stat_year': stat_year, 'stat_month': stat_month,
                                                          'keyword_year': keyword_year, 'keyword_month': keyword_month, 'checklist_year': checklist_year,
                                                          'holder_list': holder_list, 'data_year': data_year, 'match_units': match_units(request.user)})


def get_keyword_stat(request):

    month = int(request.GET.get('month'))
    year = int(request.GET.get('year'))
    year_month = f'{year}-{"{:02d}".format(month)}'
    keyword_list = list(KeywordStat.objects.filter(year_month=year_month).order_by('-count')[:10].values('keyword','count'))

    return HttpResponse(json.dumps(keyword_list), content_type='application/json')


def get_checklist_stat(request):

    year = int(request.GET.get('year'))
    checklist_list = list(ChecklistStat.objects.filter(year_month__contains=f'{year}-').order_by('year_month').values('count','year_month'))
    month_list = [*range(1,13)]

    df = pd.DataFrame(checklist_list, columns=['count','year_month'])

    for mm in month_list:
        now_year_month = f'{year}-{"{:02d}".format(mm)}'
        if not len(df[df.year_month==now_year_month]):
            df = pd.concat([df, pd.DataFrame([{'count': 0, 'year_month': now_year_month}])])
    df = df.reset_index(drop=True)

    resp = {}
    resp['data'] = [{
        'name': '名錄下載次數',
        'data': df.sort_values('year_month')['count'].to_list()
    }]
    resp['categories'] = list(df.sort_values('year_month').year_month.unique())
    
    return HttpResponse(json.dumps(resp), content_type='application/json')


def get_ark_stat(request):

    year = int(request.GET.get('year'))
    ark_list = list(DataStat.objects.filter(year_month__contains=f'{year}-',type='ark').order_by('year_month').values('count','year_month'))
    month_list = [*range(1,13)]

    df = pd.DataFrame(ark_list, columns=['count','year_month'])
    df['count'] = pd.to_numeric(df['count'], errors='coerce').fillna(0).astype(int)
    for mm in month_list:
        now_year_month = f'{year}-{"{:02d}".format(mm)}'
        if not len(df[df.year_month==now_year_month]):
            df = pd.concat([df, pd.DataFrame([{'count': 0, 'year_month': now_year_month}])])
    df = df.reset_index(drop=True)

    resp = {}
    resp['data'] = [{
        'name': 'ARK申請次數',
        'data': df.sort_values('year_month')['count'].to_list()
    }]
    resp['categories'] = list(df.sort_values('year_month').year_month.unique())
    
    return HttpResponse(json.dumps(resp), content_type='application/json')


def get_data_stat(request):

    year = int(request.GET.get('year'))
    rights_holder = _source_database_param(request)
    type = request.GET.get('type')

    if rights_holder:
        data_list = list(DataStat.objects.filter(year_month__contains=f'{year}-', rights_holder=rights_holder, type=type).order_by('year_month').values('count','year_month','rights_holder'))
    elif group :=  request.GET.get('group'):
        data_list = list(DataStat.objects.filter(year_month__contains=f'{year}-', group=group, type=type).order_by('year_month').values('count','year_month','rights_holder'))

    colors = ['#76A578','#DEE9DE','#3F5146','#E2A460','#f4e2c7','#888','#ead065','#555','#3B86C0','#304237','#C65454','#ccc']

    if type == 'data':
        month_list = [1,3,5,7,9,11]
    else:
        month_list = [*range(1,13)]

    resp = {}
    if request.GET.get('group'):
        
        df = pd.DataFrame(data_list, columns=['count','year_month','rights_holder'])
        df['count'] = df['count'].astype('int')
        r_list = df.rights_holder.unique()
        r_list.sort() # 確保同一個來源資料庫是同一個顏色
        new_data_list = []

        c = 0
        for x in r_list:
            for mm in month_list:
                now_year_month = f'{year}-{"{:02d}".format(mm)}'
                if not len(df[(df.rights_holder==x)&(df.year_month==now_year_month)]):
                    df = pd.concat([df, pd.DataFrame([{'rights_holder': x, 'count': 0, 'year_month': now_year_month}])])
            df = df.reset_index(drop=True)
            new_data_list.append({'name': x, 'data': df[df.rights_holder==x].sort_values('year_month')['count'].to_list()})
            c += 1

        if not len(r_list):
            for mm in month_list:
                now_year_month = f'{year}-{"{:02d}".format(mm)}'
                df = pd.concat([df, pd.DataFrame([{'rights_holder': '', 'count': 0, 'year_month': now_year_month}])])
                new_data_list.append({'name': '', 'data': df.sort_values('year_month')['count'].to_list()})

        resp['data'] = new_data_list
        resp['categories'] = list(df.sort_values('year_month').year_month.unique())

    elif type in ['search_times', 'download_times', 'sensitive', 'data', 'search', 'download'] and rights_holder != 'total':

        df = pd.DataFrame(data_list, columns=['count','year_month','rights_holder'])
        df['count'] = df['count'].astype('int')

        for mm in month_list:
            now_year_month = f'{year}-{"{:02d}".format(mm)}'
            if not len(df[df.year_month==now_year_month]):
                df = pd.concat([df, pd.DataFrame([{'rights_holder': rights_holder, 'count': 0, 'year_month': now_year_month}])])
        df = df.reset_index(drop=True)

        resp['data'] = [{
            'name': rights_holder,
            'data': df.sort_values('year_month')['count'].to_list()
        }]
        resp['categories'] = list(df.sort_values('year_month').year_month.unique())
        
    else:

        df = pd.DataFrame(data_list, columns=['count','year_month','rights_holder'])
        df['count'] = df['count'].astype('int')

        for mm in month_list:
            now_year_month = f'{year}-{"{:02d}".format(mm)}'
            if not len(df[df.year_month==now_year_month]):
                df = pd.concat([df, pd.DataFrame([{'count': 0, 'year_month': now_year_month}])])
        df = df.reset_index(drop=True)

        resp['data'] = [{
            'name': rights_holder or 'total',
            'data': df.sort_values('year_month')['count'].to_list()
        }]
        resp['categories'] = list(df.sort_values('year_month').year_month.unique())

    return HttpResponse(json.dumps(resp), content_type='application/json')


def get_taxon_group_list(request):

    final_list =[]

    name = request.GET.get('name')
    # 轉換成英文
    selected_name = [i for i in taxon_group_map_c if taxon_group_map_c[i]==name]

    if selected_name:
        selected_name = selected_name[0]

    # 圓餅圖
    total_count = TaxonStat.objects.get(year='x', month='x', type='taxon_group', name=selected_name, group='total').count
    
    if current_group := request.GET.get('group'):
        taxon_list = list(TaxonStat.objects.filter(year='x', month='x', type='taxon_group', name=selected_name, group=current_group).order_by('-count').values('rights_holder','count'))
    else:
        taxon_list = list(TaxonStat.objects.filter(year='x', month='x', type='taxon_group', name=selected_name).exclude(rights_holder='total').order_by('-count').values('rights_holder','count'))

    final_list = [{'rights_holder': t['rights_holder'], 'count': t['count'], 'data_percent': round((t['count'] / total_count)*100, 2) if total_count else 0,
                   'taiwan_percent': TaxonStat.objects.get(type='taiwan_percentage',  name=selected_name, rights_holder=t['rights_holder']).count } 
                  for t in taxon_list ]

    return HttpResponse(json.dumps(final_list), content_type='application/json')



def get_taxon_stat(request):
    # 資料空缺年的資料
    # 物種類群資料筆數 圓餅圖

    taxon_query = list(TaxonStat.objects.filter(year='x', month='x', rights_holder='total',type='taxon_group').order_by('-count').values('name','count'))
    taxon_group_stat = [ {'name': taxon_group_map_c[d['name']], 'y': d['count']} for d in  taxon_query]

    response = {
        'taxon_group_stat': taxon_group_stat,
    }

    return JsonResponse(response, safe=False)


def get_system_stat(request):
    no_taxon = 0
    has_taxon = 0
    data_total = []
    image_data_total = []
    taxon_group_stat = []
    quality_data_list = []
    db_quality_stat = []

    # 資料筆數 - 
    url = f"{RECORDS_URL}?facet.pivot=group,sourceDatabase&facet=true&q.op=OR&q=*%3A*&rows=0&start=0"
    data = requests.get(url, timeout=SOLR_TIMEOUT).json()
    if data['responseHeader']['status'] == 0:
        facets = data['facet_counts']['facet_pivot']['group,sourceDatabase']
        for f in facets:
            p_group = f.get('value')
            for fp in f.get('pivot'):
                p_dbname = fp.get('value')
                p_count = fp.get('count')
                
                if Partner.objects.filter(group=p_group).exists():
                    data_total.append({'name': p_dbname,'y': p_count, 'color': rights_holder_color_map[rights_holder_list.index(p_group)]})
                elif p_group == 'gbif':
                    data_total.append({'name': 'GBIF','y': p_count,  'color': rights_holder_color_map[rights_holder_list.index(p_group)]})

    # 影像資料筆數
    url = f"{RECORDS_URL}?facet.pivot=group,sourceDatabase&facet=true&q.op=OR&q=associatedMedia:*&rows=0&start=0"
    image_data = requests.get(url, timeout=SOLR_TIMEOUT).json()
    if image_data['responseHeader']['status'] == 0:
        facets = image_data['facet_counts']['facet_pivot']['group,sourceDatabase']
        for f in facets:
            p_group = f.get('value')
            for fp in f.get('pivot'):
                p_dbname = fp.get('value')
                p_count = fp.get('count')
                if Partner.objects.filter(group=p_group).exists():
                    image_data_total.append({'name': p_dbname,'y': p_count, 'color': rights_holder_color_map[rights_holder_list.index(p_group)]})
                elif p_group == 'gbif':
                    image_data_total.append({'name': 'GBIF','y': p_count, 'color': rights_holder_color_map[rights_holder_list.index(p_group)]})

    # TaiCOL對應狀況
    response = requests.get(f'{RECORDS_URL}?q=*:*&rows=0', timeout=SOLR_TIMEOUT)
    if response.status_code == 200:
        total_count = response.json()['response']['numFound']

    response = requests.get(f'{RECORDS_URL}?q=-taxonID:*&rows=0', timeout=SOLR_TIMEOUT)
    if response.status_code == 200:
        no_taxon = response.json()['response']['numFound']

    # 建立類群順序
    taxon_groups = ['甲蟲類', '蛾類', '蝶類', '蜻蛉類', '其他昆蟲',
                '蜘蛛', '魚類', '兩棲類', '爬蟲類', '鳥類', '哺乳類',
                '蝸牛與貝類', '蝦蟹類',
                '被子植物', '裸子植物', '蕨類植物', '苔蘚植物',
                '藻類', '真菌', '病毒', '細菌']

    # 格式化成 bar chart 需要的格式
    # 系統整體資料
    taxon_query_system = list(TaxonStat.objects.filter(year='x', month='x', rights_holder='total',type='taxon_group').order_by('-count').values('name','count'))
    system_dict = {taxon_group_map_c[d['name']]: d['count'] for d in taxon_query_system}

    taxon_group_stat = []
    # 第一階段：先加入所有系統的 series
    for i, group in enumerate(taxon_groups):

        system_count = system_dict.get(group, 0)        
        system_data = [0] * len(taxon_groups)
        system_data[i] = system_count
        
        taxon_group_stat.append({
            'name': f'{group}-系統',
            'data': system_data,
            'color': taxon_group_color_map[group]['dark'],
        })

    # 各單位前三類群
    top3_taxon_list = []
    top3_taxon_group = pd.DataFrame(TaxonStat.objects.filter(type='taxon_group').exclude(rights_holder='total').values('rights_holder','name','count'))
    for h in top3_taxon_group.rights_holder.unique():
        data = []
        for tt in top3_taxon_group[top3_taxon_group.rights_holder==h].sort_values('count',ascending=False)[['name','count']].values[:3]:
            data.append(f'{taxon_group_map_c[tt[0]]} ({tt[1]})')
        top3_taxon_list.append({'rights_holder': h, 'data': data})

    top5_family_list = []
    top5_family = pd.DataFrame(TaxonStat.objects.filter(type='family').exclude(rights_holder='total').values('rights_holder','name','count'))
    for h in top5_family.rights_holder.unique():
        data = []
        for tt in top5_family[top5_family.rights_holder==h].sort_values('count',ascending=False)[['name','count']].values[:5]:
            data.append(f'{tt[0]} ({tt[1]})')
        top5_family_list.append({'rights_holder': h, 'data': data})

    # 資料品質 (入口網)
    url = f"{RECORDS_URL}?facet.field=dataQuality&facet=true&q.op=OR&q=*:*&rows=0&start=0"
    data = requests.get(url, timeout=SOLR_TIMEOUT).json()
    if data['responseHeader']['status'] == 0:
        facets = data['facet_counts']['facet_fields']['dataQuality']
        for r in range(0,len(facets),2):
            quality_data_list.append({
                'name': quality_map[int(float(facets[r]))],
                'color': quality_color_map[int(float(facets[r]))],
                'y': facets[r+1]
            })

    # 資料品質 (來源資料庫)
    url = f"{RECORDS_URL}?facet.pivot=sourceDatabase,dataQuality&facet=true&q.op=OR&q=*:*&rows=0&start=0"
    quality_data = requests.get(url, timeout=SOLR_TIMEOUT).json()
    if quality_data['responseHeader']['status'] == 0:
        facets = quality_data['facet_counts']['facet_pivot']['sourceDatabase,dataQuality']
        for f in facets:
            p_dbname = f.get('value')
            quality_str_list = [p_dbname]
            for q in [3,2,1]:
                has_data = False
                for fp in f.get('pivot'):
                    if q == int(float(fp.get('value'))):
                        quality_str_list.append(fp.get('count'))
                        has_data = True
                if not has_data:
                    quality_str_list.append('0')
            db_quality_stat.append(quality_str_list)

    has_taxon = total_count - no_taxon
    response = {
        'data_total': data_total,
        'has_taxon': has_taxon,
        'no_taxon': no_taxon,
        'image_data_total': image_data_total,
        'taxon_group_stat': taxon_group_stat,
        'top3_taxon_list': top3_taxon_list,
        'top5_family_list': top5_family_list,
        'taxon_group_stat': taxon_group_stat,
        'quality_data_list': quality_data_list,
        'db_quality_stat': db_quality_stat
    }

    return JsonResponse(response, safe=False)


@system_admin_post_required
def update_tbia_about(request):
    if request.method == 'POST':
        content = request.POST.get('about_content')
        content_en = request.POST.get('about_content_en')
        a = About.objects.all().first()
        a.content = content
        a.content_en = content_en
        a.save()
        return JsonResponse({"status": 'success'}, safe=False)


def system_news(request):
    menu = request.GET.get('menu','news_apply')

    status_list = News.status.field.choices
    n = []
    form = NewsForm()
    if news_id := request.GET.get('news_id'):
        if is_system_admin(request.user) and News.objects.filter(id=news_id).exists():
            n = News.objects.get(id=news_id)
            form.fields["content"].initial = n.content

    return render(request, 'manager/system/news.html', {'form':form, 'menu': menu, 'status_list': status_list, 'n': n })


def system_info(request):
    system_admin = ''
    system_admin = User.objects.filter(is_system_admin=True).values_list('name')
    system_admin = [s[0] for s in system_admin]
    system_admin = ','.join(system_admin)

    content = About.objects.all().first().content
    content_en = About.objects.all().first().content_en
    menu = request.GET.get('menu','info')

    return render(request, 'manager/system/info.html', {'menu': menu, 'content': content, 'content_en': content_en, 'system_admin': system_admin })


def system_resource(request):
    menu = request.GET.get('menu','resource')

    content_type_choice = Resource._meta.get_field('content_type').choices

    current_r = []
    if request.GET.get('resource_id'):
        if Resource.objects.filter(id=request.GET.get('resource_id')).exists():
            current_r = Resource.objects.get(id=request.GET.get('resource_id'))
            if 'resources/' in current_r.url:
                current_r.filename =  current_r.url.split('resources/')[1]
            else:
                current_r.filename =  current_r.url

    if current_r:
        current_r.can_change_type = (
            current_r.resource_type == 'doc-link'
            and current_r.versions.count() <= 1
        )
        latest = current_r.versions.order_by('-version').first()
        current_r.latest_version = latest.version if latest else 0
        current_r.latest_doc_url = latest.doc_url if latest else ''

    return render(request, 'manager/system/resource.html', {'menu': menu, 'content_type_choice': content_type_choice, 'current_r': current_r })


def system_keyword(request):
    keywords = Keyword.objects.filter(lang='zh-hant').order_by('order').values_list('keyword', flat=True)
    keywords_en = Keyword.objects.filter(lang='en-us').order_by('order').values_list('keyword', flat=True)
    return render(request, 'manager/system/keyword.html', {'keywords':keywords,'keywords_en': keywords_en})



@login_post_required
def submit_news(request):
    if request.method == 'POST':
        current_user = request.user
        from_system = bool(request.POST.get('from_system'))
        if not (is_system_admin(current_user) if from_system else is_partner_member(current_user)):
            return JsonResponse({'status': 'fail', 'message': 'Permission denied'}, status=403)
        title = request.POST.get('title')
        type = request.POST.get('type')
        news_id = request.POST.get('news_id') if request.POST.get('news_id') else 0
        # 單位送出一律待審，只有系統管理員可以決定狀態
        status = request.POST.get('status','pending') if from_system else 'pending'
        if status not in dict(News.status_choice):
            return JsonResponse({'status': 'fail', 'message': 'Invalid parameters'}, status=400)
        content = request.POST.get('content') or ''
        tag = request.POST.get('tag')

        # 清理content
        content = sanitize_html(clean_quill_html(content))

        publish_date = request.POST.get('publish_date')
        lang = request.POST.get('news_lang')
        author_use_tbia = request.POST.get('author_use_tbia')

        if request.POST.get('from_system'):
            partner_id = None
        else:
            partner_id = current_user.partner

        # 單位只能修改 partner_news_queryset 範圍內的消息
        if not from_system and News.objects.filter(id=news_id).exists() and not partner_news_queryset(current_user).filter(id=news_id).exists():
            return JsonResponse({'status': 'fail', 'message': 'Permission denied'}, status=403)

        image_name = None
        if image := request.FILES.get('image'):
            if error := upload_error(image, IMAGE_EXTENSIONS):
                return HttpResponse(error, status=400, content_type='text/plain; charset=utf-8')
            fs = FileSystemStorage()
            image_name = fs.save(f'news/' + image.name, image)

        if News.objects.filter(id=news_id).exists():

            # 更新 news
            n = News.objects.get(id=news_id)
            ori_status = n.status
            
            if request.POST.get('from_system'):
                if author_use_tbia == 'on':
                    n.author_use_tbia = True
                else:
                    n.author_use_tbia = False

            if n.image and not image_name: # 原本就有的
                image_name = n.image
            elif image_name:
                image_name = image_name
            
            if image_name:
                n.image = image_name
            else:
                n.image = None

            n.type = type
            n.title = title
            n.content = content
            n.status = status
            n.publish_date = publish_date
            n.modified = timezone.now()
            n.lang = lang
            n.tag = tag
            n.save()

            if ori_status != 'pass' and status == 'pass':
                # 新增 ark
                # 如果已經有ARK的話就不要再給了
                if not Ark.objects.filter(type='news', model_id=n.id).exists():
                    ark_obj = Ark.objects.create(type='news', ark=ark_generator(data_type='news'), model_id=n.id)
                    # insert api
                    url = f"{env('TBIA_ARKLET_INTERNAL')}insert"
                    ark_url = f"{scheme}://{request.get_host()}/news/detail/{ark_obj.model_id}"
                    r = requests.post(url, headers={'Authorization': 'Bearer {}'.format(env('TBIA_ARKLET_KEY'))}, 
                                        data={'ark': f'ark:/{env("ARK_NAAN")}/{ark_obj.ark}', 
                                                'naan': env("ARK_NAAN"),
                                                'url': ark_url,
                                                'shoulder': '/' + ark_obj.ark[:2]}, timeout=60)

        else:

            # 新增 news
            ori_status = 'pending'

            if image_name:
                n = News.objects.create(
                    type = type,
                    user = current_user,
                    partner = partner_id,
                    title = title,
                    content = content,
                    image = image_name,
                    status = status,
                    publish_date = publish_date,
                    lang=lang,
                    tag=tag
                )
            else:
                n = News.objects.create(
                    type = type,
                    user = current_user,
                    partner = partner_id,
                    title = title,
                    content = content,
                    status = status,
                    publish_date = publish_date,
                    lang=lang,
                    tag=tag
                )

            # 一新增就直接是通過
            if request.POST.get('from_system') and status == 'pass':
                ark_obj = Ark.objects.create(type='news', ark=ark_generator(data_type='news'), model_id=n.id)
                # insert api
                url = f"{env('TBIA_ARKLET_INTERNAL')}insert"
                ark_url = f"{scheme}://{request.get_host()}/news/detail/{ark_obj.model_id}"
                r = requests.post(url, headers={'Authorization': 'Bearer {}'.format(env('TBIA_ARKLET_KEY'))}, 
                                    data={'ark': f'ark:/{env("ARK_NAAN")}/{ark_obj.ark}', 
                                           'naan': env("ARK_NAAN"),
                                           'url': ark_url,
                                           'shoulder': '/' + ark_obj.ark[:2]}, timeout=60)

        if request.POST.get('from_system'):
            if ori_status =='pending' and status in ['pass', 'fail']:
                for u in User.objects.filter(is_system_admin=True):
                    nn = Notification.objects.create(
                        type = 8,
                        content = n.id,
                        user = u
                    )
                    content = nn.get_type_display().replace('0000', str(nn.content))
                    content = content.replace("請至後台查看", f"查看發布內容：{scheme}://{request.get_host()}/news/detail/{n.id}")
                    send_notification([u.id],content,'消息發布申請結果通知')
            return redirect('system_news')
        else:
            # 新增送審通知
            if status == 'pending':
                for u in User.objects.filter(is_system_admin=True):
                    nn = Notification.objects.create(
                        type = 7,
                        content = n.id,
                        user = u
                    )
                    content = nn.get_type_display().replace('0000', str(nn.content))
                    send_notification([u.id],content,'消息發布申請通知')
            if ori_status =='pending' and status in ['pass', 'fail']:
                for u in User.objects.filter(is_system_admin=True):
                    nn = Notification.objects.create(
                        type = 8,
                        content = n.id,
                        user = u
                    )
                    content = nn.get_type_display().replace('0000', str(nn.content))
                    content = content.replace("請至後台查看", f"查看發布內容：{scheme}://{request.get_host()}/news/detail/{n.id}")
                    send_notification([u.id],content,'消息發布申請結果通知')

            return redirect('partner_news')


def withdraw_news(request):
    if news_id := request.GET.get('news_id'):
        if request.user.is_authenticated:
            if n := partner_news_queryset(request.user).filter(id=news_id).first():
                n.status = 'withdraw'
                n.save()
            return redirect('partner_news')
        else:
            return JsonResponse({'message': '權限不足'}, safe=False)


def send_msg(msg):
    msg.send()


def send_notification(user_list, content, title, content_en=None):
    try:
        email_list = []
        email = User.objects.filter(id__in=user_list).values('email')
        for e in email:
            email_list += [e['email']]

        # send email
        html_content = f"""
        您好：
        <br>
        <br>
        {content}
        <br>
        """

        if content_en:
            html_content += "<br><br>Hello,<br><br>"
            html_content += content_en
            html_content += "<br>"

        signature = """
                    <br>
                    臺灣生物多樣性資訊聯盟
                    <br>
                    Taiwan Biodiversity Information Alliance
                    """

        html_content += signature

        subject = '[TBIA 生物多樣性資料庫共通查詢系統] ' + title

        msg = EmailMessage(subject=subject, body=html_content, from_email='TBIA <no-reply@tbiadata.tw>', to=email_list)
        msg.content_subtype = "html"  # Main content is now text/html
        # 改成背景執行
        run_light(send_msg, msg)
        return {"status": 'success'}
    except:
        return {"status": 'fail'}


@login_post_required
def update_user_status(request):
    if request.method == 'POST':
        status = request.POST.get('status')
        exceed_ten = False
        if User.objects.filter(id=request.POST.get('user_id')).exists():
            u = User.objects.get(id=request.POST.get('user_id'))
            partner_id = u.partner_id

            # 系統管理員可改所有單位帳號；單位管理員只能改同單位的其他帳號
            if not is_system_admin(request.user):
                me = request.user
                if (not me.is_partner_admin or not me.partner_id or partner_id != me.partner_id
                        or u.id == me.id or u.is_system_admin):
                    return JsonResponse({'status': 'fail', 'message': 'Permission denied'}, status=403)
            if status not in ('pending', 'pass', 'fail') or (
                    status == 'pass' and request.POST.get('role') not in ('is_partner_account', 'is_partner_admin')):
                return JsonResponse({'status': 'fail', 'message': 'Invalid parameters'}, status=400)
            
            # 要確認是不是單位帳號是不是超過十個人 而且現在是要修改成pass (原本不是pass)
            if u.status != 'pass' and status == 'pass' and User.objects.filter(partner_id=partner_id,status='pass').count() >= 10:
                status = 'pending'
                exceed_ten = True
            
            if status == 'pass':
                if request.POST.get('role') == 'is_partner_account':
                    u.is_partner_account = True
                    u.is_partner_admin = False
                    u.is_staff = True
                elif request.POST.get('role') == 'is_partner_admin':
                    u.is_partner_account = False
                    u.is_partner_admin = True
                    u.is_staff = True
            else:
                u.is_partner_account = False
                u.is_partner_admin = False
                u.is_staff = False
                u.partner_id = None

            u.status = status
            u.save()

            if status != 'pending':
                nn = Notification.objects.create(
                    type = 6,
                    content = u.get_status_display(),
                    user = u
                )
                content = nn.get_type_display().replace('0000', str(nn.content))
                send_notification([u.id],content,'單位帳號申請結果通知')

            if status == 'fail':
                # 如果結果是fail 要通知系統管理員
                for uu in User.objects.filter(is_system_admin=True):
                    nn = Notification.objects.create(
                        type = 10,
                        content = u.id,
                        user = uu
                    )
                    content = nn.get_type_display().replace('0000', str(nn.content))
                    send_notification([uu.id],content,'單位帳號申請結果不通過')
                    

        return JsonResponse({"status": 'success',"exceed_ten": exceed_ten}, safe=False)


@system_admin_post_required
def save_resource_file(request):
    response = {'file': None}
    if file := request.FILES.get('file'):
        if error := upload_error(file, DOCUMENT_EXTENSIONS):
            return JsonResponse({'status': 'fail', 'message': error}, status=400)
        fs = FileSystemStorage()
        file_name = fs.save(f'resources/' + file.name, file)
        response['url'] = file_name
        response['filename'] = file_name.replace('resources/','')

    return JsonResponse(response, safe=False)


def _build_file_url(request, resource_url):
    """
    組出檔案的公開 URL。
    - resource_url 可能有或沒有 leading slash (fs.save 回傳的沒有)
    - 檔名可能有空格、中文、括號 → 必須 percent-encode 才能通過 URLValidator
    """
    scheme = 'https' if request.is_secure() else 'http'
    path = resource_url.lstrip('/')
    return f"{scheme}://{request.get_host()}/media/{quote(path, safe='/')}"


def _insert_ark(ark_id, target_url):
    api_url = f"{env('TBIA_ARKLET_INTERNAL')}insert"
    r = requests.post(
        api_url,
        headers={'Authorization': f'Bearer {env("TBIA_ARKLET_KEY")}'},
        data={
            'ark': f'ark:/{env("ARK_NAAN")}/{ark_id}',
            'naan': env("ARK_NAAN"),
            'url': target_url,
            'shoulder': '/' + ark_id[:2],
        },
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError(f"ARK 註冊失敗（{r.status_code}）：{r.text[:200]}")


def _update_ark(ark_id, target_url):
    api_url = f"{env('TBIA_ARKLET_INTERNAL')}update"
    r = requests.put(
        api_url,
        headers={
            'Authorization': f'Bearer {env("TBIA_ARKLET_KEY")}',
            'Content-Type': 'application/json',
        },
        json={
            'ark': f'ark:/{env("ARK_NAAN")}/{ark_id}',
            'url': target_url,
        },
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError(f"ARK 更新失敗（{r.status_code}）：{r.text[:200]}")


def _ark_targets(resource_type, version_obj, base_ark, request, is_base):
    """
    產生 (ark_id, target_url) 清單。
    is_base=True : base ARK（base, base.file）— 指向 latest（呼叫端確保 version_obj 是 latest）
    is_base=False: 版本 ARK（base/vN, base/vN.file）
    """
    prefix = base_ark if is_base else f'{base_ark}/v{version_obj.version}'
    pairs = []
    if resource_type == 'file':
        file_url = _build_file_url(request, version_obj.url)
        target = version_obj.doc_url or file_url
        pairs.append((prefix, target))
        pairs.append((f'{prefix}.file', file_url))
    elif resource_type == 'doc-link':
        pairs.append((prefix, version_obj.doc_url))
    return pairs


def _get_base_ark_id(resource):
    """撈出 resource 的 base ARK identifier（無版號、無 .file）"""
    for a in Ark.objects.filter(type='resource', model_id=resource.id):
        if '/' not in a.ark and not a.ark.endswith('.file'):
            return a.ark
    return None


def _create_resource_arks(resource, version_obj, request):
    """首次發布（v1）：mint base ARK，建立所有 ARK（base + v1）"""
    base_ark = ark_generator(data_type='resource')
    for is_base in (True, False):
        for ark_id, target in _ark_targets(resource.resource_type, version_obj, base_ark, request, is_base):
            Ark.objects.create(type='resource', ark=ark_id, model_id=resource.id)
            _insert_ark(ark_id, target)


def _sync_latest_arks(resource, latest, request):
    """
    將 base 與 v_latest 對應的 ARK 同步到目前 resource_type + 內容。
    處理：一般編輯、v1-only 時的 type 變更（doc-link → file）。
    多出的舊 ARK 留作孤兒，保持最後狀態。
    """
    if resource.resource_type == 'ext-link':
        return
    
    base_ark_id = _get_base_ark_id(resource)
    if base_ark_id is None:
        # 罕見：ext-link 轉成其他 type（雖然規則上不允許，但 backfill 或人工修改可能造成）
        base_ark_id = ark_generator(data_type='resource')
    
    existing = set(Ark.objects.filter(
        type='resource', model_id=resource.id
    ).values_list('ark', flat=True))
    
    target_pairs = (
        _ark_targets(resource.resource_type, latest, base_ark_id, request, is_base=True) +
        _ark_targets(resource.resource_type, latest, base_ark_id, request, is_base=False)
    )
    
    for ark_id, target_url in target_pairs:
        if ark_id in existing:
            _update_ark(ark_id, target_url)
        else:
            Ark.objects.create(type='resource', ark=ark_id, model_id=resource.id)
            _insert_ark(ark_id, target_url)


def _publish_version_arks(resource, new_version, base_ark, request):
    # 新版號 ARK：永遠是新 ARK，一律 insert
    for ark_id, target in _ark_targets(resource.resource_type, new_version, base_ark, request, is_base=False):
        Ark.objects.create(type='resource', ark=ark_id, model_id=resource.id)
        _insert_ark(ark_id, target)
    
    # Base ARK：既有的 update，新增的 insert（處理 doc-link → file 升級的 base.file 情境）
    existing = set(Ark.objects.filter(
        type='resource', model_id=resource.id
    ).values_list('ark', flat=True))
    
    for ark_id, target in _ark_targets(resource.resource_type, new_version, base_ark, request, is_base=True):
        if ark_id in existing:
            _update_ark(ark_id, target)
        else:
            Ark.objects.create(type='resource', ark=ark_id, model_id=resource.id)
            _insert_ark(ark_id, target)


@system_admin_post_required
def submit_resource(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST only'}, status=405)
    
    try:
        with transaction.atomic():
            now = timezone.now() + timedelta(hours=8)
            url = request.POST.get('url') or ''
            doc_url = request.POST.get('doc_url') or ''
            publish_date = request.POST.get('publish_date')
            title = request.POST.get('title')
            content_type = request.POST.get('content_type')
            lang = request.POST.get('lang')
            
            resource_id = int(request.POST.get('resource_id') or 0)
            existing = Resource.objects.filter(id=resource_id).first()
            
            if existing:
                is_v1_only = existing.versions.count() <= 1
                latest = existing.versions.order_by('-version').first()
                
                # type 鎖規則：只有 doc-link + v1-only 才能改
                if existing.resource_type == 'doc-link' and is_v1_only:
                    requested_type = request.POST.get('resource_type') or existing.resource_type
                    # 只允許保持 doc-link 或改成 file
                    if requested_type in ('doc-link', 'file'):
                        resource_type = requested_type
                    else:
                        resource_type = existing.resource_type  # 不允許 → ext-link，保持原值
                else:
                    resource_type = existing.resource_type

                extension = url.split('.')[-1] if resource_type == 'file' and url else ''
                
                # 所有版本相關欄位都可改
                Resource.objects.filter(id=resource_id).update(
                    resource_type=resource_type,
                    content_type=content_type, title=title, lang=lang,
                    extension=extension, url=url, doc_url=doc_url,
                    publish_date=publish_date, modified=now,
                )
                ResourceVersion.objects.filter(id=latest.id).update(
                    extension=extension, url=url, doc_url=doc_url,
                    publish_date=publish_date, modified=now,
                )
                latest.refresh_from_db()
                existing.refresh_from_db()
                
                _sync_latest_arks(existing, latest, request)

            else:
                # ── 新建（自動為 v1）──
                resource_type = request.POST.get('resource_type')
                extension = url.split('.')[-1] if resource_type == 'file' and url else ''
                
                resource = Resource.objects.create(
                    resource_type=resource_type,
                    content_type=content_type, title=title, lang=lang,
                    extension=extension, url=url, doc_url=doc_url,
                    publish_date=publish_date,
                    created=now, modified=now,
                )
                v1 = ResourceVersion.objects.create(
                    resource=resource, version=1,
                    extension=extension, url=url, doc_url=doc_url,
                    publish_date=publish_date,
                    created=now, modified=now,
                )
                
                if resource_type != 'ext-link':
                    _create_resource_arks(resource, v1, request)
        
        return JsonResponse({'success': True})
        
    except RuntimeError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@system_admin_post_required
def publish_new_resource_version(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST only'}, status=405)
    
    try:
        with transaction.atomic():
            now = timezone.now() + timedelta(hours=8)
            resource_id = int(request.POST.get('resource_id') or 0)
            resource = Resource.objects.filter(id=resource_id).first()
            
            if not resource:
                return JsonResponse({'success': False, 'error': 'resource not found'}, status=404)
            
            is_v1_only = resource.versions.count() <= 1
            if resource.resource_type == 'doc-link' and is_v1_only:
                new_resource_type = request.POST.get('resource_type') or resource.resource_type
            else:
                new_resource_type = resource.resource_type
            
            if new_resource_type == 'ext-link':
                return JsonResponse({'success': False, 'error': 'ext-link 不支援版本控制'}, status=400)
            
            url = request.POST.get('url') or ''
            doc_url = request.POST.get('doc_url') or ''
            publish_date = request.POST.get('publish_date')
            
            latest = resource.versions.order_by('-version').first()  # 即將變成前一版
            new_version_num = (latest.version + 1) if latest else 1
            extension = url.split('.')[-1] if new_resource_type == 'file' and url else ''
            
            base_ark = _get_base_ark_id(resource)
            
            # ── 新增：處理前一版 doc_url 遷移 ──
            prev_doc_url = (request.POST.get('prev_doc_url') or '').strip()
            if prev_doc_url and latest and latest.doc_url:
                # 更新前一版 DB
                ResourceVersion.objects.filter(id=latest.id).update(
                    doc_url=prev_doc_url, modified=now,
                )
                # 更新前一版的 base/v(prev) ARK (不動 .file，檔案不會搬)
                prev_ark_id = f'{base_ark}/v{latest.version}'
                _update_ark(prev_ark_id, prev_doc_url)
            
            # ── 原本的邏輯 ──
            Resource.objects.filter(id=resource_id).update(
                resource_type=new_resource_type,
                content_type=request.POST.get('content_type'),
                title=request.POST.get('title'),
                lang=request.POST.get('lang'),
                extension=extension, url=url, doc_url=doc_url,
                publish_date=publish_date,
                modified=now,
            )
            resource.refresh_from_db()
            
            new_version = ResourceVersion.objects.create(
                resource=resource, version=new_version_num,
                extension=extension, url=url, doc_url=doc_url,
                publish_date=publish_date,
                created=now, modified=now,
            )
            
            _publish_version_arks(resource, new_version, base_ark, request)
        
        return JsonResponse({'success': True, 'version': new_version_num})
    
    except RuntimeError as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)
        


def get_resource_ark_table(request):
    resource_id = request.GET.get('resource_id')
    resource = Resource.objects.filter(id=resource_id).first()
    if not resource or resource.resource_type == 'ext-link':
        return JsonResponse({'rows': []})
    
    base_ark = _get_base_ark_id(resource)
    if not base_ark:
        return JsonResponse({'rows': []})
    
    # 撈出該 resource 實際存在的 ARK 集合
    existing_arks = set(Ark.objects.filter(
        type='resource', model_id=resource.id
    ).values_list('ark', flat=True))
    
    def make_link(ark_id):
        return {
            'ark': f'ark:/{env("ARK_NAAN")}/{ark_id}',
            'ark_href': f'{env("TBIA_ARKLET_PUBLIC")}ark:/{env("ARK_NAAN")}/{ark_id}',
        }
    
    def build_row(label, prefix, version_obj):
        row = {
            'version': label,
            'publish_date': version_obj.publish_date.strftime('%Y-%m-%d') if version_obj and version_obj.publish_date else '',
            'file': None,
            'doc': None,
        }
        # 只顯示實際存在的 ARK
        if prefix in existing_arks:
            row['doc'] = make_link(prefix)
        if f'{prefix}.file' in existing_arks:
            row['file'] = make_link(f'{prefix}.file')
        return row
    
    latest = resource.versions.order_by('-version').first()
    rows = [build_row('latest', base_ark, latest)]
    for v in resource.versions.order_by('-version'):
        rows.append(build_row(f'v{v.version}', f'{base_ark}/v{v.version}', v))
    
    return JsonResponse({'rows': rows})


@system_admin_post_required
def edit_link(request):
    if request.method == 'POST':
        content = sanitize_html(request.POST.get('content'))

        if Link.objects.exists():
            n = Link.objects.all().first()
            n.modified = timezone.now()
            n.content = content
            n.save()
        else:
            Link.objects.create(
                content = content
            )
        return redirect('resources_link')


def get_news_content(request):
    response = {}
    response['content'] = ''
    news_id = request.GET.get('news_id')
    # 系統管理員可讀全部，單位帳號限 partner_news_queryset 範圍
    news = News.objects.all() if is_system_admin(request.user) else partner_news_queryset(request.user)
    if news_id and (n := news.filter(id=news_id).first()):
        response['content'] = n.content
    return JsonResponse(response, safe=False)


# 文章裡面的圖片 
@login_post_required
def save_news_image(request):
    if not (is_system_admin(request.user) or is_partner_member(request.user)):
        return JsonResponse({'status': 'fail', 'message': 'Permission denied'}, status=403)
    image_name = ''
    if image := request.FILES.get('image'):
        if error := upload_error(image, IMAGE_EXTENSIONS):
            return JsonResponse({'status': 'fail', 'message': error}, status=400)
        fs = FileSystemStorage()
        image_name = fs.save(f'news/' + image.name, image)
    return JsonResponse({'data':{'url': image_name}}, safe=False)


def get_link_content(request):
    response = {}
    response['content'] = ''
    if l := Link.objects.all().first():
        response['content'] = l.content
    return JsonResponse(response, safe=False)


def system_qa(request):
    menu = request.GET.get('menu', 'qa')
    type_choice = Qa._meta.get_field('type').choices
    current_q = []
    if request.GET.get('qa_id'):
        if Qa.objects.filter(id=request.GET.get('qa_id')).exists():
            current_q = Qa.objects.get(id=request.GET.get('qa_id'))

    return render(request, 'manager/system/qa.html', {'menu': menu, 'type_choice': type_choice, 'current_q': current_q})


@system_admin_post_required
def submit_qa(request):
    if request.method == 'POST':
        if request.POST.get('qa_id'):
            qa_id = int(request.POST.get('qa_id'))
        else:
            qa_id = 0

        if request.POST.get('order'):
            order = int(request.POST.get('order'))
        else:
            if not len(Qa.objects.all()):
                order = 0
            else:
                order = Qa.objects.latest('order').order + 1

        if Qa.objects.filter(id=qa_id).exists():
            old_order = Qa.objects.get(id=qa_id).order
            if old_order != order:
                # 如果修改後排序前進
                if old_order > order:
                    # 原本在此order之前的要加1
                    for q in Qa.objects.filter(order__lte=old_order,order__gte=order).exclude(id=qa_id):
                        q.order += 1
                        q.save()
                # 如果修改後排序後退
                else:
                    for q in Qa.objects.filter(order__lte=order,order__gte=old_order).exclude(id=qa_id):
                        q.order -= 1
                        q.save()
            Qa.objects.filter(id=qa_id).update(
                type = request.POST.get('type'),
                question = request.POST.get('question'),
                question_en = request.POST.get('question_en'),
                answer = request.POST.get('answer'),
                answer_en = request.POST.get('answer_en'),
                order = order
            )

        else: 
            # 在新增的問答 order之後的要加+1
            for q in Qa.objects.filter(order__gte=order):
                q.order += 1
                q.save()
            Qa.objects.create(
                id = Qa.objects.all().aggregate(Max('id'))['id__max']+1,
                type = request.POST.get('type'),
                question = request.POST.get('question'),
                question_en = request.POST.get('question_en'),
                answer = request.POST.get('answer'),
                answer_en = request.POST.get('answer_en'),
                order = order
            )
        return redirect('system_qa')


@system_admin_post_required
def delete_qa(request):
    if request.method == 'POST':
        if qa_id := request.POST.get('qa_id'):
            if Qa.objects.filter(id=qa_id).exists():
                q = Qa.objects.get(id=qa_id)
                q.delete()
                return JsonResponse({}, safe=False)


def submit_apply_ark(request):
    if request.method == 'POST':
        query_id = request.POST.get('query_id')
        sq = SearchQuery.objects.filter(query_id=query_id).first()
        if not sq:
            return JsonResponse({'message': '找不到這筆下載紀錄。'}, safe=False)

        # 只能申請自己的下載（畫面上也只列出自己的）
        if not request.user.is_authenticated or sq.user_id != request.user.id:
            return JsonResponse({'message': '找不到這筆下載紀錄。'}, safe=False)

        # 只有狀態為 pass（下載連結仍有效）、尚未申請過、檔案還在才可以申請；不符合就不建立 ARK
        if sq.status != 'pass':
            return JsonResponse({'message': '下載檔案已過期或尚未完成，無法申請永久保存。'}, safe=False)
        if Ark.objects.filter(model_id=sq.id, type='data').exists():
            return JsonResponse({'message': '這筆下載已經申請過永久保存。'}, safe=False)
        download_folder = os.path.join(MEDIA_ROOT, 'download')
        if not any(os.path.exists(f) for f in [
                os.path.join(download_folder, sq.type, f'tbia_{query_id}.zip'),
                os.path.join(download_folder, f'{sq.type}_public', f'tbia_{query_id}.zip')]):
            return JsonResponse({'message': '找不到下載檔案，無法申請永久保存，請聯絡管理員。'}, safe=False)

        ark = ark_generator(data_type='data')
        ark_obj = Ark.objects.create(type='data', ark=ark, model_id=sq.id)

        # 產生永久保存檔與向 arklet 註冊都移到背景；檔案完成後才註冊 ARK
        ark_url = f"{scheme}://{request.get_host()}/media/download/storage/tbia_{ark_obj.ark}.zip"
        run_heavy(build_storage_file, query_id, ark, ark_url)

        response = {'message': '申請完成，因檔案產生需要時間，若點選ARK連結無法正確跳轉至下載檔案，請稍後再試或聯絡管理員。'}

        return JsonResponse(response, safe=False)


def build_storage_file(query_id, ark, ark_url):
    """背景工作：產生永久保存檔，完成後向 arklet 註冊 ARK。可重複執行。"""
    sq = SearchQuery.objects.get(query_id=query_id)
    download_folder = os.path.join(MEDIA_ROOT, 'download')
    storage_zip = os.path.join(download_folder, 'storage', f'tbia_{ark}.zip')

    if not os.path.exists(storage_zip):
        if sq.type == 'taxon':
            # 名錄沒有敏感欄位，直接複製一份
            shutil.copyfile(os.path.join(download_folder, 'taxon', f'tbia_{query_id}.zip'), storage_zip)
        else:
            generate_storage_csv(query_id, ark)
        if not os.path.exists(storage_zip):
            raise RuntimeError(f'storage file not generated: {storage_zip}')

    r = requests.post(f"{env('TBIA_ARKLET_INTERNAL')}insert",
                      headers={'Authorization': 'Bearer {}'.format(env('TBIA_ARKLET_KEY'))},
                      data={'ark': f'ark:/{env("ARK_NAAN")}/{ark}',
                            'naan': env("ARK_NAAN"),
                            'url': ark_url,
                            'shoulder': '/' + ark[:2]},
                      timeout=60)
    r.raise_for_status()


# 永久保存資料
def generate_storage_csv(query_id, ark):

    if SearchQuery.objects.filter(query_id=query_id).exists():
        sq = SearchQuery.objects.get(query_id=query_id)
        download_folder = os.path.join(MEDIA_ROOT, 'download')
        csv_folder = os.path.join(download_folder, sq.type)
        csv_file_path = os.path.join(csv_folder, f'tbia_{query_id}.csv')
        zip_file_path = os.path.join(csv_folder, f'tbia_{query_id}.zip')
        storage_csv_folder = os.path.join(download_folder, 'storage')
        storage_zip_file_path = os.path.join(storage_csv_folder, f'tbia_{ark}.zip')
        # 有權限者的下載在產檔時已同時寫出公開版（同一次查詢；data.utils.solr_csv_to_zip public_zip_path），直接使用
        public_zip_file = os.path.join(download_folder, f'{sq.type}_public', f'tbia_{query_id}.zip')
        if os.path.exists(public_zip_file):
            shutil.copyfile(public_zip_file, storage_zip_file_path)
            return
        # 沒有公開版（v2 之前產生的舊檔、或本來就是公開的檔案）：從檔案移除敏感欄位，v1 與 v2 的欄位名稱都要處理
        # 直接從 zip 逐列讀取、逐列寫入新的 zip，不解壓縮到磁碟
        csv.field_size_limit(1 << 30)  # polygon 等欄位可能很長
        tmp_path = f'{storage_zip_file_path}.tmp'
        try:
            with zipfile.ZipFile(zip_file_path) as src, src.open(os.path.basename(csv_file_path)) as raw:
                reader = csv.reader(io.TextIOWrapper(raw, encoding='utf-8-sig', newline=''))
                cols = next(reader)
                # v2 格式、沒有公開版、但下載者有權限（或敏感申請有單位通過）：檔案可能已併入原始值，無法還原成公開版，不可保存
                if 'tbiaID' in cols and not any(c in cols for c in sensitive_cols):
                    if (sq.type == 'record' and if_raw_map(sq.user_id)) or (sq.type == 'sensitive' and get_sensitive_status(query_id) in ('通過', '部分通過')):
                        raise RuntimeError(f'找不到公開版下載檔，無法永久保存：{query_id}')
                # 拿掉敏感欄位
                drop = set(sensitive_cols) | set(SENSITIVE_COLS_V1)
                keep = [i for i, c in enumerate(cols) if c not in drop]
                with zipfile.ZipFile(tmp_path, 'w', zipfile.ZIP_DEFLATED) as dst, \
                        dst.open(f'tbia_{ark}.csv', 'w', force_zip64=True) as out, \
                        io.TextIOWrapper(out, encoding='utf-8', newline='') as text:
                    writer = csv.writer(text, lineterminator='\n')
                    writer.writerow([cols[i] for i in keep])
                    for row in reader:
                        writer.writerow([row[i] if i < len(row) else '' for i in keep])
            os.replace(tmp_path, storage_zip_file_path)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)


def get_temporal_stat(request):

    # 篩選條件 1 日期
    # 篩選條件 2 類群
    # 如果沒有選擇類群 要選擇 name is null

    # 需要回傳 1 - 年份空缺 -> 需排除year = x的資料
    # 需要回傳 2 - 月份空缺 -> 需排除year = x & month = x的資料

    start_year = to_int(request.GET.get('start_year'), 0)
    end_year = to_int(request.GET.get('end_year'), 0)
    where = request.GET.get('where')

    resp = {}
    color = '#76A578'

    year_taxon_query = TaxonStat.objects.exclude(year='x')

    if current_group := request.GET.get('group'):
        if current_group == 'total':
            color = '#3F5146'
        year_taxon_query = year_taxon_query.filter(group=current_group)

    elif current_rights_holder := _source_database_param(request):
        year_taxon_query = year_taxon_query.filter(rights_holder=current_rights_holder)
        if current_rights_holder == 'total':
            color = '#3F5146'

    if taxon_group := request.GET.get('taxon_group'):
        selected_name = taxon_group_map_e.get(taxon_group, '')
        if selected_name:
            year_taxon_query = year_taxon_query.filter(type='taxon_group', name=selected_name)
    else:
        year_taxon_query = year_taxon_query.filter(type='temporal',name__isnull=True)

    if start_year and end_year:
        year_taxon_query = year_taxon_query.filter(year__gte=start_year,year__lte=end_year)
        year_list = [str(y) for y in range(start_year, end_year +1)]    
    else:
        # 如果沒有選擇的話是1900-now
        # 如果有選擇就用選擇的範圍
        now = datetime.now()
        year_list = [str(y) for y in range(1900, now.year +1)]

    # 要用year把資料group在一起
    new_data_list = []

    year_data_list = list(year_taxon_query.values('year','rights_holder').order_by('year').annotate(total_count=Sum('count')))
    df = pd.DataFrame(year_data_list)

    if len(df):
        if where == 'system':
            for yy in year_list:
                if not len(df[df.year==yy]):
                    df = pd.concat([df, pd.DataFrame([{'total_count': 0, 'year': str(yy)}])])
            df = df[df.year!='x']
            df = df.reset_index(drop=True)
            df['year'] = df.year.astype(int)
            new_data_list.append({'name': current_rights_holder, 'data': df.sort_values('year')['total_count'].to_list(), 'color': color })
        else:
            r_list = df.rights_holder.unique()
            r_list.sort() # 確保同一個來源資料庫是同一個顏色
            c = 0
            for x in r_list:
                for yy in year_list:
                    if not len(df[(df.rights_holder==x)&(df.year==yy)]):
                        df = pd.concat([df, pd.DataFrame([{'rights_holder': x, 'total_count': 0, 'year': str(yy)}])])
                df = df[df.year!='x']
                df = df.reset_index(drop=True)
                df['year'] = df.year.astype(int)
                new_data_list.append({'name': x, 'data': df[df.rights_holder==x].sort_values('year')['total_count'].to_list(), 'color': color })
                c += 1

    # 如果都沒有 全部回傳0
    if not new_data_list:
        new_data_list.append({'name': '', 'data': [0 for y in  year_list], 'color': '' })

    resp['year_data'] = new_data_list
    resp['year_categories'] = year_list

    # 月
    # 要把資料group在一起

    month_taxon_query = TaxonStat.objects.exclude(year='x', month='x')

    if current_group := request.GET.get('group'):
        month_taxon_query = month_taxon_query.filter(group=current_group)

    elif current_rights_holder := _source_database_param(request):
        month_taxon_query = month_taxon_query.filter(rights_holder=current_rights_holder)

    if taxon_group := request.GET.get('taxon_group'):
        selected_name = taxon_group_map_e.get(taxon_group, '')
        if selected_name:
            month_taxon_query = month_taxon_query.filter(type='taxon_group', name=selected_name)
        
    else:
        month_taxon_query = month_taxon_query.filter(type='temporal',name__isnull=True)

    if start_year and end_year:
        month_taxon_query = month_taxon_query.filter(year__gte=start_year, year__lte=end_year)

    new_data_list = []

    month_data_list = list(month_taxon_query.values('month', 'rights_holder').order_by('month').annotate(total_count=Sum('count')))
    df = pd.DataFrame(month_data_list)

    month_list = [str(m) for m in range(1,13)]

    if len(df):
        if where == 'system':
            for mm in month_list:
                if not len(df[df.month==mm]):
                    df = pd.concat([df, pd.DataFrame([{'total_count': 0, 'month': mm}])])
            df = df.reset_index(drop=True)
            df = df[df.month!='x']
            df['month'] = df.month.astype(int)
            new_data_list.append({'name': current_rights_holder, 'data': df.sort_values('month')['total_count'].to_list(), 'color': color })
        else:
            r_list = df.rights_holder.unique()
            r_list.sort() # 確保同一個來源資料庫是同一個顏色
            c = 0
            for x in r_list:
                for mm in month_list:
                    if not len(df[(df.rights_holder==x)&(df.month==mm)]):
                        df = pd.concat([df, pd.DataFrame([{'rights_holder': x, 'total_count': 0, 'month': mm}])])
                df = df[df.month!='x']
                df = df.reset_index(drop=True)
                df['month'] = df.month.astype(int)
                new_data_list.append({'name': x, 'data': df[df.rights_holder==x].sort_values('month')['total_count'].to_list(), 'color': color })
                c += 1

    # 如果都沒有 全部回傳0
    if not new_data_list:
        new_data_list.append({'name': '', 'data': [0 for m in month_list], 'color': '' })

    resp['month_data'] = new_data_list
    resp['month_categories'] = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']


    return HttpResponse(json.dumps(resp), content_type='application/json')


@login_post_required
def submit_sensitive_report(request):
    if request.method == 'POST':

        query_id = request.POST.get('report_query_id')
        content = request.POST.get('report_content')

        # 只能回報自己的申請
        if not owns_sensitive_query(request.user, query_id):
            return JsonResponse({'status': 'fail', 'message': 'Permission denied'}, status=403)

        # 儲存檔案 / 文字
        # 寄送email
        file_name = None
        if file := request.FILES.get('report_file'):
            if error := upload_error(file, DOCUMENT_EXTENSIONS):
                return JsonResponse({'status': 'fail', 'message': error}, status=400)
            fs = FileSystemStorage()
            file_name = fs.save('sensitive_report/' + fs.get_valid_name(file.name), file)  # 去除 # & 等會讓連結失效的字元

        if  SensitiveDataReport.objects.filter(query_id=query_id).exists():
            if file_name:
                SensitiveDataReport.objects.filter(query_id=query_id).update(content=content, file=file_name, modified=timezone.now())
            else:
                SensitiveDataReport.objects.filter(query_id=query_id).update(content=content, modified=timezone.now())
        else:
            SensitiveDataReport.objects.create(query_id=query_id,user_id=request.user.id,
                                content=content, file=file_name, created=timezone.now(), modified=timezone.now())

        # 系統管理員
        # 夥伴單位 - 不用考慮機關委託計畫 因為一定會寄信給系統管理員

        partners = list(SensitiveDataResponse.objects.filter(query_id=query_id).exclude(partner_id=None).values_list('partner_id', flat=True))
        email_list = User.objects.filter(Q(is_system_admin=True)|Q(is_partner_admin=True, partner_id__in=partners)).values_list('email', flat=True)

        # send email
        html_content = f"""
        您好：
        <br>
        <br>
        敏感資料申請編號 {escape(query_id)} 已回報成果如下
        <br>
        成果描述：{escape(content or '')}
        <br>
        {f'成果檔案：<a href="{scheme}://{request.get_host()}/media/{file_name}" target="_blank">{scheme}://{request.get_host()}/media/{file_name}</a>' if file_name else ''}
        <br>
        <br>
        """

        signature = """
                    <br>
                    臺灣生物多樣性資訊聯盟
                    <br>
                    Taiwan Biodiversity Information Alliance
                    """

        html_content += signature

        subject = '[TBIA 生物多樣性資料庫共通查詢系統] 敏感資料成果回報'

        msg = EmailMessage(subject=subject, body=html_content, from_email='TBIA <no-reply@tbiadata.tw>', to=email_list)
        msg.content_subtype = "html"  # Main content is now text/html
        # 改成背景執行
        run_light(send_msg, msg)

        response = {'message': '回報成功'}

        return JsonResponse(response, safe=False)


# 包含申請人成果提供狀況的檔案下載
@login_post_required
def download_applicant_sensitive_report(request):
    translation.activate('zh-hant') # 強制使用中文

    now = timezone.now() + timedelta(hours=8)
    now = now.strftime('%Y-%m-%d')
    df = pd.DataFrame()

    if request.method == 'POST':

        user_id = request.POST.get('applicant_user_id')
        
        # 申請請求（一次撈出相關資料，避免每列各查一次）
        sensitive_query = list(SearchQuery.objects.filter(user_id=user_id, type='sensitive').select_related('user'))
        query_ids = [s.query_id for s in sensitive_query]
        # 限系統管理員，或審核過此申請人申請案的單位
        if not is_request_reviewer(request.user, query_ids):
            return JsonResponse({'status': 'fail', 'message': 'Permission denied'}, status=403)
        reports = {r.query_id: r for r in SensitiveDataReport.objects.filter(query_id__in=query_ids)}
        details = {d.query_id: d for d in SensitiveDataRequest.objects.filter(query_id__in=query_ids)}
        rows = []
        for s in sensitive_query:

            report_modified = ''
            reported = False
            if report := reports.get(s.query_id):
                if report.file or report.content:
                    reported = True 
                    report_modified = report.modified.strftime("%Y-%m-%d") if report.modified else ''

            report_date = ''
            
            if s.status in ['pass', 'expired']: # 通過才會有建議回報的時間
                report_date = s.modified + relativedelta(years=2)
                report_date = report_date.strftime("%Y-%m-%d")

            # 進階搜尋
            search_dict = parse_query_string(s.query)
            query = create_query_display(search_dict, escape_values=False)
            query = query.replace('<b>','').replace('</b>','')
            query = query.replace('<br>','\n')

            date = s.created + timedelta(hours=8)
            date = date.strftime('%Y-%m-%d %H:%M:%S')

            # request
            detail = details.get(s.query_id)
            if not detail:
                continue

            users = []
            for u in detail.users:
                users.append(f"姓名：{u.get('user_name')}\n單位：{u.get('user_affiliation')}\n職稱：{u.get('user_job_title')}")


            rows.append({'申請時間': date,
                                                '檔案編號': s.query_id,
                                                '搜尋條件': query,
                                                '申請人姓名': detail.applicant,
                                                '聯絡電話': detail.phone,
                                                '聯絡地址': detail.address,
                                                '申請人Email': s.user.email,
                                                '申請人所屬單位': detail.affiliation,
                                                '申請人職稱': detail.job_title,
                                                '計畫類型': detail.get_type_display(),
                                                '計畫名稱': detail.project_name,
                                                '委託計畫單位': detail.project_affiliation,
                                                '計畫主持人姓名': detail.principal_investigator,
                                                '計畫摘要': detail.abstract,
                                                '申請狀態': s.get_status_display(),
                                                '是否同意提供研究成果': detail.is_agreed_report,
                                                '建議回報完成時間': report_date,
                                                '是否已回報成果': reported,
                                                '實際回報完成時間': report_modified,
                                                '此批申請資料其他使用者': '\n---\n'.join(users),
                                                })
        df = pd.DataFrame(rows)

        response = HttpResponse(content_type='application/xlsx')
        response['Content-Disposition'] = f'attachment; filename="tbia_applicant_report_{now}.xlsx"'
        with pd.ExcelWriter(response) as writer:
            df.to_excel(writer, sheet_name='Sheet1', index=None)

    return response


def sensitive_extend_review(request, sdr_id):
    # 先確定有沒有權限
    user_id = request.user.id if request.user.id else 0

    sdr = []

    if request.GET.get('from_system'):
        if User.objects.filter(is_system_admin=True,status='pass',id=user_id).exists():
            sdr = SensitiveDataResponse.objects.filter(id=sdr_id, partner_id__isnull=True)

    elif User.objects.filter(is_partner_admin=True,status='pass',id=user_id).exclude(partner__is_collaboration=True).exists():
        partner_id = User.objects.get(id=user_id).partner_id
        sdr = SensitiveDataResponse.objects.filter(id=sdr_id, partner_id=partner_id)

    if sdr.exists():

        sdr = SensitiveDataResponse.objects.get(id=sdr_id)

        old_due = sdr.due
        new_due = check_due(old_due, 5)
        sdr.due = new_due
        sdr.save()

    return JsonResponse({'status': 'success'}, safe=False)

    
def sensitive_apply_info(request, query_id):
    # 先確定有沒有權限
    user_id = request.user.id if request.user.id else 0
    from_system = request.GET.get('from_system')
    lang = get_language()

    # 確認是不是夥伴單位帳號

    if User.objects.filter(is_partner_admin=True,status='pass',id=user_id).exclude(partner__is_collaboration=True).exists():
        partner_id = User.objects.get(id=user_id).partner_id
    else:
        partner_id = 0

    is_authenticated = False
    is_system_admin = False
    is_partner = False
    is_self = False

    # 系統管理員 (包含給秘書處審核的) is_system_admin
    if User.objects.filter(id=user_id, is_system_admin=True).exists():
        is_authenticated = True
        is_system_admin = True

    # 本人申請的
    if SearchQuery.objects.filter(user_id=user_id, query_id=query_id).exists():
        is_authenticated = True
        is_self = True

    # 夥伴單位 (應該不用管轉交的情況 因為一定是秘書處轉交給夥伴單位)
    if SensitiveDataResponse.objects.filter(query_id=query_id, partner_id=partner_id).exists():
        is_authenticated = True
        is_partner = True

    comment = []
    detail = {}
    review = {}
    partners = []
    has_partial_transferred = False
    already_transfer_partners = []

    if SensitiveDataRequest.objects.filter(query_id=query_id).exists():
        s = SensitiveDataRequest.objects.get(query_id=query_id)
        detail = s.__dict__

        r = SearchQuery.objects.get(query_id=query_id)
        
        detail['applicant_email'] = r.user.email
        detail['applicant_user_id'] = r.user.id

        is_transferred = True if SensitiveDataResponse.objects.filter(query_id=query_id, is_transferred=True) else False

        # 進階搜尋
        search_dict = parse_query_string(r.query)
        query = create_query_display(search_dict, 'zh-hant')

        if search_dict.get("record_type") == 'col':
            search_prefix = 'collection'
        else:
            search_prefix = 'occurrence'

        query_a = search_again_url(r.query, search_dict, search_prefix)

        query_str = query_a_href(query,query_a)

        data_count = ''

        if r.sensitive_stat:
            if is_system_admin:

                data_count = [f"{to_source_database(stat.get('val'))}: {stat.get('count')}" for stat in r.sensitive_stat if stat.get('val') != 'total']
                data_count = '<br>'.join(data_count)
            
            elif is_partner:

                partner_info = Partner.objects.get(id=request.user.partner.id).info
                if len(partner_info) > 1:
                    data_count = []
                    for pp in partner_info:
                        for stat in r.sensitive_stat:
                            if _same_source_database(stat.get('val'), pp.get('dbname')):
                                data_count.append(f"{to_source_database(pp.get('dbname'))}: {stat.get('count')}")
                    data_count = '<br>'.join(data_count)
                elif len(partner_info) == 1:
                    for stat in r.sensitive_stat:
                        if _same_source_database(stat.get('val'), partner_info[0].get('dbname')):
                            data_count = stat.get('count')

    sdr_id = request.GET.get('sdr_id')

    if sdr_id:
        view_only = False
        
        # TODO 目前以下是for秘書處審核的
        if SensitiveDataResponse.objects.filter(id=sdr_id, query_id=query_id).exclude(is_transferred=True, partner_id__isnull=True).exists():
            review = SensitiveDataResponse.objects.filter(id=sdr_id, query_id=query_id).exclude(is_transferred=True, partner_id__isnull=True).values()[0]

        # 列出所有相關的partner
        # 有可能之前只有存秘書處 這邊要重新query所有的夥伴單位

        sq = SearchQuery.objects.get(query_id=query_id)
        req_dict = parse_query_string(sq.query)

        query_list = create_search_query(req_dict=req_dict, get_raw_map=False)

        query = { "query": "rawDecimalLatitude:*", # 要只轉交給有敏感資料的單位（v2 欄位，3.2）
                "offset": 0,
                "limit": 0,
                "filter": query_list,
                "facet": {
                    "group": {
                        "type": "terms",
                        "field": "group",
                        "limit": -1,
                        }
                    }
                }

        if not query_list:
            query.pop('filter')

        response = requests.post(RECORDS_URL, data=json.dumps(query), headers={'content-type': "application/json" }, timeout=SOLR_TIMEOUT)
        group = response.json()['facets']['group']['buckets']
        groups = []
        for g in group:
            groups.append(g['val'])

        partners = Partner.objects.filter(group__in=groups).order_by('abbreviation','id')

        # 要排除掉已經轉交過的partners
        sdrss = SensitiveDataResponse.objects.filter(query_id=query_id,is_partial_transferred=True).exclude(partner_id__isnull=True).values_list('partner_id',flat=True)

        if len(sdrss):
            has_partial_transferred = True

        already_transfer_partners = [p.select_title for p in partners if p.id in sdrss]

        partners = [{'id': p.id, 'select_title': p.select_title} for p in partners if p.id not in sdrss]

    else:
        view_only = True
        # 審核意見
        comment = []

        # 要 is_transferred + is_partial_transferred 都為 True 才排除掉
        for sdr in SensitiveDataResponse.objects.filter(query_id=query_id).exclude(is_transferred=True, partner_id__isnull=True):
            if sdr.partner:
                if lang == 'en-us':
                    partner_name = sdr.partner.select_title_en
                else:
                    partner_name = sdr.partner.select_title 
            else:
                if lang == 'en-us':
                    partner_name = 'Taiwan Biodiversity Information Alliance'
                else:
                    partner_name = 'TBIA 臺灣生物多樣性資訊聯盟'
            # 這裡可以改成table嗎
            comment.append("""<tr>
                <td>{}</td>
                <td>{}</td>
                <td>{}</td>
                <td>{}</td>
            </tr>""".format(escape(partner_name), escape(sdr.reviewer_name), escape(sdr.comment or ""), gettext(sdr.get_status_display())))

    return render(request, 'manager/sensitive_apply_info.html', { 'is_self': is_self, 'is_partner': is_partner, 'is_system_admin': is_system_admin,
                                                                  'query': query_str, 'is_authenticated': is_authenticated, 'data_count': data_count,
                                                                  'detail': detail, 'review': review, 'partners': partners, 'has_partial_transferred': has_partial_transferred,
                                                                  'already_transfer_partners': already_transfer_partners, 'comment': comment, 'view_only': view_only,
                                                                  'is_transferred': is_transferred, 'from_system': from_system, 'sdr_id': sdr_id})


def system_index_event(request):
    if not request.user.is_system_admin:
        return render(request, 'manager/system/index_event.html')  # 模板內已處理權限不足
    context = {
        'text_zh': SiteSetting.get_value('index_event_text', 'zh-hant'),
        'url_zh': SiteSetting.get_value('index_event_url', 'zh-hant'),
        'text_en': SiteSetting.objects.filter(key='index_event_text', lang='en-us').values_list('value', flat=True).first() or '',
        'url_en': SiteSetting.objects.filter(key='index_event_url', lang='en-us').values_list('value', flat=True).first() or '',
    }
    return render(request, 'manager/system/index_event.html', context)


@system_admin_post_required
def update_index_event(request):
    if request.method == 'POST':
        mapping = {
            'zh-hant': ('index_event_text', 'index_event_url', 'text_zh', 'url_zh'),
            'en-us':   ('index_event_text', 'index_event_url', 'text_en', 'url_en'),
        }
        for lang, (text_key, url_key, text_field, url_field) in mapping.items():
            SiteSetting.objects.update_or_create(
                key=text_key, lang=lang,
                defaults={'value': request.POST.get(text_field, '')})
            SiteSetting.objects.update_or_create(
                key=url_key, lang=lang,
                defaults={'value': request.POST.get(url_field, '')})
        return JsonResponse({"status": 'success'}, safe=False)

# 光譜（有對到）固定顯示順序：對到來源階層 → 較來源退階（依 category_key）
_SPECTRUM_ORDER = ["atrank", "higher"]

# 舊版 snapshot 沒有 category_key：依顯示名稱對回 key（含已改名的舊名稱）
_LABEL_TO_KEY = {
    "對到（來源階層）": "atrank",
    "僅對到上階（較來源退階）": "higher",
    "疑似錯字／格式": "fuzzy",
    "多個候選無法判斷": "multiple",
    "缺上階層資訊": "multiple",          # 舊名稱
    "非正規學名（sp./cf. 等）": "nonstandard",
    "無學名（資料缺漏）": "noname",
    "暫定名（GTDB 等資料庫編號）": "placeholder",
    "疑應可對到（比對保守否決）": "vetoed",
    "TaiCOL 尚未收錄": "none",
}


def _cat_key(r):
    return r.get('category_key') or _LABEL_TO_KEY.get(r.get('category'), r.get('category'))


def _rates(rows):
    total = sum((r['records'] or 0) for r in rows) or 1
    matched = sum((r['records'] or 0) for r in rows if r['axis'] == 'matched')
    atrank = sum((r['records'] or 0) for r in rows if _cat_key(r) == 'atrank')
    return total, matched, atrank


def _allowed_groups(user):
    """system admin 可看全部（回 None）；一般夥伴只能看自己單位的 group。"""
    if user.is_anonymous:
        return set()
    if User.objects.filter(id=user.id, is_system_admin=True).exists():
        return None
    if getattr(user, 'partner', None):
        return {user.partner.group}
    return set()
 
 
def _partner_units(p):
    """一個 Partner 底下的資料庫清單（依 Partner.info），unit = {group}_{info_id}。
    名稱用 info 的 dbname 轉成 v2 sourceDatabase，與其他統計圖的來源資料庫下拉一致。"""
    infos = p.info or []
    if not infos:
        return [{'unit': f'{p.group}_0', 'name': getattr(p, 'title', None) or p.group}]
    return [{'unit': f'{p.group}_{i.get("id")}',
             'name': to_source_database(i.get('dbname')) or i.get('subtitle') or p.title or p.group}
            for i in infos]


def match_units(user, scope='system'):
    """比對狀況面板的資料庫下拉清單。
    scope='partner'（夥伴後台）：只回使用者所屬單位的資料庫，系統管理員在夥伴後台也只看自己單位。
    scope='system'（系統管理員後台）：系統管理員回全部資料庫。"""
    if user.is_anonymous:
        return []
    if scope == 'system' and User.objects.filter(id=user.id, is_system_admin=True).exists():
        units = [u for p in Partner.objects.all() for u in _partner_units(p)]
        return sorted(units, key=lambda u: u['name'])
    if getattr(user, 'partner', None):
        return _partner_units(user.partner)
    return []


def get_match_stat(request):
    """回傳單一資料庫某月的比對狀況（JSON），供儀表板前端繪製。
    unit = {group}_{info_id}（同一 group 可能有多個資料庫）。"""
    unit = request.GET.get('unit') or ''
    m = re.fullmatch(r'(.+)_(\d+)', unit)
    if not m:
        return JsonResponse({'error': 'unit required'}, status=400)
    group, info_id = m.group(1), int(m.group(2))

    allowed = _allowed_groups(request.user)
    if allowed is not None and group not in allowed:
        return JsonResponse({'error': 'forbidden'}, status=403)

    # 該單位所有月份的資料一次取回（每月只有十列左右），趨勢圖與前次比較共用
    all_rows = list(MatchStat.objects.filter(group=group, info_id=info_id)
                    .values('year_month', 'axis', 'category_key', 'category',
                            'responsibility', 'records', 'unique_names', 'rights_holder'))
    by_month = {}
    for r in all_rows:
        by_month.setdefault(r['year_month'], []).append(r)
    months = sorted(by_month, reverse=True)       # 只列有資料的月份，最新在前
    year_month = request.GET.get('year_month') or (months[0] if months else '')

    rows = by_month.get(year_month, [])
    if not rows:
        return JsonResponse({'unit': unit, 'group': group, 'year_month': year_month,
                             'available_months': months, 'empty': True})

    reports = {m.year_month: m for m in MatchReport.objects.filter(group=group, info_id=info_id)}
    report = reports.get(year_month)
    logic_changed = bool(report and report.logic_changed)

    total, matched, atrank = _rates(rows)

    def pct(n, t=total):
        return round(n / t * 100, 1)

    # 前次：優先用 meta.json 記錄的前次月份，否則取資料中上一個月份
    older = [m for m in months if m < year_month]
    prev_ym = (report.prev_year_month if report and report.prev_year_month in by_month
               else (older[0] if older else None))
    prev_rows = by_month.get(prev_ym, [])
    comparable = bool(prev_rows) and not logic_changed
    prev_by_key = {_cat_key(r): r for r in prev_rows}
    delta = None
    if comparable:
        pt, _, pa = _rates(prev_rows)
        delta = round(pct(atrank) - pct(pa, pt), 1)

    matched_rows = sorted((r for r in rows if r['axis'] == 'matched'),
                          key=lambda r: _SPECTRUM_ORDER.index(_cat_key(r))
                          if _cat_key(r) in _SPECTRUM_ORDER else 99)
    spectrum = [{'key': _cat_key(r), 'label': r['category'], 'records': r['records'],
                 'pct': pct(r['records'] or 0)} for r in matched_rows]

    reasons = []
    for r in rows:
        if r['axis'] != 'unmatched':
            continue
        k = _cat_key(r)
        p = prev_by_key.get(k) if comparable else None
        reasons.append({'key': k, 'label': r['category'], 'records': r['records'],
                        'unique_names': r['unique_names'],
                        'responsibility': r['responsibility'],
                        # 無前次或比對邏輯變更時為 None（前端不顯示差異）
                        'prev_records': (p['records'] or 0) if p else (0 if comparable else None)})
    reasons.sort(key=lambda x: -(x['records'] or 0))

    # 趨勢：由舊到新，比對邏輯變更的月份加標註
    trend = []
    for m in sorted(by_month):
        t, _, a = _rates(by_month[m])
        rep = reports.get(m)
        trend.append({'year_month': m, 'atrank_rate': pct(a, t),
                      'logic_changed': bool(rep and rep.logic_changed)})

    rights_holder = next((r['rights_holder'] for r in rows if r['rights_holder']), group)

    media = MEDIA_URL.rstrip('/')
    base = f"{media}/match_report/{year_month}/{unit}"
    disk = Path(MEDIA_ROOT) / 'match_report' / year_month / unit
    downloads = {
        'partner': f"{base}/unmatched_partner.csv",
        'taicol': f"{base}/for_taicol.csv",
        'email': f"{base}/email.png",
    }
    # 比較檔僅在有前次時產出，存在才給連結
    for k, fn in (('noname', 'noname_records.zip'),
                  ('compare_category', 'compare_category.csv'),
                  ('compare_names', 'compare_names.csv')):
        if (disk / fn).exists():
            downloads[k] = f"{base}/{fn}"

    return JsonResponse({
        'unit': unit, 'group': group, 'rights_holder': rights_holder, 'year_month': year_month,
        'available_months': months,
        'total': total, 'matched': matched,
        'overall_rate': pct(matched), 'atrank_rate': pct(atrank),
        'prev_year_month': prev_ym, 'logic_changed': logic_changed,
        'atrank_delta': delta,
        'compare': report.compare if (report and not logic_changed) else None,
        'trend': trend,
        'spectrum': spectrum, 'reasons': reasons,
        'downloads': downloads,
    })


# ---------------- 限制型 API key 管理 ----------------
APIKEY_PAGE_SIZE = 10
APIKEY_VALID_DAYS = 365  # 與 scripts/system/sensitive_request_review.py 一致


def _mask_key(key):
    if not key:
        return ''
    return f'{key[:4]}{"*" * 8}{key[-4:]}' if len(key) > 8 else '*' * len(key)


def system_apikey(request):
    # 權限不足由模板處理
    partners = []
    if request.user.is_authenticated and request.user.is_system_admin:
        partners = Partner.objects.order_by('id').values('id', 'title')
    return render(request, 'manager/system/apikey.html', {'partners': partners})


@system_admin_post_required
def get_apikey_list(request):
    page = to_int(request.POST.get('page'), 1) or 1
    qs = APIkey.objects.select_related('user', 'partner').order_by('-id')
    total_page = math.ceil(qs.count() / APIKEY_PAGE_SIZE)
    page = min(max(page, 1), max(total_page, 1))
    offset = (page - 1) * APIKEY_PAGE_SIZE

    status_map = dict(APIkey._meta.get_field('status').choices)
    page_keys = list(qs[offset:offset + APIKEY_PAGE_SIZE])
    # 已有啟用中 key 的使用者，其過期 / 停用的紀錄不顯示更新按鈕
    active_users = set(APIkey.objects.filter(status='pass', user_id__in=[k.user_id for k in page_keys if k.user_id])
                       .values_list('user_id', flat=True))
    data = []
    for k in page_keys:
        created = k.created + timedelta(hours=8)
        expired = created + timedelta(days=APIKEY_VALID_DAYS)
        data.append({
            'id': k.id,
            'key': _mask_key(k.key),
            'applicant': k.applicant,
            'user': f'{k.user.name} ({k.user.email})' if k.user else '',
            'partner': k.partner.title if k.partner else '',
            'created': created.strftime('%Y-%m-%d %H:%M:%S'),
            'expired': expired.strftime('%Y-%m-%d'),
            'status': k.status,
            'status_display': status_map.get(k.status, k.status),
            'can_renew': k.status in ('expired', 'disabled') and bool(k.user_id) and k.user_id not in active_users,
        })

    return JsonResponse({
        'data': data,
        'total_page': total_page,
        'current_page': page,
        'page_list': get_page_list(page, total_page) if total_page else [],
    })


@system_admin_post_required
def get_apikey_user(request):
    # 新增前確認申請者為資料庫使用者
    email = (request.POST.get('email') or '').strip()
    u = User.objects.filter(email__iexact=email).select_related('partner').first() if email else None
    if not u:
        return JsonResponse({'status': 'fail', 'message': '查無此使用者'})
    return JsonResponse({'status': 'success', 'user': {
        'id': u.id,
        'name': u.name,
        'email': u.email,
        'register_method': u.register_method,
        'partner_id': u.partner_id,
    }})


@system_admin_post_required
def create_apikey(request):
    user = User.objects.filter(id=to_int(request.POST.get('user_id'))).first()
    if not user:
        return JsonResponse({'status': 'fail', 'message': '查無此使用者'})

    applicant = (request.POST.get('applicant') or '').strip()[:100]
    if not applicant:
        return JsonResponse({'status': 'fail', 'message': '請填寫申請者姓名'})

    partner = None
    if partner_id := to_int(request.POST.get('partner_id')):
        partner = Partner.objects.filter(id=partner_id).first()

    key = secrets.token_urlsafe(32)
    while APIkey.objects.filter(key=key).exists():
        key = secrets.token_urlsafe(32)

    k = APIkey.objects.create(key=key, status='pass', user=user, partner=partner, applicant=applicant)
    # 完整 key 只在建立時回傳一次
    return JsonResponse({'status': 'success', 'id': k.id, 'key': key})


@system_admin_post_required
def reveal_apikey(request):
    k = APIkey.objects.filter(id=to_int(request.POST.get('id'))).first()
    if not k:
        return JsonResponse({'status': 'fail', 'message': '查無此 API key'})
    return JsonResponse({'status': 'success', 'key': k.key})


@system_admin_post_required
def disable_apikey(request):
    k = APIkey.objects.filter(id=to_int(request.POST.get('id'))).first()
    if not k:
        return JsonResponse({'status': 'fail', 'message': '查無此 API key'})
    if k.status != 'pass':
        return JsonResponse({'status': 'fail', 'message': '此 API key 非啟用狀態'})
    k.status = 'disabled'
    k.save(update_fields=['status'])
    return JsonResponse({'status': 'success'})


@system_admin_post_required
def renew_apikey(request):
    # 過期 / 停用的 key 重新產生：新增一筆新紀錄（沿用使用者、單位、申請者姓名），舊紀錄保留
    old = APIkey.objects.filter(id=to_int(request.POST.get('id'))).first()
    if not old:
        return JsonResponse({'status': 'fail', 'message': '查無此 API key'})
    if old.status not in ('expired', 'disabled'):
        return JsonResponse({'status': 'fail', 'message': '僅過期或停用的 API key 可以更新'})
    if not old.user:
        return JsonResponse({'status': 'fail', 'message': '此 API key 未綁定使用者，請改用新增'})
    if APIkey.objects.filter(user=old.user, status='pass').exists():
        return JsonResponse({'status': 'fail', 'message': '此使用者已有啟用中的 API key'})

    key = secrets.token_urlsafe(32)
    while APIkey.objects.filter(key=key).exists():
        key = secrets.token_urlsafe(32)

    k = APIkey.objects.create(key=key, status='pass', user=old.user, partner=old.partner, applicant=old.applicant)
    return JsonResponse({'status': 'success', 'id': k.id, 'key': key})
