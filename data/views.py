import html
import logging
import io
import shapely
import re
import json
import math
import requests
import pandas as pd
import numpy as np
import geopandas as gpd
import os
import threading
from conf.background import run_light, run_heavy

logger = logging.getLogger(__name__)
import time
from concurrent.futures import ThreadPoolExecutor
from urllib import parse
from datetime import datetime, timedelta
from bson.objectid import ObjectId
from conf.settings import  MEDIA_ROOT, SOLR_PREFIX, SOLR_TIMEOUT, RECORDS_URL, TW_GRID_URL
from conf.utils import scheme
from conf.decorators import login_post_required, system_admin_post_required
from conf.uploads import PROPOSAL_EXTENSIONS, upload_error
from data.utils import *
from data.fields import SPECIES_DOWNLOAD_COLUMNS, SPECIES_DOWNLOAD_BOOL_COLUMNS, TAXA_TO_RECORD, to_v2_field
from data.common_search import (
    TBN_COMMON_SEARCH_URL, parse_common_query, common_to_tbia, tbia_to_common, build_common_url,
)
from django.contrib import messages
from django.urls import reverse
from manager.permissions import can_review_response
from manager.utils import check_due
from django.shortcuts import render, redirect
from django.db.models import Q, Max
from django.db import connection
from django.http import JsonResponse, HttpResponse, QueryDict
from django.utils import timezone
from django.utils.translation import get_language, gettext
from django.core.files.storage import FileSystemStorage
from pages.templatetags.tags import highlight, process_text_variants, extract_text_summary
from manager.models import SearchQuery, User, SensitiveDataRequest, SensitiveDataResponse, Partner, UserDownloadStat
from pages.models import Notification, Qa
from data.models import Municipality
from pages.models import Resource, News
from manager.views import send_notification


def get_geojson(request,id):
    if SearchQuery.objects.filter(id=id).exists():
        sq = SearchQuery.objects.get(id=id)
        search_dict = parse_query_string(sq.query)
        map_json = search_dict.get('geojson')
        response = HttpResponse(map_json, content_type='application/json')
        response['Content-Disposition'] = 'attachment; filename="geojson.json"'
        return response


# 全站搜尋資料分布圖
def get_taxon_dist_init(request):
    taxon_id = request.POST.get('taxonID')
    query_list = [f'taxonID:{solr_quote(taxon_id)}','-organismQuantity:0']


    map_query = {"query": "*:*",
            "offset": 0,
            "limit": 0,
            "filter": query_list}
    
    user_id = request.user.id if request.user.id else 0
    
    map_geojson = get_map_response(map_query=map_query, grid_list=[10, 100], get_raw_map=if_raw_map(user_id))

    return HttpResponse(json.dumps(map_geojson, default=str), content_type='application/json')


# 全站搜尋資料分布圖
def get_taxon_dist(request):

    taxon_id = request.POST.get('taxonID')
    grid = to_int(request.POST.get('grid'), 0)

    user_id = request.user.id if request.user.id else 0
    
    get_raw_map = if_raw_map(user_id)


    user_id = request.user.id if request.user.id else 0
    get_raw_map =  if_raw_map(user_id)

    map_bound = check_map_bound(request.POST.get('map_bound'))
    
    if get_raw_map:
        query_list = [f"{{!cache=false}}location_rpt:{map_bound} OR raw_location_rpt:{map_bound}"]
        query_list += [ f'taxonID:{solr_quote(taxon_id)}','-organismQuantity:0'] 
    else:
        query_list = [f"{{!cache=false}}location_rpt:{map_bound}"]
        query_list += [ f'taxonID:{solr_quote(taxon_id)}','-organismQuantity:0'] 

    map_query = {"query": "*:*",
            "offset": 0,
            "limit": 0,
            "filter": query_list}
    
    map_geojson = get_map_response(map_query=map_query, grid_list=[grid], get_raw_map=get_raw_map)
    map_geojson = map_geojson[f'grid_{grid}']
    
    return HttpResponse(json.dumps(map_geojson, default=str), content_type='application/json')


def sensitive_agreement(request):
    return render(request, 'pages/agreement.html')


def send_sensitive_request(request):
    if request.method == 'GET':
        # 整理搜尋條件
        search_dict = {}
        for k in request.GET.keys():
            if k != 'lang':
                if tmp_list := request.GET.getlist(k):
                    if len(tmp_list) > 1:
                        search_dict[k] = tmp_list
                    else:
                        search_dict[k] = request.GET.get(k)
        query = create_query_display(search_dict)
        return render(request, 'pages/application.html', {'query': query})


@login_post_required
def submit_sensitive_request(request):
    if request.method == 'POST':
        req_dict = dict(request.POST)


        file_name = ''
        if file := request.FILES.get('research_proposal'):
            if error := upload_error(file, PROPOSAL_EXTENSIONS):
                return JsonResponse({'status': 'fail', 'message': error}, status=400)
            fs = FileSystemStorage()
            file_name = fs.save('research_proposal/' + fs.get_valid_name(file.name), file)  # 去除 # & 等會讓連結失效的字元

        for nq in (QUERY_REPLAY_EXCLUDE_KEYS | SENSITIVE_FORM_FIELDS):
            req_dict.pop(nq, None)

        query_string = canonical_query_string(req_dict)  # 3.4：只存 v2 標準形式的查詢條件
        user_id = request.user.id
        query_id = str(ObjectId())

        current_personal_id = SearchQuery.objects.filter(user_id=user_id,type='sensitive').aggregate(Max('personal_id'))
        current_personal_id = current_personal_id.get('personal_id__max') + 1 if current_personal_id.get('personal_id__max') else 1
        
        sq = SearchQuery.objects.create(
            user = User.objects.filter(id=user_id).first(),
            query = query_string,
            status = 'pending', # 如果單位都同意,檔案也製作好,這邊才會變成pass
            type = 'sensitive',
            query_id = query_id,
            personal_id = current_personal_id
        )

        # SensitiveDataRequest
        SensitiveDataRequest.objects.create(
            applicant = request.POST.get('applicant'),
            phone = request.POST.get('phone'),
            address = request.POST.get('address'),
            affiliation = request.POST.get('affiliation'),
            job_title = request.POST.get('job_title'),
            project_name = request.POST.get('project_name'),
            project_affiliation = request.POST.get('project_affiliation'),
            principal_investigator = request.POST.get('principal_investigator'),
            is_agreed_report = request.POST.get('is_agreed_report'),
            type = request.POST.get('type'),
            users = json.loads(request.POST.get('users')),
            abstract = request.POST.get('abstract'),
            research_proposal = file_name,
            query_id = query_id
        )

        # 以下改成背景處理
        run_heavy(background_submit_sensitive_request, request.POST.get('type'), req_dict, query_id)
        
        return JsonResponse({"status": 'success'}, safe=False)


@login_post_required
def submit_sensitive_response(request):
    sdr = SensitiveDataResponse.objects.filter(id=to_int(request.POST.get('sdr_id'))).first()
    if not sdr or not can_review_response(request.user, sdr):
        return JsonResponse({'status': 'fail', 'message': 'Permission denied'}, status=403)
    if request.POST.get('status') not in ('pass', 'fail'):
        return JsonResponse({'status': 'fail', 'message': 'Invalid parameters'}, status=400)
    sdr.status = request.POST.get('status')
    sdr.reviewer_name = request.POST.get('reviewer_name')
    sdr.comment = request.POST.get('comment')
    sdr.modified = timezone.now()  # 審核時間：check_stuck_tasks 用來計算「審核完成後多久仍未產出」
    sdr.save()
    query_id = sdr.query_id  # 以審核單的申請為準，不使用前端傳入的 query_id

    # 確認是不是最後一個單位審核, 如果是的話產生下載檔案
    # 若是機關委託計畫，排除已轉移給各單位審核的
    if not SensitiveDataResponse.objects.filter(query_id=query_id,status='pending').exclude(is_transferred=True).exists():
        run_heavy(generate_sensitive_csv, query_id, scheme, request.get_host(), query_id=query_id)

    return JsonResponse({"status": 'success'}, safe=False)


