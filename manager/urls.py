from django.urls import path

from . import views

urlpatterns = [
    # 敏感資料下載檔與含個資的上傳檔案（nginx 將這些路徑轉給 Django 檢查權限）
    path('media/download/sensitive/<path:name>', views.private_media, {'folder': 'download/sensitive'}, name='sensitive_download_file'),
    path('media/research_proposal/<path:name>', views.private_media, {'folder': 'research_proposal'}, name='research_proposal_file'),
    path('media/sensitive_report/<path:name>', views.private_media, {'folder': 'sensitive_report'}, name='sensitive_report_file'),
    # 確認是否登入
    path('get_is_authenticated', views.get_is_authenticated, name='get_is_authenticated'),
    # 後台頁面
    path('manager', views.manager, name='manager'),
    path('manager/partner', views.manager_partner, name='manager_partner'),
    path('manager/partner/news', views.partner_news, name='partner_news'),
    path('manager/partner/info', views.partner_info, name='partner_info'),
    path('manager/system', views.manager_system, name='manager_system'),
    path('manager/system/news', views.system_news, name='system_news'),
    path('manager/system/info', views.system_info, name='system_info'),
    path('manager/system/keyword', views.system_keyword, name='system_keyword'),
    path('manager/system/resource', views.system_resource, name='system_resource'),
    path('manager/system/qa', views.system_qa, name='system_qa'),
    path('manager/apply/<query_id>', views.sensitive_apply_info, name='sensitive_apply_info'),
    path('manager/extend/<sdr_id>', views.sensitive_extend_review, name='sensitive_extend_review'),
    # 登入 / 登出
    path('login', views.login_user, name='login'),
    path('logout', views.logout_user, name='logout'),
    path('login/google/callback', views.get_auth_callback, name='get_auth_callback'),
    # 驗證連結: 註冊email / 重設密碼
    path('verify-user/<uidb64>/<token>', views.verify_user, name='verify'),
    path('verify-reset-password/<uidb64>/<token>', views.verify_reset_password, name='verify_reset_password'),
    # 重設密碼
    path('reset_password', views.reset_password, name='reset_password'),
    path('reset_password_submit', views.reset_password_submit, name='reset_password_submit'),
    path('send_reset_password', views.send_reset_password, name='send_reset_password'),
    # 註冊
    path('register', views.register, name='register'),
    path('register/verification', views.register_verification, name='register_verification'),
    path('register/success', views.register_success, name='register_success'),
    path('register/resend/verification', views.resend_verification_email, name='resend_verification_email'),
    # 個人資料修改 / 單位帳號申請
    path('update_personal_info', views.update_personal_info, name='update_personal_info'),
    path('send_partner_request', views.send_partner_request, name='send_partner_request'),
    path('withdraw_partner_request', views.withdraw_partner_request, name='withdraw_partner_request'),
    # 帳號後台
    path('update_user_status', views.update_user_status, name='update_user_status'), 
    path('update_partner_info', views.update_partner_info, name='update_partner_info'), 
    # 系統後台 關鍵字 / TBIA設定
    path('update_keywords', views.update_keywords, name='update_keywords'),
    path('update_tbia_about', views.update_tbia_about, name='update_tbia_about'),
    # 取得資料 後台統計圖 / 敏感資料申請內容
    path('get_partner_stat', views.get_partner_stat, name='get_partner_stat'),
    path('get_taxon_group_stat', views.get_taxon_group_stat, name='get_taxon_group_stat'),
    path('get_user_download_stat', views.get_user_download_stat, name='get_user_download_stat'),
    path('get_system_stat', views.get_system_stat, name='get_system_stat'),
    path('get_taxon_stat', views.get_taxon_stat, name='get_taxon_stat'),
    path('get_request_detail', views.get_request_detail, name='get_request_detail'), 
    path('get_keyword_stat', views.get_keyword_stat, name='get_keyword_stat'), 
    path('get_checklist_stat', views.get_checklist_stat, name='get_checklist_stat'), 
    path('get_ark_stat', views.get_ark_stat, name='get_ark_stat'), 
    path('get_data_stat', views.get_data_stat, name='get_data_stat'), 
    path('get_taxon_group_list', views.get_taxon_group_list, name='get_taxon_group_list'), 
    path('get_temporal_stat', views.get_temporal_stat, name='get_temporal_stat'), 
    # link 管理
    path('edit_link', views.edit_link, name='edit_link'),
    path('get_link_content', views.get_link_content, name='get_link_content'),
    # resource 管理
    path('save_resource_file', views.save_resource_file, name='save_resource_file'),
    path('submit_resource', views.submit_resource, name='submit_resource'),
    path('publish_new_resource_version', views.publish_new_resource_version, name='publish_new_resource_version'),
    path('get_resource_ark_table', views.get_resource_ark_table, name='get_resource_ark_table'),
    # news 管理
    path('submit_news', views.submit_news, name='submit_news'),
    path('withdraw_news', views.withdraw_news, name='withdraw_news'),
    path('get_news_content', views.get_news_content, name='get_news_content'),
    path('save_news_image', views.save_news_image, name='save_news_image'),
    # feedback 通知 / 管理
    path('send_feedback', views.send_feedback, name='send_feedback'),
    path('update_feedback', views.update_feedback, name='update_feedback'),
    # 問題回報
    path('send_issue', views.send_issue, name='send_issue'),
    # QA 管理
    path('submit_qa', views.submit_qa, name='submit_qa'),
    path('delete_qa', views.delete_qa, name='delete_qa'),
    # 各表格換頁
    path('change_manager_page', views.change_manager_page, name='change_manager_page'),
    # 敏感資料申請報表
    path('download_sensitive_report', views.download_sensitive_report, name='download_sensitive_report'),
    path('download_partner_sensitive_report', views.download_partner_sensitive_report, name='download_partner_sensitive_report'),
    # 申請 ark
    path('submit_apply_ark', views.submit_apply_ark, name='submit_apply_ark'),
    # 敏感資料成果提交
    path('submit_sensitive_report', views.submit_sensitive_report, name='submit_sensitive_report'),
    path('download_applicant_sensitive_report', views.download_applicant_sensitive_report, name='download_applicant_sensitive_report'),
    # 首頁連結文字管理
    path('manager/system/index_event', views.system_index_event, name='system_index_event'),
    path('update_index_event', views.update_index_event, name='update_index_event'),
    # 限制型 API key 管理
    path('manager/system/apikey', views.system_apikey, name='system_apikey'),
    path('get_apikey_list', views.get_apikey_list, name='get_apikey_list'),
    path('get_apikey_user', views.get_apikey_user, name='get_apikey_user'),
    path('create_apikey', views.create_apikey, name='create_apikey'),
    path('reveal_apikey', views.reveal_apikey, name='reveal_apikey'),
    path('disable_apikey', views.disable_apikey, name='disable_apikey'),
    path('renew_apikey', views.renew_apikey, name='renew_apikey'),
    # 比對結果統計
    path('get_match_stat', views.get_match_stat, name='get_match_stat'),
]