@system_admin_post_required
def transfer_sensitive_response(request):
    # 原本的SensitiveDataResponse 改成is_transferred
    if request.method == 'POST':
        query_id = request.POST.get('query_id')
        if SensitiveDataResponse.objects.filter(query_id=query_id, partner_id=None, is_transferred=False).exists() and SearchQuery.objects.filter(query_id=query_id).exists():
            sdr = SensitiveDataResponse.objects.get(query_id=query_id, partner_id=None, is_transferred=False)
            sdr.is_transferred = True
            sdr.save()
            
            # 機關計畫送交給夥伴單位審核
            sq = SearchQuery.objects.get(query_id=query_id)
            req_dict = parse_query_string(sq.query)

            query_list = create_search_query(req_dict=req_dict, get_raw_map=True)

            query = { "query": "rawDecimalLatitude:*", # 要只轉交給有敏感資料的單位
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

            now = datetime.now() + timedelta(hours=8)
        
            for p in Partner.objects.filter(group__in=groups):
                new_sdr = SensitiveDataResponse.objects.create(
                    partner_id = p.id,
                    status = 'pending',
                    query_id = query_id,
                    due = check_due(now.date(),14) 
                )       
                # 寄送通知給系統管理員 & 單位管理員
                usrs = User.objects.filter(Q(is_system_admin=True)|Q(is_partner_admin=True, partner_id=p.id)) # 個人研究計畫
                for u in usrs:
                    nn = Notification.objects.create(
                        type = 3,
                        content = new_sdr.id,
                        user = u
                    )
                    content = nn.get_type_display().replace('0000', str(nn.content))
                    send_notification([u.id],content,'單次使用敏感資料申請通知')

    return JsonResponse({"status": 'success'}, safe=False)



@system_admin_post_required
def partial_transfer_sensitive_response(request):
    if request.method == 'POST':
        query_id = request.POST.get('query_id')
        partner_id = request.POST.get('partner_id')

        now = datetime.now() + timedelta(hours=8)
        
        new_sdr = SensitiveDataResponse.objects.create(
            partner_id = partner_id,
            status = 'pending',
            query_id = query_id,
            is_partial_transferred = True,
            due = check_due(now.date(),14) 
        )

        # 原本秘書處的response要註記有partial transferred
        # 如果已經全部轉交給單位 這邊也要把is_transferred修改

        if SensitiveDataResponse.objects.filter(query_id=query_id, partner_id=None).exists() and SearchQuery.objects.filter(query_id=query_id).exists():
            sdr = SensitiveDataResponse.objects.get(query_id=query_id, partner_id=None)
            sdr.is_partial_transferred = True

            if request.POST.get('is_last_one') == 'true':
                sdr.is_transferred = True

                # 全部相關的都改掉
                SensitiveDataResponse.objects.filter(query_id=query_id).update(is_transferred=True)
            
            sdr.save()
        
        # 寄送通知給 單位管理員
        usrs = User.objects.filter(Q(is_partner_admin=True, partner_id=partner_id))
        for u in usrs:
            nn = Notification.objects.create(
                type = 3,
                content = new_sdr.id,
                user = u
            )
            content = nn.get_type_display().replace('0000', str(nn.content))
            send_notification([u.id],content,'單次使用敏感資料申請通知')

    return JsonResponse({"status": 'success'}, safe=False)


# 延遲寄送說明（補產延遲的申請時使用，見 manage.py regenerate_sensitive）
DELAY_NOTICE = '因本系統先前發生異常，您的申請檔案未能及時產出，現已補產完成並寄出此通知，造成不便，敬請見諒。<br><br>'
DELAY_NOTICE_EN = ('Due to an earlier issue with our website, the file for your application could not be generated in time. '
                   'It has now been generated, and we apologize for the delay.<br><br>')

SENSITIVE_STATUS_EN = {
    'pending': 'Pending',
    'pass': 'Approved',
    'fail': 'Not Approved',
}


def build_download_links_html(scheme, host, category, download_id, anchor, extra_notes_zh=(), extra_notes_en=()):
    """組合中英文下載通知信件的下載連結、欄位說明與注意事項區塊"""
    url = f"{scheme}://{host}/media/download/{category}/{download_id}.zip"
    notes_zh = ['*下載檔案連結將保留三個月', *extra_notes_zh]
    notes_en = ['*The download link will be valid for three months.', *extra_notes_en]

    zh = (
        f"<br><br>檔案下載連結：{url}"
        f"<br>下載檔案欄位說明：{scheme}://{host}/data-fields#{anchor}"
        f"<br><br>{'<br>'.join(notes_zh)}"
    )
    en = (
        f"<br><br>Download Link: {url}"
        f"<br>Field Description for the Downloaded File: {scheme}://{host}/en-us/data-fields#{anchor}"
        f"<br><br>{'<br>'.join(notes_en)}"
    )
    return zh, en


def generate_sensitive_csv(query_id, scheme, host, delay_notice=False):
    
    # 只處理 pending（或管理員重新送出的 fail）：避免重新派送或多位審核者同時完成時重複產檔、重複寄信
    if SearchQuery.objects.filter(query_id=query_id, status__in=['pending', 'fail']).exists():
        sq = SearchQuery.objects.get(query_id=query_id)
        if sq.status == 'fail':
            SearchQuery.objects.filter(id=sq.id).update(status='pending', modified=timezone.now())
        req_dict = parse_query_string(sq.query)

        download_id = f"tbia_{query_id}"
        process = None
        file_done = False
        fail_groups = []

        # 這邊就會包含partial_transferred的資料
        if SensitiveDataResponse.objects.filter(query_id=query_id,status='pass').exclude(is_transferred=True,partner_id__isnull=True).exists():
            # 篩選出沒有通過的單位
            fs = list(SensitiveDataResponse.objects.filter(query_id=query_id,status='fail').values_list('partner_id'))
            if fs:
                fs = [p[0] for p in fs]
                fail_groups = list(Partner.objects.filter(id__in=fs).values_list('group'))
                fail_groups = [g[0] for g in fail_groups]

            query_list = create_search_query(req_dict=req_dict, get_raw_map=True)
            query_list_b = create_search_query(req_dict=req_dict, get_raw_map=False)

            # 排除掉不同意的單位
            if fail_groups:
                fail_groups = [ f'group:{g}' for g in fail_groups ]
                fail_groups_str = ' OR '.join( fail_groups )
                
                query_list1 = query_list + [ '-(' + fail_groups_str + ')' ]
                query_list2 = query_list_b + [ '(' + fail_groups_str + ')' ]
                
                # 準備兩組查詢參數
                query1 = {
                    "query": "*:*",
                    "offset": 0,
                    "limit": 2140000000,
                    "filter": query_list1,
                    "fields": download_fl_with_sensitive
                }

                query2 = {
                    "query": "*:*",
                    "offset": 0,
                    "limit": 2140000000,
                    "filter": query_list2,  
                    "fields": download_fl  # 不同意的單位不取 raw 欄位，不會併入原始值
                }

                csv_folder = os.path.join(MEDIA_ROOT, 'download')
                csv_folder = os.path.join(csv_folder, 'sensitive')
                csv_file_path = os.path.join(csv_folder, f'{download_id}.csv')
                zip_file_path = os.path.join(csv_folder, f'{download_id}.zip')

                # 執行兩個查詢並合併結果（第二組去掉表頭）
                csv_queries = [query1, query2]
            else:
                # 沒有不同意的單位，直接用原本的單一查詢
                query = {
                    "query": "*:*",
                    "offset": 0,
                    "limit": 2140000000,
                    "filter": query_list,
                    "fields": download_fl_with_sensitive
                }
                
                if not query_list:
                    query.pop('filter')

                csv_folder = os.path.join(MEDIA_ROOT, 'download')
                csv_folder = os.path.join(csv_folder, 'sensitive')
                csv_file_path = os.path.join(csv_folder, f'{download_id}.csv')
                zip_file_path = os.path.join(csv_folder, f'{download_id}.zip')
                csv_queries = [query]

            # 有單位通過：檔案併入原始值（無 raw* 欄位），同時寫出公開版供永久保存使用（同一次查詢，無時間差）
            file_done = solr_csv_to_zip(csv_queries, csv_file_path, zip_file_path, out_cols=download_cols,
                                        public_zip_path=public_zip_path_for('sensitive', download_id))
            if not file_done:
                raise RuntimeError(f'Solr 匯出失敗：{zip_file_path}')  # 交給 on_task_failed 標記失敗並通知
            sq.status = 'pass'
            
        else:
            # 沒有帳號通過 - 全部給模糊化後的資料
            query_list = create_search_query(req_dict=req_dict, get_raw_map=False)
            
            query = {
                "query": "*:*",
                "offset": 0,
                "limit": 2140000000,
                "filter": query_list,
                "fields": download_fl
            }
            
            if not query_list:
                query.pop('filter')

            csv_folder = os.path.join(MEDIA_ROOT, 'download')
            csv_folder = os.path.join(csv_folder, 'sensitive')
            csv_file_path = os.path.join(csv_folder, f'{download_id}.csv')
            zip_file_path = os.path.join(csv_folder, f'{download_id}.zip')

            file_done = solr_csv_to_zip([query], csv_file_path, zip_file_path, out_cols=download_cols)
            if not file_done:
                raise RuntimeError(f'Solr 匯出失敗：{zip_file_path}')  # 交給 on_task_failed 標記失敗並通知
            sq.status = 'pass'

        # 儲存到下載統計
        stat_rightsHolder = create_search_stat(query_list=query_list)
        sq.stat = stat_rightsHolder

        # 敏感資料統計
        sensitive_stat_rightsHolder = create_sensitive_partner_stat(query_list=query_list)
        sq.sensitive_stat = sensitive_stat_rightsHolder

        sq.modified = timezone.now()
        sq.save()

        # 資料集統計
        create_dataset_stat(query_list=query_list)

        if file_done:
            nn = Notification.objects.create(
                type = 4,
                content = sq.personal_id,
                user_id = sq.user_id
            )
            content = nn.get_type_display().replace('0000', str(nn.content))
            content_en = f'The review of one-time sensitive data #{str(nn.content)} is finished. The review comments are as follows:<br><br>'

            # 審核意見
            comment = []
            comment_en = [] # 英文版

            for sdr in SensitiveDataResponse.objects.filter(query_id=query_id).exclude(is_transferred=True, partner_id__isnull=True):
                if sdr.partner:
                    partner_name = sdr.partner.select_title 
                    partner_name_en = sdr.partner.select_title_en
                else:
                    partner_name = 'TBIA 臺灣生物多樣性資訊聯盟'
                    partner_name_en = 'Taiwan Biodiversity Information Alliance'
                status_en = SENSITIVE_STATUS_EN.get(sdr.status, sdr.status.capitalize())
                reviewer = sdr.reviewer_name or '-'
                review_comment = sdr.comment or '-'

                comment.append(
                    f"<b>審核單位：</b>{partner_name}<br>"
                    f"<b>審核者姓名：</b>{reviewer}<br>"
                    f"<b>審核意見：</b>{review_comment}<br>"
                    f"<b>審核結果：</b>{sdr.get_status_display()}"
                )
                comment_en.append(
                    f"<b>Reviewing Agency:</b> {partner_name_en}<br>"
                    f"<b>Reviewer:</b> {reviewer}<br>"
                    f"<b>Review Comments:</b> {review_comment}<br>"
                    f"<b>Review Outcome:</b> {status_en}"
                )

            comment = '<hr>'.join(comment) if comment else ''
            comment_en = '<hr>'.join(comment_en) if comment_en else ''
            content = content.replace('請至後台查看', '審核意見如下：<br><br>')
            content += comment
            content_en += comment_en
            if delay_notice:
                content = DELAY_NOTICE + content
                content_en = DELAY_NOTICE_EN + content_en
            if sq.status == 'pass':
                links_zh, links_en = build_download_links_html(
                    scheme, host, 'sensitive', download_id, 'occurrence-area',
                    extra_notes_zh=('*下載前需先登入申請時使用的帳號', '*針對審核結果為「不通過」或「部分通過」之申請，系統仍將提供該部分資料之模糊化後版本',),
                    extra_notes_en=("*Please log in with the account used for the application before downloading.", "*For applications with a review result of 'Not Approved' or 'Partially Approved', the system will still provide a fuzzed version of the data.",)
                )
                content += links_zh
                content_en += links_en

            content_en = '<br><hr><br>' + content_en
            send_notification([sq.user_id], content, '單次使用敏感資料申請結果通知 Your application of non-blurred sensitive data for one-time use is completed',
                              content_en=content_en)


def save_geojson(request):
    if request.method == 'POST':
        geojson = request.POST.get('geojson_text') or ''
        # 用 BytesIO 包起來，避免字串被 geopandas 當成檔案路徑或 URL 讀取
        geojson = gpd.read_file(io.BytesIO(geojson.encode('utf-8')), driver='GeoJSON')
        geojson = geojson.to_json()

        oid = str(ObjectId())
        with open(f'/tbia-volumes/media/geojson/{oid}.json', 'w') as f:
            json.dump(json.loads(geojson), f)

        return JsonResponse({"geojson_id": oid, "geojson": geojson}, safe=False)


def return_geojson_query(request):
    if request.method == 'POST':
        geojson = request.POST.get('geojson_text') or ''
        # 用 BytesIO 包起來，避免字串被 geopandas 當成檔案路徑或 URL 讀取
        geojson = gpd.read_file(io.BytesIO(geojson.encode('utf-8')), driver='GeoJSON')
        geojson = shapely.force_2d(geojson) # remove z coordinates

        g_list = []
        if len(geojson):
            g_list = geojson.geometry.values[0]

        return JsonResponse({"polygon": [str(g_list)]}, safe=False)


def send_download_request(request):
    if request.method == 'POST':
        if not request.user.is_authenticated:
            return JsonResponse({"status": 'fail'}, safe=False)
        if request.POST.get('from_full'):
            func, sq_type = generate_download_csv_full, 'record'
        elif request.POST.get('taxon'):
            func, sq_type = generate_species_csv, 'taxon'
        else:
            func, sq_type = generate_download_csv, 'record'
        # 先建立 pending 的 SearchQuery，使用者馬上就能在後台看到「處理中」；背景工作再依 query_id 產檔
        query_id = create_download_query(request.POST, request.user.id, sq_type)
        run_heavy(func, request.POST.urlencode(), request.user.id, scheme, request.get_host(), query_id, query_id=query_id)
        return JsonResponse({"status": 'success'}, safe=False)


def flatten_download_req(req_dict):
    """擷取 user_stat、排除重播用不到的 key、扁平化單元素列表。回傳 (req_dict, user_stat)。"""
    req_dict = dict(req_dict)
    user_stat = []
    for key in ['user_affiliation', 'user_role', 'user_purpose']:
        if key in req_dict:
            user_stat.append(req_dict[key][0])
    for key in QUERY_REPLAY_EXCLUDE_KEYS:
        req_dict.pop(key, None)
    req_dict = {k: (v[0] if len(v) == 1 else v) for k, v in req_dict.items()}
    return req_dict, user_stat


def create_download_query(req_dict, user_id, sq_type):
    req_dict, user_stat = flatten_download_req(req_dict)
    query_string = canonical_query_string(req_dict)  # 3.4：只存 v2 標準形式的查詢條件（分頁、表單欄位等不存）

    current_personal_id = SearchQuery.objects.filter(user_id=user_id,type=sq_type).aggregate(Max('personal_id'))
    current_personal_id = current_personal_id.get('personal_id__max') + 1 if current_personal_id.get('personal_id__max') else 1

    query_id = str(ObjectId())
    SearchQuery.objects.create(
        user = User.objects.filter(id=user_id).first(),
        query = query_string,
        status = 'pending',
        type = sq_type,
        query_id = query_id,
        personal_id = current_personal_id,
        user_stat = user_stat
    )
    return query_id


def get_pending_download_query(query_id):
    """取得待產檔的 SearchQuery：pending 或管理員重新送出的 fail（改回 pending）；已完成或已過期則回傳 None 不再執行。"""
    sq = SearchQuery.objects.filter(query_id=query_id, status__in=['pending', 'fail']).first()
    if sq and sq.status == 'fail':
        sq.status = 'pending'
        sq.modified = timezone.now()
        sq.save()
    return sq


# 進階搜尋資料下載
def generate_download_csv(post_str, user_id, scheme, host, query_id):
    sq = get_pending_download_query(query_id)
    if not sq:
        return
    req_dict = QueryDict(post_str)
    download_id = f"tbia_{query_id}"

    if User.objects.filter(id=user_id).filter(Q(is_partner_account=True,partner__is_collaboration=False)|Q(is_partner_admin=True,partner__is_collaboration=False)|Q(is_system_admin=True)).exists():
        fl_cols, public_zip = download_fl_with_sensitive, public_zip_path_for('record', download_id)
    else:
        fl_cols, public_zip = download_fl, None

    get_raw_map = if_raw_map(user_id)

    query_list = create_search_query(req_dict=req_dict, get_raw_map=get_raw_map)

    query = { "query": "*:*",
            "offset": 0,
            "limit": 2140000000,
            "filter": query_list,
            "fields": fl_cols
            }

    if not query_list:
        query.pop('filter')
    
    csv_folder = os.path.join(MEDIA_ROOT, 'download')
    csv_folder = os.path.join(csv_folder, 'record')
    csv_file_path = os.path.join(csv_folder, f'{download_id}.csv')
    zip_file_path = os.path.join(csv_folder, f'{download_id}.zip')

    # 等待檔案完成；失敗就丟出例外，交給 on_task_failed 標記 fail 並通知使用者與管理員
    if not solr_csv_to_zip([query], csv_file_path, zip_file_path, out_cols=download_cols, public_zip_path=public_zip):
        raise RuntimeError(f'Solr 匯出失敗：{zip_file_path}')

    # 儲存到下載統計

    stat_rightsHolder = create_search_stat(query_list=query_list)
    # 如果是正式會員的話 記錄是否有下載敏感資料
    sensitive_stat_rightsHolder = []
    if User.objects.filter(id=user_id).filter(Q(is_partner_account=True,partner__is_collaboration=False)|Q(is_partner_admin=True,partner__is_collaboration=False)|Q(is_system_admin=True)).exists():
        sensitive_stat_rightsHolder = create_sensitive_partner_stat(query_list=query_list)

    sq.stat = stat_rightsHolder
    sq.sensitive_stat = sensitive_stat_rightsHolder
    sq.status = 'pass'
    sq.modified = timezone.now()
    sq.save()

    # 資料集統計
    create_dataset_stat(query_list=query_list)

    # 寄送通知
    nn = Notification.objects.create(
        type = 1,
        content = sq.personal_id,
        user_id = user_id
    )
    content = nn.get_type_display().replace('0000', str(nn.content)).replace("請至後台查看", "")
    content_en = f'The download of records #{str(nn.content)} is ready.'
    links_zh, links_en = build_download_links_html(scheme, host, 'record', download_id, 'occurrence-area')
    content += links_zh
    content_en = '<br><hr><br>' + content_en + links_en
    # 欄位說明
    send_notification([user_id], content, '下載資料已完成通知 Your TBIA records download is ready', content_en=content_en)


# 進階搜尋名錄下載
def generate_species_csv(post_str, user_id, scheme, host, query_id):
    sq = get_pending_download_query(query_id)
    if not sq:
        return
    req_dict = QueryDict(post_str)
    download_id = f"tbia_{query_id}"

    get_raw_map = if_raw_map(user_id)
    query_list = create_search_query(req_dict=req_dict, get_raw_map=get_raw_map)

    query_list += ['taxonID:*']

    query = { "query": "*:*",
            "offset": 0,
            "limit": 0,
            "filter": query_list,
            "sort":  "scientificName asc",
            "facet": {
                "scientificName": {
                    "type": "terms",
                    "field": "scientificName",
                    "limit": -1,
                    "facet": {
                        "taxonID": {
                        "type": "terms",
                        "field": "taxonID",
                        "limit": -1
                        }
                    }
                }
                }
            }

    df = pd.DataFrame(columns=['taxonID','scientificName'])

    response = requests.post(RECORDS_URL, data=json.dumps(query), headers={'content-type': "application/json" }, timeout=SOLR_TIMEOUT)
    if response.json()['facets']['count']:
        data = response.json()['facets']['scientificName']['buckets']
        for d in data:
            if d['taxonID']['buckets']:
                df = pd.concat([df, pd.DataFrame([{'taxonID':d['taxonID']['buckets'][0]['val'] ,'scientificName':d['val']}])], ignore_index=True)
        if len(df):
            subset_taxon = pd.DataFrame()
            subset_taxon_list = []
            taxon_ids = [f"id:{d}" for d in df.taxonID.unique()]
            for tt in range(0, len(taxon_ids), 20):
                taxa_query = {'query': " OR ".join(taxon_ids[tt:tt+20]), 'limit': 20}
                response = requests.post(f'{SOLR_PREFIX}taxa/select', data=json.dumps(taxa_query), headers={'content-type': "application/json" }, timeout=SOLR_TIMEOUT)
                if response.status_code == 200:
                    resp = response.json()
                    if data := resp['response']['docs']:
                        subset_taxon_list += data
            # 3.5 / 7.1：taxa core 舊名（D21）→ 名錄下載欄位，值以 API 為準（format_species_download）
            subset_taxon = pd.DataFrame(format_species_download(subset_taxon_list),
                                        columns=['taxonID'] + [c for _, c in SPECIES_DOWNLOAD_COLUMNS])
            df = df.merge(subset_taxon, how='left')
    # 沒有資料時也輸出完整表頭
    df = df.reindex(columns=['taxonID', 'scientificName'] + [c for _, c in SPECIES_DOWNLOAD_COLUMNS])
    csv_folder = os.path.join(MEDIA_ROOT, 'download')
    csv_folder = os.path.join(csv_folder, 'taxon')
    zip_file_path = os.path.join(csv_folder, f'{download_id}.zip')
    compression_options = dict(method='zip', archive_name=f'{download_id}.csv')
    df.to_csv(zip_file_path, compression=compression_options, index=False)

    # 儲存到下載統計

    stat_rightsHolder = create_search_stat(query_list=query_list)
    sq.stat = stat_rightsHolder
    sq.status = 'pass'
    sq.modified = timezone.now()
    sq.save()

    # 資料集統計
    create_dataset_stat(query_list=query_list)

    # 寄送通知
    nn = Notification.objects.create(
        type = 0,
        content = sq.personal_id,
        user_id = user_id
    )

    content = nn.get_type_display().replace('0000', str(nn.content)).replace("請至後台查看", "")
    content_en = f'The download of checklist #{str(nn.content)} is ready.'
    links_zh, links_en = build_download_links_html(scheme, host, 'taxon', download_id, 'species-area')
    content += links_zh
    content_en = '<br><hr><br>' + content_en + links_en
    # 欄位說明
    send_notification([user_id], content, '下載名錄已完成通知 Your TBIA checklist download is ready', content_en=content_en)


# 全站搜尋資料下載
def generate_download_csv_full(post_str, user_id, scheme, host, query_id):
    sq = get_pending_download_query(query_id)
    if not sq:
        return
    req_dict, _ = flatten_download_req(QueryDict(post_str))

    download_id = f"tbia_{query_id}"

    if User.objects.filter(id=user_id).filter(Q(is_partner_account=True,partner__is_collaboration=False)|Q(is_partner_admin=True,partner__is_collaboration=False)|Q(is_system_admin=True)).exists():
        fl_cols, public_zip = download_fl_with_sensitive, public_zip_path_for('record', download_id)
    else:
        fl_cols, public_zip = download_fl, None

    keyword = req_dict.get('keyword', '')
    key = req_dict.get('key', '')
    value = req_dict.get('value', '')
    record_type = req_dict.get('record_type', 'occ')

    # [COMPAT-KEEP] 已存的下載條件可能是 v1 欄位名稱（例 common_name_c、rightsHolder），換成 v2
    key = to_v2_field(key)
    if key == 'sourceDatabase':
        value = to_source_database(value)

    scientific_name = req_dict.get('scientific_name', '')

    # only facet selected field
    query_list = []
    fq_list = [] 

    if record_type == 'col':
        fq_list = ['recordType:col']

    keyword = html.unescape(keyword)
    keyword_reg = build_keyword_reg(keyword)
    keyword_reg = process_text_variants(keyword_reg)

    # 查詢學名相關欄位時 去除重複空格
    keyword_name = re.sub(' +', ' ', keyword)
    keyword_name_reg = build_keyword_reg(keyword_name)
    keyword_name_reg = process_text_variants(keyword_name_reg)

    if key == 'taxonID':
        for k in taxon_facets:
            query_list += [contains_clause(k, keyword_name, keyword_name_reg)]
        q = ' OR '.join(query_list)
    else:
        if key in taxon_keyword_list:
            q = contains_clause(key, keyword_name, keyword_name_reg)
        else:
            q = contains_clause(key, keyword, keyword_reg)

    if not re.fullmatch(r'\w+', key or ''):  # key 是欄位名稱，避免組出任意查詢
        sq.status = 'fail'
        sq.modified = timezone.now()
        sq.save()
        return
    if key == 'verbatimScientificName': # 若前後有<i>也算進去
        q = rf'verbatimScientificName: (/.*[<i>]{escape_solr_query(value)}[<\/i>].*/ OR {solr_quote(value)})'
    else:
        fq_list.append(f'{key}:{solr_quote(value)}')
    if scientific_name and scientific_name != 'undefined':
        fq_list.append(f'scientificName:{solr_quote(scientific_name)}')

    query = { "query": q,
            "offset": 0,
            "limit": 2140000000,
            "filter": fq_list,
            "fields": fl_cols,
            }

    if not fq_list:
        query.pop('filter')

    csv_folder = os.path.join(MEDIA_ROOT, 'download')
    csv_folder = os.path.join(csv_folder, 'record')
    csv_file_path = os.path.join(csv_folder, f'{download_id}.csv')
    zip_file_path = os.path.join(csv_folder, f'{download_id}.zip')

    # 等待檔案完成；失敗就丟出例外，交給 on_task_failed 標記 fail 並通知使用者與管理員
    if not solr_csv_to_zip([query], csv_file_path, zip_file_path, out_cols=download_cols, public_zip_path=public_zip):
        raise RuntimeError(f'Solr 匯出失敗：{zip_file_path}')

    # 儲存到下載統計
    
    stat_rightsHolder = create_search_stat(query_list=fq_list, q=q)

    # 如果是正式會員的話 記錄是否有下載敏感資料
    sensitive_stat_rightsHolder = []
    if User.objects.filter(id=user_id).filter(Q(is_partner_account=True,partner__is_collaboration=False)|Q(is_partner_admin=True,partner__is_collaboration=False)|Q(is_system_admin=True)).exists():
        sensitive_stat_rightsHolder = create_sensitive_partner_stat(query_list=fq_list, q=q)

    sq.stat = stat_rightsHolder
    sq.sensitive_stat = sensitive_stat_rightsHolder
    sq.status = 'pass'
    sq.modified = timezone.now()
    sq.save()

    # 資料集統計
    create_dataset_stat(query_list=fq_list, q=q)

    # 寄送通知
    nn = Notification.objects.create(
        type = 1,
        content = sq.personal_id,
        user_id = user_id
    )

    content = nn.get_type_display().replace('0000', str(nn.content)).replace("請至後台查看", "")
    content_en = f'The download of records #{str(nn.content)} is ready.'
    links_zh, links_en = build_download_links_html(scheme, host, 'record', download_id, 'occurrence-area')
    content += links_zh
    content_en = '<br><hr><br>' + content_en + links_en
    # 欄位說明
    send_notification([user_id], content, '下載資料已完成通知 Your TBIA records download is ready', content_en=content_en)


def get_records(request): # 全站搜尋
    if request.method == 'POST':
        from_str = request.POST.get('from', '')
        keyword = request.POST.get('keyword', '')
        key = request.POST.get('key', '')
        value = request.POST.get('value', '')
        record_type = request.POST.get('record_type', '')
        scientific_name = request.POST.get('scientific_name', '')
        # key 是 records 欄位名稱：相容舊 key（[COMPAT-KEEP]），並避免組出任意查詢
        key = to_v2_field(key)
        if not re.fullmatch(r'\w+', key or ''):
            return HttpResponse(json.dumps({'message': 'invalid key'}), content_type='application/json', status=400)
        if key == 'sourceDatabase':
            value = to_source_database(value)
        limit = to_int(request.POST.get('limit'), -1)
        page = min(max(to_int(request.POST.get('page'), 1), 1), 10001)  # offset 最多 100000
        user_id = request.user.id if request.user.id else 0

        if request.POST.get('orderby'):
            orderby =  orderby = request.POST.get('orderby')
        else:
            orderby = 'scientificName'
        if request.POST.get('sort'):
            sort =  sort = request.POST.get('sort')
        else:
            sort = 'asc'
        if sort not in ['asc', 'desc']:
            sort = 'asc'

        # only facet selected field
        fq_list = []
        query_list = []
        if record_type == 'col':
            map_dict = map_collection
            fq_list.append('recordType:col')
            title = '自然史典藏'
            obv_str = '採集'
        else:
            map_dict = map_occurrence
            title = '物種出現紀錄'
            obv_str = '紀錄'

        
        keyword = html.unescape(keyword)

        if key in taxon_keyword_list:
            keyword = re.sub(' +', ' ', keyword)

        keyword_reg = build_keyword_reg(keyword)
        keyword_reg = process_text_variants(keyword_reg)

        params = {'keyword': keyword, 'key': key, 'value': value,
                  'record_type': record_type, 'orderby': orderby, 'sort': sort,
                  'limit': limit, 'page': page, 'from': from_str, 'get_record': 'true'}
        if scientific_name and scientific_name != 'undefined':
            params['scientific_name'] = scientific_name
        search_str = build_query_string(params)

        offset = (page-1)*10

        if key == 'taxonID':
            for k in taxon_facets:
                query_list += [contains_clause(k, keyword, keyword_reg)]
            q = ' OR '.join(query_list)
        else:
            q = contains_clause(key, keyword, keyword_reg)

        fq_list.append(f'{key}:{solr_quote(value)}')
        if scientific_name and scientific_name != 'undefined':
            fq_list.append(f'scientificName:{solr_quote(scientific_name)}')

        solr_orderby = records_sort(orderby, sort, if_raw_map(user_id), map_dict) or f'scientificName {sort}'

        query = {
            "query": q,
            "filter": fq_list,
            "limit": 10,
            "offset": offset,
            "sort":  solr_orderby
            }
        
        if not fq_list:
            query.pop('filter')

        response = requests.post(RECORDS_URL, data=json.dumps(query), headers={'content-type': "application/json" }, timeout=SOLR_TIMEOUT)
        response = response.json()
        docs = pd.DataFrame(response['response']['docs'])

        docs = docs.replace({np.nan: ''})
        docs = docs.replace({'nan': ''})

        rows = create_data_table(docs, user_id, obv_str, request.POST.get('mediaType'))

        current_page = offset / 10 + 1
        total_page = math.ceil(limit / 10)
        page_list = get_page_list(current_page, total_page)

        if request.POST.getlist('selected_col'):
            selected_col = request.POST.getlist('selected_col')
        else:
            selected_col = ['scientificName','vernacularName','alternative_name_c','recordedBy','sourceDatabase','associatedMedia']

        if orderby not in selected_col:
            selected_col.append(orderby)

        response = {
            'title': title,
            'orderby': orderby,
            'sort': sort,
            'rows' : rows,
            'current_page' : current_page,
            'total_page' : total_page,
            'selected_col': selected_col,
            'map_dict': map_dict,
            'page_list': page_list,
            'search_str': search_str
        }

        return HttpResponse(json.dumps(response), content_type='application/json')



def get_more_docs(request):
    if request.method == 'POST':
        keyword = request.POST.get('keyword', '')
        lang = request.POST.get('lang', 'zh-hant')
        keyword_reg = ''
        keyword = html.unescape(keyword)
        for j in keyword:    
            keyword_reg += f"[{j.upper()}{j.lower()}]" if is_alpha(j) else re.escape(j)
        keyword_reg = process_text_variants(keyword_reg)

        doc_type = request.POST.get('doc_type', '')

        offset = request.POST.get('offset', '')
        if offset:
            offset = int(offset)

        rows = []
        if doc_type == 'resource':
            resource = Resource.objects.filter(title__regex=keyword_reg,lang=lang).order_by('-publish_date')
            for x in resource[offset:offset+6]:
                extension = 'link' if x.extension in ['doc-link','ext-link'] else x.extension
                rows.append({
                    'cate': get_resource_cate(x.extension),
                    'title': highlight(x.title,keyword),
                    'extension': x.extension,
                    'resource_type': x.resource_type,
                    'url': x.url,
                    'doc_url': x.doc_url,
                    'date': x.publish_date.strftime("%Y-%m-%d")
                })
            has_more = True if resource[offset+6:].count() > 0 else False
        elif doc_type == 'qa':
            qa = Qa.objects.filter(Q(question__regex=keyword_reg)|Q(answer__regex=keyword_reg)).order_by('order')
            for x in qa[offset:offset+6]:
                rows.append({
                    'title': highlight(x.question,keyword),
                    'content': highlight(x.answer,keyword),
                    'id': x.id
                })
            has_more = True if qa[offset+6:].count() > 0 else False
        else:

            news = News.objects.filter(status='pass',type=doc_type,lang=lang).filter(Q(title__regex=keyword_reg)|Q(content__regex=keyword_reg)).order_by('-publish_date')
            for x in news[offset:offset+6]:
                rows.append({
                    'title': highlight(x.title,keyword),
                    'content': extract_text_summary(highlight(x.content,keyword)),
                    'id': x.id
                })
            has_more = True if news[offset+6:].count() > 0 else False

        response = {
            'rows': rows,
            'has_more': has_more
        }

        return HttpResponse(json.dumps(response), content_type='application/json')



def get_focus_cards(request):
    if request.method == 'POST':
        keyword = request.POST.get('keyword', '')
        record_type = request.POST.get('record_type', '')
        key = request.POST.get('key', '')
        lang = request.POST.get('lang', 'zh-hant')

        response = get_search_full_cards(keyword=keyword, card_class=f".{record_type}-{key}-card",
                              is_sub='true', offset=0, key=key, lang=lang)

        return HttpResponse(json.dumps(response), content_type='application/json')


def get_focus_cards_taxon(request):
    if request.method == 'POST':
        keyword = request.POST.get('keyword', '')
        record_type = request.POST.get('record_type', '')
        key = request.POST.get('key', '')
        lang = request.POST.get('lang', 'zh-hant')
        response = get_search_full_cards_taxon(keyword=keyword, card_class=f"{record_type}-{key}-card", is_sub='true', 
                                               offset=0, lang=lang)
        return HttpResponse(json.dumps(response), content_type='application/json')


def get_more_cards_taxon(request):
    if request.method == 'POST':
        keyword = request.POST.get('keyword', '')
        card_class = request.POST.get('card_class', '')
        is_sub = request.POST.get('is_sub', '')
        offset = request.POST.get('offset', '')
        lang = request.POST.get('lang', 'zh-hant')
        taxon_rank = request.POST.get('taxon_rank', '')

        response = get_search_full_cards_taxon(keyword=keyword, card_class=card_class, is_sub=is_sub,
                                                offset=offset, lang=lang, taxon_rank=taxon_rank)

        return HttpResponse(json.dumps(response), content_type='application/json')


def get_more_cards(request):
    if request.method == 'POST':
        keyword = request.POST.get('keyword', '')
        card_class = request.POST.get('card_class', '')
        is_sub = request.POST.get('is_sub', '')
        offset = request.POST.get('offset', '')
        offset = min(max(to_int(offset), 0), 10000) if offset else offset
        if card_class not in ['.occ-card', '.col-card']:
            key = card_class.split('-')[1]
        else:
            key = None

        lang = request.POST.get('lang', 'zh-hant')
        # 側欄已知的命中欄位（逗號分隔）；有給就跳過第一階段計數
        hit_fields = request.POST.get('hit_fields')
        hit_fields = [h for h in hit_fields.split(',') if h] if hit_fields else None

        response = get_search_full_cards(keyword=keyword, card_class=card_class, is_sub=is_sub, offset=offset, key=key, lang=lang, hit_fields=hit_fields)

        return HttpResponse(json.dumps(response), content_type='application/json')


def search_dataset(request):

    response = requests.get(f'{RECORDS_URL}?facet.field=sourceDatabase&facet.mincount=1&facet.limit=-1&facet=true&q.op=OR&q=*%3A*&rows=0', timeout=SOLR_TIMEOUT)
    f_list = response.json()['facet_counts']['facet_fields']['sourceDatabase']
    holder_list = [f_list[x] for x in range(0, len(f_list),2)]

    return render(request, 'data/search_dataset.html', {'holder_list': holder_list})


def get_conditional_dataset(request):
    
    if request.method == 'POST':

        total_count = 0
        req_dict = request.POST
        limit = min(max(to_int(req_dict.get('limit'), 10), 1), 100)  # 避免過大的 limit 撐爆 Solr
        
        # 安全防護：對 orderby 與 sort 進行白名單過濾
        orderby = req_dict.get('orderby', 'name')
        allowed_columns = {'tbiaDatasetID', 'name', 'occurrenceCount', 'datasetDateStart', 'datasetDateEnd', 'rights_holder', 'downloadCount'}
        if orderby == 'sourceDatabase':  # 前端用 v2 名稱，PG 欄位仍是 rights_holder [P2-2-REMOVE]
            orderby = 'rights_holder'
        if orderby not in allowed_columns:
            orderby = 'name' # 若傳入不合法欄位，強制設為預設值
            
        sort = req_dict.get('sort', 'asc').lower()
        if sort not in {'asc', 'desc'}:
            sort = 'asc'

        page = max(to_int(req_dict.get('page'), 1), 1)
        offset = (page - 1) * limit

        # 初始化查詢條件列表與對應的參數列表
        query_list = ["deprecated = 'f'"]
        query_params = [] # 用來存放參數化查詢的參數

        # taxonGroup
        # 3.4：參數名同 Dataset API（datasetTaxonGroup / datasetName / sourceDatabase），舊名稱也接受
        taxon_vals_raw = req_dict.getlist('datasetTaxonGroup') or req_dict.getlist('taxonGroup')
        if taxon_vals_raw:
            expanded = []
            for tv in taxon_vals_raw:
                if tv in taxon_group_map_c:
                    tv = taxon_group_map_c[tv]
                elif tv in old_taxon_group_map_c:
                    tv = old_taxon_group_map_c[tv]
                expanded.extend(split_group_map.get(tv, [tv]))
            
            # 安全改寫：為每個 like 條件使用 %s 佔位符
            like_clauses = []
            for tv in expanded:
                like_clauses.append('''"datasetTaxonGroup" like %s''')
                query_params.append(f'%{tv}%') # 將模糊搜尋的值加入參數列表
                
            query_list.append('({})'.format(' OR '.join(like_clauses)))

        # datasetName (改成 case-insensitive 的 ILIKE，並參數化)
        if name := (req_dict.get('datasetName') or req_dict.get('name')):
            query_list.append('''"name" ILIKE %s''')
            query_params.append(f'%{name}%')

        # rightsHolder (參數化)
        if holders := (req_dict.getlist('sourceDatabase') or req_dict.getlist('rightsHolder')):
            holder_clauses = []
            for h in holders:
                for alias in source_database_aliases(h):  # [P2-2-REMOVE] PG dataset 仍是舊名稱
                    holder_clauses.append('''"rights_holder" = %s''')
                    query_params.append(alias)
            query_list.append(f"({' OR '.join(holder_clauses)})")


        query = 'SELECT "tbiaDatasetID", "name", "occurrenceCount", "datasetDateStart", "datasetDateEnd", "rights_holder" AS "sourceDatabase", "downloadCount", "group" FROM dataset'
        count_query = 'SELECT count(*) FROM dataset'

        if len(query_list):
            query += ' WHERE ' + (' AND ').join(query_list)
            count_query += ' WHERE ' + (' AND ').join(query_list)

        with datahub_conn() as conn, conn.cursor() as cursor:

            # 傳入 query_params 來安全執行 SQL
            # 1. 先計算總數
            cursor.execute(count_query, query_params)
            count_result = cursor.fetchone()
            total_count = count_result[0]

            # 2. 再取得分頁資訊
            query += ' ORDER BY "{}" {} LIMIT {} OFFSET {} '.format(orderby, sort, limit, offset)

            df = []

            # 傳入相同的 query_params 來安全執行分頁查詢
            cursor.execute(query, query_params)
            results = cursor.fetchall()
            df = pd.DataFrame(results, columns=["tbiaDatasetID", "name", "occurrenceCount",
                                                 "datasetDateStart", "datasetDateEnd", "sourceDatabase", "downloadCount", "group"])
            df['sourceDatabase'] = df['sourceDatabase'].map(lambda x: to_source_database(x) if isinstance(x, str) else x)  # [P2-2-REMOVE]
            # 夥伴單位：dataset 只有 group，靠 Partner 帶出 tbiaPartnerID 與名稱
            df['tbiaPartnerID'] = df['group'].map(get_partner_id_by_group)
            df['partnerName'] = df['tbiaPartnerID'].map(get_partner_name)
            df = df.drop(columns=['group'])

        current_page = offset / limit + 1
        total_page = math.ceil(total_count / limit)
        page_list = get_page_list(current_page, total_page)

        response = {
            'rows' : df.to_dict('records'),
            'count': total_count,
            'page_list': page_list,
            'current_page' : current_page,
            'total_page' : total_page,
            'limit': limit,
            'orderby': orderby,
            'sort': sort,
        }
        
        return HttpResponse(json.dumps(response, default=str), content_type='application/json')


def download_dataset_results(request):

    now = datetime.now()+timedelta(hours=8)

    if request.method == 'POST':
        req_dict = request.POST

        # 安全防護：orderby / sort 白名單(欄位名無法參數化，只能白名單)
        allowed_columns = {'tbiaDatasetID', 'name', 'occurrenceCount', 'datasetDateStart',
                        'datasetDateEnd', 'rights_holder', 'downloadCount'}
        orderby = req_dict.get('orderby', 'name')
        if orderby == 'sourceDatabase':  # 前端用 v2 名稱，PG 欄位仍是 rights_holder [P2-2-REMOVE]
            orderby = 'rights_holder'

        if orderby not in allowed_columns:
            orderby = 'name'
        sort = req_dict.get('sort', 'asc').lower()
        if sort not in {'asc', 'desc'}:
            sort = 'asc'

        query_list = ["deprecated = 'f'"]
        query_params = []   # 參數化用

        # taxonGroup
        # 3.4：參數名同 Dataset API（datasetTaxonGroup / datasetName / sourceDatabase），舊名稱也接受
        taxon_vals_raw = req_dict.getlist('datasetTaxonGroup') or req_dict.getlist('taxonGroup')
        if taxon_vals_raw:
            expanded = []
            for tv in taxon_vals_raw:
                if tv in taxon_group_map_c:
                    tv = taxon_group_map_c[tv]
                elif tv in old_taxon_group_map_c:
                    tv = old_taxon_group_map_c[tv]
                expanded.extend(split_group_map.get(tv, [tv]))
            like_clauses = []
            for tv in expanded:
                like_clauses.append('"datasetTaxonGroup" like %s')
                query_params.append(f'%{tv}%')
            query_list.append('({})'.format(' OR '.join(like_clauses)))

        # datasetName
        if name := (req_dict.get('datasetName') or req_dict.get('name')):
            query_list.append('"name" like %s')
            query_params.append(f'%{name}%')

        # rightsHolder
        if holders := (req_dict.getlist('sourceDatabase') or req_dict.getlist('rightsHolder')):
            holder_clauses = []
            for h in holders:
                for alias in source_database_aliases(h):  # [P2-2-REMOVE] PG dataset 仍是舊名稱
                    holder_clauses.append('"rights_holder" = %s')
                    query_params.append(alias)
            query_list.append('({})'.format(' OR '.join(holder_clauses)))

        # 欄位名稱同 v2（3.3）：PG dataset 仍是舊名稱，用 SQL 別名輸出（[P2-2-REMOVE] 之後改欄位名即可）；
        # created / modified 同紀錄下載格式 YYYYMMDD HHMMSS；tbiaPartnerID、partnerName 由 group 對 Partner 帶入
        from data.field_doc import DATASET_DOWNLOAD_COLUMNS  # 7.1：欄位說明頁共用同一份順序（11/26 起同 API）
        dataset_download_cols = DATASET_DOWNLOAD_COLUMNS

        query = '''SELECT "name","rights_holder","group","tbiaDatasetID","sourceDatasetID","gbifDatasetID","resourceContacts",
                        "occurrenceCount","datasetDateStart","datasetDateEnd","datasetURL","datasetPublisher","datasetLicense","datasetTaxonGroup",
                        TO_CHAR("created", 'YYYYMMDD HH24MISS'), TO_CHAR("modified", 'YYYYMMDD HH24MISS') FROM dataset'''

        if len(query_list):
            query += ' WHERE ' + (' AND ').join(query_list)


        # orderby/sort 已白名單，直接內插安全
        query += ' ORDER BY "{}" {}'.format(orderby, sort)

        pg_cols = ["datasetName","sourceDatabase","group","tbiaDatasetID","datasetID","gbifDatasetID","resourceContacts",
                   "occurrenceCount","datasetDateStart","datasetDateEnd","resourceCitationIdentifier","datasetPublisher","datasetLicense","datasetTaxonGroup","created","modified"]

        with datahub_conn() as conn, conn.cursor() as cursor:
            cursor.execute(query, query_params)   # ← 傳入參數
            results = cursor.fetchall()
            df = pd.DataFrame(results, columns=pg_cols)
        df['sourceDatabase'] = df['sourceDatabase'].map(lambda x: to_source_database(x) if isinstance(x, str) else x)  # [P2-2-REMOVE]
        df['tbiaPartnerID'] = df['group'].map(get_partner_id_by_group)
        df['partnerName'] = df['tbiaPartnerID'].map(lambda x: get_partner_name(x, 'zh'))
        # 11/26：日期同 API（YYYY-MM-DD → YYYYMMDD）
        from api.v2_params import format_ymd, format_multi, DATASET_MULTI_SPLIT
        for c in ('datasetDateStart', 'datasetDateEnd'):
            df[c] = df[c].map(format_ymd)
        for c, split_re in DATASET_MULTI_SPLIT.items():   # 11/30：多值同 API 用 |
            df[c] = df[c].map(lambda x: format_multi(x, split_re))
        df = df[dataset_download_cols]

        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] =  f'attachment; filename=tbia_dataset_{now.strftime("%Y%m%d%H%M%s")}.csv'
        df.to_csv(response, index=False, escapechar='\\')

        return response


from django.core.cache import cache

def get_media_rule():
    cached = cache.get('csp_media_rule')
    if cached is not None:
        return cached

    try:
        with datahub_conn() as conn, conn.cursor() as cursor:
            cursor.execute('SELECT "media_rule" FROM media_rule')
            results = [r[0] for r in cursor.fetchall()]
    except Exception:
        results = []   # 原本沒 return，會回傳 None 害 _csp_update 炸掉

    cache.set('csp_media_rule', results, timeout=300)
    return results


def redirect_to_v2_params(request):
    """搜尋頁入口：參數不是 v2 標準形式就轉址；被移除 / 轉換的條件以 messages 帶到下一頁顯示"""
    normalized = normalize_search_params(request.GET)
    if normalized.urlencode() == request.GET.urlencode():
        return None
    for text in search_notices(normalized):
        messages.warning(request, text, extra_tags='common_search')
    return redirect(f'{request.path}?{normalized.urlencode()}')


def search_collection(request):

    # [COMPAT-KEEP] 舊網址 / 書籤 / 再次查詢帶舊參數（3.4）時轉成 v2 並轉址，讓網址、表單、查詢條件一致；
    # 已停止提供的條件會被移除，轉址後在頁面上提示
    if resp := redirect_to_v2_params(request):
        return resp

    response = requests.get(f'{RECORDS_URL}?facet.field=sourceDatabase&facet.mincount=1&facet.limit=-1&facet=true&q.op=OR&q=*%3A*&rows=0&fq=recordType:col', timeout=SOLR_TIMEOUT)
    f_list = response.json()['facet_counts']['facet_fields']['sourceDatabase']
    holder_list = [f_list[x] for x in range(0, len(f_list),2)]
    rank_list = [('界', 'Kingdom'), ('門', 'Phylum'), ('綱', 'Class'), ('目', 'Order'), ('科', 'Family'), ('屬', 'Genus'), ('種', 'Species'), ('種下', 'Infraspecies')]
    county_list = Municipality.objects.filter(municipality__isnull=True).order_by('order').values('county','county_en').distinct()
    user_stat_options = UserDownloadStat.option_choice
    affiliation_options = [u for u in user_stat_options if u[0].startswith('a')]
    role_options = [u for u in user_stat_options if u[0].startswith('b')]
    purpose_options = [u for u in user_stat_options if u[0].startswith('c')]

    common_search_warnings = [m.message for m in messages.get_messages(request) if 'common_search' in m.tags]

    response = render(request, 'data/search_collection.html', {'holder_list': holder_list, #'sensitive_list': sensitive_list,
        'common_search_warnings': common_search_warnings,
        'rank_list': rank_list, 'county_list': county_list,
        'affiliation_options': affiliation_options,
        'role_options': role_options,
        'purpose_options': purpose_options,
        })
    
    media_rule = get_media_rule()
    response._csp_dynamic_update = {
        'img-src': media_rule,
        'media-src': media_rule,
    }
    return response

    
def search_occurrence(request):

    # [COMPAT-KEEP] 舊網址 / 書籤 / 再次查詢帶舊參數（3.4）時轉成 v2 並轉址，讓網址、表單、查詢條件一致；
    # 已停止提供的條件會被移除，轉址後在頁面上提示
    if resp := redirect_to_v2_params(request):
        return resp

    response = requests.get(f'{RECORDS_URL}?facet.field=sourceDatabase&facet.mincount=1&facet.limit=-1&facet=true&q.op=OR&q=*%3A*&rows=0', timeout=SOLR_TIMEOUT)
    f_list = response.json()['facet_counts']['facet_fields']['sourceDatabase']
    holder_list = [f_list[x] for x in range(0, len(f_list),2)]
    rank_list = [('界', 'Kingdom'), ('門', 'Phylum'), ('綱', 'Class'), ('目', 'Order'), ('科', 'Family'), ('屬', 'Genus'), ('種', 'Species'), ('種下', 'Infraspecies')]
    county_list = Municipality.objects.filter(municipality__isnull=True).order_by('order').values('county','county_en').distinct()
    user_stat_options = UserDownloadStat.option_choice
    affiliation_options = [u for u in user_stat_options if u[0].startswith('a')]
    role_options = [u for u in user_stat_options if u[0].startswith('b')]
    purpose_options = [u for u in user_stat_options if u[0].startswith('c')]

    # 只取共同規格的查詢警告；其他訊息（如 allauth 登入成功）在此一併讀掉，不顯示
    common_search_warnings = [m.message for m in messages.get_messages(request) if 'common_search' in m.tags]

    response = render(request, 'data/search_occurrence.html', {'holder_list': holder_list, 
        'common_search_warnings': common_search_warnings,
        'rank_list': rank_list, 'basis_map': basis_map, 'county_list': county_list,
        'affiliation_options': affiliation_options,
        'role_options': role_options,
        'purpose_options': purpose_options,
        })

    media_rule = get_media_rule()
    response._csp_dynamic_update = {
        'img-src': media_rule,
        'media-src': media_rule,
    }
    return response


def occurrence_detail(request, id):

    user_id = request.user.id if request.user.id else 0
    row, path_str, logo = create_data_detail(id, user_id, 'occ')

    response = render(request, 'data/occurrence_detail.html', {'row': row, 'path_str': path_str, 'logo': logo})

    media_rule = get_media_rule()
    response._csp_dynamic_update = {
        'img-src': media_rule,
        'media-src': media_rule,
    }
    return response


def collection_detail(request, id):

    user_id = request.user.id if request.user.id else 0
    row, path_str, logo = create_data_detail(id, user_id, 'col')

    response = render(request, 'data/collection_detail.html', {
        'row': row, 'path_str': path_str, 'logo': logo
    })

    media_rule = get_media_rule()
    response._csp_dynamic_update = {
        'img-src': media_rule,
        'media-src': media_rule,
    }
    return response


def dataset_detail(request, id):

    user_stat_options = UserDownloadStat.option_choice
    affiliation_options = [u for u in user_stat_options if u[0].startswith('a')]
    role_options = [u for u in user_stat_options if u[0].startswith('b')]
    purpose_options = [u for u in user_stat_options if u[0].startswith('c')]

    link, logo = '', ''
    dataset_prefix = None

    query = '''SELECT * FROM dataset WHERE "tbiaDatasetID" = %s AND deprecated = 'f';'''

    resp = {}

    with datahub_conn() as conn, conn.cursor() as cursor:

        cursor.execute(query, (id,))
        column_names = [desc[0] for desc in cursor.description]
        results = cursor.fetchone()

    if results:

        i = 0
        for c in column_names:
            resp[c] = results[i]
            i += 1

        new_taxon_stat = {}

        for t in resp['datasetTaxonStat']:
            if t in taxon_group_map_c:
                new_taxon_stat[taxon_group_map_c[t]] = resp['datasetTaxonStat'][t]
            elif t in old_taxon_group_map_c:
                key = old_taxon_group_map_c[t]
                new_taxon_stat[key] = new_taxon_stat.get(key, 0) + resp['datasetTaxonStat'][t]
            else:
                new_taxon_stat[t] = resp['datasetTaxonStat'][t]

        resp['datasetTaxonStat'] = new_taxon_stat
            
        # 取得logo：同一 group 可能有多列 Partner（原本用 get 會 MultipleObjectsReturned），
        # 依資料集的來源資料庫對到 info 中相同 dbname 的那一項；PG dataset 仍是舊名稱（P2-2），Partner.dbname 在 8.1 前後新舊都有可能，兩邊都轉新名稱再比
        resp['rights_holder'] = to_source_database(resp['rights_holder'])  # [P2-2-REMOVE]
        if resp['group'] == 'gbif':
            logo = 'GBIF-2015.png'
            link = 'https://www.gbif.org/'
            dataset_prefix = 'https://www.gbif.org/dataset/'
        else:
            partners = list(Partner.objects.filter(group=resp['group']).order_by('id'))
            matched = None
            for partner in partners:
                for ii in partner.info or []:
                    if to_source_database(ii.get('dbname', '')) == resp['rights_holder']:
                        matched = (partner, ii)
                        break
                if matched:
                    break
            if matched:
                partner, ii = matched
                link = ii.get('link')
                dataset_prefix = ii.get('dataset_prefix')
            elif partners:
                partner = partners[0]
            else:
                partner = None
            if partner:
                logo = 'partner/' + partner.logo


    response = render(request, 'data/dataset_detail.html', {'logo': logo, 'link': link, 'resp': resp, 'dataset_prefix': dataset_prefix,
                'affiliation_options': affiliation_options, 'role_options': role_options, 'purpose_options': purpose_options })

    media_rule = get_media_rule()
    response._csp_dynamic_update = {
        'img-src': media_rule,
        'media-src': media_rule,
    }
    return response


def get_map_grid(request):
    if request.method == 'POST':

        req_dict = request.POST
        grid = int(req_dict.get('grid'))

        user_id = request.user.id if request.user.id else 0
        get_raw_map =  if_raw_map(user_id)

        query_list = create_search_query(req_dict=req_dict, get_raw_map=get_raw_map)

        map_query_list = query_list + ['-organismQuantity:0']
        map_bound = check_map_bound(req_dict.get('map_bound'))

        if req_dict.get('from') == 'datagap':
            query_list += [f'taxonRank:(species OR subspecies OR nothosubspecies OR variety OR subvariety OR nothovariety OR form OR subform OR "special form" OR race OR stirp OR morph OR aberration)']
        
        if get_raw_map:
            facet_grid = f'grid_{grid}'
            map_query_list += [f"{{!cache=false}}location_rpt:{map_bound} OR raw_location_rpt:{map_bound} "]
        else:
            facet_grid = f'grid_{grid}_blurred'
            map_query_list += [f"{{!cache=false}}location_rpt:{map_bound}"]

        query = { "query": "*:*",
                "filter": query_list,
                "facet": {
                        facet_grid: {
                            'field': facet_grid,
                            'mincount': 1,
                            "type": "terms",
                            "limit": -1,
                            'domain': { 'query': "*:*", 'filter': map_query_list}
                        },
                }
        }

        if not query_list:
            query.pop('filter')

        query_req = json.dumps(query)
        response = requests.post(f'{RECORDS_URL}?', data=query_req, headers={'content-type': "application/json" }, timeout=SOLR_TIMEOUT)
        resp = response.json()

        map_geojson = get_map_geojson(data_c=resp['facets'][facet_grid]['buckets'], grid=grid)
        map_geojson = map_geojson[f'grid_{grid}']


        return HttpResponse(json.dumps(map_geojson, default=str), content_type='application/json')


def get_tw_grid(request):
    if request.method == 'POST':

        req_dict = request.POST

        user_id = request.user.id if request.user.id else 0
        get_raw_map =  if_raw_map(user_id)

        query_list = create_search_query(req_dict=req_dict, get_raw_map=get_raw_map)

        # 先把map bound轉成grid

        map_bound = str(check_map_bound(req_dict.get('map_bound')))

        map_bound = map_bound[1:-1]
        map_bound_1 = map_bound.split(' TO ')[0]
        map_bound_y1 = map_bound_1.split(',')[0]
        map_bound_x1 = map_bound_1.split(',')[1]
        map_bound_2 = map_bound.split(' TO ')[1]
        map_bound_y2 = map_bound_2.split(',')[0]
        map_bound_x2 = map_bound_2.split(',')[1]

        bound_1 = convert_coor_to_grid(float(map_bound_x1),float(map_bound_y1),0.05)
        bound_2 = convert_coor_to_grid(float(map_bound_x2),float(map_bound_y2),0.05)

        facet_grid = f'grid_5'

        if get_raw_map:
            query_list += ['is_blurred:false','grid_x:[{} TO {}]'.format(bound_1[0], bound_2[0]), 'grid_y:[{} TO {}]'.format(bound_1[1], bound_2[1])]
        else:
            facet_grid = f'grid_5'
            query_list += ['is_blurred:true','grid_x:[{} TO {}]'.format(bound_1[0], bound_2[0]), 'grid_y:[{} TO {}]'.format(bound_1[1], bound_2[1])]

        query = { "query": "*:*",
                "filter": query_list,
                "limit": 0,
                "facet": {
                        facet_grid: {
                            'field': facet_grid,
                            'mincount': 1,
                            "type": "terms",
                            "limit": -1,
                            'domain': { 'query': "*:*", 'filter': query_list},
                            'facet':{
                             'count' : "sum(total_count)"
                            }
                        },
                }
        }

        if not query_list:
            query.pop('filter')

        query_req = json.dumps(query)
        response = requests.post(f'{TW_GRID_URL}?', data=query_req, headers={'content-type': "application/json" }, timeout=SOLR_TIMEOUT)
        resp = response.json()

        map_geojson = get_map_geojson(data_c=resp['facets'][facet_grid]['buckets'], grid=5)
        map_geojson = map_geojson[f'grid_5']

        return HttpResponse(json.dumps(map_geojson, default=str), content_type='application/json')


def get_tbn_query(request):
    # 依 TBN-TBIA occurrence 查詢共同規格，轉換成 TBN 的 /commonsearch/occurrence 連結
    common_params, tbn_query_str_list, tbn_error_str_list = tbia_to_common(request.POST)
    tbn_url = build_common_url(TBN_COMMON_SEARCH_URL, common_params)

    response = {
        'tbn_url': tbn_url,
        'tbn_query': tbn_query_str_list,
        'tbn_error': tbn_error_str_list
    }
    
    return HttpResponse(json.dumps(response, default=str), content_type='application/json')


def commonsearch_occurrence(request):
    # TBN-TBIA occurrence 查詢共同規格入口：驗證後轉成 TBIA 參數導向進階搜尋頁
    params, warnings, errors = parse_common_query(request.META.get('QUERY_STRING', ''))

    if errors:
        items = ''.join(f'<li>{html.escape(e)}</li>' for e in errors + warnings)
        body = (
            '<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{html.escape(gettext("查詢參數錯誤"))}</title></head><body>'
            f'<h1>{html.escape(gettext("查詢參數錯誤"))}</h1><ul>{items}</ul></body></html>'
        )
        return HttpResponse(body, status=400, content_type='text/html; charset=utf-8')

    for w in warnings:
        messages.warning(request, w, extra_tags='common_search')

    tbia_params = common_to_tbia(params)
    if tbia_params:
        # 搜尋頁需至少 2 個參數才會還原條件並自動查詢，補上 page
        tbia_params.append(('page', '1'))
    query_string = parse.urlencode(tbia_params)
    return redirect(reverse('search_occurrence') + ('?' + query_string if query_string else ''))


def get_conditional_records(request):
    if request.method == 'POST':
        req_dict = request.POST

        limit = min(max(to_int(req_dict.get('limit'), 10), 1), 100)  # 避免過大的 limit 撐爆 Solr
        orderby = req_dict.get('orderby', '')
        sort = req_dict.get('sort', 'asc')
        if sort not in ['asc', 'desc']:
            sort = 'asc'
        user_id = request.user.id if request.user.id else 0
        get_raw_map = if_raw_map(user_id)

        # selected columns
        if req_dict.getlist('selected_col'):
            selected_col = req_dict.getlist('selected_col')
        else:
            selected_col = ['scientificName','vernacularName','alternative_name_c', 'recordedBy', 'verbatimEventDate','associatedMedia']

        if orderby and orderby not in selected_col:
            selected_col.append(orderby)
        # use JSON API to avoid overlong query url

        query_list = create_search_query(req_dict=req_dict, get_raw_map=get_raw_map)

        record_type = req_dict.get('record_type')

        if record_type == 'col': # occurrence include occurrence + collection
            query_list += ['recordType:col']
            map_dict = map_collection
            obv_str = '採集'
        else:
            map_dict = map_occurrence
            obv_str = '紀錄'

        selected_grid_text = return_selected_grid_text(req_dict=req_dict, map_dict=map_dict)

        solr_orderby = records_sort(orderby, sort, get_raw_map, map_dict)
        if not solr_orderby:
            name_kw = req_dict.get('name', '')
            if not orderby and name_kw:
                # 與 create_search_query 的 name 正規化保持一致
                name_kw = html.unescape(re.sub(' +', ' ', name_kw.strip()))
                esc = name_kw.replace('\\', '\\\\').replace("'", "\\'").replace('"', '\\"')
                is_chinese = any('\u4e00' <= c <= '\u9fff' for c in name_kw)
                if is_chinese:
                    solr_orderby = (
                        f'query({{!lucene v=\'vernacularName:"{esc}"\'}}) desc,'
                        f'query({{!lucene v=\'alternative_name_c:"{esc}"\'}}) desc,'
                        f'query({{!lucene v=\'synonyms:"{esc}"\'}}) desc,'
                        f'query({{!lucene v=\'misapplied:"{esc}"\'}}) desc,'
                        f'scientificName {sort}'
                    )
                else:
                    solr_orderby = (
                        f'query({{!lucene v=\'scientificName:"{esc}"\'}}) desc,'
                        f'scientificName {sort}'
                    )
            else:
                # 未排序但沒用 name 搜尋 → 仍給一個穩定排序避免分頁亂序
                solr_orderby = 'scientificName ' + (sort or 'asc')

        page = max(to_int(req_dict.get('page'), 1), 1)

        offset = (page-1)*limit

        # 如果offset超過100000 不回傳結果
        if offset > 100000:
            return HttpResponse(json.dumps({'message': 'exceed'}, default=str), content_type='application/json')

        query = { "query": "*:*",
                  "offset": offset,
                  "limit": limit,
                  "filter": query_list,
                  "sort":  solr_orderby,
                  "facet": {'has_species': 
                            {
                                "q": "taxonID:*",
                                "type": "query",
                                }
                            }
        }

        if not query_list:
            query.pop('filter')

        # 如果是夥伴單位 / 系統管理員 帳號，disable敏感資料申請按鈕
        if not get_raw_map:
            query['facet']['has_sensitive'] =  {
                            "q": "rawDecimalLatitude:*",
                            "type": "query",
                        }

        if req_dict.get('from') == 'page':
            query.pop('facet')

        query_req = json.dumps(query)

        response = requests.post(f'{RECORDS_URL}?', data=query_req, headers={'content-type': "application/json" }, timeout=SOLR_TIMEOUT)
        resp = response.json()

        count = resp['response']['numFound']
        has_sensitive = False
        has_species = False

        if count > 0 and req_dict.get('from') != 'page':

            if not get_raw_map:
                if resp['facets']['has_sensitive']['count'] > 0:
                    has_sensitive = True

            if resp['facets']['has_species']['count'] > 0:
                has_species = True

        docs = pd.DataFrame(response.json()['response']['docs'])
        docs = docs.replace({np.nan: '', 'nan': ''})

        rows = create_data_table(docs, user_id, obv_str, normalize_search_params(req_dict).get('mediaType'))

        current_page = offset / limit + 1
        total_page = math.ceil(count / limit)
        page_list = get_page_list(current_page, total_page)

        if req_dict.get('from') == 'search':

            # 搜尋紀錄：v2 標準形式＋查詢條件白名單（3.4）
            query_string = canonical_query_string(req_dict)

            run_light(background_search_stat, query_list,record_type,query_string)

        response = {
            'rows' : rows,
            'count': count,
            'page_list': page_list,
            'current_page' : current_page,
            'total_page' : total_page,
            'selected_col': selected_col,
            'map_dict': map_dict, # 欄位對應
            'has_sensitive': has_sensitive,
            'has_species': has_species,
            'limit': limit,
            'orderby': orderby,
            'sort': sort,
            'selected_grid_text': selected_grid_text
        }
        
        return HttpResponse(json.dumps(response, default=str), content_type='application/json')


def change_dataset(request):
    ds = []
    d_list = []

    # 參數改用 params（自動 URL 編碼），使用者輸入以 solr_quote 包起來
    record_type = []
    if request.GET.get('record_type') == 'col':
        record_type = [('fq', 'record_type:/.*col.*/')]
    ds_url = f'{SOLR_PREFIX}dataset/select'
    base = [('q', '*:*'), ('q.op', 'OR'), ('fq', 'deprecated:false')]

    if datasetKey := request.GET.getlist('datasetKey'):
        params = base + [('rows', 1000000000), ('fq', f'tbiaDatasetID:({" OR ".join(solr_quote(d) for d in datasetKey)})')]
        response = requests.get(ds_url, params=params, timeout=SOLR_TIMEOUT)
        d_list = response.json()['response']['docs']


    elif holder := request.GET.getlist('holder'): # 有指定rightsHolder
        for h in holder:
            # [P2-2-REMOVE] dataset core 仍是舊名稱，新舊名稱都比對
            h_fq = ' OR '.join(solr_quote(a) for a in source_database_aliases(h))
            params = base + [('rows', 20), ('fq', f'rights_holder:({h_fq})')] + record_type
            response = requests.get(ds_url, params=params, timeout=SOLR_TIMEOUT)
            d_list = response.json()['response']['docs']

    else:
        # 起始
        response = requests.get(ds_url, params=base + [('rows', 20)] + record_type, timeout=SOLR_TIMEOUT)
        d_list = response.json()['response']['docs']
    
    # solr內的id和datahub的postgres互通
    for l in d_list:
        if l['name'] not in [d['text'] for d in ds]:
            if l.get('is_duplicated_name'):
                ds.append({'text': l['name'] + ' ({})'.format(to_source_database(l['rights_holder'])), 'value': l['tbiaDatasetID']})
            else:
                ds.append({'text': l['name'], 'value': l['tbiaDatasetID']})

    return HttpResponse(json.dumps(ds), content_type='application/json')


def change_municipality(request):
    if request.GET.get('county'):
        data = []
        lang = get_language()
        for m in Municipality.objects.filter(county=request.GET.get('county'),municipality__isnull=False).order_by('municipality').values('municipality','municipality_en'):
            data.append({'text': m['municipality_en'] if lang == 'en-us' else m['municipality'], 'value': m['municipality']})
        return HttpResponse(json.dumps(data), content_type='application/json')


def get_locality(request):
    keyword = request.GET.get('locality') or ''

    keyword = html.unescape(keyword)
    keyword_reg = build_keyword_reg(keyword)
    keyword_reg = process_text_variants(keyword_reg)

    record_type = []
    if request.GET.get('record_type') == 'col':
        record_type = [('fq', 'record_type:col')]

    locality_str = f'locality:{solr_quote(keyword)}^5 OR locality:/{escape_solr_query(keyword)}.*/^4 OR locality:/{keyword_reg}/^3 OR locality:/{keyword_reg}.*/^2 OR locality:/.*{escape_solr_query(keyword)}.*/^1 OR locality:/.*{keyword_reg}.*/'

    ds = []
    loc_url = f'{SOLR_PREFIX}locality/select'
    if keyword_reg:
        response = requests.get(loc_url, params=[('q.op', 'OR'), ('q', locality_str), ('rows', 20)] + record_type, timeout=SOLR_TIMEOUT)
    else:
        response = requests.get(loc_url, params=[('q.op', 'OR'), ('q', '*:*'), ('rows', 20), ('sort', 'locality desc'), ('start', 10)] + record_type, timeout=SOLR_TIMEOUT)

    l_list = response.json()['response']['docs']
    # solr內的id和datahub的postgres互通
    for l in l_list:
        if l['locality'] not in [d['text'] for d in ds]:
            ds.append({'text': l['locality'], 'value': l['locality']})
    
    return HttpResponse(json.dumps(ds), content_type='application/json')


# 有帶出現地參數進去的時候
def get_locality_init(request):
    keyword = request.GET.getlist('locality')

    if request.GET.get('record_type') == 'col':
        record_type = [('fq', 'record_type:col')]
    else:
        record_type = []

    ds = []
    keyword = [solr_quote(k) for k in keyword if k ]
    loc_url = f'{SOLR_PREFIX}locality/select'
    if keyword:
        f_str = ' OR '.join(keyword)
        response = requests.get(loc_url, params=[('q.op', 'OR'), ('q', '*:*')] + record_type + [('fq', f'locality:({f_str})'), ('rows', 20)], timeout=SOLR_TIMEOUT)
    else:
        response = requests.get(loc_url, params=[('q.op', 'OR'), ('q', '*:*')] + record_type + [('rows', 20), ('sort', 'locality desc'), ('start', 10)], timeout=SOLR_TIMEOUT)

    l_list = response.json()['response']['docs']
    for l in l_list:
        if l['locality'] not in [d['text'] for d in ds]:
            ds.append({'text': l['locality'], 'value': l['locality']})

    return HttpResponse(json.dumps(ds), content_type='application/json')


def get_dataset(request):

    keyword = request.GET.get('keyword', '')
    rights_holder = request.GET.getlist('holder')
    h_str = ''
    
    if not keyword:
        params = {}
        if rights_holder:
            params['holder'] = rights_holder
        
        if params:
            query_string = parse.urlencode(params, doseq=True)  # doseq=True 處理列表參數
            return redirect(f'/change_dataset?{query_string}')
        else:
            return redirect('change_dataset')

    h_str = []
    if rights_holder:
        # 多個來源資料庫也逐一加引號（原本未加引號，名稱含空白時會比對錯誤）
        # [P2-2-REMOVE] dataset core 仍是舊名稱，新舊名稱都比對
        h_str = [('fq', f'rights_holder:({" OR ".join(solr_quote(a) for h in rights_holder for a in source_database_aliases(h))})')]

    record_type = []
    if request.GET.get('record_type') == 'col':
        record_type = [('fq', 'record_type:/.*col.*/')]

    keyword_reg = build_keyword_reg(keyword)
    keyword_reg = process_text_variants(keyword_reg)

    # 完全相同 -> 相同但有大小寫跟異體字的差別 -> 開頭相同, 有大小寫跟異體字的差別  -> 包含, 有大小寫跟異體字的差別 
    dataset_str = f'name:{solr_quote(keyword)}^5 OR name:/{escape_solr_query(keyword)}.*/^4 OR name:/{keyword_reg}/^3 OR name:/{keyword_reg}.*/^2 OR name:/.*{escape_solr_query(keyword)}.*/^1 OR name:/.*{keyword_reg}.*/'
    ds = []
    response = requests.get(f'{SOLR_PREFIX}dataset/select', params=[('q.op', 'OR'), ('q', dataset_str)] + h_str + [('rows', 20)] + record_type + [('fq', 'deprecated:false')], timeout=SOLR_TIMEOUT)
    d_list = response.json()['response']['docs']

    # solr內的id和datahub的postgres互通
    for l in d_list:
        if l['name'] not in [d['text'] for d in ds]:
            if l.get('is_duplicated_name'):
                ds.append({'text': l['name'] + ' ({})'.format(to_source_database(l['rights_holder'])), 'value': l['tbiaDatasetID']})
            else:
                ds.append({'text': l['name'], 'value': l['tbiaDatasetID']})

    return HttpResponse(json.dumps(ds), content_type='application/json')


def get_higher_taxa(request):
    lang = request.GET.get('lang','zh-hant')
    translation.activate(lang)
    taxon_id = request.GET.get('taxon_id','')
    ds = '[]'
    if keyword_str := request.GET.get('keyword','').strip():
        # 跳脫後再放進正規表示式與 LIKE，避免使用者輸入被當成語法
        keyword_like = re.sub(r'([\\%_])', r'\\\1', keyword_str)
        keyword_str = process_text_variants(re.escape(keyword_str))
        # 中文搜尋包含 英文搜尋開頭為
        with connection.cursor() as cursor:
            query = """SELECT "taxonID", CONCAT_WS (' ',"accepted_name", CONCAT_WS(',', accepted_common_name_c, accepted_alternative_name_c)), "name",  name_status FROM data_name
            WHERE accepted_common_name_c ~ %s OR accepted_alternative_name_c ~ %s OR "name" ILIKE %s LIMIT 10 """
            cursor.execute(query, (keyword_str, keyword_str, f'{keyword_like}%'))
            results = cursor.fetchall()
            ds = pd.DataFrame(results, columns=['value','text','name','name_status'])

        if len(ds):
            if lang == 'en-us':
                ds['text'] = ds.apply(lambda x: x['name'] + f" ({gettext(name_status_map[x['name_status']])} {x['text']})" if x['name_status'] != 'accepted' else x['text'], axis=1)
            else:
                ds['text'] = ds.apply(lambda x: x['name'] + f" ({x['text']} {name_status_map[x['name_status']]})" if x['name_status'] != 'accepted' else x['text'], axis=1)

        ds = ds[['text','value']].to_json(orient='records')

    elif taxon_id and taxon_id != 'null':
        # 如果是有taxonID的話 就一定是回傳接受名
        with connection.cursor() as cursor:
            query = """SELECT "taxonID", CONCAT_WS (' ',"accepted_name", CONCAT_WS(',', accepted_common_name_c, accepted_alternative_name_c)), "name",  name_status FROM data_name
            WHERE "taxonID" = %s AND name_status = 'accepted'; """
            cursor.execute(query, (taxon_id,))
            results = cursor.fetchall()
            ds = pd.DataFrame(results, columns=['value','text','name','name_status'])
            ds['has_taxonID'] = True
            ds = ds[['text','value','has_taxonID']].to_json(orient='records')
    else:
        default_taxon = ('t0005214','t0004179','t0004102','t0003149','t0005573','t0005890','t0004034','t0005763','t0002476','t0004051')
        with connection.cursor() as cursor:
            # 1. 動態生成正確數量的佔位符：'%s, %s, %s, ...'
            placeholders = ', '.join(['%s'] * len(default_taxon))
            
            # 2. 將佔位符放進 IN (...) 的括號中
            query = f"""
                SELECT "taxonID", CONCAT_WS(' ', "accepted_name", CONCAT_WS(',', "accepted_common_name_c", "accepted_alternative_name_c")), "name", "name_status" 
                FROM data_name
                WHERE "taxonID" IN ({placeholders}) AND name_status = 'accepted';
            """
            
            # 3. 傳入 default_taxon（不需要再加外層括號）
            cursor.execute(query, default_taxon)
            
            results = cursor.fetchall()
            ds = pd.DataFrame(results, columns=['value', 'text', 'name', 'name_status'])
            ds = ds[['text', 'value']].to_json(orient='records')

    return HttpResponse(ds, content_type='application/json')


def _run_card_task(func, kwargs, timings=None, name=None):
    # 在執行緒中執行卡片查詢，結束時歸還該執行緒借出的 DB 連線；timings 記錄各自耗時
    t = time.perf_counter()
    try:
        return func(**kwargs)
    finally:
        if timings is not None:
            timings[name] = time.perf_counter() - t
        connection.close()


def search_full(request):
    keyword = request.GET.get('keyword', '')
    lang = get_language()

    # 單一英數字元（例如直接輸入網址 ?keyword=a）視同無關鍵字，避免高成本查詢
    too_short_latin = len(keyword.strip()) == 1 and keyword.strip().isascii() and keyword.strip().isalnum()

    t_start = time.perf_counter()
    timings = {}

    if keyword and len(keyword) < 2000 and not too_short_latin:

        counts_kwargs = dict(keyword=keyword, lang=lang, is_first_time=True)
        taxon_kwargs = dict(keyword=keyword, card_class=None, is_sub='false', offset=0, lang=lang)

        # occ / col 的總數與側欄合併成一次查詢（get_search_full_counts），與物種卡片平行
        # occ / col 卡片由前端載入後呼叫 get_more_cards
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_counts = ex.submit(_run_card_task, get_search_full_counts, counts_kwargs, timings, 'occ_col')
            f_taxon = ex.submit(_run_card_task, get_search_full_cards_taxon, taxon_kwargs, timings, 'taxon')
            (occ_resp, col_resp), taxon_resp = f_counts.result(), f_taxon.result()
        timings['cards'] = time.perf_counter() - t_start
        translation.activate(lang)

        # collection
        collection_rows = col_resp['menu_rows']
        c_collection = col_resp['total_count']
        col_cards = col_resp['data']
        collection_more = col_resp['has_more']

        # occurrence
        occurrence_rows = occ_resp['menu_rows']
        c_occurrence = occ_resp['total_count']
        occ_cards = occ_resp['data']
        occurrence_more = occ_resp['has_more']

        # taxon
        taxon_rows = taxon_resp['menu_rows']
        c_taxon = taxon_resp['total_count']
        taxon_cards = taxon_resp['data']
        taxon_more = taxon_resp['has_more']
        keyword = keyword.strip()
        keyword = html.unescape(keyword)
        keyword_reg = build_keyword_reg(keyword)
        keyword_reg = process_text_variants(keyword_reg)

        # news
        news = News.objects.filter(lang=lang,status='pass',type='news').filter(Q(title__regex=keyword_reg)|Q(content__regex=keyword_reg)).order_by('-publish_date')
        c_news = news.count()
        news_rows = []
        for x in news[:6]:
            news_rows.append({
                'title': x.title,
                'content': extract_text_summary(highlight(x.content,keyword)),
                'id': x.id
            })

        event = News.objects.filter(lang=lang,status='pass',type='event').filter(Q(title__regex=keyword_reg)|Q(content__regex=keyword_reg)).order_by('-publish_date')
        c_event = event.count()
        event_rows = []
        for x in event[:6]:
            event_rows.append({
                'title': x.title,
                'content': extract_text_summary(highlight(x.content,keyword)),
                'id': x.id
            })

        project = News.objects.filter(lang=lang,status='pass',type='project').filter(Q(title__regex=keyword_reg)|Q(content__regex=keyword_reg)).order_by('-publish_date')
        c_project = project.count()
        project_rows = []
        for x in project[:6]:
            project_rows.append({
                'title': x.title,
                'content': extract_text_summary(highlight(x.content,keyword)),
                'id': x.id
            })

        datathon = News.objects.filter(lang=lang,status='pass',type='datathon').filter(Q(title__regex=keyword_reg)|Q(content__regex=keyword_reg)).order_by('-publish_date')
        c_datathon = datathon.count()
        datathon_rows = []
        for x in datathon[:6]:
            datathon_rows.append({
                'title': x.title,
                'content': extract_text_summary(highlight(x.content,keyword)),
                'id': x.id
            })

        themeyear = News.objects.filter(lang=lang,status='pass',type='themeyear').filter(Q(title__regex=keyword_reg)|Q(content__regex=keyword_reg)).order_by('-publish_date')
        c_themeyear = themeyear.count()
        themeyear_rows = []
        for x in themeyear[:6]:
            themeyear_rows.append({
                'title': x.title,
                'content': extract_text_summary(highlight(x.content,keyword)),
                'id': x.id
            })

        qa = Qa.objects.filter(Q(question__regex=keyword_reg)|Q(answer__regex=keyword_reg)).order_by('order')
        c_qa = qa.count()
        qa_rows = []
        for x in qa[:6]:
            qa_rows.append({
                'title': x.question,
                'content': x.answer,
                'id': x.id
            })

        # resource
        resource = Resource.objects.filter(lang=lang,title__regex=keyword_reg).order_by('-publish_date')
        c_resource = resource.count()
        resource_rows = []
        for x in resource[:6]:
            extension = 'link' if x.extension in ['doc-link','ext-link'] else x.extension
            resource_rows.append({
                'cate': get_resource_cate(x.extension),
                'title': x.title,
                'extension': extension,
                'resource_type': x.resource_type,
                'url': x.url,
                'doc_url': x.doc_url,
                'date': x.publish_date.strftime("%Y-%m-%d")
            })
        
        user_stat_options = UserDownloadStat.option_choice
        affiliation_options = [u for u in user_stat_options if u[0].startswith('a')]
        role_options = [u for u in user_stat_options if u[0].startswith('b')]
        purpose_options = [u for u in user_stat_options if u[0].startswith('c')]

        response = {
            'keyword': keyword,
            'rank_groups': TAXON_RANK_GROUPS,
            'taxon': {'rows': taxon_rows, 'count': c_taxon, 'card': taxon_cards, 'more': taxon_more},
            'occurrence': {'rows': occurrence_rows, 'count': c_occurrence, 'card': occ_cards, 'more': occurrence_more},
            'collection': {'rows': collection_rows, 'count': c_collection, 'card': col_cards, 'more': collection_more},
            'news': {'rows': news_rows, 'count': c_news},
            'event': {'rows': event_rows, 'count': c_event},
            'project': {'rows': project_rows, 'count': c_project},
            'datathon': {'rows': datathon_rows, 'count': c_datathon},
            'resource': {'rows': resource_rows, 'count': c_resource},
            'themeyear': {'rows': themeyear_rows, 'count': c_themeyear},
            'qa': {'rows': qa_rows, 'count': c_qa},
            'all_empty': all(not lst for lst in [taxon_rows, occurrence_rows, collection_rows, news_rows, event_rows, project_rows,
                                                 datathon_rows, resource_rows, themeyear_rows, qa_rows]),
            'affiliation_options': affiliation_options, 'role_options': role_options, 'purpose_options': purpose_options
            }
    else:
        response = {
            'keyword': keyword,
            'rank_groups': TAXON_RANK_GROUPS,
            'taxon': {'count': 0},
            'occurrence': {'count': 0},
            'collection': {'count': 0},
            'news': {'count': 0},
            'event': {'count': 0},
            'project': {'count': 0},
            'datathon': {'count': 0},
            'resource': {'count': 0},
            'themeyear': {'count': 0},
            'qa': {'count': 0},
            'all_empty': True,
            'too_short_latin': too_short_latin,
        }

    resp =  render(request, 'data/search_full.html', response)

    # 超過 2 秒才記錄各段耗時（occ_col/taxon 平行；others = 新聞、問答等 DB 查詢 + render）
    total = time.perf_counter() - t_start
    if total > 2:
        cards = timings.pop('cards', 0)
        detail = ' '.join(f'{k}={v:.2f}s' for k, v in timings.items())
        logger.warning('search_full slow: keyword=%r total=%.2fs %s others=%.2fs', keyword, total, detail, total - cards)

    media_rule = get_media_rule()
    resp._csp_update = {
        'img-src': media_rule,
        'media-src': media_rule,
    }
    return resp


def background_submit_sensitive_request(project_type, req_dict, query_id):
    # 重新派送時已建立過審核單就略過，避免重複通知
    if SensitiveDataResponse.objects.filter(query_id=query_id).exists():
        return

    if project_type == '0':

        # 個人研究計畫
        query_list = create_search_query(req_dict=req_dict, get_raw_map=True)

        # 抓出所有單位
        query = { "query": "rawDecimalLatitude:*",
                    "offset": 0,
                    "limit": 0,
                    "filter": query_list,
                    "facet":{  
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
        groups = []
        if  response.json()['facets'].get('group'):
            group = response.json()['facets']['group']['buckets']
            for g in group:
                groups.append(g['val'])

        now = datetime.now() + timedelta(hours=8)

        for p in Partner.objects.filter(group__in=groups):
            sdr = SensitiveDataResponse.objects.create(
                partner_id = p.id,
                status = 'pending',
                query_id = query_id,
                due = check_due(now.date(),14) 
            )       
            # 寄送通知給系統管理員 & 單位管理員
            usrs = User.objects.filter(Q(is_system_admin=True)|Q(is_partner_admin=True, partner_id=p.id)) # 個人研究計畫
            for u in usrs:
                nn = Notification.objects.create(
                    type = 3,
                    content = sdr.id,
                    user = u,
                )
                content = nn.get_type_display().replace('0000', str(nn.content))
                send_notification([u.id],content,'單次使用敏感資料申請通知')

    else:
        # 委辦工作或補助計畫
        now = datetime.now() + timedelta(hours=8)
        sdr = SensitiveDataResponse.objects.create(
                    status = 'pending',
                    query_id = query_id,
                    due = check_due(now.date(),7) 
                )     
        usrs = User.objects.filter(is_system_admin=True) 
        for u in usrs:
            nn = Notification.objects.create(
                type = 3,
                content = sdr.id,
                user = u
            )
            content = nn.get_type_display().replace('0000', str(nn.content))
            send_notification([u.id],content,'單次使用敏感資料申請通知')


# 給工具使用的API
def get_taxon_by_region(request):

    is_in_taiwan = request.GET.get('only_in_taiwan')
    exclude_cultured = request.GET.get('exclude_cultured')
    county = request.GET.get('county')
    municipality = request.GET.get('municipality')
    
    query_list = []
    if bioGroup := request.GET.get('bioGroup'):
        groups = split_group_map.get(bioGroup, [bioGroup])
        query_list.append(f'taxonGroup:({" OR ".join(solr_quote(g) for g in groups)})')

    if is_in_taiwan == 'yes':
        query_list.append('is_in_taiwan:true')

    if exclude_cultured == 'yes':
        query_list.append('-alien_type:cultured')

    if county:
        query_list.append(f'county:{solr_quote(county)}')

    if municipality:
        query_list.append(f'municipality:{solr_quote(municipality)}')

    # 階層只撈種&種下 再往上補階層到科

    selected_ranks = rank_list[rank_list.index('species'):]
    query_list.append('taxonRank:({})'.format(' OR '.join(selected_ranks)))

    query = { "query": "*:*",
        "limit": 0,
        "filter": query_list,
        "facet": {"taxonID": {
                        'type': 'terms',
                        'field': 'taxonID',
                        'mincount': 1,
                        'limit': -1,
                        'offset': 0,
                        'allBuckets': False,
                        'numBuckets': False
                  }}
    }

    query_req = json.dumps(query)

    resp = requests.post(f'{RECORDS_URL}?', data=query_req, headers={'content-type': "application/json" }, timeout=SOLR_TIMEOUT)
    resp = resp.json()
    taxon_ids = [r['val'] for r in resp['facets']['taxonID']['buckets']]

    # 從這邊再去取得這些階層的科&屬

    taxon_ids += get_family_taxon_ids(taxon_ids)
    taxon_ids = [x for x in taxon_ids if x and str(x).strip().lower() != 'nan']
    taxon_ids = list(set(taxon_ids))

    return HttpResponse(json.dumps(taxon_ids), content_type='application/json')
